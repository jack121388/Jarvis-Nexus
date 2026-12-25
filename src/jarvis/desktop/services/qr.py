"""Encode a one-time sign-in code in memory for the native dialog."""

from segno import make_qr


def matrix(text: str) -> tuple[tuple[bool, ...], ...]:
    """Return dark modules. The view adds four white modules on each side."""
    if not isinstance(text, str) or not 0 < len(text) <= 2953:
        raise ValueError("Invalid QR content")
    try:
        data = text.encode("utf-8")
        eci = not text.isascii()
        # The UTF-8 ECI header costs one byte of capacity in a version 40 QR.
        level = "M" if len(data) <= 2331 - int(eci) else "L"
        code = make_qr(data, mode="byte", encoding="utf-8", eci=eci, error=level)
    except ValueError:
        raise ValueError("Invalid QR content") from None
    return tuple(tuple(map(bool, row)) for row in code.matrix)
