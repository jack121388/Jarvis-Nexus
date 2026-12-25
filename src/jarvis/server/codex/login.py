"""Coordinate one user-initiated ChatGPT device login on the server."""
from __future__ import annotations

import math
import re
import threading
import time

from . import engine

_URL = "https://auth.openai.com/codex/device"
_START_WAIT = 45.0
_CANCEL_WAIT = 2.0
_TTL = 900
_MESSAGES = {
    "idle": "尚未开始登录。",
    "busy": "另一台设备正在登录，请稍后检查账号状态。",
    "starting": "正在确认 Codex 登录状态…",
    "pending": "请在官方登录页输入设备码完成授权。请勿向他人发送设备码。",
    "cancelling": "正在取消登录…",
    "cancelled": "登录已取消。",
    "expired": "设备码已过期，请重新登录。",
    "done": "已登录 ChatGPT。",
    "authenticated": "服务器已有 Codex 登录，请刷新账号状态。",
    "failed": "登录未完成。请检查服务器连接和 ChatGPT 的设备码登录设置，然后重试。",
}


def _result(state):
    return {"state": state, "message": _MESSAGES[state]}


def _completed(packet, login_id):
    if packet.get("method") == "account/login/completed":
        params = packet.get("params") or {}
        if params.get("loginId") == login_id:
            return "done" if params.get("success") is True else "failed"
    return None


def _cancel_login(session, login_id):
    # A completion may race a cancellation. Never log the raw RPC payload.
    try:
        rid = session.request("account/login/cancel", {"loginId": login_id})
        deadline = time.monotonic() + _CANCEL_WAIT
        while time.monotonic() < deadline:
            packet = session.receive(deadline, stopping=True)
            matched = _completed(packet, login_id)
            if matched:
                return "done" if matched == "done" else None
            if packet.get("id") == rid:
                # notFound may mean a successful completion is already in flight.
                if (packet.get("result") or {}).get("status") != "notFound":
                    break
    except (engine.EngineError, OSError):
        pass  # The caller also closes the private app-server process.
    return None


class DeviceLogin:
    """Keep only the desktop-facing verification code in volatile state."""

    def __init__(self, invalidate_profile, *, enabled=True):
        self._invalidate = invalidate_profile
        self._enabled = enabled
        self._lock = threading.Lock()
        self._owner = self._worker = self._code = None
        self._stop = threading.Event()
        self._state = "idle"
        self._deadline = 0.

    def _snapshot(self, device):
        if device != self._owner:
            return _result("busy" if self._worker else "idle")
        if self._state != "pending":
            return _result(self._state)
        remaining = math.ceil(self._deadline - time.monotonic())
        if remaining <= 0:
            # The worker publishes a terminal state only after releasing the slot.
            return _result("cancelling")
        return dict(_result("pending"), verificationUrl=_URL,
                    userCode=self._code, expiresIn=remaining)

    def status(self, device):
        with self._lock:
            return self._snapshot(device)

    def _cancel(self):
        if self._worker:
            self._stop.set()
            self._code = None
            self._state = "cancelling"

    def close(self):
        with self._lock:
            self._enabled = False
            self._cancel()
            thread = self._worker
        if thread:
            thread.join(timeout=_CANCEL_WAIT + 4)

    def request(self, device, req):
        if (not isinstance(req, dict) or set(req) - {"action"}
                or req.get("action", "start") not in ("start", "cancel")):
            raise ValueError("登录操作无效。")
        with self._lock:
            if req.get("action") == "cancel":
                if device == self._owner:
                    self._cancel()
            elif not self._enabled:
                raise ValueError("此服务未启用设备登录。")
            elif not self._worker:
                self._owner, self._state = device, "starting"
                self._stop = threading.Event()
                self._worker = threading.Thread(target=self._run, name="jarvis-login", daemon=True)
                try:
                    self._worker.start()
                except (OSError, RuntimeError):
                    self._worker, self._state = None, "failed"
            return self._snapshot(device)

    def _run(self):
        outcome = "failed"
        try:
            with engine._open(cancel=self._stop) as session:
                # Check the CLI directly. The desktop profile may be cached.
                current = session.rpc("account/read", {"refreshToken": False})
                if engine.Engine._account_state(current)["loggedIn"]:
                    outcome = "authenticated"
                elif not self._stop.is_set() and current.get("requiresOpenaiAuth", True) is True:
                    outcome = self._login(session)
        except Exception:
            # Do not let an exception from the auth protocol reach thread logs.
            pass
        finally:
            with self._lock:
                self._code = None
                if self._stop.is_set() and outcome == "failed":
                    outcome = "cancelled"
                self._state = "cancelling" if outcome == "cancelled" else "starting"
            # Clear cached account data even if a login completed during shutdown.
            try:
                self._invalidate()
            finally:
                with self._lock:
                    self._state = outcome
                    self._worker = None

    def _login(self, session):
        rid = session.request("account/login/start", {"type": "chatgptDeviceCode"})
        deadline = time.monotonic() + _START_WAIT
        early = {}
        while True:
            packet = session.receive(deadline)
            if packet.get("id") == rid:
                if packet.get("error") is not None:
                    return "failed"
                reply = packet["result"]
                break
            if packet.get("method") == "account/login/completed":
                params = packet.get("params") or {}
                early[params.get("loginId")] = params.get("success") is True
        login_id = reply.get("loginId")
        if not isinstance(login_id, str) or not login_id:
            return "failed"
        if login_id in early:
            return "done" if early[login_id] else "failed"

        result = None
        deadline = time.monotonic() + _TTL
        try:
            code = reply.get("userCode")
            if (reply.get("type") != "chatgptDeviceCode"
                    or reply.get("verificationUrl") not in (_URL, _URL + "/")
                    or not isinstance(code, str) or not 6 <= len(code) <= 32
                    or not re.fullmatch(r"[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*", code)):
                return "failed"
            with self._lock:
                if not self._stop.is_set():
                    self._state, self._code, self._deadline = "pending", code, deadline
            while not self._stop.is_set() and time.monotonic() < deadline:
                result = _completed(session.receive(deadline), login_id)
                if result:
                    break
        except (engine.EngineError, engine._Cancelled):
            pass
        finally:
            with self._lock:
                self._code = None
                if self._state == "pending":
                    self._state = "starting"
            if not result:
                result = _cancel_login(session, login_id)
        return result or ("expired" if time.monotonic() >= deadline else "failed")
