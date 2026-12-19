"""Native Windows NTFS storage primitives for the session media state machine.

This is an internal, deliberately small descriptor adapter, not a general os
replacement. Directory objects own no-delete TRAVERSE pins; file descriptors own
verified Win32 handles through the CRT. The public media state machine remains
the same on both platforms. Windows administrators and other processes running
as the token user are inside the trust boundary.

Durability (Option A): every written file and every created/mutated media or
session directory MUST flush successfully. Checkpoint ancestor flushing walks
upward from the session, stopping ONLY on ERROR_ACCESS_DENIED above that session.
Pre-existing system ancestors (C:\\Users, C:\\) cannot be flushed by a standard
user. This is not a promise to flush the volume root or survive volume failure.
No access-denied exception is accepted on a file or the session/media subtree.
"""
from __future__ import annotations

import ctypes as C
import io
import os
import re
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import PureWindowsPath

from ..io._windows_files import IO_STATUS_BLOCK, replace_sibling

DWORD, WORD, BYTE = C.c_uint32, C.c_uint16, C.c_ubyte
BOOL, HANDLE, PVOID = C.c_int32, C.c_void_p, C.c_void_p
INVALID = HANDLE(-1).value
READ, WRITE, DELETE = 0x80000000, 0x40000000, 0x10000
NOFOLLOW, BACKUP = 0x00200000, 0x02000000
DIRECTORY, REPARSE = 0x10, 0x400
_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])$", re.IGNORECASE)


class SECURITY_ATTRIBUTES(C.Structure):
    _fields_ = [("length", DWORD), ("descriptor", PVOID), ("inherit", BOOL)]


class FILETIME(C.Structure):
    _fields_ = [("low", DWORD), ("high", DWORD)]


class FILE_INFO(C.Structure):
    _fields_ = [
        ("attributes", DWORD), ("creation", FILETIME), ("access", FILETIME),
        ("write", FILETIME), ("volume", DWORD), ("size_high", DWORD),
        ("size_low", DWORD), ("links", DWORD), ("index_high", DWORD), ("index_low", DWORD),
    ]


class ACL_INFO(C.Structure):
    _fields_ = [("count", DWORD), ("used", DWORD), ("free", DWORD)]


class ACE(C.Structure):
    _fields_ = [("kind", BYTE), ("flags", BYTE), ("size", WORD), ("mask", DWORD)]


class UNICODE_STRING(C.Structure):
    _fields_ = [("length", WORD), ("maximum", WORD), ("buffer", PVOID)]


class OBJECT_ATTRIBUTES(C.Structure):
    _fields_ = [("length", DWORD), ("root", HANDLE),
                ("name", C.POINTER(UNICODE_STRING)), ("attributes", DWORD),
                ("security", PVOID), ("qos", PVOID)]


class OVERLAPPED(C.Structure):
    _fields_ = [("internal", C.c_size_t), ("internal_high", C.c_size_t),
                ("offset", DWORD), ("offset_high", DWORD), ("event", HANDLE)]


def component(name):
    if (not isinstance(name, str) or not name or name in {".", ".."}
            or name.endswith((".", " "))
            or any(c in name for c in '<>:"/\\|?*')
            or any(ord(c) < 32 for c in name)
            or _RESERVED.fullmatch(name.split(".")[0])):
        raise refusal("Unsafe Windows media path component")
    return name


def disk_path(value):
    """Accept extended DOS disk paths, never device/pipe/ADS/UNC namespaces.

    This backend qualifies local fixed NTFS only. Keeping the extended prefix
    through every OS call preserves long-path behavior with LongPathsEnabled=0.
    """
    raw = os.fspath(value).replace("/", "\\")
    raw = raw.removeprefix("\\\\?\\")
    if not re.match(r"^[A-Za-z]:\\", raw):
        raise refusal("Windows media requires an absolute local NTFS disk path")
    for part in raw[3:].rstrip("\\").split("\\"):
        if part:
            component(part)
        elif len(raw) > 3:
            raise refusal("Empty Windows media path component")
    return PureWindowsPath(raw[0].upper() + raw[1:])


def native(path):
    return "\\\\?\\" + str(disk_path(path))


def spelling(path):
    return tuple(disk_path(path).parts)


