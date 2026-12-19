"""Native NTFS qualification plus portable namespace/durability negative controls."""
import ctypes as C
import gc
import hashlib
import io
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest
from PIL import Image

from amplifier_foundation.session import _windows_media as win
from amplifier_foundation.session.checkpoint import (
    CheckpointRefused,
    acknowledge_legacy_checkpoint,
    verified_checkpoint_refs,
)
from amplifier_foundation.session.media import (
    MEDIA_NAMESPACE,
    MediaPolicy,
    MediaRefusal,
    SessionMediaStore,
    media_policy_for_root,
)

native = pytest.mark.skipif(os.name != "nt", reason="Native Windows local NTFS qualification")


@pytest.mark.parametrize("platform,has_birthtime,expected", [
    ("nt", True, 5), ("nt", False, 6), ("posix", True, 6), ("posix", False, 6),
])
def test_checkpoint_stamp_uses_platform_timestamp(monkeypatch, platform, has_birthtime, expected):
    from amplifier_foundation.session import checkpoint

    info = SimpleNamespace(st_dev=1, st_ino=2, st_size=3, st_mtime_ns=4, st_ctime_ns=6)
    if has_birthtime:
        info.st_birthtime_ns = 5
    # Replace only this module's os reference, not the process-wide os.name used
    # by pathlib/pytest. This deterministic test runs on POSIX and Windows.
    monkeypatch.setattr(checkpoint, "os", SimpleNamespace(name=platform))
    assert checkpoint._stamp(info) == (1, 2, 3, 4, expected)


@pytest.mark.parametrize("changed", ["content", "blank"])
def test_checkpoint_ref_scan_hashes_bytes_even_with_unchanged_stamp(monkeypatch, changed):
    from amplifier_foundation.session import checkpoint

    ref = {"v": 1}
    raw = (json.dumps({"role": "tool", "metadata": {MEDIA_NAMESPACE: {"refs": [ref]}}})
           + "\n \n").encode()
    altered = (raw.replace(b'"v": 1', b'"v": 2') if changed == "content"
               else raw[:-2] + b"\t\n")
    assert len(raw) == len(altered) and raw != altered
    stamp = (1, 2, len(raw), 4, 5)
    receipt = checkpoint.LegacyCheckpointReceipt(
        "session1", len(raw), 1, hashlib.sha256(raw).hexdigest(),
        Path("session"), stamp, checkpoint._SEAL, "",
    )
    object.__setattr__(receipt, "_attestation", checkpoint._attest(receipt))
    opens = 0

    class Stream(io.BytesIO):
        def fileno(self):
            return 7

    @contextmanager
    def primary(_):
        nonlocal opens
        opens += 1
        with Stream(altered) as stream:
            yield stream, []

    monkeypatch.setattr(checkpoint, "_primary", primary)
    monkeypatch.setattr(checkpoint, "_stamp", lambda _: stamp)
    monkeypatch.setattr(checkpoint, "os", SimpleNamespace(fstat=lambda _: None))
    refs = receipt.iter_refs()
    try:
        with pytest.raises(CheckpointRefused, match="content changed"):
            next(refs)
    finally:
        refs.close()
    assert opens == 1  # Single verified pass refuses before yielding any altered ref.


