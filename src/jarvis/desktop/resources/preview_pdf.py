"""Rasterize one PDF page with the system PDF library. No files, URLs or viewers."""

import ctypes as c
import math
import sys
from contextlib import ExitStack
from time import monotonic
from uuid import UUID

from PySide6.QtCore import QByteArray, QDataStream
from PySide6.QtGui import QImage, QImageReader

_P, _U, _D = c.c_void_p, c.c_uint32, c.c_double
_EDGE = 2304


def _dimensions(width, height):
    if not all(math.isfinite(x) and 0 < x <= 100_000 for x in (width, height)):
        raise ValueError
    scale = _EDGE / max(width, height)
    return max(1, round(scale * width)), max(1, round(scale * height))


def render(data, page, stop):
    """Return a QImage and page count, keeping native objects on this worker."""
    if not data.startswith(b"%PDF-") or len(data) > 16 << 20 or stop.is_set():
        raise ValueError
    with ExitStack() as stack:
        if sys.platform == "win32":
            return _windows(stack, data, page, stop)
        if sys.platform == "darwin":
            return _mac(stack, data, page, stop)
    raise OSError


def _function(library, name, result, *args):
    function = getattr(library, name)
    function.restype, function.argtypes = result, args
    return function


def _windows(stack, data, index, stop):
    # Windows.Data.Pdf accepts IRandomAccessStream. Bridge two private in-memory
    # IStreams, one for the input and one for the system encoder's PNG output.
    rt = c.WinDLL("combase.dll", winmode=0x800)
    core = c.WinDLL("shcore.dll", winmode=0x800)
    shell = c.WinDLL("shlwapi.dll", winmode=0x800)
    hr = c.c_int32

    def check(result):
        if result < 0:
            raise OSError

    def call(obj, slot, *args):
        # Interfaces below use the SDK's IInspectable vtable (six base slots)
        # except IUnknown and IStream. All pointer parameters are pointer-sized.
        address = c.cast(obj, c.POINTER(c.POINTER(_P)))[0][slot]
        types = [type(x) if isinstance(x, (_U, c.c_int64)) else _P for x in args]
        method = c.WINFUNCTYPE(hr, _P, *types)(address)
        check(method(obj, *args))

    def keep(obj):
        if not obj:
            raise OSError
        stack.callback(call, obj, 2)  # IUnknown::Release
        return obj

    def iid(value):
        return (c.c_ubyte * 16).from_buffer_copy(UUID(value).bytes_le)

    def interface(obj, slot, *args):
        result = _P()
        call(obj, slot, *args, c.byref(result))
        return keep(result)

    def stream(payload):
        create = _function(shell, "SHCreateMemStream", _P, c.c_char_p, _U)
        raw = keep(_P(create(payload, len(payload))))
        wrap = _function(core, "CreateRandomAccessStreamOverStream", hr, _P, _U, _P, _P)
        wrapped = _P()
        check(wrap(raw, 0, iid("905a0fe1-bc53-11df-8c49-001e4fc686da"), c.byref(wrapped)))
        return raw, keep(wrapped)

    def activate(name, factory=False):
        string, result = _P(), _P()
        create = _function(rt, "WindowsCreateString", hr, c.c_wchar_p, _U, _P)
        check(create(name, len(name), c.byref(string)))
        stack.callback(_function(rt, "WindowsDeleteString", hr, _P), string)
        if factory:
            get = _function(rt, "RoGetActivationFactory", hr, _P, _P, _P)
            check(get(string, iid("433a0b5f-c007-4788-90f2-08143d922599"), c.byref(result)))
        else:
            check(_function(rt, "RoActivateInstance", hr, _P, _P)(string, c.byref(result)))
        return keep(result)

    def wait(operation):
        info = interface(operation, 0, iid("00000036-0000-0000-c000-000000000046"))
        status = _U()
        deadline = monotonic() + 12
        while True:
            call(info, 7, c.byref(status))  # IAsyncInfo::Status
            if status.value == 1:
                return
            if status.value != 0:
                raise OSError
            if stop.wait(.01) or monotonic() >= deadline:
                call(info, 9)  # Cancel
                raise OSError

    check(_function(rt, "RoInitialize", hr, _U)(1))
    stack.callback(_function(rt, "RoUninitialize", None))
    factory = activate("Windows.Data.Pdf.PdfDocument", True)
    _, source = stream(data)
    load = interface(factory, 8, source)  # LoadFromStreamAsync
    wait(load)
    document = interface(load, 8)  # IAsyncOperation::GetResults
    count = _U()
    call(document, 7, c.byref(count))
    if not 0 <= index < count.value <= 100_000 or stop.is_set():
        raise ValueError
    page = interface(document, 6, _U(index))
    size = (c.c_float * 2)()
    call(page, 10, size)
    width, height = _dimensions(*size)
    options = activate("Windows.Data.Pdf.PdfPageRenderOptions")
    call(options, 9, _U(width))
    call(options, 11, _U(height))
    output, target = stream(b"")
    render_page = interface(page, 7, target, options)
    wait(render_page)
    call(render_page, 8)  # IAsyncAction::GetResults
    length = c.c_uint64()
    call(output, 5, c.c_int64(0), _U(2), c.byref(length))  # IStream::Seek
    if not 0 < length.value <= 24 << 20 or stop.is_set():
        raise ValueError
    call(output, 5, c.c_int64(0), _U(0), None)
    payload, read = c.create_string_buffer(length.value), _U()
    call(output, 3, payload, _U(length.value), c.byref(read))
    if read.value != length.value:
        raise OSError
    buffer = QDataStream(QByteArray(payload.raw))
    reader = QImageReader(buffer.device(), b"png")
    reader.setAutoDetectImageFormat(False)
    if reader.size().isEmpty() or max(reader.size().toTuple()) > _EDGE:
        raise ValueError
    image = reader.read()
    if image.isNull():
        raise OSError
    return image, count.value