def same_path(actual, expected, *, exact_leaf=True):
    """Ancestors use Windows case semantics; private leaves retain exact spelling.

    This does not accept 8.3 aliases: folding case never expands a short name.
    """
    left, right = spelling(actual), spelling(expected)
    return (tuple(p.casefold() for p in left) == tuple(p.casefold() for p in right)
            and (not exact_leaf or left[-1] == right[-1]))


def refusal(message):
    # Lazy import: media.py selects this adapter before defining MediaRefusal.
    from .media import MediaRefusal
    return MediaRefusal(message)


def identity(info):
    return info.volume, info.index_high, info.index_low


class API:
    def __init__(self):
        if os.name != "nt":
            raise RuntimeError("Native Windows media requires Windows")
        kernel = C.WinDLL("kernel32", use_last_error=True)
        security = C.WinDLL("advapi32", use_last_error=True)
        ntdll = C.WinDLL("ntdll", use_last_error=True)
        signatures = {
            "CreateFileW": (HANDLE, [C.c_wchar_p, DWORD, DWORD, C.POINTER(SECURITY_ATTRIBUTES), DWORD, DWORD, HANDLE]),
            "CloseHandle": (BOOL, [HANDLE]),
            "GetFileType": (DWORD, [HANDLE]),
            "GetCurrentProcess": (HANDLE, []),
            "GetFileInformationByHandle": (BOOL, [HANDLE, C.POINTER(FILE_INFO)]),
            "GetFinalPathNameByHandleW": (DWORD, [HANDLE, C.c_wchar_p, DWORD, DWORD]),
            "GetLongPathNameW": (DWORD, [C.c_wchar_p, C.c_wchar_p, DWORD]),
            "GetVolumeInformationByHandleW": (BOOL, [HANDLE, C.c_wchar_p, DWORD, PVOID, PVOID, PVOID, C.c_wchar_p, DWORD]),
            "GetDriveTypeW": (DWORD, [C.c_wchar_p]),
            "GetDiskFreeSpaceExW": (BOOL, [C.c_wchar_p, C.POINTER(C.c_uint64), PVOID, PVOID]),
            "FlushFileBuffers": (BOOL, [HANDLE]),
            "SetFileInformationByHandle": (BOOL, [HANDLE, C.c_int32, PVOID, DWORD]),
            "LockFileEx": (BOOL, [HANDLE, DWORD, DWORD, DWORD, DWORD, C.POINTER(OVERLAPPED)]),
            "UnlockFileEx": (BOOL, [HANDLE, DWORD, DWORD, DWORD, C.POINTER(OVERLAPPED)]),
            "LocalFree": (PVOID, [PVOID]),
        }
        security_signatures = {
            "OpenProcessToken": (BOOL, [HANDLE, DWORD, C.POINTER(HANDLE)]),
            "GetTokenInformation": (BOOL, [HANDLE, DWORD, PVOID, DWORD, C.POINTER(DWORD)]),
            "ConvertSidToStringSidW": (BOOL, [PVOID, C.POINTER(C.c_wchar_p)]),
            "ConvertStringSecurityDescriptorToSecurityDescriptorW": (BOOL, [C.c_wchar_p, DWORD, C.POINTER(PVOID), PVOID]),
            "GetSecurityInfo": (DWORD, [HANDLE, DWORD, DWORD, C.POINTER(PVOID), PVOID, C.POINTER(PVOID), PVOID, C.POINTER(PVOID)]),
            "GetSecurityDescriptorControl": (BOOL, [PVOID, C.POINTER(WORD), C.POINTER(DWORD)]),
            "GetAclInformation": (BOOL, [PVOID, PVOID, DWORD, DWORD]),
            "GetAce": (BOOL, [PVOID, DWORD, C.POINTER(PVOID)]),
            "IsValidSid": (BOOL, [PVOID]),
        }
        native_signatures = {
            "NtCreateFile": (C.c_int32, [
                C.POINTER(HANDLE), DWORD, C.POINTER(OBJECT_ATTRIBUTES),
                C.POINTER(IO_STATUS_BLOCK), PVOID, DWORD, DWORD, DWORD, DWORD, PVOID, DWORD,
            ]),
            "NtSetInformationFile": (C.c_int32, [HANDLE, C.POINTER(IO_STATUS_BLOCK), PVOID, DWORD, C.c_int32]),
            "RtlNtStatusToDosError": (DWORD, [C.c_int32]),
        }
        for dll, table in ((kernel, signatures), (security, security_signatures),
                           (ntdll, native_signatures)):
            for name, (result, args) in table.items():
                function = getattr(dll, name)
                function.restype, function.argtypes = result, args
                setattr(self, name, function)
        self.sid = self.token_user()

    @staticmethod
    def ok(result):
        if not result:
            raise C.WinError(C.get_last_error())

    def close(self, handle):
        self.ok(self.CloseHandle(handle))

    def sid_text(self, pointer):
        self.ok(self.IsValidSid(pointer))
        text = C.c_wchar_p()
        self.ok(self.ConvertSidToStringSidW(pointer, C.byref(text)))
        try:
            return text.value
        finally:
            self.LocalFree(C.cast(text, PVOID))

    def token_user(self):
        token = HANDLE()
        self.ok(self.OpenProcessToken(self.GetCurrentProcess(), 8, C.byref(token)))
        try:
            size = DWORD()
            if self.GetTokenInformation(token, 1, None, 0, C.byref(size)) or C.get_last_error() != 122:
                raise OSError("Cannot size Windows TokenUser")
            buffer = C.create_string_buffer(size.value)
            self.ok(self.GetTokenInformation(token, 1, buffer, size, C.byref(size)))
            return self.sid_text(C.cast(buffer, C.POINTER(PVOID))[0])
        finally:
            self.close(token)

    @contextmanager
    def private_security(self, *, directory=False):
        descriptor = PVOID()
        inherit = "OICI" if directory else ""
        self.ok(self.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            f"O:{self.sid}D:P(A;{inherit};FA;;;{self.sid})(A;{inherit};FA;;;SY)",
            1, C.byref(descriptor), None))
        try:
            yield SECURITY_ATTRIBUTES(C.sizeof(SECURITY_ATTRIBUTES), descriptor, False)
        finally:
            self.LocalFree(descriptor)

    def private(self, handle):
        owner, dacl, descriptor = PVOID(), PVOID(), PVOID()
        error = self.GetSecurityInfo(handle, 1, 5, C.byref(owner), None,
                                     C.byref(dacl), None, C.byref(descriptor))
        if error:
            raise C.WinError(error)
        try:
            control, revision = WORD(), DWORD()
            self.ok(self.GetSecurityDescriptorControl(descriptor, C.byref(control), C.byref(revision)))
            if self.sid_text(owner) != self.sid or not dacl or not control.value & 4:
                raise refusal("Media object is not owned by the current user")
            # Private media uses a protected DACL, not mode-bit approximations.
            if not control.value & 0x1000:
                raise refusal("Media object DACL is not protected")
            info = ACL_INFO()
            self.ok(self.GetAclInformation(dacl, C.byref(info), C.sizeof(info), 2))
            for index in range(info.count):
                pointer = PVOID()
                self.ok(self.GetAce(dacl, index, C.byref(pointer)))
                ace = C.cast(pointer, C.POINTER(ACE)).contents
                if ace.kind not in {0, 1} or ace.flags & ~0x1F or ace.size < C.sizeof(ACE) + 8:
                    raise refusal("Unsupported media security ACE")
                sid = pointer.value + C.sizeof(ACE)
                count = BYTE.from_address(sid + 1).value
                if ace.size != C.sizeof(ACE) + 8 + 4 * count:
                    raise refusal("Unsupported media SID layout")
                principal = self.sid_text(PVOID(sid))
                if ace.kind == 0 and ace.mask and principal not in {self.sid, "S-1-5-18"}:
                    raise refusal("Media DACL grants foreign access")
        finally:
            self.LocalFree(descriptor)

    def info(self, handle, *, directory):
        if self.GetFileType(handle) != 1:
            raise refusal("Media object is not a disk object")
        info = FILE_INFO()
        self.ok(self.GetFileInformationByHandle(handle, C.byref(info)))
        if (info.attributes & REPARSE or bool(info.attributes & DIRECTORY) != directory
                or not directory and info.links != 1):
            raise refusal("Media object is reparse, hardlinked, or the wrong type")
        return info

    def final(self, handle):
        buffer = C.create_unicode_buffer(32768)
        length = self.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
        if not length or length >= len(buffer):
            raise OSError("Cannot verify Windows media path")
        return disk_path(buffer.value)

    def relative_open(self, parent, name, access, share, security, *, directory, create):
        """Open/create exactly one child of a held directory, never a pathname chain.

        OBJ_DONT_REPARSE and FILE_OPEN_REPARSE_POINT refuse redirects, including
        conversion races. Pre-existing session/ancestor DACLs need not be private:
        their names are not authority for descendant mutations.
        """
        text = C.create_unicode_buffer(component(name))
        length = len(name.encode("utf-16-le"))
        if length > 65532:
            raise refusal("Windows media component is too long")
        string = UNICODE_STRING(length, length + 2, C.cast(text, PVOID))
        attributes = OBJECT_ATTRIBUTES(
            C.sizeof(OBJECT_ATTRIBUTES), parent, C.pointer(string), 0x1040,
            security.descriptor if create else None, None,
        )
        opened, status = HANDLE(), IO_STATUS_BLOCK()
        result = self.NtCreateFile(
            C.byref(opened), access | 0x100000, C.byref(attributes), C.byref(status),
            None, 0, share, 2 if create else 1,
            NOFOLLOW | 0x20 | (1 if directory else 0x40), None, 0,
        )  # FILE_CREATE/OPEN, SYNCHRONOUS_IO_NONALERT, DIRECTORY/NON_DIRECTORY.
        if result < 0:
            if result & 0xFFFFFFFF in {0xC000050B, 0xC0000279, 0xC00000BA, 0xC0000103}:
                raise refusal("Media path is reparse or the wrong object type")
            raise C.WinError(self.RtlNtStatusToDosError(result))
        if result == 0x103:
            if opened.value:
                self.close(opened)
            raise OSError("Unexpected pending native media open; no retry")
        return opened.value

    def open(self, path, *, directory=False, write=False, create=False,
             delete=False, shared_write=True, shared_delete=False, private=False, parent=None):
        # TRAVERSE participates in directory sharing checks; attributes alone do not.
        access = 0x20080 | (0x20 if directory else READ)
        access |= WRITE if write else 0
        access |= DELETE if delete else 0
        share = (3 if shared_write else 1) | (4 if shared_delete else 0)
        with self.private_security(directory=directory) as security:
            if parent is None:
                handle = self.CreateFileW(native(path), access, share,
                                          C.byref(security) if create else None,
                                          1 if create else 3, BACKUP | NOFOLLOW, None)
                error = C.get_last_error() if handle == INVALID else 0
            else:
                handle = self.relative_open(parent, disk_path(path).name, access, share,
                                            security, directory=directory, create=create)
        if handle == INVALID:
            raise C.WinError(error)
        try:
            self.info(handle, directory=directory)
            if not same_path(self.final(handle), path, exact_leaf=private or not directory):
                raise refusal("Media path has a canonical namespace alias")
            if private:
                self.private(handle)
            return handle
        except BaseException:
            self.close(handle)
            raise

    def flush(self, handle):
        self.ok(self.FlushFileBuffers(handle))

    def require_ntfs(self, handle):
        filesystem = C.create_unicode_buffer(32)
        self.ok(self.GetVolumeInformationByHandleW(
            handle, None, 0, None, None, None, filesystem, len(filesystem)))
        if filesystem.value != "NTFS":
            raise refusal("Session media durability requires NTFS")

    def rename(self, handle, destination):
        # Native sibling rename avoids the Win32 wrapper reopening an absolute
        # target parent. Reuse Foundation's existing same-directory primitive.
        replace_sibling(self, handle, component(disk_path(destination).name))

    def discard(self, handle):
        delete = BYTE(1)
        self.ok(self.SetFileInformationByHandle(handle, 4, C.byref(delete), C.sizeof(delete)))

    def lock(self, handle, *, blocking=False, unlock=False):
        overlap = OVERLAPPED()
        if unlock:
            self.ok(self.UnlockFileEx(handle, 0, 0xFFFFFFFF, 0xFFFFFFFF, C.byref(overlap)))
        elif not self.LockFileEx(handle, 2 | (0 if blocking else 1), 0,
                                 0xFFFFFFFF, 0xFFFFFFFF, C.byref(overlap)):
            error = C.get_last_error()
            if error == 33:
                raise BlockingIOError("Media store already has an active writer")
            raise C.WinError(error)