@pytest.mark.parametrize("mutated,should_pass", [
    ("st_ctime_ns", True),
    ("st_birthtime_ns", False),
    ("st_mtime_ns", False),
    ("st_size", False),
])
def test_verify_file_tolerates_windows_changetime_and_refuses_other_changes(
    monkeypatch, mutated, should_pass,
):
    from amplifier_foundation.session import media

    payload = b"hello-media-bytes"
    ref = {"bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
    before = SimpleNamespace(
        st_dev=1, st_ino=2, st_size=len(payload),
        st_mtime_ns=10, st_ctime_ns=20, st_birthtime_ns=30,
    )
    after = SimpleNamespace(**vars(before))
    setattr(after, mutated, getattr(after, mutated) + 1)
    fake_os = SimpleNamespace(
        name="nt",
        O_RDONLY=0,
        O_NOFOLLOW=0,
        O_NONBLOCK=0,
        open=lambda *args, **kwargs: 9,
        fdopen=lambda fd, mode: io.BytesIO(payload),
        fstat=lambda fd: after,
    )
    monkeypatch.setattr(media, "os", fake_os)
    monkeypatch.setattr(media, "_private_file", lambda fd: before)
    store = object.__new__(media.SessionMediaStore)
    if should_pass:
        store._verify_file(ref, 3, "asset.bin")
    else:
        with pytest.raises(MediaRefusal, match="original media bytes changed"):
            store._verify_file(ref, 3, "asset.bin")


@pytest.mark.parametrize("path", [
    r"\\.\pipe\media", r"\\?\GLOBALROOT\Device\HarddiskVolume1\file",
    r"\\?\Volume{abc}\file", r"C:\media\file:stream", r"C:relative",
    r"\rooted", r"\\server\share\media", r"C:\media\..\other",
    r"C:\media\NUL", r"C:\media\trailing.", r"C:\media\trailing ",
])
def test_namespaces_refused_before_io(path):
    with pytest.raises(MediaRefusal):
        win.disk_path(path)


def test_extended_disk_spelling_is_preserved():
    assert win.native(r"\\?\C:\media\file") == r"\\?\C:\media\file"
    assert win.disk_path(r"\\?\C:\media\file") == PureWindowsPath(r"C:\media\file")


def test_native_abi_layouts_are_fixed_width():
    assert C.sizeof(win.FILE_INFO) == 52
    if C.sizeof(C.c_void_p) == 8:
        assert C.sizeof(win.UNICODE_STRING) == 16
        assert C.sizeof(win.OBJECT_ATTRIBUTES) == 48
        assert C.sizeof(win.OVERLAPPED) == 32


def denied(code=5):
    error = OSError("synthetic Windows flush failure")
    error.winerror = code
    return error


@pytest.mark.parametrize("failure", ["file", "session", "parent", "grandparent", "other"])
def test_option_a_only_allows_ancestor_access_denied(monkeypatch, failure):
    seen = []
    monkeypatch.setattr(win, "handle", lambda fd: fd)

    def flush_file(fd):
        seen.append("file")
        if failure == "file":
            raise denied()

    def flush_directory(value):
        seen.append(value)
        if value == failure:
            raise denied()
        if failure == "other" and value == "parent":
            raise denied(1117)

    monkeypatch.setattr(win, "api", lambda: SimpleNamespace(flush=flush_file))
    monkeypatch.setattr(win, "flush_directory", flush_directory)
    directories = ["grandparent", "parent", "session"]
    if failure in {"file", "session", "other"}:
        with pytest.raises(OSError):
            win.flush_checkpoint(7, directories)
    else:
        win.flush_checkpoint(7, directories)
    assert seen[:1] == ["file"]
    if failure == "parent":
        assert seen == ["file", "session", "parent"]
    if failure == "grandparent":
        assert seen == ["file", "session", "parent", "grandparent"]


def pixels(fmt="PNG"):
    stream = io.BytesIO()
    Image.new("RGB", (3, 2), "red").save(stream, format=fmt)
    return stream.getvalue()


def origin(call="call1"):
    return {"kind": "tool", "session_id": "session1", "id": call}


def ingest(store, data=None, call="call1"):
    return store.ingest_sync(data if data is not None else pixels(),
                             source_format="image-bytes", origin=origin(call), policy=None)["value"]


@pytest.fixture
def store(tmp_path):
    if os.name != "nt":
        pytest.skip("Native Windows local NTFS qualification")
    value = SessionMediaStore(tmp_path / "media", "session1",
                              checkpoint_verifier=lambda receipt: receipt["refs"])
    try:
        yield value
    finally:
        value.close()


@native
@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "GIF", "WEBP"])
def test_native_lifecycle_dedup_snapshot_resume_and_cleanup(tmp_path, fmt):
    data = pixels(fmt)
    root = tmp_path / "session" / "media"
    store = SessionMediaStore(root, "session1", checkpoint_verifier=verified_checkpoint_refs)
    try:
        first = ingest(store, io.BytesIO(data))
        assert first == ingest(store, data)
        second = ingest(store, data, "call2")
        assert first["sha256"] == hashlib.sha256(data).hexdigest() == second["sha256"]
        assert first["provenance"] != second["provenance"]
        for ref in (first, second):
            with store.resolve_ref(ref, committed=False) as stream:
                assert stream.read() == data
            store.publish_sync([ref], origin=ref["provenance"], disposition="retain")
        assert len(list((root / "assets").iterdir())) == 1
        rows = [{"role": "tool", "metadata": {MEDIA_NAMESPACE: {"refs": [first, second]}}}]
        (root.parent / "transcript.jsonl").write_text(json.dumps(rows[0]) + "\n")
        receipt = acknowledge_legacy_checkpoint(root.parent, session_id="session1", expected_messages=rows)
        assert receipt.verify()["message_count"] == 1
        store.acknowledge_checkpoint(receipt)
        # Matching stages alone are retired; immutable content-addressed assets remain.
        assert list((root / "staging").iterdir()) == []
        for ref in (first, second):
            with store.resolve_ref(ref) as stream:
                assert stream.read() == data
        assert media_policy_for_root(root) == MediaPolicy()
        assert list(store.journal())
        observer = SessionMediaStore(root, "session1", read_only=True,
                                      source_read_verifier=lambda ref, purpose: True)
        try:
            with observer.resolve_checkpointed_ref_for_source_read(first) as stream:
                assert stream.read() == data
        finally:
            observer.close()
    finally:
        store.close()
    resumed = SessionMediaStore(root, "session1", checkpoint_verifier=verified_checkpoint_refs)
    try:
        with pytest.raises(MediaRefusal):
            resumed.resolve_ref(first)
        resumed.acknowledge_checkpoint(acknowledge_legacy_checkpoint(
            root.parent, session_id="session1", expected_messages=rows))
        with resumed.resolve_ref(first) as stream:
            assert stream.read() == data
    finally:
        resumed.close()
    shutil.rmtree(root.parent)
    assert not root.parent.exists()  # No leaked directory/file/lock handles.


@native
def test_native_exclusive_writer_lock_cross_process_and_reopen(store):
    script = (
        "import sys; from amplifier_foundation.session.media import SessionMediaStore,MediaRefusal\n"
        "try: SessionMediaStore(sys.argv[1], 'session1')\n"
        "except MediaRefusal: sys.exit(23)\n"
        "sys.exit(0)\n"
    )
    result = subprocess.run([sys.executable, "-c", script, str(store.root)], capture_output=True, check=False)
    assert result.returncode == 23, result.stderr.decode()
    store.close()
    reopened = SessionMediaStore(store.root, "session1")
    reopened.close()


@native
def test_native_capacity_and_quota_fail_closed(store, monkeypatch):
    assert win.capacity(store._root) > 0
    monkeypatch.setattr(win, "capacity", lambda fd: 4)
    with pytest.raises(MediaRefusal, match="byte limit"):
        ingest(store)
    assert not list((store.root / "origins").iterdir())


