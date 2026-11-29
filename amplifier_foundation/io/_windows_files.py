"""Windows file mechanisms without an application ownership/ACL policy.

Readers share deletion so an atomic publisher can preserve their old snapshot.
The native sibling rename is also used by the private session backend, whose
path, ownership and directory-pin checks remain that backend's responsibility.
"""

from __future__ import annotations

import ctypes as C
import os
from contextlib import contextmanager
from pathlib import Path

DWORD = C.c_uint32
WORD = C.c_uint16
HANDLE = C.c_void_p
PVOID = C.c_void_p


class FILE_RENAME_INFO(C.Structure):
    _fields_ = [("Flags", DWORD), ("RootDirectory", HANDLE),
                ("FileNameLength", DWORD), ("FileName", WORD * 1)]


class _IO_STATUS_VALUE(C.Union):
    _fields_ = [("Status", C.c_int32), ("Pointer", PVOID)]


class IO_STATUS_BLOCK(C.Structure):
    _fields_ = [("Result", _IO_STATUS_VALUE), ("Information", C.c_size_t)]


def replace_sibling(api, handle: int, name: str) -> None:
    """Rename a synchronous DELETE-access source handle within its directory.

    FileRenameInformationEx REPLACE_IF_EXISTS | POSIX_SEMANTICS keeps existing
    readers on the old object while subsequent opens see the complete new file.
    The caller owns all path/admission checks and the handle lifetime. No retry,
    truncation, permission change or ambiguous-result replay is performed here.
    """
    if not name or name in {".", ".."} or any(c in name for c in "\\/\x00"):
        raise ValueError("native sibling replacement requires a single file name")
    encoded = name.encode("utf-16-le")
    buffer = C.create_string_buffer(C.sizeof(FILE_RENAME_INFO) + len(encoded))
    info = FILE_RENAME_INFO.from_buffer(buffer)
    info.Flags = 3  # FILE_RENAME_REPLACE_IF_EXISTS | FILE_RENAME_POSIX_SEMANTICS
    info.FileNameLength = len(encoded)  # UTF-16 bytes, excluding NUL.
    C.memmove(C.addressof(buffer) + FILE_RENAME_INFO.FileName.offset, encoded, len(encoded))
    result = IO_STATUS_BLOCK()
    status = C.c_int32(api.NtSetInformationFile(
        handle, C.byref(result), buffer, len(buffer), 65,  # Native, NOT Win32 class 22.
    )).value
    if status < 0:
        error = C.WinError(api.RtlNtStatusToDosError(status))
        error.ntstatus = status & 0xFFFFFFFF
        raise error
    if status == 0x103:  # STATUS_PENDING: never replay an uncertain effect.
        raise OSError("unexpected pending native rename on a synchronous handle")


class _API:
    def __init__(self) -> None:
        if os.name != "nt":
            raise RuntimeError("native Windows file I/O is unavailable on this platform")
        kernel = C.WinDLL("kernel32", use_last_error=True)
        native = C.WinDLL("ntdll", use_last_error=True)
        for dll, name, result, args in (
            (kernel, "CreateFileW", HANDLE,
             [C.c_wchar_p, DWORD, DWORD, PVOID, DWORD, DWORD, HANDLE]),
            (kernel, "CloseHandle", C.c_int32, [HANDLE]),
            (native, "NtSetInformationFile", C.c_int32,
             [HANDLE, C.POINTER(IO_STATUS_BLOCK), PVOID, DWORD, C.c_int]),
            (native, "RtlNtStatusToDosError", DWORD, [C.c_int32]),
        ):
            function = getattr(dll, name)
            function.restype, function.argtypes = result, args
            setattr(self, name, function)

    def open(self, path: Path, access: int) -> int:
        # OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, synchronous, non-inheritable.
        # Normal Win32 path resolution and ACLs, with no private-state adoption.
        handle = self.CreateFileW(str(path), access, 7, None, 3, 0x80, None)
        if handle == C.c_void_p(-1).value:
            raise C.WinError(C.get_last_error())
        return handle

    def close(self, handle: int) -> None:
        if not self.CloseHandle(handle):
            raise C.WinError(C.get_last_error())


@contextmanager
def open_binary(path: Path):
    """Open a normal read-only file with read/write/delete sharing on Windows."""
    import msvcrt

    api = _API()
    handle = api.open(path, 0x80000000)  # GENERIC_READ
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        api.close(handle)
        raise
    # open_osfhandle transfers handle ownership; fdopen transfers descriptor
    # ownership only on success. Close exactly one owner on every failure path.
    try:
        stream = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise
    with stream:
        yield stream


def replace_temporary(source: Path, target: Path) -> None:
    """Publish the already-closed sibling temporary created by _write_atomic."""
    if os.path.normcase(os.path.abspath(source.parent)) != os.path.normcase(os.path.abspath(target.parent)):
        raise ValueError("atomic temporary and target must share a directory")
    api = _API()
    handle = api.open(source, 0x10000)  # DELETE on this temporary, not the target.
    unsupported = False
    try:
        try:
            replace_sibling(api, handle, target.name)
        except OSError as error:
            # These native completion statuses specifically reject the operation
            # or information class without a rename. Preserve legacy ordinary
            # saves on filesystems/Windows versions lacking POSIX replacement.
            # Do not infer support from mapped WinError 87 (invalid parameter),
            # retry permissions/sharing errors, or replay STATUS_PENDING.
            if getattr(error, "ntstatus", None) not in {
                0xC0000002,  # STATUS_NOT_IMPLEMENTED
                0xC0000003,  # STATUS_INVALID_INFO_CLASS
                0xC0000010,  # STATUS_INVALID_DEVICE_REQUEST
                0xC00000BB,  # STATUS_NOT_SUPPORTED
            }:
                raise
            unsupported = True
    finally:
        api.close(handle)
    if unsupported:
        source.replace(target)  # Previous behavior; open-target refusal remains an error.
