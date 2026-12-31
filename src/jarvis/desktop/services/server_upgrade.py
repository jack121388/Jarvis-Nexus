"""Explicit in-place upgrades of a connected wizard-managed Jarvis server.

Only public identity metadata crosses SSH. The private keys and API token
stay on the desktop. One SSH session carries both upload and activation.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
import hashlib
import http.client
import io
import json
from pathlib import Path
import re
import ssl
import tarfile
import tempfile
import threading
from time import monotonic, sleep
from urllib.parse import urlsplit

from .. import VERSION as BUNDLED_VERSION
from ..i18n import labels, tr
from . import credentials, provision, release


MIN_SERVER_VERSION = "2.4.0"
_PHASES = labels({
    "package": "正在核对桌面端内置的服务器更新包…",
    "identity": "正在核对当前连接、设备登记和服务器版本…",
    "ssh": "正在验证 SSH 服务器身份…",
    "upload": "正在传输服务器更新包…",
    "check": "正在检查现有安装、服务和运行中的任务…",
    "stage": "正在校验并准备新版服务器…",
    "confirm": "正在复核服务器身份和其他设备的连接状态…",
    "commit": "正在切换服务器版本，请等待服务恢复…",
    "restart": "正在重启 Jarvis 服务…",
    "verify": "正在验证新版服务…",
    "rollback": "新版服务未通过检查，正在恢复原版本…",
    "health": "正在通过原连接地址核对服务和运行版本…",
})
_ERRORS = labels({
    "consent": "请在设置中确认本次服务器升级。",
    "target": "请使用当前服务器的地址和安装时的普通 SSH 用户。",
    "identity": "连接或设备登记已变化，请重新连接服务器后再确认升级。",
    "health": "无法核对服务器身份和运行版本，请检查连接后重试。",
    "peer": "请退出另一台电脑上的 Jarvis，等待 45 秒后重试。",
    "package": "服务器更新包校验失败，请重新安装最新桌面端。",
    "existing": "仅支持升级由 Jarvis 部署向导安装且未自行修改的用户服务。",
    "notice": "无法确认移动通知是否已发送完毕，升级已停止。请检查微信和钉钉的发送状态，勿重复发送。",
    "queue_check": "无法检查服务器上的本地套接字队列，已停止升级。请让管理员检查内核的 CONFIG_UNIX_DIAG 支持和访问权限。",
    "busy": "服务器正在使用中，请等待任务和传输结束，并断开远程桌面后重试。",
    "power": "服务器有电源或定时唤醒计划，升级已暂缓。请等计划执行完毕，或由发起人取消后重试。",
    "version": "服务器版本已变化或不支持本次升级，请刷新版本后再确认。",
    "current": "服务器版本已是最新或高于内置版本，无需升级。",
    "space": "服务器可用空间不足，请释放磁盘空间后重试。",
    "service": "服务器未通过运行检查，请核对 Jarvis 用户服务状态。",
    "invalid": "无法验证升级请求，请核对服务器连接和安装文件。",
    "interrupted": "升级确认前连接中断，未切换服务器版本。",
    "rollback": "新版服务未通过检查，已确认原版本恢复运行。",
    "recovery": "无法确认原版本已恢复，请检查 Jarvis 服务状态后再操作。",
    "uncertain": "未能确认升级结果，请先检查服务状态和实际版本，避免重复升级。",
})
_SSH_PIN = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")
_BUILD = re.compile("[a-f0-9]{24}")
_HASH = re.compile("[a-f0-9]{64}")
_LOCK = threading.Lock()


@dataclass(frozen=True)
class ServerUpgradeRequest:
    base: str
    current: str
    target: str
    key_file: str = field(default="", repr=False)
    trusted: str = ""
    authorized: bool = False
    scope: str = field(default="", repr=False)


@dataclass(frozen=True)
class ServerUpgradeProgress:
    phase: str
    message: str
    cancellable: bool


@dataclass(frozen=True)
class ServerUpgradeResult:
    state: str
    message: str
    fingerprint: str = ""
    version: str = ""


@dataclass(frozen=True)
class _State:
    version: str
    build: str
    address: str
    power_busy: bool = field(default=False, compare=False)


class _Failure(Exception):
    """Fixed error codes only. Never render network input or exception text."""


def _require(condition, code="invalid"):
    if not condition:
        raise _Failure(code)


def _unique(items):
    result = dict(items)
    _require(len(result) == len(items))
    return result


def target_error(value: str) -> str:
    """An upgrade must name the original non-root account explicitly."""
    if not isinstance(value, str) or provision.target_error(value):
        return _ERRORS["target"]
    user, sep, _ = value.strip().partition("@")
    return "" if sep and user.lower() != "root" else _ERRORS["target"]


def _identity(request):
    # Match Gate._scope against the live session's non-authorizing binding.
    # A fresh pairing at the same URL must invalidate an earlier confirmation.
    try:
        record = credentials.load(request.base)
        cert = ssl.PEM_cert_to_DER_cert(record["cert"])
        pin = hashlib.sha256(cert).hexdigest()
        server, device, install = record["server"], record["id"], record["install"]
        fields = ["Jarvis Desktop 2", server, device, install, pin]
        scope = hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()
        _require(device == credentials.role() and device in ("mac", "windows")
                 and _HASH.fullmatch(server) and re.fullmatch("[0-9a-f]{32}", install)
                 and request.scope == scope, "identity")
        return dict(server=server, id=device, install=install, fingerprint=pin)
    except (OSError, ValueError, KeyError, TypeError):
        raise _Failure("identity") from None


def _state(request, identity, stop, *, before):
    """Read one direct, pinned mTLS response without touching the session token."""
    endpoint = urlsplit(request.base)
    deadline = monotonic() + 15
    with closing(http.client.HTTPConnection(endpoint.netloc)) as conn:
        conn.auto_open = False
        sock = conn.sock = credentials.connect(request.base, timeout=7)
        leaf = sock.getpeercert(binary_form=True)
        _require(leaf and hashlib.sha256(leaf).hexdigest() == identity["server"], "identity")
        address, port = sock.getpeername()[:2]
        _require(port == endpoint.port, "identity")
        _require(not stop.is_set(), "interrupted")
        # The release reader bounds slow responses and polls cancellation even
        # during header parsing. Reject redirects and ambiguous body framing.
        reader = release._Reader(sock, stop, deadline, 7)
        conn.response_class = reader.response
        conn.request("GET", "/api/state", headers={"Host": endpoint.netloc, "Accept-Encoding": "identity",
                                                  "Connection": "close"})
        with conn.getresponse() as response:
            headers = response.headers
            size = response.getheader("Content-Length", "")
            build = response.getheader("X-Jarvis-Build", "")
            _require(response.status == 200 and not headers.defects and headers.get_content_type() == "application/json"
                     and "Transfer-Encoding" not in headers and "Content-Range" not in headers
                     and response.getheader("Content-Encoding", "identity") == "identity"
                     and headers.get_all("X-Jarvis-API") == ["1"] and _BUILD.fullmatch(build)
                     and re.fullmatch("[1-9][0-9]{0,7}", size) and int(size) <= (32 << 20), "health")
            body = response.read()
            _require(len(body) == int(size) and monotonic() < deadline, "health")
    data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique)
    _require(isinstance(data, dict) and type(data.get("api")) is int and data["api"] == 1
             and data.get("device") == identity["id"] and data.get("desktopScope") == request.scope, "identity")
    _require(isinstance(data.get("token"), str) and re.fullmatch("[a-zA-Z0-9_-]{1,256}", data["token"]), "health")
    version = data.get("serverVersion")
    release._version(version)
    # Older servers omit this non-identifying activity flag.
    power_busy = data.get("powerBusy", False)
    _require(type(power_busy) is bool, "health")
    if before:
        online = data.get("online")
        _require(isinstance(online, dict) and online.get(identity["id"]) is True
                 and online.keys() <= {"mac", "windows"} and all(type(v) is bool for v in online.values()), "health")
        _require(sum(online.values()) == 1, "peer")
        _require(version == request.current, "version")
        # Check both before SSH and before releasing the commit nonce.
        _require(not power_busy, "power")
    return _State(version, build, address, power_busy)


def _package():
    # Use the same release pin and packaged location as initial installation.
    # Compute the expected X-Jarvis-Build independently of the SSH reply using
    # the release packer's path convention. No archive code is run or extracted.
    try:
        _, archive = provision._bundle()
        _require(hashlib.sha256(archive).hexdigest() == provision._ARCHIVE_SHA256, "package")
        hashes = {}
        version = None
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as src:
            for item in src:
                if not item.name.endswith(".py"):
                    continue
                _require(item.isfile() and item.name.startswith("Jarvis/jarvis/")
                         and 0 < item.size <= 8_000_000, "package")
                name = item.name.removeprefix("Jarvis/jarvis/")
                with src.extractfile(item) as member:
                    raw = member.read()
                if name == "__init__.py":
                    version = re.findall(rb'^__version__ = "([0-9.]+)"\r?$', raw, re.MULTILINE)
                    continue
                key = name.removeprefix("server/") if name.startswith("server/") else "../" + name
                _require(key not in hashes, "package")
                hashes[key] = hashlib.sha256(raw).digest()
        _require("api.py" in hashes and version == [BUNDLED_VERSION.encode("ascii")], "package")
        digest = hashlib.sha256()
        for key, value in sorted(hashes.items()):
            digest.update(key.encode("utf-8") + b"\0" + value)
        return archive, digest.hexdigest()[:24]
    except (OSError, ValueError, tarfile.TarError, EOFError):
        raise _Failure("package") from None


def _upload(archive):
    from .server_upgrade_target import SCRIPT

    script = SCRIPT.encode("utf-8")
    script_pin = hashlib.sha256(script).hexdigest()
    pin = provision._ARCHIVE_SHA256
    _require(_HASH.fullmatch(pin), "package")
    release._version(BUNDLED_VERSION)
    # Only decimal lengths, locally computed hashes and a validated version
    # reach the command line. Keep the acknowledgment on this same SSH pipe.
    command = f"""set -eu
