"""Authorize one DingTalk organization and create its Jarvis robot on Linux."""

import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import platform
import re
import selectors
import shutil
import signal
import subprocess
import tarfile
import tempfile
import time
from urllib.parse import parse_qsl, unquote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener


_BINS = {
    "x86_64": ("amd64", 21000888, "6234addaf2f46f077b3e7b1f25ec488cc0de6efa440164c72d4133b9353ec325"),
    "aarch64": ("arm64", 19656199, "246735f0301f440e7f0539ec37f5a36da8d552a96a51bf340abf779b035b4874"),
}
_SOURCES = (
    "https://gitee.com/dingtalk-real-ai/dingtalk-workspace-cli",
    "https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli",
)
_SUBMIT = ["dev", "app", "robot", "submit", "--name", "Jarvis", "--robot-name", "Jarvis",
           "--desc", "Jarvis 个人工作助手"]


class Error(Exception):
    def __init__(self, kind):
        self.kind = kind
        super().__init__(kind)


class _ReleaseRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urlsplit(newurl)
        if url.scheme != "https" or url.netloc not in (
                "gitee.com", "foruda.gitee.com", "github.com", "release-assets.githubusercontent.com",
                "objects.githubusercontent.com"):
            raise ValueError
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _install(home, stop):
    try:
        from websocket import ABNF, WebSocketTimeoutException, create_connection
    except ImportError:
        raise Error("missing_dependency") from None
    spec = _BINS.get(platform.machine())
    if not spec:
        raise Error("missing_dependency")
    arch, size, digest = spec
    path = "/releases/download/v1.0.73/dws-linux-" + arch + ".tar.gz"
    opener = build_opener(ProxyHandler({}), _ReleaseRedirect())
    # Verify the whole official archive before opening it. Only the executable
    # is needed. No installer, skills, or changes to the user's DWS profile.
    with tempfile.NamedTemporaryFile(dir=home) as package:
        for source in _SOURCES:
            if stop.is_set():
                raise Error("cancelled")
            try:
                package.seek(0)
                package.truncate()
                check = hashlib.sha256()
                deadline = time.monotonic() + 50
                with opener.open(source + path, timeout=9) as response:
                    while True:
                        if stop.is_set():
                            raise Error("cancelled")
                        if time.monotonic() >= deadline or package.tell() > size:
                            raise ValueError
                        chunk = response.read1(128 * 1024)
                        if not chunk:
                            break
                        check.update(chunk)
                        package.write(chunk)
                if package.tell() == size and check.hexdigest() == digest:
                    break
            except (OSError, HTTPException, ValueError):
                continue
        else:
            raise Error("offline")
        package.seek(0)
        binary = home / "dws"
        with tarfile.open(fileobj=package, mode="r:gz") as archive:
            entry, = [m for m in archive if m.name in ("./dws", "dws") and m.isfile()]
            if not 0 < entry.size < 100_000_000:
                raise Error("missing_dependency")
            with archive.extractfile(entry) as source, binary.open("xb") as target:
                shutil.copyfileobj(source, target)
        binary.chmod(0o700)
        return binary


def _command(home, args, stop, on_line=None):
    if stop.is_set():
        raise Error("cancelled")
    env = dict(PATH="/usr/bin:/bin", HOME=str(home), TMPDIR=str(home), LANG="C.UTF-8", DWS_LANG="zh",
               DWS_CONFIG_DIR=str(home / ".dws"), DWS_NO_UPDATE_CHECK="1", DWS_NO_SKILLS="1",
               DWS_DISABLE_KEYCHAIN="1", DWS_NO_TELEMETRY="1", DO_NOT_TRACK="1", NO_COLOR="1")
    deadline = time.monotonic() + (600 if on_line else 50)
    cmd = [str(home / "dws"), *args, "--format", "json"]
    with subprocess.Popen(cmd, cwd=home, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True) as child, selectors.DefaultSelector() as sel:
        buffers = [bytearray(), bytearray()]
        try:
            sel.register(child.stdout, selectors.EVENT_READ, 0)
            sel.register(child.stderr, selectors.EVENT_READ, 1)
            while sel.get_map() or child.poll() is None:
                if stop.is_set():
                    raise Error("cancelled")
                if time.monotonic() >= deadline:
                    raise Error("timeout")
                for key, _ in sel.select(.2):
                    chunk = os.read(key.fd, 8192)
                    if not chunk:
                        sel.unregister(key.fd)
                        continue
                    buf = buffers[key.data]
                    buf.extend(chunk)
                    if len(buf) > 1024 * 1024:
                        raise Error("failed")
                    if on_line and key.data == 1:
                        while b"\n" in buf:
                            line, _, rest = buf.partition(b"\n")
                            buf[:] = rest
                            on_line(line.decode("utf-8", "replace").strip())
            return child.returncode, bytes(buffers[0]), bytes(buffers[1])
        finally:
            if child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def _unique(pairs):
    value = dict(pairs)
    if len(pairs) != len(value):
        raise ValueError
    return value