@native
@pytest.mark.parametrize("failure", ["file", "directory"])
def test_native_file_and_owned_directory_flush_failure_cannot_commit(store, monkeypatch, failure):
    ref = ingest(store)
    real = win.api().flush
    seen = []

    def fail_selected(handle):
        info = win.FILE_INFO()
        win.api().ok(win.api().GetFileInformationByHandle(handle, C.byref(info)))
        kind = "directory" if info.attributes & win.DIRECTORY else "file"
        seen.append(kind)
        if kind == failure:
            raise denied()
        real(handle)

    monkeypatch.setattr(win.api(), "flush", fail_selected)
    with pytest.raises(OSError):
        store.publish_sync([ref], origin=origin(), disposition="retain")
    assert failure in seen
    if failure == "directory":
        assert "file" in seen  # The file flush succeeded independently.
    assert not store._checkpoints
    with pytest.raises(MediaRefusal):
        store.resolve_ref(ref)
    monkeypatch.setattr(win.api(), "flush", real)
    store.publish_sync([ref], origin=origin(), disposition="retain")
    with pytest.raises(MediaRefusal):
        store.resolve_ref(ref)


def junction(link, target):
    result = subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(target)],
                            capture_output=True, check=False)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert os.lstat(link).st_file_attributes & 0x400


@native
@pytest.mark.parametrize("target", ["root", "assets", "staging", "records", "origins"])
def test_native_real_unprivileged_junction_refused_and_no_handles_leak(tmp_path, target):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "media"
    if target == "root":
        link = root
    else:
        initial = SessionMediaStore(root, "session1")
        initial.close()
        link = root / target
        link.rmdir()
    junction(link, outside)
    try:
        with pytest.raises(MediaRefusal):
            SessionMediaStore(root, "session1")
    finally:
        link.rmdir()
    assert not list(outside.iterdir())
    shutil.rmtree(tmp_path)


@native
@pytest.mark.parametrize("target", ["root", "file"])
def test_native_permissive_dacl_is_not_silently_repaired(tmp_path, target):
    root = tmp_path / "media"
    store = SessionMediaStore(root, "session1")
    store.close()
    path = root if target == "root" else root / "owner.json"
    result = subprocess.run(["icacls", str(path), "/grant", "*S-1-1-0:(R)"], capture_output=True, check=False)
    assert result.returncode == 0, result.stderr.decode()
    with pytest.raises(MediaRefusal):
        SessionMediaStore(root, "session1")
    shutil.rmtree(root)


@native
@pytest.mark.parametrize("mode", ["mismatch", "corrupt", "pending", "replaced", "changed"])
def test_native_checkpoint_refuses_bad_or_changed_primary(tmp_path, mode):
    session = tmp_path / "session"
    session.mkdir()
    rows = [{"role": "user", "content": "saved"}]
    primary = session / "transcript.jsonl"
    primary.write_text(json.dumps(rows[0]) + "\n")
    receipt = acknowledge_legacy_checkpoint(session, session_id="session1", expected_messages=rows)
    if mode == "mismatch":
        rows = []
    elif mode == "corrupt":
        primary.write_text("not JSON")
    elif mode == "pending":
        (session / "transcript.jsonl.append-pending").write_text("{}")
    elif mode == "replaced":
        replacement = session / "replacement"
        replacement.write_bytes(primary.read_bytes())
        replacement.replace(primary)
    else:
        primary.write_text('{"role":"user","content":"other"}\n')
    with pytest.raises(CheckpointRefused):
        if mode in {"replaced", "changed"}:
            receipt.verify()
        else:
            acknowledge_legacy_checkpoint(session, session_id="session1", expected_messages=rows)
    shutil.rmtree(session)


class _FileBasicInfo(C.Structure):
    _fields_ = [
        ("CreationTime", C.c_int64), ("LastAccessTime", C.c_int64),
        ("LastWriteTime", C.c_int64), ("ChangeTime", C.c_int64),
        ("FileAttributes", C.c_uint32),
    ]


def _file_basic(path, **changes):
    """Read/change native NTFS times, independently of Python's ctime mapping."""
    kernel = C.WinDLL("kernel32", use_last_error=True)
    get = kernel.GetFileInformationByHandleEx
    get.restype, get.argtypes = win.BOOL, [win.HANDLE, C.c_int32, win.PVOID, win.DWORD]
    with path.open("r+b" if changes else "rb") as stream:
        handle = win.handle(stream.fileno())
        if changes:
            update = _FileBasicInfo()
            for name, value in changes.items():
                setattr(update, name, value)
            # Zero-valued fields preserve their current values. No byte write,
            # SetFileTime approximation, or application timestamp mock is used.
            win.api().ok(win.api().SetFileInformationByHandle(
                handle, 0, C.byref(update), C.sizeof(update)))  # FileBasicInfo
        info = _FileBasicInfo()
        win.api().ok(get(handle, 0, C.byref(info), C.sizeof(info)))
        return {name: getattr(info, name) for name, _ in info._fields_}


def _checkpoint_facts(primary):
    from amplifier_foundation.session.checkpoint import _stamp

    with primary.open("rb") as stream:
        return _stamp(os.fstat(stream.fileno())), hashlib.sha256(stream.read()).hexdigest()


def _fresh_checkpoint(session):
    session.mkdir()
    ref = {"v": 1, "provenance": {"id": "call1"}}
    rows = [{"role": "tool", "content": "saved",
             "metadata": {MEDIA_NAMESPACE: {"refs": [ref]}}}]
    raw = (json.dumps(rows[0]) + "\n").encode()
    primary = session / "transcript.jsonl"
    primary.write_bytes(raw)
    receipt = acknowledge_legacy_checkpoint(session, session_id="session1", expected_messages=rows)
    return primary, raw, ref, receipt


@native
def test_native_checkpoint_changetime_only_does_not_invalidate(tmp_path):
    primary, _, ref, receipt = _fresh_checkpoint(tmp_path / "session")
    before = _file_basic(primary)
    facts = _checkpoint_facts(primary)
    assert receipt.verify()["message_count"] == 1
    assert list(receipt.iter_refs()) == [ref]
    _file_basic(primary, ChangeTime=before["ChangeTime"] + 10_000_000)
    after = _file_basic(primary)
    assert after["ChangeTime"] != before["ChangeTime"]
    assert after["CreationTime"] == before["CreationTime"]
    assert after["LastWriteTime"] == before["LastWriteTime"]
    # Identity, size, LastWriteTime, CreationTime and every byte stay identical.
    assert _checkpoint_facts(primary) == facts
    assert receipt.verify()["message_count"] == 1
    assert list(receipt.iter_refs()) == [ref]
    print("CHANGETIME_ONLY_PASS", before["ChangeTime"], "->", after["ChangeTime"],
          "UNCHANGED_STAMP_AND_SHA256", facts)