class _Rect(c.Structure):
    _fields_ = [(name, _D) for name in ("x", "y", "w", "h")]


class _Transform(c.Structure):
    _fields_ = [(name, _D) for name in ("a", "b", "c", "d", "tx", "ty")]


def _mac(stack, data, index, stop):
    cg = c.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    n = c.c_size_t

    def func(name, result, *args):
        return _function(cg, name, result, *args)

    def keep(obj, release):
        if not obj:
            raise OSError
        stack.callback(func(release, None, _P), obj)
        return obj

    # CGDataProvider borrows data until the stack exits. Core Graphics draws
    # only the requested page, with no PDF actions, links or scripting surface.
    create = func("CGDataProviderCreateWithData", _P, _P, c.c_char_p, n, _P)
    source = keep(create(None, data, len(data), None), "CGDataProviderRelease")
    document = keep(func("CGPDFDocumentCreateWithProvider", _P, _P)(source), "CGPDFDocumentRelease")
    count = func("CGPDFDocumentGetNumberOfPages", n, _P)(document)
    if not 0 <= index < count <= 100_000 or stop.is_set():
        raise ValueError
    page = func("CGPDFDocumentGetPage", _P, _P, n)(document, index + 1)
    if not page:
        raise ValueError
    crop = func("CGPDFPageGetBoxRect", _Rect, _P, c.c_int)(page, 1)
    angle = func("CGPDFPageGetRotationAngle", c.c_int, _P)(page)
    width, height = _dimensions(crop.w, crop.h)
    if angle % 180:
        width, height = height, width
    image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
    if image.isNull():
        raise OSError
    image.fill(0xffffffff)
    pixels = (c.c_ubyte * image.sizeInBytes()).from_buffer(image.bits())
    rgb = keep(func("CGColorSpaceCreateDeviceRGB", _P)(), "CGColorSpaceRelease")
    make = func("CGBitmapContextCreate", _P, _P, n, n, n, n, _P, _U)
    context = keep(make(pixels, width, height, 8, image.bytesPerLine(), rgb, 0x2002), "CGContextRelease")
    transform = func("CGPDFPageGetDrawingTransform", _Transform, _P, c.c_int, _Rect, c.c_int, c.c_bool)
    fit = transform(page, 1, _Rect(0, 0, width, height), 0, True)
    func("CGContextConcatCTM", None, _P, _Transform)(context, fit)
    if stop.is_set():
        raise OSError
    func("CGContextDrawPDFPage", None, _P, _P)(context, page)
    return image, count
