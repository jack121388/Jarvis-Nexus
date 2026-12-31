"""Inspect or, with a second authorization, install missing server runtime libraries."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import tarfile
import tempfile
from urllib.parse import urlsplit

from ..i18n import labels, tr
from . import credentials, provision, release, server_upgrade as upgrade
from .server_upgrade import _Failure, _require


_PHASES = labels({
    "identity": "正在核对连接和设备身份…",
    "ssh": "正在验证 SSH 主机…",
    "check": "正在检查服务器运行库…",
    "install": "正在通过 Ubuntu 软件源安装缺少的运行库…",
    "verify": "正在复查运行库和原有连接…",
})
_ERRORS = labels({
    "system": "服务器不满足运行条件，请联系管理员检查 Ubuntu 版本和系统依赖。",
    "existing": "仅支持由 Jarvis 向导部署且未自行修改的 Ubuntu 用户服务。",
    "invalid": "无法核对运行库检查请求，请重新检查。",
    "identity": "服务器或设备授权已变化，请重新连接后再检查。",
    "changed": "服务器或缺少的运行库已变化，请重新检查。",
    "busy": "服务器正在进行其他维护，请稍后再试。",
    "power": "服务器有待执行的电源或唤醒计划，请等计划结束后再检查运行库。",
    "sudo": "当前用户没有所需的免密 sudo 权限。请联系服务器管理员。",
    "deps": "未能确认运行库已补齐。请检查系统软件源、权限和包管理状态后再检查。",
    "service": "无法核对 Jarvis 服务状态，请重新连接后再检查。",
    "package": "无法核对内置服务包，请检查桌面端安装。",
    "interrupted": "检查已中断，请重新检查。",
    "unknown": "未能确认安装结果。请先重新检查运行库，不要重复安装。",
})
_PACKAGES = {("libglib2.0-0",), ("libglib2.0-0t64",), ("libxtst6",),
             ("libglib2.0-0", "libxtst6"), ("libglib2.0-0t64", "libxtst6")}


@dataclass(frozen=True, repr=False)
class _Plan:
    packages: tuple
    ticket: str
    fingerprint: str
    target: str
    scope: str
    server: upgrade._State


@dataclass(frozen=True, repr=False)
class RepairRequest(upgrade.ServerUpgradeRequest):
    plan: _Plan | None = None
    install: bool = False


@dataclass(frozen=True)
class RepairResult:
    state: str
    message: str
    fingerprint: str = ""
    plan: _Plan | None = field(default=None, repr=False)


def _tree(server):
    # Prior releases use the guard's PREVIOUS table. For the current release
    # compute the exact wizard tree from the verified archive, without extraction.
    if server.version != upgrade.BUNDLED_VERSION:
        return "-"
    payload, build = upgrade._package()
    _require(build == server.build, "identity")
    files = {".release": hashlib.sha256(provision._ARCHIVE_SHA256.encode()).digest()}
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as src:
        for member in src:
            name = member.name.removeprefix("Jarvis/")
            _require(name != member.name and member.isreg() and name not in files, "package")
            with src.extractfile(member) as stream:
                files[name] = hashlib.sha256(stream.read()).digest()
    dirs = {p.as_posix() for k in files for p in PurePosixPath(k).parents if p.parts}
    digest = hashlib.sha256()
    for name in sorted(dirs | files.keys()):
        digest.update(name.encode("ascii") + b"\0")
        digest.update(b"D" if name in dirs else b"F" + files[name])
    return digest.hexdigest()


def _upload(tree):
    from .server_repair_target import SCRIPT
    from .server_upgrade_target import SCRIPT as guard

    release._version(upgrade.BUNDLED_VERSION)
    _require(tree == "-" or upgrade._HASH.fullmatch(tree), "package")
    a, b = guard.encode(), SCRIPT.encode()
    # Only local digests, lengths and the validated bundled version enter the
    # command. Both scripts are received and checked before running either.
    command = f"""set -eu
