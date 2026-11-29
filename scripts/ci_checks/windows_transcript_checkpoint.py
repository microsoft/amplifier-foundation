"""Synthetic Foundation-only Windows replacement probe. Never opens live history."""
import argparse
import ctypes
import hashlib
import importlib.metadata
import inspect
import json
import os
from pathlib import Path
import tempfile
import threading
from contextlib import contextmanager
from contextlib import ExitStack
from unittest.mock import patch

from amplifier_foundation.session.history import SessionHistoryStore
from amplifier_foundation.session.store import read_jsonl


def replacement(store, rows):
    temporaries, observed = {}, []
    original_temporary, original_replace = tempfile.NamedTemporaryFile, Path.replace

    def temporary(*args, **kwargs):
        result = original_temporary(*args, **kwargs)
        temporaries[Path(result.name)] = result
        return result

    def closed(source):
        writer = temporaries.get(source)
        if writer is not None:
            assert writer.closed, 'Publication attempted before temporary writer closed'
            observed.append(True)

    def replace(source, target):
        closed(source)
        return original_replace(source, target)

    try:
        with ExitStack() as stack:
            stack.enter_context(patch.object(tempfile, 'NamedTemporaryFile', temporary))
            stack.enter_context(patch.object(Path, 'replace', replace))
            # The baseline has no helper. Observe the actual candidate helper
            # without replacing its native behavior or its result.
            try:
                from amplifier_foundation.io import _windows_files
            except ImportError:
                pass
            else:
                original_native = _windows_files.replace_temporary
                def native(source, target):
                    closed(source)
                    return original_native(source, target)
                stack.enter_context(patch.object(_windows_files, 'replace_temporary', native))
            store.save(rows, {}, preserve_system=True, incremental=True)
        return {'saved': True, 'atomicTempClosedBeforePublication': bool(observed)}
    except OSError as error:
        cause = error
        while cause.__cause__ is not None:
            cause = cause.__cause__
        return {'saved': False, 'errno': cause.errno,
                'winerror': getattr(cause, 'winerror', None),
                'errorType': type(cause).__name__, 'message': str(error),
                'causeMessage': str(cause), 'filename': getattr(cause, 'filename', None),
                'filename2': getattr(cause, 'filename2', None),
                'atomicTempClosedBeforePublication': bool(observed)}


