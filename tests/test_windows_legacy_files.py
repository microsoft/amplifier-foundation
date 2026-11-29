"""Legacy Windows sharing has no private ACL or directory-adoption policy."""

import ctypes as C
import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_foundation.io import _windows_files as win
from amplifier_foundation.io import files
from amplifier_foundation.session.history import SessionHistoryStore
from amplifier_foundation.session import jsonl, store


def test_open_requests_normal_acl_access_and_delete_sharing():
    api = win._API.__new__(win._API)
    calls = []
    api.CreateFileW = lambda *args: calls.append(args) or 123
    assert api.open(Path("relative-history.jsonl"), 0x80000000) == 123
    assert calls == [("relative-history.jsonl", 0x80000000, 7, None, 3, 0x80, None)]


@pytest.mark.parametrize("failure", ["descriptor", "stream", "read", "none"])
def test_reader_transfers_and_closes_exact_handle_owner(monkeypatch, failure):
    calls = []
    api = SimpleNamespace(open=lambda *a: 123, close=lambda h: calls.append(("handle", h)))
    monkeypatch.setattr(win, "_API", lambda: api)
    fault = OSError("synthetic")

    def descriptor(handle, flags):
        assert handle == 123 and flags & 0x8000
        if failure == "descriptor":
            raise fault
        return 456

    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            calls.append(("stream", 456))

    def stream(fd, mode):
        assert (fd, mode) == (456, "rb")
        if failure == "stream":
            raise fault
        return Stream()

    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(open_osfhandle=descriptor))
    monkeypatch.setattr(win, "os", SimpleNamespace(
        O_RDONLY=os.O_RDONLY, O_BINARY=0x8000, fdopen=stream,
        close=lambda fd: calls.append(("descriptor", fd)),
    ))

    def run():
        with win.open_binary(Path("ordinary.jsonl")):
            if failure == "read":
                raise fault

    if failure == "none":
        run()
    else:
        with pytest.raises(OSError) as caught:
            run()
        assert caught.value is fault
    owner = {"descriptor": "handle", "stream": "descriptor"}.get(failure, "stream")
    assert calls == [(owner, 123 if owner == "handle" else 456)]


@pytest.mark.parametrize("error", [0, 5, 32, 50, 87, 120, "pending"])
def test_legacy_native_replacement_never_retries_or_changes_permissions(monkeypatch, tmp_path, error):
    calls = []
    fault = OSError("synthetic native refusal")
    fault.winerror = error

    def rename(handle, status, buffer, size, kind):
        info = C.cast(buffer, C.POINTER(win.FILE_RENAME_INFO)).contents
        assert handle == 123 and kind == 65 and info.Flags == 3 and not info.RootDirectory
        raw = C.string_at(C.addressof(buffer) + win.FILE_RENAME_INFO.FileName.offset, info.FileNameLength)
        assert raw.decode("utf-16-le") == "saved-\u2603.jsonl"
        calls.append("rename")
        return 0x103 if error == "pending" else 0xC0000022 if error else 0

    api = SimpleNamespace(
        open=lambda path, access: calls.append((path, access)) or 123,
        close=lambda handle: calls.append(("close", handle)),
        NtSetInformationFile=rename, RtlNtStatusToDosError=lambda status: error,
    )
    monkeypatch.setattr(win, "_API", lambda: api)
    monkeypatch.setattr(C, "WinError", lambda code: fault, raising=False)
    source, target = tmp_path / "closed.tmp", tmp_path / "saved-\u2603.jsonl"
    if error:
        with pytest.raises(OSError) as caught:
            win.replace_temporary(source, target)
        if error != "pending":
            assert caught.value is fault
    else:
        win.replace_temporary(source, target)
    assert calls == [(source, 0x10000), "rename", ("close", 123)]


def test_atomic_writer_closes_temp_and_preserves_original_on_refusal(monkeypatch, tmp_path):
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(b"original")
    monkeypatch.setattr(files, "os", SimpleNamespace(name="nt"))
    opened = []
    original = files.tempfile.NamedTemporaryFile

    def temporary(**kwargs):
        result = original(**kwargs)
        opened.append(result)
        return result

    error = PermissionError("ordinary access denied")

    def refuse(source, target):
        assert opened[0].closed
        assert source.read_bytes() == b"new" and target.read_bytes() == b"original"
        raise error

    monkeypatch.setattr(files.tempfile, "NamedTemporaryFile", temporary)
    monkeypatch.setattr(win, "replace_temporary", refuse)
    with pytest.raises(OSError) as caught:
        files._write_atomic(path, b"new", mode="wb")
    assert caught.value.__cause__ is error
    assert path.read_bytes() == b"original"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["transcript.jsonl"]