_api = None


def api():
    global _api
    if _api is None:
        _api = API()
    return _api


def handle(fd):
    import msvcrt
    return msvcrt.get_osfhandle(fd)


def descriptor(owned_handle, flags):
    import msvcrt
    try:
        return msvcrt.open_osfhandle(owned_handle, flags | os.O_BINARY)
    except BaseException:
        api().close(owned_handle)
        raise


@dataclass
class Directory:
    path: PureWindowsPath
    handle: int
    info: FILE_INFO
    parent: Directory | None = None
    owns_parent: bool = False
    closed: bool = False
    private: bool = False

    def check(self):
        if self.closed:
            raise refusal("Closed Windows media directory")
        if self.parent:
            self.parent.check()
        current = api().info(self.handle, directory=True)
        if identity(current) != identity(self.info) or not same_path(
                api().final(self.handle), self.path, exact_leaf=self.private):
            raise refusal("Media directory changed")
        if self.private:
            api().private(self.handle)

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                api().close(self.handle)
            finally:
                if self.owns_parent and self.parent is not None:
                    self.parent.close()


def _directory(path, *, parent=None, create=False, private=False, writable=False, owns_parent=False):
    if parent:
        parent.check()
    made = False
    parent_handle = parent.handle if parent else None
    try:
        opened = api().open(path, directory=True, write=writable,
                            private=private, parent=parent_handle)
    except FileNotFoundError:
        if not create:
            raise
        try:
            opened = api().open(path, directory=True, write=True, create=True,
                                private=True, parent=parent_handle)
            made = True
        except FileExistsError:
            opened = api().open(path, directory=True, write=writable, private=private,
                                parent=parent_handle)
    try:
        result = Directory(api().final(opened), opened, api().info(opened, directory=True),
                           parent, owns_parent, private=private or made)
        if made:
            # Neither this newly created object nor its mutated parent may skip a flush.
            api().flush(opened)
            if parent is not None:
                flush_directory(parent)
        return result
    except BaseException:
        # Parent ownership transfers only when this function returns.
        api().close(opened)
        raise