@native
@pytest.mark.parametrize("change", [
    "content", "size", "mtime", "birthtime", "replacement", "content-restored-times",
])
def test_native_checkpoint_still_refuses_actual_changes(tmp_path, change):
    primary, raw, _, receipt = _fresh_checkpoint(tmp_path / "session")
    before = _file_basic(primary)
    stamp, digest = _checkpoint_facts(primary)
    assert receipt.verify()["message_count"] == 1
    if change in {"content", "content-restored-times"}:
        primary.write_bytes(raw.replace(b"saved", b"other"))
    elif change == "size":
        primary.write_bytes(raw + b"\n")
    elif change in {"mtime", "birthtime"}:
        name = "LastWriteTime" if change == "mtime" else "CreationTime"
        _file_basic(primary, **{name: before[name] + 10_000_000})
    elif change == "replacement":
        replacement = primary.with_name("replacement")
        replacement.write_bytes(raw)
        replacement.replace(primary)
    if change == "content-restored-times":
        _file_basic(primary, CreationTime=before["CreationTime"],
                    LastWriteTime=before["LastWriteTime"])
        actual_stamp, actual_digest = _checkpoint_facts(primary)
        assert actual_stamp == stamp
        assert actual_digest != digest  # Full-byte check, not timestamp rejection.
    elif change in {"mtime", "birthtime", "replacement"}:
        actual_stamp, actual_digest = _checkpoint_facts(primary)
        index = {"mtime": 3, "birthtime": 4, "replacement": 1}[change]
        assert actual_stamp[index] != stamp[index]
        assert actual_digest == digest
    for verify in (receipt.verify, lambda: list(receipt.iter_refs())):
        with pytest.raises(CheckpointRefused):
            verify()
    print("ACTUAL_CHANGE_REFUSED", change)


@native
def test_native_four_fresh_checkpoints_stable_over_two_seconds(tmp_path):
    checkpoints = [_fresh_checkpoint(tmp_path / f"session{index}") for index in range(4)]
    initial = [_checkpoint_facts(primary) for primary, _, _, _ in checkpoints]
    start = time.monotonic()
    passes = 0
    while True:
        for primary, _, ref, receipt in checkpoints:
            assert receipt.verify()["message_count"] == 1
            assert list(receipt.iter_refs()) == [ref]
        passes += 1
        if time.monotonic() - start >= 2.1:
            break
        time.sleep(0.05)  # Exercise delayed metadata work, not a UI ready gate.
    elapsed = time.monotonic() - start
    assert [_checkpoint_facts(primary) for primary, _, _, _ in checkpoints] == initial
    assert passes >= 2
    print("FRESH_CHECKPOINT_STABILITY_PASS", "transcripts=4", f"seconds={elapsed:.3f}",
          f"rounds={passes}", "false_refusals=0")


@native
def test_native_checkpoint_session_junction_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "transcript.jsonl").write_text('{"role":"user"}\n')
    link = tmp_path / "link"
    junction(link, real)
    try:
        with pytest.raises(CheckpointRefused):
            acknowledge_legacy_checkpoint(link, session_id="session1", expected_messages=[{"role": "user"}])
    finally:
        link.rmdir()


@native
def test_native_owned_directory_failure_never_uses_ancestor_exception(tmp_path, monkeypatch):
    session = tmp_path / "session"
    session.mkdir()
    rows = [{"role": "user"}]
    (session / "transcript.jsonl").write_text(json.dumps(rows[0]) + "\n")
    real = win.flush_directory

    def fail_leaf(directory):
        if directory.path.name == "session":
            raise denied()
        real(directory)

    monkeypatch.setattr(win, "flush_directory", fail_leaf)
    with pytest.raises(CheckpointRefused):
        acknowledge_legacy_checkpoint(session, session_id="session1", expected_messages=rows)


@native
def test_native_private_file_hardlinks_and_existing_writers_refused(store):
    ref = ingest(store)
    store.publish_sync([ref], origin=origin(), disposition="retain")
    asset = store.root / "assets" / ref["sha256"]
    alias = store.root / "hardlink"
    os.link(asset, alias)
    with pytest.raises(MediaRefusal):
        store.resolve_ref(ref, committed=False)
    alias.unlink()
    with asset.open("r+b"), pytest.raises(PermissionError):
        store.resolve_ref(ref, committed=False)


@native
def test_native_flushes_owned_subtree_and_stops_at_actual_system_ancestor(tmp_path, monkeypatch):
    session = tmp_path / "session"
    session.mkdir()
    rows = [{"role": "user"}]
    (session / "transcript.jsonl").write_text(json.dumps(rows[0]) + "\n")
    observed = []
    real = win.flush_directory

    def observe(directory):
        try:
            real(directory)
        except OSError as exc:
            observed.append((str(directory.path), getattr(exc, "winerror", None)))
            raise
        observed.append((str(directory.path), 0))

    monkeypatch.setattr(win, "flush_directory", observe)
    receipt = acknowledge_legacy_checkpoint(session, session_id="session1", expected_messages=rows)
    assert receipt.verify()["message_count"] == 1
    assert observed[0] == (str(session), 0)
    # Standard users hit ERROR_ACCESS_DENIED above their owned profile. An
    # elevated CI runner may legitimately have permission to flush the root.
    assert observed[-1][1] == 5 or observed[-1] == (str(session.anchor), 0)
    assert all(error == 0 for _, error in observed[:-1])
    print("OPTION_A_ACTUAL_FLUSHES", observed)


