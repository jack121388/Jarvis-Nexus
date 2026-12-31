"""Poll public branch heads and connect to fixed GitHub hosts without redirects or credentials."""
from __future__ import annotations

from collections import deque
from contextlib import closing
import http.client
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
from urllib.parse import quote


_HOST = "api.github.com"
_ARCHIVES = "codeload.github.com"
_LIMIT = 128 * 1024
_ERROR = "请使用有效的公开 GitHub 仓库和分支名称"
_OWNER = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}")
_BRANCH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_CREDENTIAL = re.compile(r"(?i)(?<![A-Za-z0-9])(?:gh[pousr]_|github_pat_|xox[baprs]-|sk-)[A-Za-z0-9_-]{8,}")
_BUDGET = deque()
_LOCK = threading.Lock()


class Unavailable(Exception):
    def __init__(self, code="trigger_unavailable", delay=600):
        super().__init__(code)
        self.code, self.delay = code, delay


def validate(item):
    repo, branch = item.get("repo"), item.get("branch", "")
    if type(repo) is not str or len(repo) > 140 or type(branch) is not str or len(branch) > 128:
        raise ValueError(_ERROR)
    owner, _, name = repo.partition("/")
    if (len(owner) > 39 or not _OWNER.fullmatch(owner) or not _NAME.fullmatch(name)
            or name in (".", "..") or _CREDENTIAL.search(repo) or _CREDENTIAL.search(branch)
            or ".." in branch or branch.startswith("refs/")
            or branch and any(not _BRANCH.fullmatch(part) or part.endswith((".lock", "."))
                              for part in branch.split("/"))):
        raise ValueError(_ERROR)
    return {"kind": "github", "repo": repo, "branch": branch}


def _reserve():
    # Limit anonymous requests across workflows, including retries after failures.
    now = time.monotonic()
    with _LOCK:
        while _BUDGET and _BUDGET[0] <= now - 3600:
            _BUDGET.popleft()
        if len(_BUDGET) >= 54:
            raise Unavailable("trigger_rate_limit", max(60, 3601 - int(now - _BUDGET[0])))
        _BUDGET.append(now)


def _check(allowed, deadline):
    if not allowed():
        raise Unavailable("trigger_denied")
    left = deadline - time.monotonic()
    if left <= 0:
        raise Unavailable()
    return min(4.0, left)


def _addresses(host=_HOST):
    # Connect to a checked numeric address. Do not resolve the host a second time.
    if host not in (_HOST, _ARCHIVES):
        raise Unavailable("trigger_denied")
    answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    for family, _, _, _, address in answers[:16]:
        if family not in (socket.AF_INET, socket.AF_INET6) or address[1] != 443:
            continue
        ip = ipaddress.ip_address(address[0])
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback
                or ip.is_unspecified or ip.is_link_local or ip.is_private):
            continue
        if isinstance(ip, ipaddress.IPv6Address):
            if (ip not in ipaddress.ip_network("2000::/3") or ip.sixtofour or ip.teredo
                    or family != socket.AF_INET6):
                continue
        elif family != socket.AF_INET:
            continue
        yield family, (str(ip), 443)


def _connect(context, allowed, deadline, *, archives=False):
    _check(allowed, deadline)
    host = _ARCHIVES if archives else _HOST
    for family, address in (_addresses(host) if archives else _addresses()):
        with socket.socket(family, socket.SOCK_STREAM) as raw:
            raw.settimeout(_check(allowed, deadline))
            try:
                raw.connect(address)
            except OSError:
                continue
            raw.settimeout(_check(allowed, deadline))
            # Hostname verification and SNI use only the fixed official hostname.
            return context.wrap_socket(raw, server_hostname=host)
    raise Unavailable()


def _payload(response, allowed, deadline):
    if response.status in (403, 429):
        retry = response.getheader("Retry-After", "")
        seconds = int(retry) if re.fullmatch("[0-9]{1,6}", retry) else 1800
        raise Unavailable("trigger_rate_limit", min(3600, max(600, seconds)))
    if response.status in (401, 404, 451):
        raise Unavailable("trigger_denied")
    if response.status != 200 or response.getheader("Content-Encoding", "identity").lower() != "identity":
        raise Unavailable()
    length = response.getheader("Content-Length")
    if length is not None and (not re.fullmatch("[0-9]{1,6}", length) or int(length) > _LIMIT):
        raise Unavailable()
    raw = bytearray()
    while len(raw) <= _LIMIT:
        _check(allowed, deadline)
        block = response.read1(min(8192, _LIMIT + 1 - len(raw)))
        if not block:
            break
        raw.extend(block)
    if len(raw) > _LIMIT or (length is not None and int(length) != len(raw)):
        raise Unavailable()
    commits = json.loads(raw.decode("utf-8"))
    if type(commits) is not list or len(commits) != 1 or type(commits[0]) is not dict:
        raise Unavailable()
    sha = commits[0].get("sha")
    if type(sha) is not str or not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", sha):
        raise Unavailable()
    return sha


def head(item, allowed):
    """Return a commit ID only. The caller owns all durable state and retry scheduling."""
    value = validate(item)
    path = "/repos/" + value["repo"] + "/commits?per_page=1"
    if value["branch"]:
        path += "&sha=" + quote(value["branch"], safe="")
    deadline = time.monotonic() + 10
    _check(allowed, deadline)
    _reserve()
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_default_certs()
        with closing(http.client.HTTPSConnection(_HOST, timeout=4, context=context)) as client:
            client.auto_open = False
            client.sock = _connect(context, allowed, deadline)
            client.sock.settimeout(_check(allowed, deadline))
            client.request("GET", path, headers={"Accept": "application/vnd.github+json",
                                                "Accept-Encoding": "identity",
                                                "User-Agent": "Jarvis-Workflow",
                                                "Connection": "close"})
            client.sock.settimeout(_check(allowed, deadline))
            with client.getresponse() as reply:
                result = _payload(reply, allowed, deadline)
            _check(allowed, deadline)
            return result
    except (OSError, ValueError, OverflowError, RecursionError, http.client.HTTPException):
        raise Unavailable() from None
