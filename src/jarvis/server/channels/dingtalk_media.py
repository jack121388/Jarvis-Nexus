"""DingTalk's Stream callback download, OAPI upload and one-user robot send."""

import json
import re
import secrets
import time
from urllib.parse import urlencode

from . import media
from .media import MAX_MEDIA, field, require
from ...resources.protocol import ResourceError


_API = "api.dingtalk.com"
_TOKEN = "/v1.0/oauth2/accessToken"
_DOWNLOAD = "/v1.0/robot/messageFiles/download"
_SEND = "/v1.0/robot/oToMessages/batchSend"


def incoming(data):
    kind = data["msgtype"]
    item = data.get("content")
    if isinstance(item, str):
        try:
            item = json.loads(item)
        except (ValueError, RecursionError):
            raise ResourceError("invalid") from None
    require(isinstance(item, dict) and kind in ("file", "picture"))
    code = field(item.get("downloadCode") or item.get("pictureDownloadCode"))
    descriptor = dict(image=kind == "picture", code=code)
    if kind == "file":
        descriptor["name"] = media.safe_name(item.get("fileName"))
        if item.get("fileSize") not in (None, ""):
            descriptor["size"] = media.size(item["fileSize"])
    return descriptor


def _allowed(host, path):
    # Only the URL returned directly by the authenticated download endpoint.
    return (host.endswith((".dingtalk.com", ".dingtalkusercontent.com", ".alicdn.com", ".ddstatic.com"))
            or re.fullmatch(r"[a-z0-9-]+\.oss(?:-[a-z0-9-]+)?\.aliyuncs\.com", host))


def _multipart(name, data, mime):
    boundary = "Jarvis" + secrets.token_hex(16)
    header = (f'--{boundary}\r\nContent-Disposition: form-data; name="media"; filename="{name}"\r\n'
              f'Content-Type: {mime}\r\n\r\n')
    return header.encode() + data + f"\r\n--{boundary}--\r\n".encode(), {
        "Content-Type": "multipart/form-data; boundary=" + boundary,
    }


def _success(value):
    return type(value) in (int, str) and value in (0, "0")


class Media:
    def __init__(self, config, stop, generation):
        self.config, self.stop, self.generation = config, stop, generation
        self._token, self._until = None, 0

    def _post(self, path, body, check):
        headers = {"Content-Type": "application/json"}
        if path != _TOKEN:
            headers["x-acs-dingtalk-access-token"] = self._access(check)
        try:
            raw, _ = media.exchange(self.stop, check, _API, path, body=json.dumps(body).encode(),
                                    headers=headers, delivery=path == _SEND)
        except ResourceError as exc:
            if exc.code == "provider_denied":
                self._until = 0
            raise
        result = media.decode(raw, delivery=path == _SEND)
        for key in ("code", "errcode"):
            if key in result:
                require(type(result[key]) in (int, str), "uncertain" if path == _SEND else "provider")
                ambiguous = path == _SEND and result.get("processQueryKey")
                require(_success(result[key]), "uncertain" if ambiguous else "provider")
        return result

    def _access(self, check):
        if time.monotonic() >= self._until:
            result = self._post(_TOKEN, dict(appKey=self.config["clientId"], appSecret=self.config["clientSecret"]),
                                check)
            self._token = field(result.get("accessToken"))
            ttl = result.get("expireIn")
            self._until = time.monotonic() + min(ttl - 60, 6900) if type(ttl) is int and ttl > 60 else 0
        return self._token

    def fetch(self, source, check):
        info = self._post(_DOWNLOAD, dict(robotCode=self.config["clientId"], downloadCode=field(source["code"])),
                          check)
        host, path = media.cdn_address(info.get("downloadUrl"), _allowed)
        raw, _ = media.exchange(self.stop, check, host, path, limit=MAX_MEDIA)
        return raw

    def send(self, hook, peer, recipient, name, data, check):
        from .gateway import identity

        require(check(), "cancelled")
        # This exact callback's sender must hash back to the immutable binding.
        require(isinstance(recipient, list) and len(recipient) == 3
                and all(isinstance(v, str) and v.isprintable() and 0 < len(v) <= 512 for v in recipient)
                and identity(self.generation, *recipient) == peer, "denied")
        name = media.safe_name(name)
        media.size(len(data))
        ext = media.image_extension(data)
        picture = ext in ("png", "jpg", "gif") and len(data) <= 1024 * 1024
        kind = "image" if picture else "file"
        mime = ("image/" + ("jpeg" if ext == "jpg" else ext)) if picture else "application/octet-stream"
        payload, headers = _multipart(name, data, mime)
        path = "/media/upload?" + urlencode(dict(access_token=self._access(check), type=kind))
        try:
            response, _ = media.exchange(self.stop, check, "oapi.dingtalk.com", path, body=payload, headers=headers)
        except ResourceError as exc:
            if exc.code == "provider_denied":
                self._until = 0
            raise
        upload = media.decode(response)
        if not _success(upload.get("errcode")):
            self._until = 0
            raise ResourceError("provider")
        mid = field(upload.get("media_id"), 2048)
        if picture:
            key, params = "sampleImageMsg", {"photoURL": mid}
        else:
            extension = name.rpartition(".")[2].lower() if "." in name else "file"
            key, params = "sampleFile", dict(mediaId=mid, fileName=name, fileType=extension)
        request = dict(robotCode=self.config["clientId"], userIds=[recipient[1]], msgKey=key,
                       msgParam=json.dumps(params, ensure_ascii=False, separators=(",", ":")))
        result = self._post(_SEND, request, check)
        for field_name in ("invalidStaffIdList", "flowControlledStaffIdList"):
            failed = result.get(field_name)
            if failed is not None:
                # This request has exactly one recipient. A malformed list or
                # a failure for someone else confirms neither outcome.
                require(isinstance(failed, list) and all(v == recipient[1] for v in failed), "uncertain")
                require(not failed, "provider")
        require(isinstance(result.get("processQueryKey"), str) and result["processQueryKey"].strip(), "uncertain")