@native
@pytest.mark.parametrize("target", ["writer.lock", "owner.json"])
def test_native_control_file_junctions_refused(tmp_path, target):
    root, outside = tmp_path / "media", tmp_path / "outside"
    initial = SessionMediaStore(root, "session1")
    initial.close()
    outside.mkdir()
    link = root / target
    link.unlink()
    junction(link, outside)
    try:
        with pytest.raises(MediaRefusal):
            SessionMediaStore(root, "session1")
    finally:
        link.rmdir()
    assert not list(outside.iterdir())
    shutil.rmtree(root)


@native
def test_native_published_asset_junction_refused(store, tmp_path):
    ref = ingest(store)
    store.publish_sync([ref], origin=origin(), disposition="retain")
    asset = store.root / "assets" / ref["sha256"]
    outside = tmp_path / "outside"
    outside.mkdir()
    asset.unlink()
    junction(asset, outside)
    try:
        with pytest.raises(MediaRefusal):
            store.resolve_ref(ref, committed=False)
    finally:
        asset.rmdir()


@native
def test_native_checkpoint_file_junction_refused(tmp_path):
    session, outside = tmp_path / "session", tmp_path / "outside"
    session.mkdir()
    outside.mkdir()
    link = session / "transcript.jsonl"
    junction(link, outside)
    try:
        with pytest.raises(CheckpointRefused):
            acknowledge_legacy_checkpoint(session, session_id="session1", expected_messages=[])
    finally:
        link.rmdir()


@native
@pytest.mark.parametrize("failure", ["record-directory", "checkpoint-file"])
def test_native_ack_flush_failure_never_retires_staging(store, monkeypatch, failure):
    ref = ingest(store)
    store.publish_sync([ref], origin=origin(), disposition="retain")
    if failure == "record-directory":
        real = win.flush_directory

        def fail(directory):
            if directory.path == store._dirs["records"].path:
                raise denied()
            real(directory)

        monkeypatch.setattr(win, "flush_directory", fail)
        with pytest.raises(OSError):
            store.acknowledge_checkpoint({"refs": [ref]})
    else:
        rows = [{"role": "tool", "metadata": {MEDIA_NAMESPACE: {"refs": [ref]}}}]
        (store.root.parent / "transcript.jsonl").write_text(json.dumps(rows[0]) + "\n")
        store.checkpoint_verifier = verified_checkpoint_refs
        real, seen = win.api().flush, []

        def fail_canonical(handle):
            path = win.api().final(handle)
            seen.append(path.name)
            if path.name == "transcript.jsonl":
                raise denied()
            real(handle)

        monkeypatch.setattr(win.api(), "flush", fail_canonical)
        with pytest.raises(CheckpointRefused):
            receipt = acknowledge_legacy_checkpoint(
                store.root.parent, session_id="session1", expected_messages=rows)
            store.acknowledge_checkpoint(receipt)
        assert "transcript.jsonl" in seen
    assert store._checkpoints == {}
    assert list((store.root / "staging").glob("*.bin"))
    with pytest.raises(MediaRefusal):
        store.resolve_ref(ref)


@native
def test_native_acl_change_during_lifetime_refuses_mutation(store):
    result = subprocess.run(["icacls", str(store.root / "staging"), "/grant", "*S-1-1-0:(R)"],
                            capture_output=True, check=False)
    assert result.returncode == 0, result.stderr.decode()
    with pytest.raises(MediaRefusal):
        ingest(store)


@native
def test_native_foreign_owner_check_uses_real_security_descriptor(store, monkeypatch):
    # Observe the real owner SID from the live descriptor against a different
    # expected token user. No owner/DACL changes or elevated rights are needed.
    monkeypatch.setattr(win.api(), "sid", "S-1-5-21-1-2-3-9999")
    with pytest.raises(MediaRefusal, match="owned by"):
        store._root.check()


@native
def test_native_extended_long_path_roundtrip_and_cleanup(tmp_path):
    ordinary = tmp_path
    for _ in range(7):
        ordinary /= "long-media-segment-" + "x" * 25
    root = Path("\\\\?\\" + str(ordinary / "media"))
    store = SessionMediaStore(root, "session1", checkpoint_verifier=lambda receipt: receipt["refs"])
    try:
        ref = ingest(store)
        store.publish_sync([ref], origin=origin(), disposition="retain")
        store.acknowledge_checkpoint({"refs": [ref]})
        with store.resolve_ref(ref) as stream:
            assert stream.read() == pixels()
    finally:
        store.close()
    shutil.rmtree(Path("\\\\?\\" + str(tmp_path)))


@pytest.mark.parametrize("error", [ValueError, KeyboardInterrupt])
@pytest.mark.parametrize("already_closed", [False, True])
def test_fdopen_failure_releases_handle(tmp_path, monkeypatch, error, already_closed):
    path = tmp_path / "probe.bin"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)

    def fail(raw):
        if already_closed:
            raw.close()
        raise error("synthetic stream construction failure")

    monkeypatch.setattr(win.io, "BufferedReader", fail)
    with pytest.raises(error):
        win.media_os.fdopen(fd, "rb")
    with pytest.raises(OSError):
        os.fstat(fd)
    path.unlink()