umask 077
export PATH=/usr/bin:/bin
d=$(/usr/bin/mktemp -d /tmp/jarvis-upgrade.XXXXXXXXXX)
cleanup() {{
    /usr/bin/rm -f -- "$d/target.py" "$d/Jarvis-Server-Linux.tar.gz"
    /usr/bin/rmdir -- "$d"
}}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
cd "$d"
/usr/bin/head -c {len(script)} >target.py
/usr/bin/head -c {len(archive)} >Jarvis-Server-Linux.tar.gz
printf '%s  %s\\n' {script_pin} target.py {pin} Jarvis-Server-Linux.tar.gz | /usr/bin/sha256sum -c --status - || {{
    printf '%s\\n' '{{"ok":false,"code":"package"}}'
    exit 1
}}
/usr/bin/python3 -IB target.py {pin} {BUNDLED_VERSION}"""
    return command, script


class _Operation:
    def __init__(self, request, progress, cancelled):
        self.request = request
        self.progress = progress
        self.cancelled = cancelled
        self.committed = False

    def is_set(self):
        """Event-compatible cancellation for the SSH watcher and TLS reader."""
        if self.committed:
            return False
        try:
            return bool(self.cancelled())
        except RuntimeError:
            return True

    def _emit(self, phase):
        _require(not self.is_set(), "interrupted")
        try:
            self.progress(ServerUpgradeProgress(phase, _PHASES[phase], not self.committed and phase != "commit"))
        except RuntimeError:
            # Never interrupt an activation because the dialog has gone away.
            _require(self.committed, "interrupted")
        _require(not self.is_set(), "interrupted")

    def _confirm(self, stream, nonce, deadline):
        self._emit("confirm")
        _require(_identity(self.request) == self.identity, "identity")
        state = _state(self.request, self.identity, self, before=True)
        _require(state == self.before and _identity(self.request) == self.identity, "identity")
        _require(monotonic() < deadline, "interrupted")
        # The worker's synchronous progress callback closes the UI cancel gate.
        # Its last cancel check must win over any nearly simultaneous click.
        self._emit("commit")
        self.committed = True  # From this write onwards, a broken pipe is ambiguous.
        stream.write(nonce.encode("ascii") + b"\n")
        stream.close()

    def _exchange(self, ssh, target, archive):
        command, script = _upload(archive)
        envelope = dict(self.identity, previous=self.before.version, build=self.before.build)
        sequence = iter(("check", "stage", "pending", "restart", "verify"))
        phase = ""
        result = None
        deadline = monotonic() + 600
        with provision._process([*ssh, target, command], self, 900, upload=True) as child:
            child.stdin.write(script)
            child.stdin.write(archive)
            child.stdin.write(json.dumps(envelope, separators=(",", ":")).encode("ascii") + b"\n")
            child.stdin.flush()
            for _ in range(10):
                line = child.stdout.readline(1025)
                if not line:
                    break
                _require(len(line) <= 1024 and line.endswith(b"\n") and result is None)
                data = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
                _require(isinstance(data, dict))
                if "ok" in data:
                    result = data
                elif data == {"stage": "rollback"}:
                    _require(self.committed and phase in ("restart", "verify"))
                    phase = "rollback"
                    self._emit(phase)
                else:
                    _require(phase != "rollback")
                    phase = next(sequence, None)
                    if phase == "pending":
                        _require(set(data) == {"pending"} and isinstance(data["pending"], str)
                                 and re.fullmatch("[0-9a-f]{32}", data["pending"]))
                        self._confirm(child.stdin, data["pending"], deadline)
                    else:
                        _require(phase and data == {"stage": phase})
                        self._emit(phase)
            else:
                raise _Failure("invalid")
            rc = child.wait()
        _require(result is not None, "interrupted")
        if result["ok"] is False:
            _require(rc == 1 and set(result) == {"ok", "code"} and isinstance(result["code"], str))
            code = result["code"]
            if code == "queue_check":
                _require(not self.committed and phase == "check")
                return code
            if code == "notice":
                _require((not self.committed and phase == "check")
                         or (self.committed and phase == "restart"))
                return code
            if code == "rollback":
                _require(self.committed and phase == "rollback")
                return code
            _require(code in {"invalid", "existing", "identity", "busy", "package", "version", "current",
                              "space", "service", "interrupted", "recovery"})
            # The target samples activity again just before stopping the old
            # service. It may still refuse a busy server in the restart phase.
            _require(phase not in ("verify", "rollback") or code == "recovery")
            return code
        _require(rc == 0 and self.committed and phase == "verify" and result["ok"] is True
                 and result == dict(ok=True, previous=self.before.version, version=BUNDLED_VERSION, build=self.build))
        return "ready"

    def _health(self, outcome):
        self._emit("health")
        expected = (self.before if outcome == "rollback" else
                    _State(BUNDLED_VERSION, self.build, self.before.address))
        # Never replay SSH. If the receipt was lost, report the observed version
        # as a point-in-time read only. The remote transaction may still roll back.
        for delay in ((0,) if outcome == "uncertain" else (0, 1, 3)):
            if delay:
                sleep(delay)
            try:
                _require(_identity(self.request) == self.identity, "identity")
                observed = _state(self.request, self.identity, self, before=False)
            except (OSError, http.client.HTTPException, ValueError, RecursionError):
                continue
            _require(observed.address == expected.address and _identity(self.request) == self.identity, "identity")
            if outcome == "uncertain" or observed != expected:
                message = tr("本次检查读到服务器版本 {}，升级结果仍待确认。请先核对服务状态。", observed.version)
                return ServerUpgradeResult("uncertain", message, version=observed.version)
            message = (_ERRORS["rollback"] if outcome == "rollback"
                       else tr("已确认服务器升级至 {}，服务运行正常。", observed.version))
            return ServerUpgradeResult(outcome, message, version=observed.version)
        return ServerUpgradeResult("uncertain", _ERRORS["uncertain"])

    def run(self):
        request = self.request
        _require(isinstance(request, ServerUpgradeRequest) and request.authorized is True, "consent")
        _require(isinstance(request.scope, str) and _HASH.fullmatch(request.scope)
                 and isinstance(request.base, str) and request.base.startswith("https://")
                 and credentials.normalize_base(request.base) == request.base, "identity")
        _require(not target_error(request.target) and isinstance(request.key_file, str)
                 and isinstance(request.trusted, str) and (not request.trusted or _SSH_PIN.fullmatch(request.trusted)),
                 "target")
        target, port = provision._target(request.target)
        host = urlsplit(request.base).hostname
        _require(target.split("@")[1].lower() == host, "target")
        try:
            current = release._version(request.current)
        except OSError:
            raise _Failure("version") from None
        _require(current >= release._version(MIN_SERVER_VERSION), "version")
        if current >= release._version(BUNDLED_VERSION):
            return ServerUpgradeResult("current", _ERRORS["current"])
        self._emit("package")
        archive, self.build = _package()
        self._emit("identity")
        self.identity = _identity(request)
        self.before = _state(request, self.identity, self, before=True)
        self._emit("ssh")
        # Ignore ambient SSH config, including Match/ProxyCommand, remote shell
        # overrides and multiplexing. Use system known_hosts or an individually
        # confirmed Ed25519 fingerprint, then one private exact-key pin.
        ssh = [provision._openssh("ssh"), "-F", "none", *provision._ssh_args(port, request.key_file)]
        _require(provision._public_ip(host) == self.before.address, "identity")
        with tempfile.TemporaryDirectory(prefix="jarvis-upgrade-") as folder:
            pin = Path(folder) / "known_hosts"
            _require(pin.is_absolute() and str(pin).isprintable() and not any(c in str(pin) for c in '%"$'), "target")
            verified = provision._verify(ssh, target, request.trusted, pin, self)
            if isinstance(verified, provision.Event):
                _require(verified.state == "trust" and not request.trusted and _SSH_PIN.fullmatch(verified.fingerprint))
                return ServerUpgradeResult("trust", verified.message, verified.fingerprint)
            hostname, address = verified
            _require(hostname.lower() == host and address == self.before.address, "identity")
            self._emit("upload")
            try:
                outcome = self._exchange(ssh, target, archive)
            except (_Failure, provision._Failure, OSError, ValueError, RecursionError) as error:
                if not self.committed:
                    if isinstance(error, (_Failure, provision._Failure)):
                        raise
                    raise _Failure("interrupted") from None
                outcome = "uncertain"
        if outcome in ("ready", "rollback", "uncertain"):
            return self._health(outcome)
        state = outcome if outcome in ("current", "recovery") else "error"
        return ServerUpgradeResult(state, _ERRORS[outcome])


class ServerUpgradeService:
    """Run off the GUI thread, once per explicit Settings confirmation."""

    def upgrade(self, request: ServerUpgradeRequest, progress, cancelled) -> ServerUpgradeResult:
        if not _LOCK.acquire(blocking=False):
            return ServerUpgradeResult("error", _ERRORS["busy"])
        job = _Operation(request, progress, cancelled)
        try:
            try:
                result = job.run()
            except (_Failure, provision._Failure) as exc:
                if job.committed:
                    return ServerUpgradeResult("uncertain", _ERRORS["uncertain"])
                message = _ERRORS[exc.args[0]] if isinstance(exc, _Failure) else str(exc)
                result = ServerUpgradeResult("error", message)
            except Exception:
                # Neither local paths nor arbitrary remote diagnostics are UI text.
                if job.committed:
                    return ServerUpgradeResult("uncertain", _ERRORS["uncertain"])
                result = ServerUpgradeResult("error", _ERRORS["health"])
            if job.is_set():
                return ServerUpgradeResult("cancelled", tr("已取消升级，未切换服务器版本。"))
            return result
        finally:
            _LOCK.release()