def root_directory(root, *, create=True):
    path = disk_path(root)
    if path == PureWindowsPath(path.anchor):
        raise refusal("Media root cannot be a volume root")
    if api().GetDriveTypeW(str(path.anchor)) != 3:
        raise refusal("Media storage requires local fixed NTFS")
    parent = None
    try:
        chain = [*reversed(path.parents), path]
        for part in chain:
            last = part == path
            next_dir = _directory(part, parent=parent, create=create and part != chain[0],
                                  private=last, writable=last and create, owns_parent=True)
            parent = next_dir
            api().require_ntfs(parent.handle)
        return parent
    except BaseException:
        if parent:
            parent.close()
        raise


def child_directory(parent, name, *, create=True):
    return _directory(parent.path / component(name), parent=parent, create=create,
                      private=True, writable=create)


def flush_directory(directory):
    """Flush the exact pinned directory; never tolerate failure here."""
    directory.check()
    # ReOpenFile does not qualify directory write upgrades on native NTFS.
    # Open only under the held no-delete ancestor chain, without following
    # reparses, then compare the exact volume/fileID before issuing the flush.
    reopened = api().open(directory.path, directory=True, write=True,
                          parent=directory.parent.handle if directory.parent else None)
    try:
        if identity(api().info(reopened, directory=True)) != identity(directory.info):
            raise refusal("Directory identity changed before flush")
        api().flush(reopened)
    finally:
        api().close(reopened)