@pytest.mark.parametrize("status", [0xC0000002, 0xC0000003, 0xC0000010, 0xC00000BB])
@pytest.mark.parametrize("fallback_denied", [False, True])
def test_only_unsupported_native_operation_falls_back_after_close(monkeypatch, tmp_path, status, fallback_denied):
    source, target = tmp_path / "temporary", tmp_path / "target"
    source.write_bytes(b"new")
    target.write_bytes(b"old")
    calls = []
    api = SimpleNamespace(
        open=lambda *a: 123,
        close=lambda h: calls.append("close"),
        NtSetInformationFile=lambda *a: calls.append("native") or status,
        RtlNtStatusToDosError=lambda code: 50,
    )
    monkeypatch.setattr(win, "_API", lambda: api)
    monkeypatch.setattr(C, "WinError", lambda code: OSError("unsupported"), raising=False)
    original = Path.replace
    denied = PermissionError("fallback sharing refusal")

    def fallback(path, destination):
        assert calls == ["native", "close"]
        calls.append("fallback")
        if fallback_denied:
            raise denied
        return original(path, destination)

    monkeypatch.setattr(Path, "replace", fallback)
    if fallback_denied:
        with pytest.raises(PermissionError) as caught:
            win.replace_temporary(source, target)
        assert caught.value is denied
        assert source.read_bytes() == b"new" and target.read_bytes() == b"old"
    else:
        win.replace_temporary(source, target)
        assert target.read_bytes() == b"new" and not source.exists()
    assert calls == ["native", "close", "fallback"]


@pytest.mark.skipif(os.name != "nt", reason="actual Windows sharing required")
@pytest.mark.parametrize("reader_kind", ["binary", "indexed", "legacy"])
def test_native_legacy_checkpoint_retains_reader_snapshot(tmp_path, reader_kind):
    history = SessionHistoryStore(tmp_path / "ordinary inherited ACL")
    old = [{"role": "user", "content": "old"}, {"role": "assistant", "content": "tail"}]
    new = [dict(old[0], content="new"), old[1]]
    history.save(old, {}, incremental=True)
    path = history.transcript_path
    old_bytes = path.read_bytes()
    if reader_kind == "binary":
        with jsonl._open_binary(path) as reader:
            history.save(new, {}, incremental=True)
            assert reader.read() == old_bytes
    else:
        iterator = iter(history.indexed_messages()) if reader_kind == "indexed" else store.read_jsonl(path)
        assert next(iterator) == old[0]
        try:
            history.save(new, {}, incremental=True)
            assert next(iterator) == old[1]
            if reader_kind == "indexed":
                with pytest.raises(ValueError, match="changed"):
                    next(iterator)
            else:
                with pytest.raises(StopIteration):
                    next(iterator)
        finally:
            iterator.close()
    assert [json.loads(line) for line in path.read_bytes().splitlines()] == new
    assert history.load_messages() == new
    assert not list(path.parent.glob("*.tmp"))


@pytest.mark.skipif(os.name != "nt", reason="actual Windows ACL/sharing required")
def test_native_legacy_external_unshared_reader_still_refuses(tmp_path):
    target = tmp_path / "ordinary.jsonl"
    target.write_bytes(b"old")
    with target.open("rb") as reader:
        with pytest.raises(OSError):
            files._write_atomic(target, b"new", mode="wb")
        assert target.read_bytes() == reader.read() == b"old"
    files._write_atomic(target, b"new", mode="wb")
    assert target.read_bytes() == b"new"
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.skipif(os.name != "nt", reason="actual Windows access checks required")
def test_native_legacy_readonly_target_is_not_overridden(tmp_path):
    target = tmp_path / "readonly.jsonl"
    target.write_bytes(b"old")
    target.chmod(stat.S_IREAD)
    try:
        with pytest.raises(OSError):
            files._write_atomic(target, b"new", mode="wb")
        assert target.read_bytes() == b"old"
        assert not list(tmp_path.glob("*.tmp"))
    finally:
        target.chmod(stat.S_IWRITE | stat.S_IREAD)