def _trusted(url):
    if not isinstance(url, str) or not re.fullmatch(r"[!-~]{1,8192}", url) or "\\" in url:
        return False
    parsed = urlsplit(url)
    return parsed.scheme == "https" and bool(re.fullmatch(r"(?:[a-zA-Z0-9-]+\.)*dingtalk\.com", parsed.netloc))


def _login(home, show, stop):
    # Device flow prints the code, then a complete verification URL and a
    # shorter manual URL, each on its own line. Only relay the first URL.
    code = ""
    issued = False

    def receive(line):
        nonlocal code, issued
        line = re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
        match = re.fullmatch(r"授权码[:：]\s*([A-Za-z0-9-]{4,64})", line)
        if match:
            code = match[1]
        elif code and _trusted(line):
            show("login", url=line, code=code)
            issued, code = True, ""

    status, _, _ = _command(home, ["auth", "login", "--device", "--no-browser"], stop, receive)
    if not issued:
        raise Error("offline")
    if status:
        raise Error("denied")
    return _identity(home, stop)


def _identity(home, stop):
    status, out, _ = _command(home, ["auth", "status", "--readonly"], stop)
    if status:
        raise Error("denied")
    profile = json.loads(out, object_pairs_hook=_unique)
    if not isinstance(profile, dict) or profile.get("authenticated") is not True or profile.get("token_valid") is not True:
        raise Error("denied")
    corp, user = profile.get("corp_id"), profile.get("user_id")
    if not all(isinstance(v, str) and re.fullmatch(r"[!-~]{1,256}", v) for v in (corp, user)):
        raise Error("denied")
    name = profile.get("corp_name")
    label = "".join(c for c in name if c.isprintable()).strip() if isinstance(name, str) else ""
    return corp, user, (label or corp)[:72]


def _permission(stderr):
    # A permission challenge may be retried only when DWS rejected the command
    # before starting the operation. Never look for links in arbitrary errors.
    frame = json.loads(stderr, object_pairs_hook=_unique)
    codes = {"PAT_NO_PERMISSION", "PAT_LOW_RISK_NO_PERMISSION", "PAT_MEDIUM_RISK_NO_PERMISSION",
             "PAT_HIGH_RISK_NO_PERMISSION", "PAT_SCOPE_AUTH_REQUIRED"}
    if (not isinstance(frame, dict) or set(frame) != {"success", "code", "data"}
            or frame["success"] is not False or frame["code"] not in codes):
        raise ValueError
    data = frame["data"]
    if (not isinstance(data, dict) or data.get("retryable", True) is not True
            or any(data.get(k, False) is not False for k in
                   ("openBrowser", "executionStarted", "execution_started", "unknown", "submitted", "success"))
            or data.keys() & {"taskId", "unifiedAppId", "operation", "result", "outcome", "checkpoint",
                              "knownSideEffects", "hostControl"}):
        raise ValueError
    url, = [data[k] for k in ("uri", "authUrl", "authorizationUrl") if k in data]
    if not _trusted(url):
        raise ValueError
    parsed = urlsplit(url)
    query = _unique(parse_qsl(parsed.query, strict_parsing=True, keep_blank_values=True,
                              max_num_fields=2)) if parsed.query else {}
    if parsed.netloc != "open-dev.dingtalk.com" or parsed.path != "/fe/old" or query.keys() - {"hash"}:
        raise ValueError
    route = unquote(parsed.fragment) if parsed.fragment.lower().startswith("%2f") else parsed.fragment
    if (not route.startswith("/personalAuthorization?") or
            unquote(query.get("hash", route)).removeprefix("#") != unquote(route)):
        raise ValueError
    fields = _unique(parse_qsl(route.split("?", 1)[1], strict_parsing=True, keep_blank_values=True,
                               max_num_fields=24))
    if (any(not fields.get(k) or data.get(k, fields[k]) != fields[k] for k in ("flowId", "userCode"))
            or any(re.search("redirect|url|callback|return|target|next|goto|jump", k, re.I)
                   or not re.fullmatch(r"[a-zA-Z0-9_]{1,64}", k)
                   or not re.fullmatch(r"[a-zA-Z0-9_.~+=:/-]{0,1024}", value) or "://" in value
                   for k, value in fields.items())):
        raise ValueError
    return url