def private_file(fd):
    api().info(handle(fd), directory=False)
    api().private(handle(fd))
    return os.fstat(fd)


def capacity(fd):
    """Available caller bytes, queried through the held object's verified path."""
    if isinstance(fd, Directory):
        fd.check()
        path = fd.path
    else:
        api().info(handle(fd), directory=False)
        path = api().final(handle(fd)).parent
    available = C.c_uint64()
    api().ok(api().GetDiskFreeSpaceExW(native(path) + "\\", C.byref(available), None, None))
    return available.value


class MediaOS:
    """Only the descriptor operations used by media.py, backed by Win32 handles."""
    O_NOFOLLOW, O_NONBLOCK = 0, 0

    def __getattr__(self, name):
        return getattr(os, name)

    def open(self, name, flags, mode=0o600, *, dir_fd):
        dir_fd.check()
        path = dir_fd.path / component(name)
        create = bool(flags & os.O_CREAT)
        exclusive = bool(flags & os.O_EXCL)
        write = bool(flags & (os.O_RDWR | os.O_WRONLY))
        # Control records are atomic replace targets. Readers pin the old object
        # but must not block a writer's rename; directories/assets/stages do not
        # share DELETE. In-place writers remain excluded by read opens.
        lock = name == "writer.lock"
        control = not write and (dir_fd.path.name in {"records", "origins"} or name == "owner.json")
        try:
            opened = api().open(path, write=write, create=create, private=True,
                                shared_write=write or lock, shared_delete=control, parent=dir_fd.handle)
        except FileExistsError:
            if exclusive or not create:
                raise
            opened = api().open(path, write=write, private=True, shared_write=write or lock,
                                shared_delete=control,
                                parent=dir_fd.handle)
        else:
            if lock and create:
                try:
                    api().flush(opened)
                    flush_directory(dir_fd)
                except BaseException:
                    api().close(opened)
                    raise
        return descriptor(opened, os.O_RDWR if write else os.O_RDONLY)

    def fdopen(self, fd, mode):
        # This adapter only serves the media pipeline's binary streams.
        try:
            wrapper = {"rb": io.BufferedReader, "wb": io.BufferedWriter,
                       "w+b": io.BufferedRandom}[mode]
            raw = io.FileIO(fd, mode, closefd=True)
        except BaseException:
            # FileIO takes descriptor ownership only after successful init.
            os.close(fd)
            raise
        try:
            return wrapper(raw)
        except BaseException:
            # Wrapping may have closed raw and recycled its integer descriptor.
            # Closing the owning object is idempotent; os.close(fd) is NOT safe.
            raw.close()
            raise

    def close(self, fd):
        if isinstance(fd, Directory):
            fd.close()
        else:
            try:
                flock.release(fd)
            finally:
                os.close(fd)

    def fsync(self, fd):
        if isinstance(fd, Directory):
            flush_directory(fd)
            return
        source = handle(fd)
        api().info(source, directory=False)
        api().flush(source)

    def replace(self, source, destination, *, src_dir_fd, dst_dir_fd):
        src_dir_fd.check()
        dst_dir_fd.check()
        path = src_dir_fd.path / component(source)
        target = dst_dir_fd.path / component(destination)
        # Refuse an unsafe existing destination, rather than overwriting its evidence.
        try:
            existing = api().open(target, private=True, parent=dst_dir_fd.handle)
        except FileNotFoundError:
            pass
        else:
            api().close(existing)
        if src_dir_fd is not dst_dir_fd:
            raise refusal("Windows media replacement requires the same pinned directory")
        opened = api().open(path, write=True, delete=True, private=True, shared_write=False,
                            parent=src_dir_fd.handle)
        try:
            api().flush(opened)
            api().rename(opened, target)
        finally:
            api().close(opened)

    def unlink(self, name, *, dir_fd):
        dir_fd.check()
        opened = api().open(dir_fd.path / component(name), delete=True, private=True,
                            shared_write=False, parent=dir_fd.handle)
        try:
            api().discard(opened)
        finally:
            api().close(opened)

    def scandir(self, directory):
        directory.check()
        return os.scandir(native(directory.path))


