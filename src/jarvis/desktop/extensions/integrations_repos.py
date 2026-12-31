"""One anonymous HTTPS GET to a fixed public repository API, without redirects."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import http.client
import ipaddress
import re
import socket
import ssl
from time import monotonic
from urllib.parse import quote

from .adapters import AdapterError
from .integrations_json import decode


_LIMIT = 128 << 10
_SECRET = re.compile(r"(?i)(?<![A-Za-z0-9])(?:gh[pousr]_|github_pat_|glpat-|xox[baprs]-|sk-|AKIA|ASIA|eyJ)"
                     r"[A-Za-z0-9_-]{8,}|[A-Za-z0-9]{40,}")


def _target(key, repo):
    parts = repo.split("/")
    if (len(repo) <= 256 and not _SECRET.search(repo) and ".." not in repo
            and all(re.fullmatch(r"[A-Za-z0-9._-]{1,100}", s) and not s.endswith(".") for s in parts)):
        if (key == "github" and len(parts) == 2 and len(parts[0]) <= 39
                and re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", parts[0])):
            return "api.github.com", "/repos/" + repo
        if key == "gitlab" and 2 <= len(parts) <= 12 and all(p[0].isalnum() for p in parts):
            return "gitlab.com", "/api/v4/projects/" + quote(repo, safe="")
    raise AdapterError("请只填写公开仓库路径，如 owner/project，不要输入网址或令牌。")


def _remaining(deadline):
    left = deadline - monotonic()
    if left <= 0:
        raise TimeoutError
    return min(3, left)


def _connect(host, context, deadline):
    # Pin a public address for the entire call, with the official name for
    # certificate verification and SNI. Never reuse credentials or a proxy.
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    for family, _, _, _, address in addresses[:16]:
        if family not in (socket.AF_INET, socket.AF_INET6) or address[1] != 443:
            continue
        ip = ipaddress.ip_address(address[0])
        if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local:
            continue
        if isinstance(ip, ipaddress.IPv6Address):
            if family != socket.AF_INET6 or ip not in ipaddress.ip_network("2000::/3") or ip.sixtofour or ip.teredo:
                continue
        elif family != socket.AF_INET:
            continue
        with socket.socket(family, socket.SOCK_STREAM) as raw:
            raw.settimeout(_remaining(deadline))
            try:
                raw.connect((str(ip), 443))
            except OSError:
                continue
            raw.settimeout(_remaining(deadline))
            return context.wrap_socket(raw, server_hostname=host)
    raise OSError


def _body(response, deadline):
    if response.status in (403, 429):
        raise AdapterError("仓库服务限制访问，请稍后重试。")
    if response.status in (401, 404, 451):
        raise AdapterError("未找到可公开访问的仓库。")
    length = response.getheader("Content-Length")
    transfer = response.getheader("Transfer-Encoding")
    if (response.status != 200 or response.getheader("Content-Encoding", "identity").lower() != "identity"
            or transfer is not None and (transfer.lower() != "chunked" or length is not None)
            or length is not None and (not re.fullmatch("[0-9]{1,6}", length) or int(length) > _LIMIT)):
        raise ValueError
    data = bytearray()
    while len(data) <= _LIMIT:
        _remaining(deadline)
        part = response.read1(min(8192, _LIMIT + 1 - len(data)))
        if not part:
            break
        data.extend(part)
    if len(data) > _LIMIT or (length is not None and len(data) != int(length)):
        raise ValueError
    return decode(data)


def _get(host, path):
    deadline = monotonic() + 9
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_default_certs()
    with closing(http.client.HTTPSConnection(host, timeout=3, context=context)) as client:
        client.auto_open = False
        client.sock = _connect(host, context, deadline)
        client.sock.settimeout(_remaining(deadline))
        client.request("GET", path, headers={"User-Agent": "Jarvis", "Accept": "application/json",
                                             "Accept-Encoding": "identity", "Connection": "close"})
        client.sock.settimeout(_remaining(deadline))
        with client.getresponse() as response:
            return _body(response, deadline)


def _summary(key, repo, data):
    if not isinstance(data, dict):
        raise ValueError
    github = key == "github"
    public = data.get("private") is False if github else data.get("visibility") == "public"
    full = data.get("full_name" if github else "path_with_namespace")
    if not public or not isinstance(full, str) or full.casefold() != repo.casefold():
        raise ValueError
    branch = data.get("default_branch")
    if not isinstance(branch, str) or not re.fullmatch(r"[A-Za-z0-9_./-]{1,128}", branch) or _SECRET.search(branch):
        branch = "—"
    result = {"默认分支": branch}
    for field, label in (("stargazers_count" if github else "star_count", "★"),
                         ("forks_count", "Fork"),
                         ("open_issues_count", "Issues + PR" if github else "Issues")):
        number = data.get(field)
        if type(number) is int and 0 <= number < 1 << 63:
            result[label] = number
    updated = data.get("updated_at" if github else "last_activity_at")
    if isinstance(updated, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.+-]{8,24}Z?", updated):
        result["更新时间"] = datetime.fromisoformat(updated.replace("Z", "+00:00")).isoformat(" ")
    if len(result) == 1:
        raise ValueError
    return result


def repository(key, repo):
    host, path = _target(key, repo)
    try:
        return _summary(key, repo, _get(host, path))
    except (OSError, ValueError, OverflowError, RecursionError, http.client.HTTPException):
        raise AdapterError("查询失败，请检查网络和公开仓库路径。") from None
