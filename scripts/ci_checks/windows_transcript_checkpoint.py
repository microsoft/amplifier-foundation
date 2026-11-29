"""Synthetic Foundation-only Windows replacement probe. Never opens live history."""
import argparse
import ctypes
import importlib.metadata
import json
import os
from pathlib import Path
import tempfile
import threading
from contextlib import contextmanager

from amplifier_foundation.session.history import SessionHistoryStore


def replacement(store, rows):
    try:
        store.save(rows, {}, preserve_system=True, incremental=True)
        return {'saved': True}
    except OSError as error:
        cause = error
        while cause.__cause__ is not None:
            cause = cause.__cause__
        return {'saved': False, 'errno': cause.errno,
                'winerror': getattr(cause, 'winerror', None),
                'errorType': type(cause).__name__}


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
    with os.fdopen(descriptor, 'rb') as stream:
        yield stream


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = {'platform': os.name, 'syntheticOnly': True,
              'foundationSource': json.loads(importlib.metadata.distribution(
                  'amplifier-foundation').read_text('direct_url.json') or '{}'),
              'cases': {}}
    original = [{'role': 'user', 'content': 'original'}, {'role': 'assistant', 'content': 'saved'}]
    changed = [{'role': 'user', 'content': 'rewritten'}, {'role': 'assistant', 'content': 'saved'}]
    with tempfile.TemporaryDirectory(prefix='foundation-reader-sharing-') as temporary:
        base = Path(temporary)
        for name in ('plain_reader', 'lazy_iterator', 'projector_thread', 'delete_share_reader'):
            store = SessionHistoryStore(base / name)
            store.save(original, {}, preserve_system=True, incremental=True)
            path = store.transcript_path
            old = path.read_bytes()
            if name == 'plain_reader':
                with path.open('rb') as reader:
                    outcome = replacement(store, changed)
            elif name == 'lazy_iterator':
                iterator = iter(store.indexed_messages())
                assert next(iterator) == original[0]
                try:
                    outcome = replacement(store, changed)
                finally:
                    iterator.close()
            elif name == 'projector_thread':
                index = store.indexed_messages()
                entered, resume = threading.Event(), threading.Event()
                errors = []
                def project(row, position):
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
                finally:
                    resume.set()
                    thread.join(10)
                    assert not thread.is_alive()
                outcome['readerResult'] = errors or ['complete']
            else:
                with shared_reader(path) as reader:
                    outcome = replacement(store, changed)
                    outcome['heldReaderStillSeesOriginal'] = reader.read() == old
            if not outcome['saved']:
                assert path.read_bytes() == old
            after = replacement(store, changed)
            assert after['saved']
            assert store.load_messages() == changed
            outcome['afterReaderClosed'] = 'saved'
            report['cases'][name] = outcome
    report['temporaryResourcesRemoved'] = not Path(temporary).exists()
    encoded = json.dumps(report, indent=2) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded, encoding="utf-8")
    print(encoded, end="")


if __name__ == '__main__':
    main()