media_os = MediaOS()


class WriterLocks:
    LOCK_EX, LOCK_NB = 2, 4

    def __init__(self):
        self.held = set()

    def flock(self, fd, flags):
        api().lock(handle(fd), blocking=not bool(flags & self.LOCK_NB))
        self.held.add(fd)

    def release(self, fd):
        if fd in self.held:
            self.held.remove(fd)
            api().lock(handle(fd), unlock=True)


flock = WriterLocks()


def close_handles(descriptors):
    """Attempt every close even if another close/unlock fails or is cancelled."""
    failure = None
    for fd in descriptors:
        if fd is None:
            continue
        try:
            media_os.close(fd)
        except BaseException as exc:  # noqa: BLE001 - finish all closes, then re-raise.
            if failure is None:
                failure = exc
    if failure is not None:
        raise failure


class TemporaryFiles:
    @staticmethod
    def TemporaryFile(*, mode="w+b"):
        """Private delete-on-close scratch, never a canonical durability claim.

        Windows ignores POSIX 0600 on tempfile.TemporaryFile(). Snapshots and ACK
        spools must therefore get the same explicit protected TokenUser/SYSTEM
        DACL as originals, even if TEMP has permissive inherited ACLs. Open the
        unique child relative to pinned directories, mark that exact handle for
        deletion, and transfer ownership to the returned standard buffered stream.
        No pathname is reopened and observers never mutate the media subtree.
        """
        if mode != "w+b":
            raise refusal("Private media scratch requires binary update mode")
        # Expand only the system scratch spelling, NOT arbitrary media paths.
        # GetLongPathNameW retains lexical junction components, so the subsequent
        # pinned NOFOLLOW walk still rejects every reparse, including ancestors.
        raw = disk_path(tempfile.gettempdir())
        buffer = C.create_unicode_buffer(32768)
        length = api().GetLongPathNameW(native(raw), buffer, len(buffer))
        if not length or length >= len(buffer):
            raise refusal("Cannot establish canonical Windows scratch directory")
        path = disk_path(buffer.value)
        directories, stream = [], None
        try:
            for part in [*reversed(path.parents), path]:
                directories.append(_directory(part, parent=directories[-1] if directories else None))
            leaf = directories[-1]
            api().require_ntfs(leaf.handle)
            opened = api().open(leaf.path / f".amp-media-{uuid.uuid4().hex}.tmp",
                                write=True, create=True, delete=True, private=True,
                                parent=leaf.handle)
            try:
                api().discard(opened)  # Exact-object delete on last close, even cancellation.
            except BaseException:
                api().close(opened)
                raise
            fd = descriptor(opened, os.O_RDWR)
            stream = media_os.fdopen(fd, mode)
            return stream
        finally:
            try:
                close_handles(reversed(directories))
            except BaseException:
                if stream is not None:
                    stream.close()
                raise


