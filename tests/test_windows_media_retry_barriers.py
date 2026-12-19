"""Exercise Windows retry policy with deterministic faults on POSIX and NTFS."""
import io
import os
from datetime import UTC, datetime, timedelta

import pytest
from PIL import Image

from amplifier_foundation.session import media


def pixels():
    stream = io.BytesIO()
    Image.new("RGB", (3, 2), "red").save(stream, format="PNG")
    return stream.getvalue()


ORIGIN = {"kind": "tool", "session_id": "session1", "id": "call1"}


def ingest(store):
    return store.ingest_sync(pixels(), source_format="image-bytes", origin=ORIGIN, policy=None)["value"]


def denied():
    error = OSError("injected owned-directory flush failure")
    error.winerror = 5
    return error


@pytest.fixture
def store(tmp_path):
    value = media.SessionMediaStore(tmp_path / "media", "session1",
                                   checkpoint_verifier=lambda receipt: receipt["refs"])
    try:
        yield value
    finally:
        value.close()


def windows_policy(patch, store):
    """Real disk operations; select only Windows state-machine retry semantics."""
    if os.name == "nt":
        return
    original = media.os

    class WindowsPolicyOS:
        name = "nt"

        def __getattr__(self, name):
            return getattr(original, name)

    # Do not alter process-wide os.name or pathlib's platform selection.
    patch.setattr(media, "os", WindowsPolicyOS())
    patch.setattr(media, "_private_file", os.fstat)
    patch.setattr(media, "_resource_byte_limit", lambda fd, policy: 1024 * 1024)

    def sync_file(directory, name):
        fd = os.open(name, os.O_RDWR | os.O_NOFOLLOW, dir_fd=directory)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    patch.setattr(store, "_fsync_file", sync_file)


def test_windows_ack_retries_missing_stage_directory_barrier_before_authority(store, monkeypatch):
    ref = ingest(store)
    store.publish_sync([ref], origin=ORIGIN, disposition="retain")
    real, seen, fault = media.os.fsync, [], [True]
    staging = store._dirs["staging"]

    def flush(fd):
        if fd == staging:
            seen.append("staging")
            if fault[0]:
                raise denied()
        real(fd)

    with monkeypatch.context() as patch:
        windows_policy(patch, store)
        patch.setattr(media.os, "fsync", flush)
        for _ in range(2):
            with pytest.raises(OSError) as caught:
                store.acknowledge_checkpoint({"refs": [ref]})
            assert caught.value.winerror == 5
            assert store._checkpoints == {}
            assert list((store.root / "staging").iterdir()) == []
            with pytest.raises(media.MediaRefusal):
                store.resolve_ref(ref)
        fault[0] = False
        assert store.acknowledge_checkpoint({"refs": [ref]})["state"] == "committed"
        assert len(seen) == 3  # Retry must flush even after both unlinks succeeded.
        with store.resolve_ref(ref) as source:
            assert source.read() == pixels()


@pytest.mark.parametrize("directory", ["origins", "records"])
def test_windows_publication_retries_visible_replace_barrier(store, monkeypatch, directory):
    ref = ingest(store)
    real, seen, fault = media.os.fsync, [], [True]
    target = store._dirs[directory]

    def flush(fd):
        if fd == target:
            seen.append(directory)
            if fault[0]:
                raise denied()
        real(fd)

    with monkeypatch.context() as patch:
        windows_policy(patch, store)
        patch.setattr(media.os, "fsync", flush)
        for _ in range(2):
            with pytest.raises(OSError) as caught:
                store.publish_sync([ref], origin=ORIGIN, disposition="retain")
            assert caught.value.winerror == 5
            assert store._checkpoints == {}
        fault[0] = False
        result = store.publish_sync([ref], origin=ORIGIN, disposition="retain")
        assert result["refs"] == [ref]
        assert result["publication"]["state"] == "published"
        assert seen == [directory] * 3
        store.acknowledge_checkpoint({"refs": [ref]})
        with store.resolve_ref(ref) as source:
            assert source.read() == pixels()


def test_windows_drop_retries_visible_record_barrier(store, monkeypatch):
    ref = ingest(store)
    real, seen, fault = media.os.fsync, [], [True]
    directory = store._dirs["records"]

    def flush(fd):
        if fd == directory:
            seen.append("records")
            if fault[0]:
                raise denied()
        real(fd)

    with monkeypatch.context() as patch:
        windows_policy(patch, store)
        patch.setattr(media.os, "fsync", flush)
        for _ in range(2):
            with pytest.raises(OSError) as caught:
                store.publish_sync([ref], origin=ORIGIN, disposition="drop")
            assert caught.value.winerror == 5
            assert store._read(directory, media._key(ref) + ".json")["state"] == "dropped"
            assert store._read(store._dirs["origins"], media._key(ORIGIN) + ".json")["publication"] is None
        fault[0] = False
        assert store.publish_sync([ref], origin=ORIGIN, disposition="drop")["publication"]["state"] == "dropped"
        assert seen == ["records"] * 3


