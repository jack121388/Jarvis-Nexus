"""Owner-only Weixin QR sign-in over a private terminal or an SSH pipe."""

import getpass
import json
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import sys
import time
import warnings

from . import ilink, service


_TIMEOUT = 480
_QR = "/usr/bin/qrencode"
_MESSAGES = {
    "scanned": "已扫码，请在手机上确认。",
    "expired": "二维码已过期，正在刷新。",
    "blocked": "验证码尝试次数过多，正在刷新二维码。",
    "saved": "微信授权已保存。请稍候，再向微信 ClawBot 发送一条测试消息。",
    "occupied": "当前 Jarvis 已有微信配置，未覆盖。请用 --status 检查连接。",
    "already_bound": "微信提示已有绑定，未签发新凭证。请在微信中核对当前绑定。",
    "incomplete": "微信未返回完整的本人授权，未保存。",
    "busy": "另一处正在连接微信，请先完成该次操作。",
    "offline": "暂时无法连接微信，请检查网络后重试。",
    "timeout": "本次授权已超时，请重新开始。",
    "cancelled": "已取消授权。",
    "unsafe": "无法安全保存授权，请检查配置目录的归属和权限。",
    "failed": "微信授权未完成，请重新开始。",
}


def _emit(pipe, state, **fields):
    if pipe:
        print(json.dumps(dict(state=state, **fields)), flush=True)
    else:
        print(_MESSAGES[state], flush=True)


def _pin(pipe, deadline):
    if pipe:
        _emit(True, "pin")
        # Read a single bounded line without leaving a half-written prompt
        # holding the login lock indefinitely.
        line = b""
        while len(line) < 128:
            if not select.select([0], [], [], max(0, deadline - time.monotonic()))[0]:
                raise TimeoutError
            chunk = os.read(0, 128 - len(line))
            if not chunk:
                return ""
            line += chunk
            if b"\n" in line:
                break
        if not line.endswith(b"\n") or line.count(b"\n") != 1:
            return ""
        try:
            data = json.loads(line, object_pairs_hook=service._unique)
        except ValueError:
            return ""
        code = data["pin"] if isinstance(data, dict) and set(data) == {"pin"} else None
    else:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            code = getpass.getpass("请输入手机上显示的数字 > ")
    return code if isinstance(code, str) and re.fullmatch(r"[0-9]{1,16}", code) else ""


def _cancelled(pipe, delay=0):
    # The only expected input is a solicited PIN. EOF also cancels a login.
    if pipe:
        return bool(select.select([0], [], [], delay)[0])
    if delay:
        time.sleep(delay)
    return False


def _save(reply, write):
    if not all(reply.get(k) for k in ("bot_token", "ilink_bot_id", "ilink_user_id")):
        return "incomplete"
    try:
        write(dict(
            bot_token=reply["bot_token"], ilink_bot_id=reply["ilink_bot_id"],
            ilink_user_id=reply["ilink_user_id"], baseurl=reply.get("baseurl", ilink.BASE_URL),
            paired_at=time.time_ns() // 1_000_000,
        ))
    except ValueError:
        return "incomplete"
    return "saved"


def _login(show, ask_pin, cancelled, write):
    deadline = time.monotonic() + _TIMEOUT
    for attempt in range(3):
        if cancelled():
            return "cancelled"
        if time.monotonic() >= deadline:
            return "timeout"
        qr = ilink.get_bot_qrcode()
        content = qr["qrcode_img_content"]
        if not re.fullmatch(r"[!-~]{1,2048}", content):
            return "failed"
        show("qr", content=content)
        base, pin, scanned = ilink.BASE_URL, "", False
        while time.monotonic() < deadline:
            if cancelled():
                return "cancelled"
            try:
                reply = ilink.get_qrcode_status(qr["qrcode"], base, pin)
            except ilink.Error as error:
                if error.kind != "offline":
                    raise
                reply = {"status": "wait"}
            if cancelled():
                return "cancelled"
            if time.monotonic() >= deadline:
                return "timeout"
            state = reply["status"]
            if state == "confirmed":
                return _save(reply, write)
            if state == "binded_redirect":
                # Weixin did not issue credentials. Never claim the old bot.
                return "already_bound"
            if state in ("expired", "verify_code_blocked"):
                if attempt == 2:
                    return "timeout"
                show("expired" if state == "expired" else "blocked")
                break
            if "need_verifycode" in state:
                pin = ask_pin(deadline)
                if not pin:
                    return "cancelled"
                continue
            if state == "scaned_but_redirect":
                base = "https://" + reply["redirect_host"]
                if not ilink.valid_base_url(base):
                    return "failed"
            elif state == "scaned":
                pin = ""
                if not scanned:
                    show("scanned")
                    scanned = True
            elif state != "wait":
                return "failed"
            if cancelled(1):
                return "cancelled"
    return "timeout"


def login(directory, show, ask_pin, cancelled, write):
    """All local and desktop wizards share the same lock and login flow."""
    import fcntl

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with service._directory(directory) as parent:
        # Device enrollment already locks the parent. Use a separate lease
        # across the entire scan so two wizards cannot both offer a switch.
        flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(".weixin-login.lock", flags, 0o600, dir_fd=parent)
        try:
            service._check(os.fstat(fd))
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "busy"
            if os.path.lexists(directory / service.WEIXIN_CONFIG):
                return "occupied"
            return _login(show, ask_pin, cancelled, write)
        finally:
            os.close(fd)


def _start(pipe):
    def show(state, **fields):
        if state == "qr" and not pipe:
            subprocess.run([_QR, "-t", "UTF8"], input=fields["content"].encode("ascii"),
                           stderr=subprocess.DEVNULL, timeout=5, check=True)
        else:
            _emit(pipe, state, **fields)

    return login(Path.home() / ".config/jarvis", show, lambda deadline: _pin(pipe, deadline),
                 lambda delay=0: _cancelled(pipe, delay), service.write_weixin)


def main():
    args = sys.argv[1:]
    if sys.platform != "linux" or args not in ([], ["--status"], ["--pipe"]):
        print("请在 Jarvis 的 Linux 服务器上运行，使用 --status 检查连接。", file=sys.stderr)
        return 1
    if args == ["--status"]:
        print(json.dumps(service.weixin_status()))
        return 0
    os.umask(0o077)
    pipe = args == ["--pipe"]
    if pipe:
        if any(not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode))
               for mode in (os.fstat(0).st_mode, os.fstat(1).st_mode)):
            return 1
    else:
        if not all(f.isatty() for f in (sys.stdin, sys.stdout, sys.stderr)):
            return 1
        if not os.access(_QR, os.X_OK):
            print("请先安装 qrencode，再重新运行。")
            return 1
        print("请仅用本人微信扫码。确认后可能断开原助手，且你可通过微信指挥 Jarvis 执行任务。", flush=True)
    try:
        result = _start(pipe)
    except FileExistsError:
        result = "occupied"
    except (KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        result = "cancelled"
    except TimeoutError:
        result = "timeout"
    except ilink.Error as error:
        result = "offline" if error.kind == "offline" else "failed"
    except OSError:
        result = "unsafe"
    except Exception:
        # Never put response bodies, credentials or URLs into an SSH diagnostic.
        result = "failed"
    try:
        _emit(pipe, result)
    except BrokenPipeError:
        return 1
    return 0 if result == "saved" else 1


if __name__ == "__main__":
    raise SystemExit(main())