umask 077
export PATH=/usr/bin:/bin
d=$(/usr/bin/mktemp -d /tmp/jarvis-repair.XXXXXXXXXX)
cleanup() {{
    /usr/bin/rm -f -- "$d/guard.py" "$d/repair.py"
    /usr/bin/rmdir -- "$d"
}}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
cd "$d"
/usr/bin/head -c {len(a)} >guard.py
/usr/bin/head -c {len(b)} >repair.py
printf '%s  %s\\n' {hashlib.sha256(a).hexdigest()} guard.py {hashlib.sha256(b).hexdigest()} repair.py | /usr/bin/sha256sum -c --status -
/usr/bin/env -i HOME="$HOME" PATH=/usr/bin:/bin LC_ALL=C /usr/bin/python3 -IBS repair.py {upgrade.BUNDLED_VERSION} {tree}"""
    return command, a + b


def _response(stream):
    raw = stream.readline(1025)
    _require(len(raw) <= 1024 and raw.endswith(b"\n"), "interrupted")
    result = json.loads(raw.decode("ascii"), object_pairs_hook=upgrade._unique)
    _require(type(result) is dict)
    return result


class _Repair(upgrade._Operation):
    def _phase(self, name):
        _require(not self.is_set(), "interrupted")
        self.progress(upgrade.ServerUpgradeProgress(name, _PHASES[name], not self.committed and name != "install"))
        _require(not self.is_set(), "interrupted")

    def _connected(self):
        _require(upgrade._identity(self.request) == self.identity, "identity")
        observed = upgrade._state(self.request, self.identity, self, before=False)
        _require(observed.version == self.request.current and
                 upgrade._identity(self.request) == self.identity, "identity")
        if not self.committed:
            _require(getattr(observed, "power_busy", False) is False, "power")
        return observed

    def _inspect(self, ssh, target, fingerprint):
        req, plan = self.request, self.request.plan
        if plan:
            _require((plan.fingerprint, plan.target, plan.scope, plan.server)
                     == (fingerprint, req.target, req.scope, self.before), "changed")
        self._phase("check")
        command, payload = _upload(_tree(self.before))
        envelope = dict(self.identity, previous=self.before.version, build=self.before.build)
        approval = dict(ticket=plan.ticket, packages=plan.packages) if plan else None
        with provision._process([*ssh, target, command], self, 600, upload=True) as child:
            child.stdin.write(payload)
            for data in envelope, approval:
                child.stdin.write(json.dumps(data, separators=(",", ":")).encode("ascii") + b"\n")
            if plan:
                child.stdin.flush()
            else:
                child.stdin.close()
            reply = _response(child.stdout)
            if "pending" in reply:
                nonce = reply["pending"]
                _require(plan and set(reply) == {"pending"} and isinstance(nonce, str)
                         and re.fullmatch("[0-9a-f]{32}", nonce))
                _require(self._connected() == self.before, "changed")
                self._phase("install")
                self.committed = True
                child.stdin.write(nonce.encode("ascii") + b"\n")
                child.stdin.close()
                reply = _response(child.stdout)
            _require(not child.stdout.read(1))
            rc = child.wait()
        if reply.get("status") == "error":
            code = reply.get("code")
            _require(rc == 1 and set(reply) == {"status", "code"} and isinstance(code, str))
            raise _Failure(code if code in _ERRORS else "service")
        _require(rc == 0)
        if not self.committed and not plan and reply.get("status") == "missing":
            _require(set(reply) == {"status", "packages", "ticket"} and type(reply["packages"]) is list
                     and all(type(n) is str for n in reply["packages"]) and tuple(reply["packages"]) in _PACKAGES
                     and type(reply["ticket"]) is str and upgrade._HASH.fullmatch(reply["ticket"]))
            offer = _Plan(tuple(reply["packages"]), reply["ticket"], fingerprint, req.target, req.scope, self.before)
            _require(self._connected() == self.before, "changed")
            return RepairResult("missing", tr("缺少运行库。"), plan=offer)
        _require(reply == {"status": "installed" if self.committed else "healthy"})
        self._phase("verify")
        _require(self._connected() == self.before, "changed")
        message = (tr("已补齐运行库，原有服务器连接已核验。") if self.committed
                   else tr("运行库已齐全，无需安装。"))
        return RepairResult("healthy", message)

    def run(self):
        req = self.request
        _require(isinstance(req, RepairRequest) and req.authorized is True and type(req.install) is bool)
        _require((not req.install and req.plan is None) or (
            req.install and isinstance(req.plan, _Plan) and req.plan.packages in _PACKAGES
            and upgrade._HASH.fullmatch(req.plan.ticket) and req.trusted == req.plan.fingerprint))
        _require(not upgrade.target_error(req.target) and isinstance(req.key_file, str)
                 and isinstance(req.trusted, str) and (not req.trusted or upgrade._SSH_PIN.fullmatch(req.trusted)))
        _require(req.base.startswith("https://") and credentials.normalize_base(req.base) == req.base
                 and upgrade._HASH.fullmatch(req.scope), "identity")
        _require(release._version(upgrade.MIN_SERVER_VERSION) <= release._version(req.current)
                 <= release._version(upgrade.BUNDLED_VERSION), "existing")
        target, port = provision._target(req.target)
        host = urlsplit(req.base).hostname
        _require(target.split("@")[1].lower() == host, "identity")
        self._phase("identity")
        self.identity = upgrade._identity(req)
        self.before = self._connected()
        self._phase("ssh")
        ssh = [provision._openssh("ssh"), "-F", "none", *provision._ssh_args(port, req.key_file)]
        _require(provision._public_ip(host) == self.before.address, "identity")
        with tempfile.TemporaryDirectory(prefix="jarvis-repair-") as folder:
            pin = Path(folder) / "known_hosts"
            _require(pin.is_absolute() and str(pin).isprintable() and not any(c in str(pin) for c in '%"$'))
            verified = provision._verify(ssh, target, req.trusted, pin, self)
            if isinstance(verified, provision.Event):
                _require(verified.state == "trust" and not req.trusted and not req.install
                         and upgrade._SSH_PIN.fullmatch(verified.fingerprint))
                return RepairResult("trust", verified.message, verified.fingerprint)
            _require(verified[0].lower() == host and verified[1] == self.before.address, "identity")
            key = pin.read_bytes().split()
            _require(len(key) == 3 and key[:2] == [b"jarvis-install", b"ssh-ed25519"], "identity")
            digest = hashlib.sha256(base64.b64decode(key[2], validate=True)).digest()
            fingerprint = "SHA256:" + base64.b64encode(digest).decode().rstrip("=")
            _require(not req.trusted or fingerprint == req.trusted, "identity")
            return self._inspect(ssh, target, fingerprint)


def repair(request, progress, cancelled):
    """Serialize with upgrades. A lost receipt after approval never triggers a retry."""
    if not upgrade._LOCK.acquire(blocking=False):
        return RepairResult("error", _ERRORS["busy"])
    try:
        job = _Repair(request, progress, cancelled)
        try:
            return job.run()
        except Exception as exc:
            if job.committed:
                code = exc.args[0] if isinstance(exc, _Failure) and exc.args else None
                if code in ("sudo", "deps"):
                    return RepairResult("error", _ERRORS[code])
                return RepairResult("unknown", _ERRORS["unknown"])
            if job.is_set():
                return RepairResult("cancelled", tr("已取消检查，未开始安装。"))
            if isinstance(exc, provision._Failure):
                return RepairResult("error", str(exc))
            code = exc.args[0] if isinstance(exc, _Failure) and exc.args else None
            return RepairResult("error", _ERRORS[code if code in _ERRORS else "service"])
    finally:
        upgrade._LOCK.release()