@pytest.mark.parametrize("mode", ["rb", "wb", "w+b"])
def test_fdopen_wrapper_failure_never_closes_recycled_descriptor(tmp_path, monkeypatch, mode):
    first, second = tmp_path / "first", tmp_path / "second"
    fd = os.open(first, os.O_RDWR | os.O_CREAT, 0o600)
    recycled = []

    def fail(raw):
        assert raw.fileno() == fd
        raw.close()
        replacement = os.open(second, os.O_RDWR | os.O_CREAT, 0o600)
        if replacement != fd:
            os.dup2(replacement, fd)
            os.close(replacement)
        recycled.append(fd)
        raise ValueError("wrapping failed after raw closed and descriptor was reused")

    wrapper = {"rb": "BufferedReader", "wb": "BufferedWriter", "w+b": "BufferedRandom"}[mode]
    monkeypatch.setattr(win.io, wrapper, fail)
    try:
        with pytest.raises(ValueError, match="descriptor was reused"):
            win.media_os.fdopen(fd, mode)
        assert recycled == [fd]
        os.write(fd, b"still owned by the unrelated operation")
        os.lseek(fd, 0, 0)
        assert os.read(fd, 100) == b"still owned by the unrelated operation"
    finally:
        if recycled:
            os.close(fd)


