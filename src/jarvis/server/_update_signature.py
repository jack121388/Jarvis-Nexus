"""Verify the same pinned release signature as the desktop, on Linux."""
from __future__ import annotations

import tempfile

from . import enrollment


# Uncompressed SEC1 point, kept in sync with desktop/services/release_signature.py.
# The server is installed independently and cannot import the desktop client.
PUBLIC_KEY = bytes.fromhex(
    "04341d65180c503df5cd1b0c73a7ea8ef0672342aabf384c57df4fc7d1cc6f80a0"
    "6166866be16216c8aeee61b2d0fcef0285156f2e8adbceb530ab4f4ff23e59b3"
)
_P256_SPKI = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d030107034200")


def _integer(raw):
    # ASN.1 INTEGER is signed. OpenSSL expects DER, the wire format is r || s.
    value = raw.lstrip(b"\0") or b"\0"
    if value[0] & 128:
        value = b"\0" + value
    return bytes((2, len(value))) + value


def verify(payload, signature):
    if len(signature) != 64:
        return False
    numbers = _integer(signature[:32]) + _integer(signature[32:])
    with tempfile.TemporaryFile() as key, tempfile.TemporaryFile() as proof:
        key.write(_P256_SPKI + PUBLIC_KEY)
        proof.write(bytes((48, len(numbers))) + numbers)
        key.seek(0)
        proof.seek(0)
        try:
            result = enrollment._openssl(
                "dgst", "-sha256", "-keyform", "DER", "-verify", enrollment._path(key.fileno()),
                "-signature", enrollment._path(proof.fileno()), data=payload, files=(key.fileno(), proof.fileno()),
            )
        except RuntimeError:
            return False
        return result.strip() == b"Verified OK"
