"""Verify Jarvis update manifests with the pinned P-256 release key."""
from __future__ import annotations

from contextlib import ExitStack
import ctypes as ct
import hashlib
import struct
import sys


# Uncompressed SEC1 public point. The manifest cannot supply its own trust key.
PUBLIC_KEY = bytes.fromhex(
    "04341d65180c503df5cd1b0c73a7ea8ef0672342aabf384c57df4fc7d1cc6f80a0"
    "6166866be16216c8aeee61b2d0fcef0285156f2e8adbceb530ab4f4ff23e59b3"
)


def _bind(function, result, *args):
    function.argtypes = args
    function.restype = result
    return function


def _windows(message, signature):
    bcrypt = ct.WinDLL("bcrypt.dll", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
    handle, status, size = ct.c_void_p, ct.c_long, ct.c_ulong
    open_algorithm = _bind(bcrypt.BCryptOpenAlgorithmProvider, status,
                           ct.POINTER(handle), ct.c_wchar_p, ct.c_wchar_p, size)
    close_algorithm = _bind(bcrypt.BCryptCloseAlgorithmProvider, status, handle, size)
    import_key = _bind(bcrypt.BCryptImportKeyPair, status,
                       handle, handle, ct.c_wchar_p, ct.POINTER(handle), ct.c_char_p, size, size)
    destroy_key = _bind(bcrypt.BCryptDestroyKey, status, handle)
    check = _bind(bcrypt.BCryptVerifySignature, status,
                  handle, handle, ct.c_char_p, size, ct.c_char_p, size, size)
    # BCRYPT_ECCKEY_BLOB header followed by two big-endian coordinates.
    blob = struct.pack("<4sI", b"ECS1", 32) + PUBLIC_KEY[1:]
    algorithm, key = handle(), handle()
    with ExitStack() as cleanup:
        if open_algorithm(ct.byref(algorithm), "ECDSA_P256", None, 0) or not algorithm:
            return False
        cleanup.callback(close_algorithm, algorithm, 0)
        if import_key(algorithm, None, "ECCPUBLICBLOB", ct.byref(key), blob, len(blob), 0) or not key:
            return False
        cleanup.callback(destroy_key, key)
        digest = hashlib.sha256(message).digest()
        return check(key, None, digest, len(digest), signature, len(signature), 0) == 0


def _macos(message, signature):
    cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    security = ct.CDLL("/System/Library/Frameworks/Security.framework/Security")
    ref, index = ct.c_void_p, ct.c_long
    release = _bind(cf.CFRelease, None, ref)
    data = _bind(cf.CFDataCreate, ref, ref, ct.c_char_p, index)
    dictionary = _bind(cf.CFDictionaryCreate, ref,
                       ref, ct.POINTER(ref), ct.POINTER(ref), index, ref, ref)
    import_key = _bind(security.SecKeyCreateWithData, ref, ref, ref, ref)
    check = _bind(security.SecKeyVerifySignature, ct.c_bool, ref, ref, ref, ref, ref)

    def constant(name):
        value = ref.in_dll(security, name).value
        if not value:
            raise ValueError(name)
        return value

    def own(value):
        if not value:
            raise ValueError("Invalid Core Foundation object")
        cleanup.callback(release, value)
        return value

    with ExitStack() as cleanup:
        names = (ref * 2)(constant("kSecAttrKeyType"), constant("kSecAttrKeyClass"))
        values = (ref * 2)(constant("kSecAttrKeyTypeECSECPrimeRandom"), constant("kSecAttrKeyClassPublic"))
        attrs = own(dictionary(None, names, values, 2,
                               ct.addressof(ct.c_byte.in_dll(cf, "kCFTypeDictionaryKeyCallBacks")),
                               ct.addressof(ct.c_byte.in_dll(cf, "kCFTypeDictionaryValueCallBacks"))))
        point = own(data(None, PUBLIC_KEY, len(PUBLIC_KEY)))
        key = own(import_key(point, attrs, None))
        algorithm = constant("kSecKeyAlgorithmECDSASignatureMessageRFC4754SHA256")
        body = own(data(None, message, len(message)))
        proof = own(data(None, signature, len(signature)))
        return check(key, algorithm, body, proof, None)


def verify(message: bytes, signature: bytes) -> bool:
    """Verify the exact message bytes and a fixed-width, big-endian r || s signature."""
    if type(message) is not bytes or type(signature) is not bytes or len(signature) != 64:
        return False
    try:
        if len(PUBLIC_KEY) != 65 or PUBLIC_KEY[0] != 4:
            return False
        if sys.platform == "win32":
            return _windows(message, signature)
        if sys.platform == "darwin":
            return _macos(message, signature)
    except Exception:
        # A missing or failing native verifier must never allow installation.
        return False
    return False
