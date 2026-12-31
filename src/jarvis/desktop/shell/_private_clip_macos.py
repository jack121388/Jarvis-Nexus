"""Publish native privacy types and text as one local NSPasteboardItem."""
import ctypes as c
from functools import lru_cache


_TEXT = "public.utf8-plain-text"
_PRIVATE = (("org.nspasteboard.TransientType", "1"), ("org.nspasteboard.ConcealedType", "1"))
_CURRENT_HOST_ONLY = 1  # NSPasteboardContentsCurrentHostOnly


def _kind(name):
    return "org.jarvis." + name.removeprefix("application/x-jarvis-")


class _Pasteboard:
    def __init__(self):
        objc = c.CDLL("/usr/lib/libobjc.A.dylib")
        ptr = c.c_void_p
        objc.objc_getClass.argtypes = objc.sel_registerName.argtypes = [c.c_char_p]
        objc.objc_getClass.restype = objc.sel_registerName.restype = ptr

        def message(name, result=ptr, *args):
            invoke = c.CFUNCTYPE(result, ptr, ptr, *args)(("objc_msgSend", objc))
            selector = objc.sel_registerName(name)
            return lambda obj, *values: invoke(obj, selector, *values)

        self.board = objc.objc_getClass(b"NSPasteboard")
        self.general = message(b"generalPasteboard")
        self.item = objc.objc_getClass(b"NSPasteboardItem")
        self.array = objc.objc_getClass(b"NSArray")
        self.string = objc.objc_getClass(b"NSString")
        if not all((self.board, self.item, self.array, self.string)):
            raise OSError
        self.new = message(b"new")
        self.release = message(b"release", None)
        self.to_string = message(b"stringWithUTF8String:", ptr, c.c_char_p)
        self.utf8 = message(b"UTF8String", c.c_char_p)
        self.objects = message(b"arrayWithObject:", ptr, ptr)
        self.put = message(b"setString:forType:", c.c_bool, ptr, ptr)
        self.get = message(b"stringForType:", ptr, ptr)
        self.prepare = message(b"prepareForNewContentsWithOptions:", c.c_ssize_t, c.c_size_t)
        self.publish = message(b"writeObjects:", c.c_bool, ptr)
        self.count = message(b"changeCount", c.c_ssize_t)
        self.empty = message(b"clearContents", c.c_ssize_t)

    def _string(self, value):
        result = self.to_string(self.string, value.encode("utf-8"))
        if not result:
            raise OSError
        return result

    def _matches(self, board, serial, kind, marker, text):
        def read(name):
            return self.utf8(self.get(board, self._string(name)))

        return (self.count(board) == serial and read(kind) == marker.hex().encode("ascii")
                and self.count(board) == serial and read(_TEXT) == text.encode("utf-8")
                and self.count(board) == serial)

    def write(self, name, marker, text):
        # A generic Qt MIME entry can become a private Qt flavor. Managers
        # and the clipboard bridge need the actual NSPasteboard type names.
        kind = _kind(name)
        board = self.general(self.board)
        if not board:
            return None
        item = self.new(self.item)
        if not item:
            return None
        try:
            for key, value in (*_PRIVATE, (kind, marker.hex()), (_TEXT, text)):
                if not self.put(item, self._string(value), self._string(key)):
                    return None
            items = self.objects(self.array, item)
            if not items:
                return None
            self.prepare(board, _CURRENT_HOST_ONLY)
            if self.publish(board, items):
                serial = self.count(board)
                if self._matches(board, serial, kind, marker, text):
                    return serial
        finally:
            self.release(item)

    def clear(self, serial, name, marker, text):
        board = self.general(self.board)
        if board and self._matches(board, serial, _kind(name), marker, text):
            self.empty(board)


@lru_cache(maxsize=1)
def pasteboard():
    return _Pasteboard()