@contextmanager
def shared_reader(path):
    if os.name != 'nt':
        with path.open('rb') as stream:
            yield stream
        return
    # Test comparator only; no application or Foundation behavior is patched.
    import msvcrt
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                       ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    handle = create(str(path), 0x80000000, 7, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        close(handle)
        raise
    try:
        stream = os.fdopen(descriptor, 'rb')
    except BaseException:
        os.close(descriptor)
        raise
    with stream:
        yield stream


def reopened(path, rows):
    # Independent of Foundation's index, cache and load_messages implementation.
    assert [json.loads(line) for line in path.read_bytes().splitlines()] == rows
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = {'platform': os.name, 'syntheticOnly': True,
              'foundationSource': json.loads(importlib.metadata.distribution(
                  'amplifier-foundation').read_text('direct_url.json') or '{}'),
              'cases': {}}
    from amplifier_foundation.io import files
    from amplifier_foundation.session import jsonl as history_jsonl
    from amplifier_foundation.session import store as history_store
    source_modules = [files, history_jsonl, history_store]
    try:
        from amplifier_foundation.io import _windows_files
    except ImportError:
        pass
    else:
        source_modules.append(_windows_files)
    report['loadedSources'] = {
        module.__name__: {'path': inspect.getfile(module),
                          'sha256': hashlib.sha256(Path(inspect.getfile(module)).read_bytes()).hexdigest()}
        for module in source_modules
    }
    original = [{'role': 'user', 'content': 'original'}, {'role': 'assistant', 'content': 'saved'}]
    changed = [{'role': 'user', 'content': 'rewritten'}, {'role': 'assistant', 'content': 'saved'}]
    with tempfile.TemporaryDirectory(prefix='foundation-reader-sharing-') as temporary:
        base = Path(temporary)
        for name in ('plain_reader', 'lazy_iterator', 'projector_thread', 'delete_share_reader',
                     'legacy_generator'):
            store = SessionHistoryStore(base / name)
            store.save(original, {}, preserve_system=True, incremental=True)
            path = store.transcript_path
            old = path.read_bytes()
            if name == 'plain_reader':
                with path.open('rb') as reader:
                    outcome = replacement(store, changed)
                    outcome['heldReaderStillSeesOriginal'] = reader.read() == old
                    outcome['reopenedRawMatchesExpected'] = reopened(path, changed if outcome['saved'] else original)
            elif name in ('lazy_iterator', 'legacy_generator'):
                iterator = iter(store.indexed_messages()) if name == 'lazy_iterator' else read_jsonl(path)
                assert next(iterator) == original[0]
                try:
                    outcome = replacement(store, changed)
                    outcome['reopenedRawMatchesExpected'] = reopened(path, changed if outcome['saved'] else original)
                    outcome['heldReaderStillSeesOriginal'] = next(iterator) == original[1]
                    try:
                        next(iterator)
                    except (ValueError, StopIteration) as error:
                        outcome['readerResult'] = type(error).__name__
                    else:
                        raise AssertionError('Unexpected additional original row')
                    expected = 'ValueError' if name == 'lazy_iterator' and outcome['saved'] else 'StopIteration'
                    assert outcome['readerResult'] == expected
                finally:
                    iterator.close()
            elif name == 'projector_thread':
                index = store.indexed_messages()
                entered, resume = threading.Event(), threading.Event()
                errors, seen = [], []
                def project(row, position):
                    seen.append(row)
                    if position == 0:
                        entered.set()
                        if not resume.wait(10):
                            raise RuntimeError('Reproduction controller did not release reader')
                    return row['role']
                def read():
                    try:
                        index.project('fixture', project)
                    except BaseException as error:
                        errors.append(type(error).__name__)
                thread = threading.Thread(target=read)
                thread.start()
                try:
                    assert entered.wait(10)
                    outcome = replacement(store, changed)
                    outcome['reopenedRawMatchesExpected'] = reopened(path, changed if outcome['saved'] else original)
                finally:
                    resume.set()
                    thread.join(10)
                    assert not thread.is_alive()
                outcome['readerResult'] = errors or ['complete']
                outcome['heldReaderStillSeesOriginal'] = seen == original
                assert outcome['readerResult'] == (['ValueError'] if outcome['saved'] else ['complete'])
            else:
                with shared_reader(path) as reader:
                    outcome = replacement(store, changed)
                    outcome['heldReaderStillSeesOriginal'] = reader.read() == old
                    outcome['reopenedRawMatchesExpected'] = reopened(path, changed if outcome['saved'] else original)
                outcome['readerOpenFlags'] = {'access': 'GENERIC_READ', 'share': 7,
                                              'disposition': 'OPEN_EXISTING', 'attributes': 0x80}
            if not outcome['saved']:
                assert path.read_bytes() == old
            after = replacement(store, changed)
            assert after['saved']
            assert store.load_messages() == changed
            outcome['afterReaderClosed'] = 'saved'
            outcome['afterReaderClosedRawVerified'] = reopened(path, changed)
            assert outcome['heldReaderStillSeesOriginal']
            assert not list(path.parent.glob('*.tmp'))
            report['cases'][name] = outcome
        # Independent unchanged MoveFileEx/Path.replace comparator: sharing
        # DELETE alone is insufficient on Windows, even with a closed source.
        control = base / 'movefile-control'
        control.mkdir()
        target, source = control / 'target.jsonl', control / 'closed.tmp'
        target.write_bytes(b'original')
        with source.open('wb') as writer:
            writer.write(b'replacement')
        with shared_reader(target) as reader:
            assert writer.closed
            try:
                source.replace(target)
                result = {'saved': True}
            except OSError as error:
                result = {'saved': False, 'errno': error.errno,
                          'winerror': getattr(error, 'winerror', None),
                          'filename': error.filename, 'filename2': error.filename2,
                          'message': str(error)}
            result['sourceClosedBeforePublication'] = writer.closed
            result['heldReaderStillSeesOriginal'] = reader.read() == b'original'
            assert target.read_bytes() == (b'replacement' if result['saved'] else b'original')
        if not result['saved']:
            source.replace(target)
        result['afterReaderClosedRawVerified'] = target.read_bytes() == b'replacement'
        report['moveFileExDeleteShareControl'] = result
    report['temporaryResourcesRemoved'] = not Path(temporary).exists()
    encoded = json.dumps(report, indent=2) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded, encoding="utf-8")
    print(encoded, end="")


if __name__ == '__main__':
    main()