@pytest.mark.parametrize("mode", ["invalid", "rr", ""])
def test_fileio_init_failure_leaves_descriptor_with_caller(tmp_path, mode):
    # Qualify CPython's ownership boundary with the real constructor on POSIX/NT.
    fd = os.open(tmp_path / "probe", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        with pytest.raises(ValueError):
            io.FileIO(fd, mode, closefd=True)
        os.write(fd, b"still owned")
    finally:
        os.close(fd)


def test_fdopen_fileio_init_failure_closes_untransferred_descriptor(tmp_path, monkeypatch):
    fd = os.open(tmp_path / "probe", os.O_RDWR | os.O_CREAT, 0o600)
    real = io.FileIO

    def fail(fd, mode, **kwargs):
        return real(fd, "invalid", **kwargs)

    monkeypatch.setattr(win.io, "FileIO", fail)
    with pytest.raises(ValueError):
        win.media_os.fdopen(fd, "rb")
    with pytest.raises(OSError):
        os.fstat(fd)


@native
def test_native_blocking_lock_waits_until_current_writer_releases(store):
    # Child announces readiness before its synchronous blocking LockFileEx.
    script = (
        "import os,sys,time\n"
        "from amplifier_foundation.session import _windows_media as w\n"
        "d=w.root_directory(sys.argv[1],create=False)\n"
        "f=w.media_os.open('writer.lock',os.O_RDWR,dir_fd=d)\n"
        "print('READY',flush=True)\n"
        "w.flock.flock(f,w.flock.LOCK_EX)\n"
        "print('LOCKED',time.time_ns(),flush=True)\n"
        "w.media_os.close(f);d.close()\n"
    )
    child = subprocess.Popen([sys.executable, "-c", script, str(store.root)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "READY"
        assert child.poll() is None
        lines = queue.Queue()
        reader = threading.Thread(target=lambda: lines.put(child.stdout.readline()), daemon=True)
        reader.start()
        with pytest.raises(queue.Empty):
            lines.get(timeout=0.4)  # No acquisition while the parent holds writer.lock.
        released_after = time.time_ns()
        store.close()
        acquired = lines.get(timeout=20).strip().split()
        reader.join(timeout=5)
        assert acquired[0] == "LOCKED"
        assert int(acquired[1]) >= released_after
        out, err = child.communicate(timeout=20)
        assert child.returncode == 0, err
        assert out == ""
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


@native
@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
def test_native_store_closes_remaining_handles_after_close_failure(store, monkeypatch, failure):
    original = win.api().close
    first = next(iter(store._dirs.values())).handle

    def fail_after_close(handle):
        original(handle)
        if handle == first:
            raise failure("synthetic close failure")

    monkeypatch.setattr(win.api(), "close", fail_after_close)
    with pytest.raises(failure):
        store.close()
    shutil.rmtree(store.root)
    assert not store.root.exists()


@native
@pytest.mark.parametrize("namespace", [r"\\.\pipe\test", r"\\?\GLOBALROOT\file", r"C:\media:stream"])
def test_native_checkpoint_device_and_ads_namespaces_refused(namespace):
    with pytest.raises(CheckpointRefused):
        acknowledge_legacy_checkpoint(namespace, session_id="session1", expected_messages=[])


@native
@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
def test_native_directory_construction_failure_closes_new_handle(store, monkeypatch, failure):
    original = win.api().info
    observed = 0

    def fail_second_info(handle, *, directory):
        nonlocal observed
        value = original(handle, directory=directory)
        if win.api().final(handle).name == "probe-directory":
            observed += 1
            if observed == 2:
                raise failure("synthetic directory construction failure")
        return value

    monkeypatch.setattr(win.api(), "info", fail_second_info)
    with pytest.raises(failure):
        win.child_directory(store._root, "probe-directory")
    (store.root / "probe-directory").rmdir()


@native
def test_native_already_open_source_is_copied_without_path_reopen(store, tmp_path, monkeypatch):
    source = tmp_path / "source.png"
    source.write_bytes(pixels())
    with source.open("rb") as stream:
        real_native, seen = win.api().open, []

        def no_source_reopen(path, *args, **kwargs):
            assert not win.same_path(path, source), "source pathname must not be reopened"
            seen.append(str(path))
            return real_native(path, *args, **kwargs)

        monkeypatch.setattr(win.api(), "open", no_source_reopen)
        # The opened source is the authority; every actual native pathname open
        # is guarded, rather than just Path.open (unused by this adapter).
        assert stream.tell() == 0
        ref = ingest(store, stream)
        assert stream.tell() == len(pixels())
        assert seen  # The guard really observed native storage opens.
        with store.resolve_ref(ref, committed=False) as copied:
            assert copied.read() == pixels()
    assert ref["sha256"] == hashlib.sha256(pixels()).hexdigest()


@native
def test_native_handle_count_stable_across_success_and_refusal(tmp_path):
    function = C.WinDLL("kernel32", use_last_error=True).GetProcessHandleCount
    function.restype, function.argtypes = win.BOOL, [win.HANDLE, C.POINTER(win.DWORD)]

    def count():
        result = win.DWORD()
        win.api().ok(function(win.api().GetCurrentProcess(), C.byref(result)))
        return result.value

    # Warm the full path before measuring. Match Python object lifetimes too:
    # unreachable exception tracebacks and closed-store synchronization objects
    # must not be mistaken for still-open native media handles.
    initial = SessionMediaStore(tmp_path / "initial", "session1")
    try:
        ref = ingest(initial)
        initial.publish_sync([ref], origin=origin(), disposition="retain")
        with pytest.raises(MediaRefusal):
            SessionMediaStore(initial.root, "session1")
    finally:
        initial.close()
    del initial
    for _ in range(3):
        gc.collect()
    before = count()
    for index in range(12):
        store = SessionMediaStore(tmp_path / str(index), "session1")
        try:
            ref = ingest(store)
            store.publish_sync([ref], origin=origin(), disposition="retain")
            with pytest.raises(MediaRefusal):
                SessionMediaStore(store.root, "session1")
        finally:
            store.close()
    del store
    for _ in range(3):
        gc.collect()
    after = count()
    assert after <= before
    print("HANDLE_COUNT_BEFORE_AFTER", before, after)
    shutil.rmtree(tmp_path)


@native
def test_native_environment_records_real_token_and_os():
    token, elevation, returned = win.HANDLE(), win.DWORD(), win.DWORD()
    win.api().ok(win.api().OpenProcessToken(win.api().GetCurrentProcess(), 8, C.byref(token)))
    try:
        win.api().ok(win.api().GetTokenInformation(token, 20, C.byref(elevation),
                                                  C.sizeof(elevation), C.byref(returned)))
    finally:
        win.api().close(token)
    assert returned.value == C.sizeof(elevation)
    assert elevation.value in {0, 1}
    assert os.name == "nt" and sys.getwindowsversion().major == 10
    assert sys.getwindowsversion().build >= 22000  # Real Windows 11/Server qualification.
    assert win.api().sid.startswith("S-1-")  # Includes Entra ID S-1-12 accounts.
    assert win.api().sid == win.api().token_user()
    print("WINDOWS_QUALIFICATION", sys.version, sys.getwindowsversion(),
          "TokenIsElevated", elevation.value)


@native
def test_native_snapshots_and_ack_spools_are_private_in_permissive_temp(store, tmp_path, monkeypatch):
    result = subprocess.run(["icacls", str(tmp_path), "/grant", "*S-1-1-0:(OI)(CI)(F)"],
                            capture_output=True, check=False)
    assert result.returncode == 0, result.stderr.decode()
    monkeypatch.setattr(win.tempfile, "gettempdir", lambda: str(tmp_path))
    ref = ingest(store)
    store.publish_sync([ref], origin=origin(), disposition="retain")
    with store.resolve_ref(ref, committed=False) as stream:
        win.api().private(win.handle(stream.fileno()))
        assert stream.read() == pixels()
    store.acknowledge_checkpoint({"refs": [ref]})
    assert not list(tmp_path.glob(".amp-media-*.tmp"))


@native
def test_native_short_temp_alias_supports_snapshot_publish_and_canonical_ack(tmp_path, monkeypatch):
    directory = tmp_path / "longtempdirname"
    directory.mkdir()
    short = C.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
    short.restype, short.argtypes = win.DWORD, [C.c_wchar_p, C.c_wchar_p, win.DWORD]
    buffer = C.create_unicode_buffer(32768)
    assert short(str(directory), buffer, len(buffer))
    if buffer.value.casefold() == str(directory).casefold():
        pytest.skip("NTFS 8.3 name creation disabled on this volume")
    assert "~" in buffer.value
    monkeypatch.setattr(win.tempfile, "gettempdir", lambda: buffer.value)
    with win.temporary_files.TemporaryFile() as scratch:
        scratch.write(b"private scratch")
        scratch.seek(0)
        assert scratch.read() == b"private scratch"
        # Delete-on-close scratch has no surviving directory link; validate the
        # real protected DACL, not the canonical single-link-file predicate.
        win.api().private(win.handle(scratch.fileno()))
    store = SessionMediaStore(tmp_path / "session" / "media", "session1",
                              checkpoint_verifier=verified_checkpoint_refs)
    try:
        ref = ingest(store)
        with store.resolve_ref(ref, committed=False) as snapshot:
            assert snapshot.read() == pixels()
        assert store.publish_sync([ref], origin=origin(), disposition="retain")["refs"] == [ref]
        rows = [{"role": "tool", "metadata": {MEDIA_NAMESPACE: {"refs": [ref]}}}]
        (store.root.parent / "transcript.jsonl").write_text(json.dumps(rows[0]) + "\n")
        receipt = acknowledge_legacy_checkpoint(
            store.root.parent, session_id="session1", expected_messages=rows)
        assert store.acknowledge_checkpoint(receipt)["state"] == "committed"
        with store.resolve_ref(ref) as snapshot:
            assert snapshot.read() == pixels()
    finally:
        store.close()
    assert not list(directory.iterdir())
    print("SHORT_TEMP_ALIAS", buffer.value, "->", directory)


@native
def test_native_short_temp_alias_does_not_hide_junction(tmp_path, monkeypatch):
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "tempjunction"
    junction(link, target)
    try:
        monkeypatch.setattr(win.tempfile, "gettempdir", lambda: str(link))
        with pytest.raises(MediaRefusal):
            win.temporary_files.TemporaryFile()
        short = C.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
        short.restype, short.argtypes = win.DWORD, [C.c_wchar_p, C.c_wchar_p, win.DWORD]
        buffer = C.create_unicode_buffer(32768)
        assert short(str(link), buffer, len(buffer))
        if buffer.value.casefold() == str(link).casefold():
            pytest.skip("NTFS 8.3 name creation disabled on this volume")
        assert "~" in buffer.value
        monkeypatch.setattr(win.tempfile, "gettempdir", lambda: buffer.value)
        with pytest.raises(MediaRefusal):
            win.temporary_files.TemporaryFile()
    finally:
        link.rmdir()
    assert not list(target.iterdir())


@native
def test_native_writer_reopen_retries_media_root_flush_after_visible_owner(tmp_path, monkeypatch):
    root = tmp_path / "media"
    real, seen, paths, fault = win.api().flush, [], [], [True]

    def flush(handle):
        path = win.api().final(handle)
        paths.append(path)
        if path == win.disk_path(root) and (root / "owner.json").exists():
            seen.append("media")
            if fault[0]:
                raise denied()
        real(handle)

    monkeypatch.setattr(win.api(), "flush", flush)
    for _ in range(2):
        with pytest.raises(OSError) as caught:
            SessionMediaStore(root, "session1")
        assert caught.value.winerror == 5
        assert json.loads((root / "owner.json").read_bytes()) == {"v": 1, "session_id": "session1"}
    assert seen == ["media"] * 2
    fault[0] = False
    paths.clear()
    store = SessionMediaStore(root, "session1")
    try:
        assert seen == ["media"] * 3
        assert paths == [win.disk_path(root / name) for name in (
            "assets", "staging", "records", "origins",
        )] + [win.disk_path(root)]
        assert ingest(store)
    finally:
        store.close()


@native
@pytest.mark.parametrize("writable", [False, True])
def test_native_primary_allows_concurrent_readers_but_excludes_writers(tmp_path, writable):
    session = tmp_path / "session"
    session.mkdir()
    path = session / "transcript.jsonl"
    data = b'{"role":"user","content":"saved"}\n'
    path.write_bytes(data)
    with win.primary(session, writable=writable) as (stream, directories):
        assert path.read_bytes() == data  # Ordinary in-process open(..., 'rb').
        result = subprocess.run(
            [sys.executable, "-c", "import pathlib,sys;sys.stdout.buffer.write(pathlib.Path(sys.argv[1]).read_bytes())",
             str(path)], capture_output=True, check=False, timeout=20)
        assert result.returncode == 0, result.stderr
        assert result.stdout == data
        with pytest.raises(PermissionError), path.open("r+b"):
            pass
        replacement = session / "replacement"
        replacement.write_bytes(data)
        with pytest.raises(PermissionError):
            replacement.replace(path)
        assert stream.read() == data
        if writable:
            win.flush_checkpoint(stream.fileno(), directories)
    # Qualify the exact ACK/verify handle modes, not a new receipt after deliberate
    # mutation attempts. Real receipt/primary binding is exercised independently
    # by the lifecycle, canonical-flush-fault and short-temp-alias regressions.
    assert path.read_bytes() == data


@native
@pytest.mark.parametrize("control", ["owner", "records", "origins"])
def test_native_observer_does_not_block_control_record_replacement(store, control):
    ref = ingest(store)
    from amplifier_foundation.session.media import _key
    directory = store._root if control == "owner" else store._dirs[control]
    name = ("owner.json" if control == "owner" else
            _key(ref if control == "records" else origin()) + ".json")
    observer = SessionMediaStore(store.root, "session1", read_only=True)
    observer_directory = observer._root if control == "owner" else observer._dirs[control]
    fd = win.media_os.open(name, os.O_RDONLY, dir_fd=observer_directory)
    try:
        old = json.loads(os.read(fd, 65536))
        new = {**old, "replacement_probe": True}
        store._write(directory, name, new)  # Must not hit WinError 32.
        assert store._read(directory, name) == new
        os.lseek(fd, 0, 0)
        assert json.loads(os.read(fd, 65536)) == old  # Old object remains readable.
        store._write(directory, name, old)
    finally:
        os.close(fd)
        observer.close()


@native
def test_native_writer_reopen_succeeds_while_observer_holds_owner_json(tmp_path):
    root = tmp_path / "media"
    initial = SessionMediaStore(root, "session1")
    initial.close()
    observer = SessionMediaStore(root, "session1", read_only=True)
    fd = win.media_os.open("owner.json", os.O_RDONLY, dir_fd=observer._root)
    reopened = None
    try:
        assert json.loads(os.read(fd, 65536)) == {"v": 1, "session_id": "session1"}
        reopened = SessionMediaStore(root, "session1")
        assert ingest(reopened)
    finally:
        if reopened is not None:
            reopened.close()
        os.close(fd)
        observer.close()


@native
def test_native_case_variant_ancestors_allow_store_and_checkpoint(tmp_path):
    session = tmp_path / "CaseVariantParent" / "session"
    root = session / "media"
    initial = SessionMediaStore(root, "session1")
    initial.close()
    variant = str(root.parent).swapcase() + "\\media"  # Owned leaf remains exact.
    store = SessionMediaStore(variant, "session1", checkpoint_verifier=verified_checkpoint_refs)
    try:
        ref = ingest(store)
        store.publish_sync([ref], origin=origin(), disposition="retain")
        rows = [{"role": "tool", "metadata": {MEDIA_NAMESPACE: {"refs": [ref]}}}]
        (session / "transcript.jsonl").write_text(json.dumps(rows[0]) + "\n")
        receipt = acknowledge_legacy_checkpoint(
            str(session).swapcase(), session_id="session1", expected_messages=rows)
        assert store.acknowledge_checkpoint(receipt)["state"] == "committed"
        with store.resolve_ref(ref) as snapshot:
            assert snapshot.read() == pixels()
    finally:
        store.close()
    with pytest.raises(MediaRefusal, match="alias"):
        SessionMediaStore(str(session) + "\\MEDIA", "session1")


@native
def test_native_primary_unicode_failure_is_checkpoint_refusal(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise UnicodeError("synthetic native Unicode conversion failure")
    monkeypatch.setattr(win, "_directory", fail)
    with pytest.raises(CheckpointRefused, match="could not be verified"), win.primary(tmp_path):
        pass