temporary_files = TemporaryFiles()


def _check_pending(directory, pending):
    if pending:
        from .checkpoint import CheckpointRefused
        try:
            opened = api().open(directory.path / "transcript.jsonl.append-pending",
                                parent=directory.handle)
        except FileNotFoundError:
            pass
        else:
            api().close(opened)
            raise CheckpointRefused("Unresolved legacy transcript append")


@contextmanager
def primary(session_dir, *, writable=False, filename="transcript.jsonl", pending=True):
    """Pin canonical checkpoint and lexical ancestors without requiring media ACLs."""
    from .checkpoint import CheckpointRefused
    from .media import MediaRefusal

    try:
        path = disk_path(session_dir)
    except (ValueError, UnicodeError) as exc:
        raise CheckpointRefused("Unsafe Windows canonical checkpoint path") from exc
    directories, stream = [], None
    try:
        if api().GetDriveTypeW(str(path.anchor)) != 3:
            raise CheckpointRefused("Canonical checkpoint requires local fixed NTFS")
        for part in [*reversed(path.parents), path]:
            directory = _directory(part, parent=directories[-1] if directories else None)
            directories.append(directory)
        leaf = directories[-1]
        api().require_ntfs(leaf.handle)

        _check_pending(leaf, pending)
        opened = api().open(leaf.path / component(filename), write=writable, shared_write=False,
                            parent=leaf.handle)
        fd = descriptor(opened, os.O_RDWR if writable else os.O_RDONLY)
        stream = media_os.fdopen(fd, "rb")
        # Share mode excludes writers and replacement in both directions.
        # An exclusive byte-range lock here would also deny ordinary readers.
        before = identity(api().info(handle(fd), directory=False))
        yield stream, directories
        _check_pending(leaf, pending)
        leaf.check()
        if (identity(api().info(handle(fd), directory=False)) != before
                or not same_path(api().final(handle(fd)), leaf.path / filename)):
            raise CheckpointRefused("Canonical primary changed during acknowledgement")
    except (OSError, UnicodeError, MediaRefusal) as exc:
        raise CheckpointRefused("Canonical checkpoint could not be verified") from exc
    finally:
        try:
            if stream is not None:
                stream.close()
        finally:
            close_handles(reversed(directories))


def flush_checkpoint(fd, directories):
    """Option A: file + session MUST flush; only ancestors may stop on access denied."""
    # This original file handle already has GENERIC_WRITE and excludes writers.
    api().flush(handle(fd))
    for index in range(len(directories) - 1, -1, -1):
        try:
            flush_directory(directories[index])
        except OSError as exc:
            if index < len(directories) - 1 and getattr(exc, "winerror", None) == 5:
                break
            raise