def test_windows_expiry_between_ack_attempts_does_not_skip_staging_barrier(store, monkeypatch):
    now = datetime.now(UTC)
    provenance = {**ORIGIN, "created_at": now.isoformat(),
                  "expires_at": (now + timedelta(hours=1)).isoformat()}
    ref = store.ingest_sync(pixels(), source_format="image-bytes", origin=provenance, policy=None)["value"]
    store.publish_sync([ref], origin=provenance, disposition="retain")
    real, seen, fault = media.os.fsync, [], [True]

    class ExpiredClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now + timedelta(hours=2)

    def flush(fd):
        if fd == store._dirs["staging"]:
            seen.append("staging")
            if fault[0]:
                raise denied()
        real(fd)

    with monkeypatch.context() as patch:
        windows_policy(patch, store)
        patch.setattr(media.os, "fsync", flush)
        for attempt in range(2):
            if attempt:
                patch.setattr(media, "datetime", ExpiredClock)
                patch.setattr(store, "_retire_committed_stage",
                              lambda record: pytest.fail("Expiry must prevent further deletion"))
            with pytest.raises(OSError) as caught:
                store.acknowledge_checkpoint({"refs": [ref]})
            assert caught.value.winerror == 5
            assert store._checkpoints == {}
            assert list((store.root / "staging").iterdir()) == []
        fault[0] = False
        assert store.acknowledge_checkpoint({"refs": [ref]})["state"] == "committed"
        assert store._checkpoints
        assert seen == ["staging"] * 3


@pytest.mark.parametrize("count", [0, 1, 3])
def test_windows_ack_flushes_staging_once_for_all_retirements(store, monkeypatch, count):
    refs = []
    for index in range(count):
        origin = {**ORIGIN, "id": f"call{index}"}
        ref = store.ingest_sync(pixels(), source_format="image-bytes", origin=origin, policy=None)["value"]
        store.publish_sync([ref], origin=origin, disposition="retain")
        refs.append(ref)
    real, seen = media.os.fsync, []

    def flush(fd):
        if fd == store._dirs["staging"]:
            seen.append("staging")
        real(fd)

    with monkeypatch.context() as patch:
        windows_policy(patch, store)
        patch.setattr(media.os, "fsync", flush)
        assert store.acknowledge_checkpoint({"refs": refs})["ref_count"] == count
        assert seen == ["staging"]
        assert list((store.root / "staging").iterdir()) == []


@pytest.mark.parametrize("phase", ["open", "flush"])
@pytest.mark.parametrize("code,failures", [(32, 2), (32, 6), (5, 1)])
def test_windows_file_flush_retry_is_bounded_and_sharing_violation_only(
    store, monkeypatch, phase, code, failures,
):
    ingest(store)
    sync_file = media.SessionMediaStore._fsync_file
    real_open, real_sync = media.os.open, media.os.fsync
    calls, delays, closed = [], [], []
    real_close = media.os.close

    def fail():
        calls.append(phase)
        if len(calls) <= failures:
            error = denied()
            error.winerror = code
            raise error

    def opened(*args, **kwargs):
        if phase == "open":
            fail()
        return real_open(*args, **kwargs)

    def flushed(fd):
        if phase == "flush":
            fail()
        return real_sync(fd)

    def close(fd):
        closed.append(fd)
        return real_close(fd)

    with monkeypatch.context() as patch:
        windows_policy(patch, store)
        patch.setattr(media.os, "open", opened)
        patch.setattr(media.os, "fsync", flushed)
        patch.setattr(media.os, "close", close)
        patch.setattr(media.time, "sleep", delays.append)
        if code == 32 and failures < 6:
            sync_file(store._root, "owner.json")
            assert len(calls) == failures + 1
        else:
            with pytest.raises(OSError) as caught:
                sync_file(store._root, "owner.json")
            assert caught.value.winerror == code
            assert len(calls) == failures
        assert delays == [0.025] * (min(failures, 5) if code == 32 else 0)
        assert len(closed) == (len(calls) if phase == "flush" else int(failures < 6 and code == 32))


def test_windows_duplicate_stage_retirement_propagates_flush_failure(store, monkeypatch):
    ref = ingest(store)
    real, removed, seen = store._remove_stage, [False], []
    fsync = media.os.fsync

    def remove(name):
        removed[0] = True
        real(name)

    def flush(fd):
        if fd == store._dirs["staging"] and removed[0]:
            seen.append("retirement")
            raise denied()
        fsync(fd)

    with monkeypatch.context() as patch:
        windows_policy(patch, store)
        patch.setattr(store, "_remove_stage", remove)
        patch.setattr(media.os, "fsync", flush)
        with pytest.raises(OSError) as caught:
            ingest(store)
        assert caught.value.winerror == 5
        assert seen == ["retirement"]
        assert store._checkpoints == {}
    assert ingest(store) == ref


@pytest.mark.skipif(os.name != "posix", reason="POSIX cleanup semantics must remain unchanged")
def test_posix_stage_cleanup_remains_best_effort(store, monkeypatch):
    ref = ingest(store)
    store.publish_sync([ref], origin=ORIGIN, disposition="retain")
    real = media.os.fsync

    def flush(fd):
        if fd == store._dirs["staging"]:
            raise denied()
        real(fd)

    monkeypatch.setattr(media.os, "fsync", flush)
    assert store.acknowledge_checkpoint({"refs": [ref]})["state"] == "committed"
    assert store._checkpoints