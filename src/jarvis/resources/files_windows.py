"""Windows Shell APIs. Refuse a recycle request if the Shell would erase it."""
from __future__ import annotations

from contextlib import contextmanager
import contextvars
import ctypes as c
import os
from pathlib import Path
from uuid import UUID

from .files_paths import authorize, require
from .protocol import ResourceError


_P = c.c_void_p
_U = c.c_uint32
_HR = c.c_int32
if os.name == "nt":
    _ole = c.WinDLL("ole32", winmode=0x800)
    _shell = c.WinDLL("shell32", winmode=0x800)
    _kernel = c.WinDLL("kernel32", winmode=0x800)


def _guid(text):
    return c.create_string_buffer(UUID(text).bytes_le)


def _check(hr):
    require(hr >= 0, "io")


@contextmanager
def _apartment():
    hr = _ole.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
    require(hr >= 0, "unsupported")
    try:
        yield
    finally:
        _ole.CoUninitialize()


def drives():
    bits = _kernel.GetLogicalDrives()
    for i in range(26):
        if bits & (1 << i):
            root = chr(65 + i) + ":\\"
            if _kernel.GetDriveTypeW(root) in (2, 3, 5, 6):
                yield Path(root)


def shortcuts():
    result = {}
    for key, folder_id in (("desktop", "b4bfcc3a-db2c-424c-b029-7fe99a87c641"),
                           ("downloads", "374de290-123f-4565-9164-39c4925e467b")):
        path = c.c_wchar_p()
        if _shell.SHGetKnownFolderPath(_guid(folder_id), 0, None, c.byref(path)) >= 0:
            try:
                result[key] = Path(path.value)
            finally:
                _ole.CoTaskMemFree(path)
    return result


def show(path, reveal):
    # The caller holds the selected directory without delete sharing.
    # The fixed 'explore' verb applies only to directories. Individual files
    # are selected via PIDLs and never passed to an executable association.
    with _apartment():
        if not reveal or not path.name:
            explore = _shell.ShellExecuteW
            explore.argtypes = (_P, c.c_wchar_p, c.c_wchar_p, _P, _P, c.c_int)
            explore.restype = c.c_ssize_t
            require(explore(None, "explore", str(path), None, None, 1) > 32, "unsupported")
            return
        pidl = _P()
        _check(_shell.SHParseDisplayName(str(path), None, c.byref(pidl), 0, None))
        try:
            folder = _P()
            _check(_shell.SHParseDisplayName(str(path.parent), None, c.byref(folder), 0, None))
            try:
                _shell.ILFindLastID.restype = _P
                child = _P(_shell.ILFindLastID(pidl))
                _check(_shell.SHOpenFolderAndSelectItems(folder, 1, c.byref(child), 0))
            finally:
                _ole.CoTaskMemFree(folder)
        finally:
            _ole.CoTaskMemFree(pidl)


def _method(obj, index, *argtypes):
    table = c.cast(obj, c.POINTER(c.POINTER(_P)))[0]
    return c.WINFUNCTYPE(_HR, _P, *argtypes)(table[index])


class _RecycleGuard:
    """IFileOperationProgressSink denying any permanent-delete fallback."""

    def __init__(self, verify):
        self.context = contextvars.copy_context()
        self.verify = verify
        self.error = None
        self.checked = self.done = False
        self.refs = 1
        self.callbacks = []

        def slot(fn, *args):
            self.callbacks.append(c.WINFUNCTYPE(_HR, _P, *args)(fn))

        def ok(*_):
            return 0

        slot(self._query, _P, c.POINTER(_P))
        slot(self._add)
        slot(self._release)
        slot(ok)
        slot(ok, _HR)
        slot(ok, _U, _P, _P)
        slot(ok, _U, _P, _P, _HR, _P)
        for _ in range(2):
            slot(ok, _U, _P, _P, _P)
            slot(ok, _U, _P, _P, _P, _HR, _P)
        slot(self._before, _U, _P)
        slot(self._after, _U, _P, _HR, _P)
        slot(ok, _U, _P, _P)
        slot(ok, _U, _P, _P, _P, _U, _HR, _P)
        slot(ok, _U, _U)
        for _ in range(3):
            slot(ok)
        self.table = (_P * len(self.callbacks))(*(c.cast(fn, _P) for fn in self.callbacks))
        self.object = _P(c.addressof(self.table))

    def _query(self, obj, iid, output):
        if c.string_at(iid, 16) not in (UUID("00000000-0000-0000-c000-000000000046").bytes_le,
                                        UUID("04b0f1a7-9490-44bc-96e1-4296a31252e2").bytes_le):
            output[0] = None
            return -2147467262  # E_NOINTERFACE
        output[0] = obj
        self._add(obj)
        return 0

    def _add(self, obj):
        self.refs += 1
        return self.refs

    def _release(self, obj):
        self.refs -= 1
        return self.refs

    def _before(self, obj, flags, item):
        try:
            require(flags & 0x80, "unsupported")  # TSF_DELETE_RECYCLE_IF_POSSIBLE
            self.context.run(authorize)
            self.context.run(self.verify)
            self.context.run(authorize)
            self.checked = True
            return 0
        except ResourceError as exc:
            self.error = exc.code
        except Exception:
            self.error = "changed"
        return -2147467260  # E_ABORT

    def _after(self, obj, flags, item, hr, new):
        self.done = self.checked and hr == 0
        return 0


def recycle(path, verify):
    operation, item = _P(), _P()
    sink = _RecycleGuard(verify)
    with _apartment():
        _check(_ole.CoCreateInstance(_guid("3ad05575-8857-4850-9277-11b85bdb8e09"), None, 1,
                                     _guid("947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8"),
                                     c.byref(operation)))
        try:
            # RECYCLEONDELETE | EARLYFAILURE | NOCOPYHOOKS | NOERRORUI |
            # ALLOWUNDO | NOCONFIRMATION | SILENT. No permanent fallback.
            _check(_method(operation, 5, _U)(operation, 0x980454))
            _check(_shell.SHCreateItemFromParsingName(
                str(path), None, _guid("43826d1e-e718-42ee-bc55-a1e261c37bfe"), c.byref(item)))
            _check(_method(operation, 18, _P, _P)(operation, item, c.byref(sink.object)))
            hr = _method(operation, 21)(operation)
            if sink.error:
                raise ResourceError(sink.error)
            _check(hr)
            aborted = c.c_int()
            _check(_method(operation, 22, _P)(operation, c.byref(aborted)))
            require(not aborted.value and sink.done, "io")
        finally:
            if item:
                _method(item, 2)(item)
            _method(operation, 2)(operation)
