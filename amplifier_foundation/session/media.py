"""Session-owned original media. Hosts own policy, origins and checkpoints.

No application root selection, transcript writer or vendor wire encoding lives
here. Durability uses POSIX descriptors/directory fsync or native Windows NTFS
handles with the documented session-subtree FlushFileBuffers boundary.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import copy
import hashlib
import io
import json
import math
import os
import re
import stat
import tempfile
import threading
import time
import uuid
import warnings
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable

try:
    import fcntl
except ImportError:  # Text/ref readers remain importable on unqualified platforms.
    fcntl = None

if os.name == "nt":
    from . import _windows_media
    # Internal descriptor adapter only; never monkeypatch the process-wide os
    # module. Keep every POSIX operation and the shared state machine unchanged.
    os = _windows_media.media_os
    fcntl = _windows_media.flock
    tempfile = _windows_media.temporary_files

MEDIA_NAMESPACE = "experimental.media.v1"
_SESSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,220}$")
_SHA = re.compile(r"^[0-9a-f]{64}$")
_STAGE_NAME = re.compile(r"[0-9a-f]{32}\.bin")
_REF_FIELDS = {"v", "session_id", "sha256", "mime", "bytes", "width", "height", "provenance"}
_ORIGIN_FIELDS = {"kind", "session_id", "id", "created_at", "expires_at"}
_IMAGE_MIME = {"PNG": "image/png", "JPEG": "image/jpeg",
               "GIF": "image/gif", "WEBP": "image/webp"}
_IMAGE_FORMATS = tuple(_IMAGE_MIME)
_MIMES = frozenset(_IMAGE_MIME.values())
_CHUNK = 64 * 1024  # I/O chunk, not an observation quota.


class MediaRefusal(ValueError):
    """Local refusal, never evidence of a transport attempt."""

    def __init__(self, message: str, *, code: str = "refused") -> None:
        super().__init__(message)
        self.code = code


def _json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _key(value: Any) -> str:
    return hashlib.sha256(_json(value)).hexdigest()


def _positive(value: Any, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise MediaRefusal(f"{name} must be a positive integer")
    return value


def _session(value: Any) -> str:
    if not isinstance(value, str) or not _SESSION.fullmatch(value):
        raise MediaRefusal("invalid session identity")
    return value


def _date(value: Any) -> datetime:
    if not isinstance(value, str):
        raise MediaRefusal("timestamp must be timezone-qualified text")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise MediaRefusal("invalid timestamp") from exc
    if result.tzinfo is None or result.utcoffset() is None:
        raise MediaRefusal("timestamp must include timezone")
    return result


def validate_blob_ref(ref: Any) -> dict[str, Any]:
    """Strict minimum reader; structural validity never grants access."""
    if not isinstance(ref, dict) or set(ref) != _REF_FIELDS:
        raise MediaRefusal("invalid media reference fields")
    if type(ref["v"]) is not int or ref["v"] != 1:
        raise MediaRefusal("unsupported media reference version")
    _session(ref["session_id"])
    if not isinstance(ref["sha256"], str) or not _SHA.fullmatch(ref["sha256"]):
        raise MediaRefusal("invalid original media digest")
    if not isinstance(ref["mime"], str) or ref["mime"] not in _MIMES:
        raise MediaRefusal("unsupported image format")
    for name in ("bytes", "width", "height"):
        _positive(ref[name], name)
    origin = ref["provenance"]
    if not isinstance(origin, dict) or set(origin) != _ORIGIN_FIELDS:
        raise MediaRefusal("invalid original media provenance fields")
    if not isinstance(origin["kind"], str) or origin["kind"] not in {"tool", "upload", "host"}:
        raise MediaRefusal("invalid media origin kind")
    _session(origin["session_id"])
    if not isinstance(origin["id"], str) or not origin["id"]:
        raise MediaRefusal("missing actual origin identity")
    created = _date(origin["created_at"])
    if origin["expires_at"] is not None and _date(origin["expires_at"]) < created:
        raise MediaRefusal("expiry precedes original observation")
    return copy.deepcopy(ref)


@dataclass(frozen=True)
class MediaPolicy:
    """Optional host quotas; decoder/filesystem safety is enforced separately."""
    max_bytes: int | None = None
    max_pixels: int | None = None
    max_images: int | None = None
    retention: str = "durable"
    ttl_seconds: float | None = None

    def __post_init__(self) -> None:
        for name in ("max_bytes", "max_pixels", "max_images"):
            if getattr(self, name) is not None:
                _positive(getattr(self, name), name)
        if self.retention not in {"durable", "request-only", "drop"}:
            raise MediaRefusal("unsupported host retention policy")
        if self.ttl_seconds is not None and (
            isinstance(self.ttl_seconds, bool)
            or not isinstance(self.ttl_seconds, (int, float))
            or not math.isfinite(self.ttl_seconds) or self.ttl_seconds <= 0
        ):
            raise MediaRefusal("invalid host media TTL")

    def restrict(self, policy: Any) -> MediaPolicy:
        if policy is None:
            return self
        if not isinstance(policy, Mapping) or set(policy) - {
            "max_bytes", "max_pixels", "max_images", "retention"
        }:
            raise MediaRefusal("unknown producer policy")
        changes = {}
        for name in ("max_bytes", "max_pixels", "max_images"):
            if name in policy:
                value = _positive(policy[name], name)
                if getattr(self, name) is not None and value > getattr(self, name):
                    raise MediaRefusal("producer cannot expand host limits")
                changes[name] = value
        rank = {"drop": 0, "request-only": 1, "durable": 2}
        if "retention" in policy:
            value = policy["retention"]
            if not isinstance(value, str) or value not in rank or rank[value] > rank[self.retention]:
                raise MediaRefusal("producer cannot expand retention")
            changes["retention"] = value
        return replace(self, **changes)


def _windows_resource_byte_limit(fd: int, policy: MediaPolicy) -> int:
    try:
        available = _windows_media.capacity(fd)
        if policy.max_bytes is not None:
            available = min(available, policy.max_bytes)
        return _positive(available, "available image storage bytes")
    except OSError as exc:
        raise MediaRefusal("cannot establish filesystem media resource bound") from exc


def _resource_byte_limit(fd: int, policy: MediaPolicy) -> int:
    """Real capacity of the held destination, not a package observation quota."""
    if os.name == "nt":
        return _windows_resource_byte_limit(fd, policy)
    try:
        space = os.fstatvfs(fd)
        block_size = _positive(space.f_frsize, "filesystem fragment size")
        if type(space.f_bavail) is not int or space.f_bavail < 0:
            raise MediaRefusal("filesystem available capacity is invalid")
        bounds = [space.f_bavail * block_size]
        try:
            import resource
        except ImportError:
            pass  # The filesystem still supplies a finite resource boundary.
        else:
            soft, _ = resource.getrlimit(resource.RLIMIT_FSIZE)
            if soft != resource.RLIM_INFINITY:
                if type(soft) is not int or soft < 0:
                    raise MediaRefusal("process file-size resource limit is invalid")
                bounds.append(soft)
        if policy.max_bytes is not None:
            bounds.append(policy.max_bytes)
        return _positive(min(bounds), "available image storage bytes")
    except OSError as exc:
        raise MediaRefusal("cannot establish filesystem media resource bound") from exc


def media_policy_for_root(
    root: Path | str, *, host_limits: Mapping | None = None,
    provider_limits: Mapping | None = None, retention: str = "durable",
    ttl_seconds: float | None = None,
) -> MediaPolicy:
    """Adapt explicit trusted limits; never invent a count or expiry default.

    ``root`` must already be an owner-private directory. This read-only check
    confers no filesystem authority; every store independently opens its own
    explicit root and rechecks destination capacity for every image. Provider
    limits are optional facts supplied by their actual host/provider owner.
    """
    limits: dict[str, int | None] = dict.fromkeys(("max_bytes", "max_pixels", "max_images"))
    for source in (host_limits, provider_limits):
        if source is None:
            continue
        if not isinstance(source, Mapping) or set(source) - set(limits):
            raise MediaRefusal("unknown host/provider media limits")
        for name, value in source.items():
            if value is None:
                continue
            value = _positive(value, name)
            limits[name] = value if limits[name] is None else min(limits[name], value)
    policy = MediaPolicy(**limits, retention=retention, ttl_seconds=ttl_seconds)
    fd = _root_descriptor(Path(root), create=False)
    try:
        _resource_byte_limit(fd, policy)
    finally:
        os.close(fd)
    return policy


def _private_file(fd: int) -> os.stat_result:
    if os.name == "nt":
        return _windows_media.private_file(fd)
    value = os.fstat(fd)
    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
        raise MediaRefusal("media descriptor is not a private regular file")
    if value.st_mode & 0o077 or value.st_uid != os.getuid():
        raise MediaRefusal("media file is not owner-private")
    return value


def _directory(parent: int, name: str, *, create: bool = True) -> int:
    if os.name == "nt":
        return _windows_media.child_directory(parent, name, create=create)
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
            os.fsync(parent)
        except FileExistsError:
            pass
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    value = os.fstat(fd)
    if value.st_mode & 0o077 or value.st_uid != os.getuid():
        os.close(fd)
        raise MediaRefusal("media directory is not owner-private")
    return fd


def _root_descriptor(root: Path, *, create: bool = True) -> int:
    if os.name == "nt":
        return _windows_media.root_directory(root, create=create)
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        raise MediaRefusal("media durability requires qualified POSIX descriptors")
    if not root.is_absolute() or ".." in root.parts or root == Path("/"):
        raise MediaRefusal("media root must be explicit absolute private path")
    parent = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in root.parts[1:]:
            try:
                fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o700, dir_fd=parent)
                os.fsync(parent)
                fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = fd
        value = os.fstat(parent)
        if value.st_mode & 0o077 or value.st_uid != os.getuid():
            raise MediaRefusal("media root must be owner-private")
        return parent
    except BaseException:
        os.close(parent)
        raise


class _Base64Stream:
    def __init__(self, data: str) -> None:
        self.data, self.position, self.pending, self.ended = data, 0, b"", False

    def read(self, n: int) -> bytes:
        if not self.pending and not self.ended:
            end = min(len(self.data), self.position + max(4, (n // 3) * 4))
            text = self.data[self.position:end]
            self.position, self.ended = end, end == len(self.data)
            if not self.ended and "=" in text:
                raise MediaRefusal("base64 padding before end")
            try:
                self.pending = base64.b64decode(text, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise MediaRefusal("invalid strict base64 image") from exc
            if self.ended and base64.b64encode(self.pending).decode("ascii") != text:
                raise MediaRefusal("noncanonical base64 image")
        value, self.pending = self.pending[:n], self.pending[n:]
        return value


def _decode_image(stream: BinaryIO, policy: MediaPolicy) -> tuple[str, int, int]:
    try:
        from PIL import Image
    except ImportError as exc:
        raise MediaRefusal("image decoder unavailable; install the media extra") from exc
    try:
        # Pillow's installed bomb threshold is a decoder constraint, not a host
        # observation quota. Never turn a disabled global threshold into an
        # unlimited default, and never modify Pillow's process-global setting.
        decoder_pixels = Image.MAX_IMAGE_PIXELS
        if decoder_pixels is not None:
            decoder_pixels = _positive(decoder_pixels, "Pillow pixel safety threshold")
        bounds = [n for n in (decoder_pixels, policy.max_pixels) if n is not None]
        if not bounds:
            raise MediaRefusal("no finite image decoder pixel safety bound")
        pixel_limit = min(bounds)
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(stream, formats=_IMAGE_FORMATS) as image:
                width, height = image.size
                if width * height > pixel_limit:
                    raise MediaRefusal("image exceeds decoder or host pixel limit")
                if getattr(image, "is_animated", False):
                    raise MediaRefusal("animated images are not supported")
                mime = _IMAGE_MIME[image.format]
                image.verify()
            stream.seek(0)
            with Image.open(stream, formats=_IMAGE_FORMATS) as decoded:
                decoded.load()
            return mime, width, height
    except MediaRefusal:
        raise
    except Exception as exc:
        raise MediaRefusal("image decoder rejected original bytes") from exc


class SessionMediaStore:
    """Explicit host-owned store. Never inherit a parent's live instance."""

    def __init__(self, root: Path | str, session_id: str, *, policy: MediaPolicy | None = None,
                 checkpoint_verifier: Callable[[Any], Any] | None = None,
                 origin_resolver: Callable[[], Any] | None = None,
                 policy_verifier: Callable[..., Any] | None = None,
                 nested_verifier: Callable[..., Any] | None = None,
                 read_only: bool = False,
                 source_read_verifier: Callable[..., Any] | None = None,
                 request_only_verifier: Callable[..., Any] | None = None) -> None:
        self.session_id = _session(session_id)
        if policy is not None and not isinstance(policy, MediaPolicy):
            raise MediaRefusal("store policy must be a MediaPolicy or None")
        self.policy, self.root = policy if policy is not None else MediaPolicy(), Path(root)
        self.checkpoint_verifier, self.origin_resolver = checkpoint_verifier, origin_resolver
        self.policy_verifier, self.nested_verifier = policy_verifier, nested_verifier
        self.read_only = read_only
        self.source_read_verifier = source_read_verifier
        self.request_only_verifier = request_only_verifier
        self.epoch, self._closed = 0, False
        self._lock = threading.RLock()
        self._prepared: dict[int, Any] = {}
        self._checkpoints: dict[str, Any] = {}
        self._root = _root_descriptor(self.root, create=not read_only)
        self._dirs: dict[str, int] = {}
        self._ownership: int | None = None
        try:
            if not read_only:
                self._ownership = os.open("writer.lock", os.O_RDWR | os.O_CREAT |
                                          os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=self._root)
                _private_file(self._ownership)
                try:
                    fcntl.flock(self._ownership, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise MediaRefusal("media store already has an active writer") from exc
            for name in ("assets", "staging", "records", "origins"):
                self._dirs[name] = _directory(self._root, name, create=not read_only)
            owner = self._read(self._root, "owner.json")
            if owner is None:
                self._write(self._root, "owner.json", {"v": 1, "session_id": self.session_id})
            elif owner != {"v": 1, "session_id": self.session_id}:
                raise MediaRefusal("media root belongs to a different session")
            if os.name == "nt" and not read_only:
                # Visible names may survive a previous failed initialization; owner.json
                # bytes were flushed before replacement, so finish every owned-directory barrier.
                for directory in self._dirs.values():
                    os.fsync(directory)
                os.fsync(self._root)
        except BaseException:
            self.close()
            raise

    def _check(self) -> None:
        if self._closed:
            raise MediaRefusal("media store closed")

    def _writable(self) -> None:
        self._check()
        if self.read_only:
            raise MediaRefusal("read-only media store cannot mutate")

    def _read(self, directory: int, name: str) -> Any:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            _private_file(stream.fileno())
            return json.load(stream)

    def _write(self, directory: int, name: str, value: Any) -> None:
        self._replace_record(directory, name, value)
        os.fsync(directory)

    def _replace_record(self, directory: int, name: str, value: Any) -> None:
        """Replace a file after flushing its bytes. The caller flushes its directory."""
        if self.read_only:
            raise MediaRefusal("read-only media store cannot mutate")
        temporary = f".{name}.{uuid.uuid4().hex}"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        # Failure deliberately leaves evidence; never replay/delete uncertain writes.
        with os.fdopen(fd, "wb") as stream:
            stream.write(_json(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)

    def _origin(self, origin: Any, policy: MediaPolicy) -> tuple[dict, str]:
        if origin is None:
            if self.origin_resolver is None:
                raise MediaRefusal("no trusted current-call media origin binding")
            origin = self.origin_resolver()
        if not isinstance(origin, Mapping) or set(origin) not in (
            {"kind", "session_id", "id"}, _ORIGIN_FIELDS
        ):
            raise MediaRefusal("invalid trusted media origin")
        origin = dict(origin)
        if origin["kind"] not in {"tool", "upload", "host"}:
            raise MediaRefusal("invalid media origin")
        _session(origin["session_id"])
        if origin["session_id"] != self.session_id:
            raise MediaRefusal("origin is not bound to this session")
        if not isinstance(origin["id"], str) or not origin["id"]:
            raise MediaRefusal("real origin ID required")
        key = _key({k: origin[k] for k in ("kind", "session_id", "id")})
        prior = self._read(self._dirs["origins"], key + ".json")
        if prior:
            if set(origin) == _ORIGIN_FIELDS and origin != prior["origin"]:
                raise MediaRefusal("conflicting original provenance")
            return prior["origin"], key
        if set(origin) != _ORIGIN_FIELDS:
            origin.update(created_at=datetime.now(timezone.utc).isoformat(), expires_at=None)
        created, expires = _date(origin["created_at"]), origin["expires_at"]
        if expires is not None and _date(expires) < created:
            raise MediaRefusal("original expiry precedes creation")
        if policy.ttl_seconds is not None:
            maximum = created + timedelta(seconds=policy.ttl_seconds)
            if expires is None or _date(expires) > maximum:
                origin["expires_at"] = maximum.isoformat()
        return origin, key

    def _source(self, value: Any) -> tuple[Any, str | None]:
        if isinstance(value, (bytes, bytearray, memoryview)):
            return io.BytesIO(value), None
        if hasattr(value, "read"):
            return value, None
        if isinstance(value, Mapping):
            if set(value) <= {"stream", "mime"} and "stream" in value:
                return value["stream"], value.get("mime")
            if set(value) <= {"encoding", "data", "mime"} and value.get("encoding") == "base64":
                if not isinstance(value.get("data"), str):
                    raise MediaRefusal("base64 source must be explicitly tagged text")
                return _Base64Stream(value["data"]), value.get("mime")
        raise MediaRefusal("unsupported canonical image-bytes source")

    def _stage(self, value: Any, origin: dict, policy: MediaPolicy) -> dict:
        stream, claimed_mime = self._source(value)
        if not callable(getattr(stream, "read", None)):
            raise MediaRefusal("image source must be binary stream")
        name = uuid.uuid4().hex + ".bin"
        self._write(self._dirs["staging"], name + ".json", {
            "v": 1, "state": "staging", "staging": name, "origin": origin,
            "intended_owner": self.session_id, "ref": None,
        })
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=self._dirs["staging"])
        sha, length = hashlib.sha256(), 0
        with os.fdopen(fd, "w+b") as target:
            byte_limit = _resource_byte_limit(target.fileno(), policy)
            while True:
                read_size = min(_CHUNK, byte_limit - length + 1)
                chunk = stream.read(read_size)
                if not isinstance(chunk, bytes):
                    raise MediaRefusal("image stream returned non-binary data")
                if len(chunk) > read_size:
                    raise MediaRefusal("image stream exceeded requested read bound")
                if not chunk:
                    break
                length += len(chunk)
                if length > byte_limit:
                    raise MediaRefusal("image exceeds filesystem, process or host byte limit")
                if len(chunk) > _resource_byte_limit(target.fileno(), policy):
                    raise MediaRefusal("filesystem image capacity changed during staging")
                target.write(chunk)
                sha.update(chunk)
            if not length:
                raise MediaRefusal("empty image")
            target.flush()
            target.seek(0)
            mime, width, height = _decode_image(target, policy)
            if claimed_mime is not None and claimed_mime != mime:
                raise MediaRefusal("claimed MIME differs from original image")
            os.fsync(target.fileno())
        os.fsync(self._dirs["staging"])
        ref = {"v": 1, "session_id": self.session_id, "sha256": sha.hexdigest(),
               "mime": mime, "bytes": length, "width": width, "height": height,
               "provenance": copy.deepcopy(origin)}
        record_name = _key(ref) + ".json"
        prior = self._read(self._dirs["records"], record_name)
        if prior is None:
            self._write(self._dirs["records"], record_name, {
                "v": 1, "ref": ref, "state": "staged", "staging": name,
                "retention": policy.retention, "checkpoint": None,
                "intended_owner": self.session_id,
            })
        elif prior["ref"] != ref or prior["retention"] != policy.retention:
            raise MediaRefusal("conflicting staged media observation")
        elif policy.retention == "durable" and self._has_original(prior):
            # Re-ingest validated the bytes again. Retire only this invocation's
            # scratch after proving the earlier record still has its own original.
            try:
                self._remove_stage(name)
            except OSError:
                if os.name == "nt":
                    raise
                # POSIX: the original record remains authoritative.
            return ref
        self._write(self._dirs["staging"], name + ".json", {
            "v": 1, "state": "staged", "staging": name, "origin": origin,
            "intended_owner": self.session_id, "ref": ref,
        })
        return ref

    def _has_original(self, record: dict) -> bool:
        ref = record["ref"]
        expiry = ref["provenance"]["expires_at"]
        if expiry is not None and _date(expiry) <= datetime.now(timezone.utc):
            return False
        if record["state"] == "staged":
            directory, name = self._dirs["staging"], record.get("staging")
        elif record["state"] in {"published", "committed"}:
            directory, name = self._dirs["assets"], ref["sha256"]
        else:
            return False
        try:
            if record["state"] == "staged" and not self._owns_stage(record):
                return False
            self._verify_file(ref, directory, name)
        except (OSError, ValueError):
            return False  # The fresh copy may be useful for recovery.
        return True

    async def ingest(self, value: Any, *, source_format: str, origin: Any, policy: Any) -> dict:
        return self.ingest_sync(value, source_format=source_format, origin=origin, policy=policy)

    def ingest_sync(self, value: Any, *, source_format: str, origin: Any, policy: Any) -> dict:
        """Host-only synchronous adapter; structural capability remains async."""
        self._writable()
        with self._lock:
            selected = self.policy.restrict(policy)
            provenance, origin_key = self._origin(origin, selected)
            if selected.retention == "drop":
                raise MediaRefusal("host policy forbids retaining image bytes")
            if source_format == "image-bytes":
                refs = [self._stage(value, provenance, selected)]
                normalized = refs[0]
            elif source_format == "core-tool-result":
                normalized, refs = self._adapt_tool_result(value, provenance, selected)
            else:
                raise MediaRefusal("unknown canonical media source format")
            if selected.max_images is not None and len(refs) > selected.max_images:
                raise MediaRefusal("image count exceeds host limit")
            old = self._read(self._dirs["origins"], origin_key + ".json")
            if old and old["refs"] != refs and not (
                source_format == "core-tool-result"
                and all(ref in old["refs"] for ref in refs)
            ):
                raise MediaRefusal("conflicting reuse of actual media origin")
            if not old:
                self._write(self._dirs["origins"], origin_key + ".json", {
                    "v": 1, "origin": provenance, "refs": refs, "publication": None,
                })
            return {"value": normalized, "staged_refs": copy.deepcopy(refs)}


    def _adapt_tool_result(self, value: Any, origin: dict, policy: MediaPolicy) -> tuple[Any, list]:
        from amplifier_core import ToolResult
        from amplifier_core.message_models import ImageBlock, TextBlock

        if not isinstance(value, ToolResult):
            raise MediaRefusal("core-tool-result requires actual Core ToolResult")
        result = value.model_copy(deep=True)
        refs: list[dict] = []
        output = result.output
        if isinstance(output, dict) and MEDIA_NAMESPACE in output:
            carrier = output[MEDIA_NAMESPACE]
            if not isinstance(carrier, dict) or set(carrier) != {"refs"} or not isinstance(carrier["refs"], list):
                raise MediaRefusal("invalid structured tool media carrier")
            for ref in carrier["refs"]:
                self.validate_ref(ref, committed=False, check_expiry=False)
                self._validate_origin_relation(origin, ref)
                refs.append(copy.deepcopy(ref))
        content = []
        for block in getattr(result, "content", None) or []:
            if not isinstance(block, ImageBlock):
                content.append(block)
                continue
            if policy.max_images is not None and len(refs) >= policy.max_images:
                raise MediaRefusal("image count exceeds host limit")
            source = block.source
            if set(source) - {"type", "media_type", "data"} or source.get("type") != "base64":
                raise MediaRefusal("only canonical inline base64 tool images supported")
            ref = self._stage({"encoding": "base64", "data": source.get("data"),
                               "mime": source.get("media_type")}, origin, policy)
            refs.append(ref)
            content.append(TextBlock(text=f"[Session image {ref['sha256']}]"))
        if refs:
            if output is None:
                output = {}
            elif not isinstance(output, dict):
                output = {"result": output}  # Never parse JSON-looking original text.
            result.output = {**output, MEDIA_NAMESPACE: {"refs": copy.deepcopy(refs)}}
        if hasattr(result, "content"):
            result.content = content or None
        return result, refs

    def _validate_origin_relation(self, origin: dict, ref: dict) -> None:
        if ref["provenance"] == origin:
            return
        if self.nested_verifier is None or self.nested_verifier(
            copy.deepcopy(origin), copy.deepcopy(ref)
        ) is not True:
            raise MediaRefusal("no dispatcher-attested parent/child media relationship")

    def validate_ref(self, ref: Any, *, committed: bool = True,
                     check_expiry: bool = True) -> dict:
        self._check()
        normalized = validate_blob_ref(ref)
        if normalized["session_id"] != self.session_id:
            raise MediaRefusal("foreign media owner")
        record = self._read(self._dirs["records"], _key(normalized) + ".json")
        if record is None or record["ref"] != normalized:
            raise MediaRefusal("unowned or forged media reference")
        if record["state"] == "dropped" or self.policy.retention == "drop":
            raise MediaRefusal("media retention revoked")
        if committed:
            if record["state"] != "committed":
                raise MediaRefusal("media lacks acknowledged canonical checkpoint")
            self.verify_checkpoint(normalized)
        expires = normalized["provenance"]["expires_at"]
        if check_expiry and expires is not None and _date(expires) <= datetime.now(timezone.utc):
            raise MediaRefusal("original image observation expired", code="expired")
        if check_expiry and self.policy_verifier is not None:
            if self.policy_verifier(copy.deepcopy(normalized), purpose="model") is not True:
                raise MediaRefusal("source owner refused media delivery", code="source_policy")
        return normalized

    def validate_published_ref(self, ref: Any, *, check_expiry: bool = False) -> dict:
        """Host-only accepted history/recovery identity, not model reachability.

        The host separately owns the selected current/recovery source and its
        export/transfer permission. Staged observations never qualify.
        """
        return self._validate_source_ref(ref, purpose="transfer", check_expiry=check_expiry)

    def _validate_source_ref(self, ref: Any, *, purpose: str, check_expiry: bool = False) -> dict:
        normalized = self.validate_ref(ref, committed=False, check_expiry=check_expiry)
        record = self._read(self._dirs["records"], _key(normalized) + ".json")
        if purpose == "download" and record["state"] != "committed":
            raise MediaRefusal("download requires a previously checkpointed original")
        if record["state"] not in {"published", "committed"}:
            raise MediaRefusal("media lacks accepted publication")
        if self.read_only and (
            self.source_read_verifier is None or self.source_read_verifier(
                copy.deepcopy(normalized), purpose=purpose
            ) is not True
        ):
            raise MediaRefusal(f"read-only {purpose} lacks verified selected source")
        return normalized

    def resolve_published_ref(self, ref: Any) -> BinaryIO:
        return self._source_snapshot(ref, purpose="transfer")

    def resolve_checkpointed_ref_for_source_read(self, ref: Any) -> BinaryIO:
        """Open a verified original for a host-authorized download while the writer is asleep."""
        if not self.read_only:
            raise MediaRefusal("download requires a read-only observer")
        return self._source_snapshot(ref, purpose="download")

    def _source_snapshot(self, ref: Any, *, purpose: str) -> BinaryIO:
        def validate(selected) -> dict:
            if purpose == "transfer":
                return self.validate_published_ref(selected)
            return self._validate_source_ref(selected, purpose=purpose)

        def require_unexpired(normalized: dict) -> None:
            expires = normalized["provenance"]["expires_at"]
            if expires is not None and _date(expires) <= datetime.now(timezone.utc):
                raise MediaRefusal("expired source has metadata only", code="expired")

        normalized = validate(ref)
        require_unexpired(normalized)
        snapshot = self._open_verified(normalized, self._dirs["assets"], normalized["sha256"])
        try:
            final = validate(normalized)
            if purpose == "download":
                require_unexpired(final)
            return snapshot
        except BaseException:
            snapshot.close()
            raise

    def _verify_file(self, ref: dict, directory: int, name: str, copy_to: BinaryIO | None = None) -> None:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            before = _private_file(fd)
            if before.st_size != ref["bytes"]:
                raise MediaRefusal("original media size changed")
            sha = hashlib.sha256()
            while chunk := stream.read(_CHUNK):
                sha.update(chunk)
                if copy_to is not None:
                    copy_to.write(chunk)
            after = os.fstat(fd)
            stamp_field = (
                "st_birthtime_ns"
                if os.name == "nt" and hasattr(before, "st_birthtime_ns")
                else "st_ctime_ns"
            )
            fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", stamp_field)
            if any(getattr(before, f) != getattr(after, f) for f in fields) or sha.hexdigest() != ref["sha256"]:
                raise MediaRefusal("original media bytes changed")

    def _open_verified(self, ref: dict, directory: int, name: str) -> BinaryIO:
        snapshot = tempfile.TemporaryFile(mode="w+b")
        try:
            self._verify_file(ref, directory, name, copy_to=snapshot)
            snapshot.seek(0)
            return snapshot
        except BaseException:
            snapshot.close()
            raise

    def resolve_ref(self, ref: Any, *, committed: bool = True) -> BinaryIO:
        if self.read_only:
            raise MediaRefusal("observer reads require guarded resolve_published_ref")
        if committed:
            normalized = self.validate_ref(ref)
        else:
            # Keep a staged reader's snapshot alive across publication/retirement.
            with self._lock:
                normalized = self.validate_ref(ref, committed=False)
                record = self._read(self._dirs["records"], _key(normalized) + ".json")
                if record["state"] == "staged":
                    return self._open_verified(normalized, self._dirs["staging"], record["staging"])
        return self._open_verified(normalized, self._dirs["assets"], normalized["sha256"])

    async def publish(self, refs: Any, *, origin: Any, disposition: str) -> dict:
        return self.publish_sync(refs, origin=origin, disposition=disposition)

    def publish_sync(self, refs: Any, *, origin: Any, disposition: str) -> dict:
        """Host-only synchronous publication; no event loop or tool replay."""
        self._writable()
        if disposition not in {"retain", "drop"} or not isinstance(refs, list):
            raise MediaRefusal("invalid media publication request")
        refs = [validate_blob_ref(ref) for ref in refs]
        with self._lock:
            provenance, origin_key = self._origin(origin, self.policy)
            saved = self._read(self._dirs["origins"], origin_key + ".json")
            if saved is None and not refs:
                return {"refs": [], "publication": {"state": "dropped", "durability": "none"}}
            if saved is None or any(ref not in saved["refs"] for ref in refs):
                raise MediaRefusal("publication is not staged for actual origin")
            publication = {"refs": refs, "disposition": disposition}
            if saved["publication"] is not None:
                if saved["publication"] != publication:
                    raise MediaRefusal("conflicting publication for actual media origin")
                if os.name == "nt":
                    # A visible replace is not proof of the parent flush. Repeat
                    # matching record/asset barriers on every publication retry.
                    for ref in saved["refs"]:
                        name = _key(ref) + ".json"
                        record = self._read(self._dirs["records"], name)
                        if (not record or record.get("ref") != ref
                                or record.get("state") not in {"published", "committed", "dropped"}):
                            raise MediaRefusal("publication record is not settled")
                        if disposition == "retain" and ref in refs:
                            self.validate_ref(ref, committed=False, check_expiry=False)
                            self._verify_file(ref, self._dirs["assets"], ref["sha256"])
                            self._fsync_file(self._dirs["assets"], ref["sha256"])
                            os.fsync(self._dirs["assets"])
                        self._fsync_file(self._dirs["records"], name)
                    os.fsync(self._dirs["records"])
                    self._fsync_file(self._dirs["origins"], origin_key + ".json")
                    os.fsync(self._dirs["origins"])
                return {"refs": copy.deepcopy(refs if disposition == "retain" else []),
                        "publication": {"state": "published" if refs and disposition == "retain" else "dropped",
                                        "durability": "assets-only" if refs and disposition == "retain" else "none"}}
            for ref in saved["refs"]:
                record_name = _key(ref) + ".json"
                record = self._read(self._dirs["records"], record_name)
                retained = disposition == "retain" and ref in refs
                if record is not None and record["state"] == "dropped" and not retained:
                    # Reconcile an identical partially persisted drop operation.
                    if os.name == "nt":
                        self._fsync_file(self._dirs["records"], record_name)
                        os.fsync(self._dirs["records"])
                    continue
                checked = self.validate_ref(ref, committed=False, check_expiry=False)
                self._validate_origin_relation(provenance, checked)
                if retained:
                    with self.resolve_ref(ref, committed=False) as source:
                        digest = ref["sha256"]
                        try:
                            fd = os.open(digest, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                                         os.O_NOFOLLOW, 0o600, dir_fd=self._dirs["assets"])
                        except FileExistsError:
                            self._verify_file(ref, self._dirs["assets"], digest)
                            self._fsync_file(self._dirs["assets"], digest)
                            os.fsync(self._dirs["assets"])
                        else:
                            with os.fdopen(fd, "wb") as target:
                                while chunk := source.read(_CHUNK):
                                    target.write(chunk)
                                target.flush()
                                os.fsync(target.fileno())
                            os.fsync(self._dirs["assets"])
                    if record["state"] != "committed":
                        record["state"] = "published"
                elif record["state"] in {"committed", "published"} and ref["provenance"] != provenance:
                    # Outer suppression cannot revoke an independently settled child.
                    continue
                elif record["state"] == "committed":
                    raise MediaRefusal("publication cannot revoke committed reference")
                else:
                    record["state"] = "dropped"
                self._write(self._dirs["records"], record_name, record)
            saved["publication"] = publication
            self._write(self._dirs["origins"], origin_key + ".json", saved)
            kept = refs if disposition == "retain" else []
            return {"refs": copy.deepcopy(kept), "publication": {
                "state": "published" if kept else "dropped",
                "durability": "assets-only" if kept else "none",
            }}

    def acknowledge_checkpoint(self, receipt: Any) -> dict:
        """Host-only canonical ACK, not a seventh capability operation."""
        self._check()
        if self.read_only:
            raise MediaRefusal("read-only media store cannot bind canonical acceptance")
        if self.checkpoint_verifier is None:
            raise MediaRefusal("host has no durable checkpoint verifier")
        # Local checkpoint authority stays in memory. Its seal/HMAC/private path
        # must never be serialized or reconstructed from a journal.
        serialized = receipt.verify() if callable(getattr(receipt, "verify", None)) else receipt
        serialized = json.loads(_json(serialized))
        if isinstance(serialized, dict) and serialized.get("session_id", self.session_id) != self.session_id:
            raise MediaRefusal("checkpoint belongs to a different canonical session")
        checkpoint_key = _key(serialized)
        count = 0
        # Disk spool bounds memory by one ref and exhausts the source verifier
        # BEFORE any acceptance is bound (its final checks may still refuse).
        with self._lock, tempfile.TemporaryFile(mode="w+b") as pending:
            for ref in self.checkpoint_verifier(receipt):
                self.validate_ref(ref, committed=False, check_expiry=False)
                record = self._read(self._dirs["records"], _key(ref) + ".json")
                if record["state"] not in {"published", "committed"}:
                    raise MediaRefusal("checkpoint references unpublished media")
                if record["retention"] != "durable":
                    raise MediaRefusal("request-only observation cannot become durable")
                expiry = ref["provenance"]["expires_at"]
                expired = expiry is not None and _date(expiry) <= datetime.now(timezone.utc)
                if not (record["state"] == "committed" and expired):
                    self._verify_file(ref, self._dirs["assets"], ref["sha256"])
                stage = record.get("staging") if not expired else None
                pending.write(_json({"ref": ref, "staging": stage}) + b"\n")
                count += 1
            pending.seek(0)
            directory = self._dirs["records"]
            for line in pending:
                name = _key(json.loads(line)["ref"]) + ".json"
                record = self._read(directory, name)
                if (record["state"] == "committed" and "checkpoint" in record
                        and _key(record["checkpoint"]) == checkpoint_key):
                    # A prior replace can be visible despite a failed directory sync.
                    self._fsync_file(directory, name)
                else:
                    record.update(state="committed", checkpoint=serialized)
                    self._replace_record(directory, name, record)
            if count:
                # All entries share this directory. Finish the durability barrier
                # before retiring any staging or granting checkpoint access.
                os.fsync(directory)
                pending.seek(0)
                for line in pending:
                    observation = json.loads(line)
                    if observation["staging"]:
                        self._retire_committed_stage(observation)
            if os.name == "nt":
                # Expiry revokes deletion authority, not an outstanding directory
                # flush. One barrier covers all retirements, even an empty retry.
                os.fsync(self._dirs["staging"])
            self._checkpoints = {checkpoint_key: receipt}
        # This pipeline acknowledges only the existing legacy canonical source.
        # A caller-supplied diagnostic kind cannot select a different format.
        return {"state": "committed", "durability": "legacy-checkpoint-backed",
                "ref_count": count}

    def _remove_stage(self, name: str, *, sync: bool = True) -> None:
        directory = self._dirs["staging"]
        for entry in (name, name + ".json"):
            try:
                os.unlink(entry, dir_fd=directory)
            except FileNotFoundError:
                pass
        if sync:
            os.fsync(directory)

    def _owns_stage(self, record: dict) -> bool:
        name, ref = record.get("staging"), record["ref"]
        if not isinstance(name, str) or not _STAGE_NAME.fullmatch(name):
            return False
        receipt = self._read(self._dirs["staging"], name + ".json")
        return receipt == {"v": 1, "state": "staged", "staging": name, "ref": ref,
                           "origin": ref["provenance"], "intended_owner": self.session_id}

    def _retire_committed_stage(self, record: dict) -> None:
        # The immutable record retains its original staging name. Only a matching
        # local staging receipt authorizes removal; a repeated ACK has none to do.
        name, ref = record["staging"], record["ref"]
        directory = self._dirs["staging"]
        try:
            if not self._owns_stage(record):
                # Windows ACK performs one unconditional directory barrier after
                # the loop, including when both unlinks previously succeeded.
                return
            # Only a surviving stage needs another record read. Its current
            # committed owner must still name the stage observed before the flush.
            current = self._read(self._dirs["records"], _key(ref) + ".json")
            if not current or current.get("state") != "committed" or current.get("staging") != name:
                return
            try:
                self._verify_file(ref, directory, name)
            except FileNotFoundError:
                pass  # Reconcile interruption between the two unlinks.
            if os.name == "nt":
                self._remove_stage(name, sync=False)
            else:
                self._remove_stage(name)
        except (OSError, ValueError):
            if os.name == "nt":
                raise
            # Leave uncertain evidence for recovery. Cleanup cannot revoke an ACK.
            return

    @staticmethod
    def _fsync_file(directory: int, name: str) -> None:
        if os.name == "nt":
            for attempt in range(6):
                try:
                    fd = os.open(name, os.O_RDWR | os.O_NOFOLLOW, dir_fd=directory)
                    try:
                        _private_file(fd)
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                    break
                except OSError as exc:
                    # A transient observer can overlap the write-mode flush open.
                    # Only sharing violations retry; the final failure is fatal.
                    if getattr(exc, "winerror", None) != 32 or attempt == 5:
                        raise
                    time.sleep(0.025)
            return
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            _private_file(fd)
            os.fsync(fd)
        finally:
            os.close(fd)

    def verify_checkpoint(self, ref: dict) -> None:
        record = self._read(self._dirs["records"], _key(ref) + ".json")
        if not record or record["state"] != "committed" or self.checkpoint_verifier is None:
            raise MediaRefusal("no verified canonical media checkpoint")
        receipt = self._checkpoints.get(_key(record["checkpoint"]))
        if receipt is None:
            raise MediaRefusal("resumed host must acknowledge current canonical source")
        # Exhaust source-verifying iterators, even after finding the wanted ref.
        found = False
        for accepted in self.checkpoint_verifier(receipt):
            found = found or _json(ref) == _json(accepted)
        if not found:
            raise MediaRefusal("media is no longer in verified canonical prefix")






    def journal(self):
        """Enumerable metadata-only recovery entries, no deletion or hydration."""
        self._check()
        for directory in ("records", "staging"):
            # scandir(fd) avoids materializing a corpus-size filename list.
            with os.scandir(self._dirs[directory]) as entries:
                for entry in entries:
                    if entry.name.endswith(".json") and not entry.name.startswith("."):
                        record = self._read(self._dirs[directory], entry.name)
                        if record:
                            yield record

    def classify_origin(self, origin_or_ref: dict, *, classification: str) -> None:
        """Host-only indexed source routing, never consent or model authority.

        Hosts call after actual producer admission using the original real call,
        not a model argument or marker string. Classification is immutable and
        follows original provenance through adoption. No pixel bytes live here.
        """
        with self._lock:
            self._classify_origin(origin_or_ref, classification=classification)

    def _classify_origin(self, origin_or_ref: dict, *, classification: str) -> None:
        self._writable()
        if not isinstance(classification, str) or not re.fullmatch(
            r"[a-z][a-z0-9.-]{0,100}", classification
        ):
            raise MediaRefusal("invalid source classification")
        if set(origin_or_ref) == _REF_FIELDS:
            normalized = self.validate_ref(origin_or_ref, committed=False, check_expiry=False)
            provenance = normalized["provenance"]
        else:
            provenance, key = self._origin(origin_or_ref, self.policy)
            if self._read(self._dirs["origins"], key + ".json") is None:
                raise MediaRefusal("source classification requires admitted origin")
        key = _key({k: provenance[k] for k in ("kind", "session_id", "id")})
        name = key + ".classification.json"
        value = {"v": 1, "origin": {k: provenance[k] for k in ("kind", "session_id", "id")},
                 "classification": classification}
        previous = self._read(self._dirs["origins"], name)
        if previous is not None and previous != value:
            raise MediaRefusal("source classification cannot be rebound")
        if previous is None:
            self._write(self._dirs["origins"], name, value)

    def get_origin_classification(self, ref: dict) -> str | None:
        """Host-only source routing lookup; absence is not permission."""
        normalized = self.validate_ref(ref, committed=False, check_expiry=False)
        provenance = normalized["provenance"]
        identity = {k: provenance[k] for k in ("kind", "session_id", "id")}
        record = self._read(self._dirs["origins"], _key(identity) + ".classification.json")
        if record is None:
            return None
        if record.get("origin") != identity or record.get("v") != 1:
            raise MediaRefusal("invalid source classification record")
        return record["classification"]

    def register_prepared(self, prepared: Any) -> None:
        self._check()
        self._prepared[id(prepared.request)] = prepared

    def unregister_prepared(self, prepared: Any) -> None:
        self._prepared.pop(id(prepared.request), None)

    def revoke(self) -> None:
        """Invalidate policy epoch without deleting pixels or canonical evidence."""
        self.epoch += 1
        for prepared in list(self._prepared.values()):
            prepared.release()

    def close(self) -> None:
        if self._closed:
            return
        if os.name == "nt":
            try:
                self.revoke()
            finally:
                self._closed = True
                descriptors = [*self._dirs.values(), self._ownership, self._root]
                self._dirs.clear()
                self._ownership = None
                _windows_media.close_handles(descriptors)
            return
        self.revoke()
        self._closed = True
        for fd in self._dirs.values():
            os.close(fd)
        self._dirs.clear()
        if self._ownership is not None:
            os.close(self._ownership)
            self._ownership = None
        os.close(self._root)


class SessionMediaCapability:
    """Six-operation structural interface for trusted mounted consumers."""
    version = 1

    def __init__(self, store: SessionMediaStore, *, enabled: bool = False) -> None:
        self._store, self.session_id, self.enabled = store, store.session_id, enabled
        self._consumers: dict[str, dict] = {}

    async def ingest(self, value, *, source_format, origin, policy):
        if not self.enabled:
            raise MediaRefusal("compatible media graph is not enabled by host")
        return await self._store.ingest(value, source_format=source_format, origin=origin, policy=policy)

    async def publish(self, refs, *, origin, disposition):
        return await self._store.publish(refs, origin=origin, disposition=disposition)

    def validate(self, value, *, purpose, request_options=None):
        if purpose in {"count", "transport", "provider-count", "provider-send"}:
            prepared = self._store._prepared.get(id(value))
            if prepared is None or prepared.request is not value:
                raise MediaRefusal("unknown private media projection")
            return prepared.validate(request_options=request_options)
        if purpose not in {"model", "reference", "persist"}:
            raise MediaRefusal("unsupported media validation purpose")
        for ref in value if isinstance(value, list) else [value]:
            self._store.validate_ref(ref, committed=purpose != "persist")
        return {"valid": True}

    def resolve(self, ref, *, purpose):
        if purpose != "model":
            raise MediaRefusal("ordinary media resolution requires model purpose")
        return self._store.resolve_ref(ref)

    async def prepare_request(self, request, *, provider_identity, model, request_options,
                              purpose, execution_scope):
        from .media_projection import prepare_media_request
        return await prepare_media_request(
            self._store, request, provider_identity=provider_identity, model=model,
            request_options=request_options, purpose=purpose, execution_scope=execution_scope,
        )

    def report(self, origin_or_prepared, *, event, outcome, details=None):
        facts = details or {}
        if not isinstance(facts, dict) or any(
            not isinstance(k, str) or (v is not None and type(v) not in {str, bool, int, float})
            for k, v in facts.items()
        ):
            raise MediaRefusal("media reports accept scalar facts only")
        if event == "consumer-ready":
            if not isinstance(origin_or_prepared, str):
                raise MediaRefusal("consumer readiness requires component identity")
            self._consumers[origin_or_prepared] = copy.deepcopy(facts)
        receipt = {"recorded": True, "authoritative": False, "event": event,
                   "outcome": outcome, "enabled": self.enabled}
        if event == "readiness":
            receipt["consumers"] = copy.deepcopy(self._consumers)
        return receipt


class NeutralSessionMediaStore:
    """No-storage neutral projector for unqualified/text-only hosts/platforms.

    It cannot accept a ref, create files, ingest bytes or make durable claims.
    Raw unadmitted inline images become warnings through the same projector.
    """
    policy = {"retention": "drop"}
    origin_resolver = None
    nested_verifier = None
    request_only_verifier = None

    def __init__(self, session_id: str) -> None:
        self.session_id = _session(session_id)
        self.epoch = 0
        self._prepared: dict[int, Any] = {}
        self._closed = False

    def validate_ref(self, ref, *, committed=True, check_expiry=True):
        validate_blob_ref(ref)
        raise MediaRefusal("neutral host has no admitted media owner")

    def resolve_ref(self, ref, *, committed=True):
        return self.validate_ref(ref, committed=committed)

    def verify_checkpoint(self, ref):
        raise MediaRefusal("neutral host has no canonical media checkpoint")

    async def ingest(self, *args, **kwargs):
        raise MediaRefusal("neutral host does not ingest image bytes")

    async def publish(self, *args, **kwargs):
        raise MediaRefusal("neutral host does not publish media")

    def register_prepared(self, prepared):
        if self._closed:
            raise MediaRefusal("neutral media store closed")
        self._prepared[id(prepared.request)] = prepared

    def unregister_prepared(self, prepared):
        self._prepared.pop(id(prepared.request), None)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.epoch += 1
        for prepared in list(self._prepared.values()):
            prepared.release()


def bind_session_media(coordinator: Any, *, store: SessionMediaStore,
                       enabled: bool = False) -> SessionMediaCapability:
    """Public before_initialize installer; host explicitly chooses every input."""
    if coordinator.get_capability(MEDIA_NAMESPACE) is not None:
        raise MediaRefusal("coordinator already has media; do not inherit live state")
    session_id = getattr(coordinator, "session_id", store.session_id)
    if session_id != store.session_id:
        raise MediaRefusal("media installer session mismatch")
    if store.origin_resolver is None:
        def current_origin():
            task = asyncio.current_task()
            contexts = getattr(coordinator, "_tool_dispatch_contexts", {})
            context = contexts.get(task) if task is not None else None
            call_id = context.get("tool_call_id") if isinstance(context, dict) else None
            if not isinstance(call_id, str) or not call_id:
                raise MediaRefusal("no trusted current-task tool call identity")
            return {"kind": "tool", "session_id": store.session_id, "id": call_id}
        store.origin_resolver = current_origin
    if store.nested_verifier is None:
        def verify_nested(parent_origin, ref):
            verifier = coordinator.get_capability("tools.dispatch.media_refs")
            if verifier is None:
                verifier = coordinator.get_capability("session.media.nested_verifier")
            return callable(verifier) and verifier(parent_origin, ref) is True
        store.nested_verifier = verify_nested
    capability = SessionMediaCapability(store, enabled=enabled)
    coordinator.register_capability(MEDIA_NAMESPACE, capability)
    return capability