def _app(home, args, who, ask, show, stop):
    for attempt in range(2):
        code, out, err = _command(home, ["dev", "app", *args], stop)
        if not code:
            return _result(out)
        if code != 4 or out.strip():
            raise Error("uncertain")
        url = _permission(err)
        if attempt:
            raise Error("denied")
        if not ask("permission", url=url):
            raise Error("cancelled")
        if who != _identity(home, stop):
            raise Error("denied")
        show("creating")


def _field(frames, *aliases):
    values = {item[k] for item in frames for k in aliases if item.get(k) not in ("", None)}
    if not values:
        return ""
    value, = values
    if type(value) is int and aliases[0] in ("taskId", "unifiedAppId"):
        value = str(value)
    if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_+/=.:~-]{1,1024}", value)
            or re.search(r"masked|redacted|placeholder|hidden|x{5,}|\.{2,}|^(?:null|undefined|none)$", value, re.I)):
        raise ValueError
    return value


def _result(raw):
    payload = json.loads(raw, object_pairs_hook=_unique)
    frames = []
    for _ in range(8):
        if isinstance(payload, str):
            payload = json.loads(payload, object_pairs_hook=_unique)
        if (not isinstance(payload, dict) or payload.get("dry_run") or payload.get("dryRun")
                or payload.get("error") or payload.get("success", True) is not True
                or payload.get("ok", True) is not True or payload.get("outcome", "") not in ("success", "pending", "")):
            raise ValueError
        frames.append(payload)
        nested = [payload[k] for k in ("data", "content", "result", "credentials")
                  if isinstance(payload.get(k), (list, dict)) or
                  isinstance(payload.get(k), str) and payload[k].lstrip().startswith("{")]
        if not nested:
            break
        payload, = nested
    else:
        raise ValueError
    task, app = _field(frames, "taskId"), _field(frames, "unifiedAppId")
    state = _field(frames, "status", "taskStatus").upper()
    if state in ("WAITING", "PROCESSING", "PENDING", "RUNNING") or any(
            item.get("outcome") == "pending" for item in frames):
        return task, "", "", ""
    if state in ("AUDIT", "UNDER_REVIEW", "PENDING_APPROVAL", "WAITING_FOR_APPROVAL", "APPROVAL_REQUIRED"):
        # Private testing can be available while the organization reviews publication.
        if not any(f.get("localConnectReady") is True or
                   isinstance(f.get("lifecycle"), dict) and f["lifecycle"].get("localConnectReady") is True
                   for f in frames):
            raise Error("approval")
    elif state not in ("", "SUCCESS"):
        raise Error("failed" if state in ("FAILED", "FAIL", "REJECTED", "DENIED") else "uncertain")
    client = _field([payload], "clientId", "clientID", "appKey")
    secret = _field([payload], "clientSecret", "appSecret")
    if client and secret:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{4,255}", client) or len(secret) < 12:
            raise ValueError
        return task, app, client, secret
    return task, app if state == "SUCCESS" else "", "", ""


def _create(home, show, ask, stop, who):
    request, task, application = _SUBMIT[2:] + ["--yes"], "", ""
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        current, app, client, secret = _app(home, request, who, ask, show, stop)
        if (task and current and current != task) or (application and app and application != app):
            raise Error("uncertain")
        if client and secret:
            return client, secret, who[0]
        if application:
            raise Error("uncertain")
        if app:
            application = app
            request = ["credentials", "get", "--unified-app-id", application]
            continue
        task = current or task
        if not task:
            raise Error("uncertain")
        request = ["robot", "result", "--task-id", task]
        if stop.wait(2):
            raise Error("cancelled")
    raise Error("uncertain")


def run(show, ask, stop):
    """The caller exclusively owns the enrollment and persists the returned credentials."""
    creating = False
    try:
        with tempfile.TemporaryDirectory(prefix=".jarvis-dingtalk-", dir=Path.home()) as work:
            home = Path(work)
            _install(home, stop)
            who = _login(home, show, stop)
            if _command(home, ["pat", "browser-policy", "--enabled=false"], stop)[0]:
                raise Error("denied")
            if _command(home, [*_SUBMIT, "--dry-run"], stop)[0]:
                raise Error("failed")
            if not ask("confirm", organization=who[2]):
                raise Error("cancelled")
            if who != _identity(home, stop):
                raise Error("denied")
            show("creating")
            creating = True
            return _create(home, show, ask, stop, who)
    except Error as exc:
        if creating and exc.kind in ("offline", "timeout"):
            raise Error("uncertain") from None
        raise
    except Exception:
        # Do not pass DWS diagnostics, authorization links, or response bodies into logs.
        raise Error("uncertain" if creating else "failed") from None
