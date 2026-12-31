"""Weixin iLink image and file items, using Tencent's native CDN protocol."""

import base64
import ctypes as ct
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import re
import secrets
from urllib.parse import urlencode

from . import ReplySender, ilink, media
from .media import MAX_MEDIA, field, require
from ...resources.protocol import ResourceError


_CDN = "novac2c.cdn.weixin.qq.com"


@lru_cache(maxsize=1)
def _evp():
    # Resolve the OpenSSL library used by this Python installation. Do not
    # execute a shell or put per-file keys in an argument or temporary file.
    import _ssl
    binary = Path(_ssl.__file__)
    if os.name == "nt":
        binary = binary.with_name("libcrypto-3.dll")
    lib = ct.CDLL(str(binary))
    pointer, number = ct.c_void_p, ct.c_int
    for name, result, args in (
        ("EVP_CIPHER_CTX_new", pointer, []), ("EVP_CIPHER_CTX_free", None, [pointer]),
        ("EVP_aes_128_ecb", pointer, []),
        ("EVP_CipherInit_ex", number, [pointer, pointer, pointer, ct.c_char_p, pointer, number]),
        ("EVP_CipherUpdate", number, [pointer, pointer, ct.POINTER(number), ct.c_char_p, number]),
        ("EVP_CipherFinal_ex", number, [pointer, pointer, ct.POINTER(number)]),
        ("ERR_clear_error", None, []),
    ):
        api = getattr(lib, name)
        api.restype, api.argtypes = result, args
    return lib


def _crypt(payload, key, *, encrypt):
    """AES-128-ECB with PKCS#7 padding as required by the iLink media wire format."""
    require(isinstance(key, bytes) and len(key) == 16 and isinstance(payload, bytes)
            and len(payload) <= MAX_MEDIA + 16, "provider")
    if not encrypt:
        require(payload and not len(payload) % 16, "checksum")
    try:
        lib = _evp()
    except (ImportError, AttributeError, OSError):
        raise ResourceError("media_crypto") from None
    ctx = lib.EVP_CIPHER_CTX_new()
    require(ctx, "media_crypto")
    try:
        cipher = lib.EVP_aes_128_ecb()
        require(cipher and lib.EVP_CipherInit_ex(ctx, cipher, None, key, None, int(encrypt)) == 1,
                "media_crypto")
        buf = ct.create_string_buffer(len(payload) + 32)
        length, tail = ct.c_int(), ct.c_int()
        require(lib.EVP_CipherUpdate(ctx, buf, ct.byref(length), payload, len(payload)) == 1,
                "media_crypto")
        require(lib.EVP_CipherFinal_ex(ctx, ct.byref(buf, length.value), ct.byref(tail)) == 1,
                "checksum")
        return buf[:length.value + tail.value]
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)
        lib.ERR_clear_error()


def _key(item, source):
    if item.get("aeskey"):
        value = field(item["aeskey"], 32)
    elif source.get("aes_key"):
        try:
            raw = base64.b64decode(field(source["aes_key"], 64), validate=True)
            if len(raw) == 16:
                return raw.hex()
            value = raw.decode("ascii")
        except ValueError:
            raise ResourceError("provider") from None
    else:
        return ""
    require(re.fullmatch("[0-9a-fA-F]{32}", value), "provider")
    return value


def _url(full, parameter, operation, filekey=""):
    path = "/c2c/" + operation
    if full:
        return media.cdn_address(full, lambda host, route: host == _CDN and route == path)
    args = {"encrypted_query_param": field(parameter)}
    if filekey:
        args["filekey"] = filekey
    return _CDN, path + "?" + urlencode(args)


def incoming(item):
    image = item["type"] == 2
    tag = "image_item" if image else "file_item"
    payload = item.get(tag)
    require(isinstance(payload, dict) and not any(k.endswith("_item") and k != tag for k in item))
    source = payload.get("media")
    require(isinstance(source, dict))
    key = _key(payload, source)
    require(image or key, "provider")
    url = _url(source.get("full_url"), source.get("encrypt_query_param"), "download")
    descriptor = dict(image=image, url="https://" + url[0] + url[1], key=key)
    if not image:
        descriptor["name"] = media.safe_name(payload.get("file_name"))
        if payload.get("len") not in (None, ""):
            descriptor["size"] = media.size(payload["len"])
        if payload.get("md5"):
            md5 = field(payload["md5"], 32)
            require(re.fullmatch("[0-9a-fA-F]{32}", md5), "provider")
            descriptor["md5"] = md5.lower()
    return descriptor


class Media:
    def __init__(self, config, stop, expired):
        self.config, self.stop, self.expired = config, stop, expired

    def fetch(self, source, check):
        host, path = _url(source["url"], None, "download")
        raw, _ = media.exchange(self.stop, check, host, path, limit=MAX_MEDIA + 16)
        if source["key"]:
            raw = _crypt(raw, bytes.fromhex(source["key"]), encrypt=False)
        media.size(len(raw))
        if "md5" in source:
            require(hashlib.md5(raw, usedforsecurity=False).hexdigest() == source["md5"], "checksum")
        return raw

    def send(self, hook, peer, recipient, name, data, check):
        from .gateway import identity

        require(check(), "cancelled")
        require(identity("weixin", self.config["ilink_bot_id"], self.config["ilink_user_id"],
                         self.config["paired_at"]) == peer, "denied")
        field(hook)
        media.size(len(data))
        name = media.safe_name(name)
        image = media.image_extension(data) in ("jpg", "png", "gif", "webp")
        owner = field(self.config["ilink_user_id"], 512)
        key, filekey = secrets.token_bytes(16), secrets.token_hex(16)
        encrypted = _crypt(data, key, encrypt=True)
        params = dict(filekey=filekey, media_type=1 if image else 3, to_user_id=owner,
                      rawsize=len(data), rawfilemd5=hashlib.md5(data, usedforsecurity=False).hexdigest(),
                      filesize=len(encrypted), no_need_thumb=True, aeskey=key.hex())
        require(check(), "cancelled")
        sending = False
        try:
            info = ilink._request(self.config["baseurl"], "getuploadurl", params,
                                  token=self.config["bot_token"])
            host, path = _url(info.get("upload_full_url"), info.get("upload_param"), "upload", filekey)
            _, code = media.exchange(self.stop, check, host, path, body=encrypted,
                                     headers={"Content-Type": "application/octet-stream"})
            # The wire representation is base64 of ASCII hex, not of the key bytes.
            ref = dict(encrypt_query_param=field(code), encrypt_type=1,
                       aes_key=base64.b64encode(key.hex().encode()).decode("ascii"))
            if image:
                item = dict(type=2, image_item=dict(media=ref, mid_size=len(encrypted)))
            else:
                item = dict(type=4, file_item=dict(media=ref, file_name=name, len=str(len(data))))
            sending = True
            result = ilink.send_item(self.config, hook, item, ReplySender(self.stop, check))
            require(result is not None, "provider")
            require(ilink.accepted(result), "uncertain")
        except ilink.Error as exc:
            if exc.kind == "auth_error":
                self.expired()
                raise ResourceError("provider_denied") from None
            ambiguous = sending and exc.kind in ("offline", "protocol")
            raise ResourceError("uncertain" if ambiguous else "provider") from None
