"""Private desktop enrollment for the server's two chat channels."""

from collections import deque
import hashlib
import hmac
import json
import math
import re
import secrets
import threading
import time

from ..values import require, validate_request_id
from . import ilink, service, weixin_login


_FILES = {
    "weixin": (service.WEIXIN_CONFIG, service.WEIXIN_STATUS),
    "dingtalk": (service._CONFIG, service._STATUS),
}
_ACTIONS = {"start", "poll", "cancel", "pin", "confirm", "permission"}
_TTL = 600
_ACTIVITY = ("updated", "received", "sent", "sendFailed", "acknowledged", "ackFailed",
             "lastReceivedAt", "lastSendAt", "lastSendOk", "lastAckAt", "lastAckOk")


def _status(directory, root, channel):
    # Health checks never open the secret. An old heartbeat from a previous
    # configuration cannot report a new connection as paired or online.
    cfg, heartbeat = _FILES[channel]
    empty = dict(configured=False, state="disabled", connected=False, paired=False, stale=True)
    if directory is None:
        return empty
    try:
        info = (directory / cfg).lstat()
        service._check(info)
    except FileNotFoundError:
        return empty
    except OSError:
        return dict(empty, configured=True, state="invalid_config")
    empty.update(configured=True, state="starting")
    try:
        data = service._current_status(directory / cfg, root / heartbeat, info)
        if data and data["state"] != "disabled":
            result = dict(configured=True, state="offline" if data["stale"] else data["state"],
                          paired=data["paired"], connected=data["connected"], stale=data["stale"])
            if data["paired"] and data["connected"] and not data["stale"]:
                result.update({key: data[key] for key in _ACTIVITY if key in data})
            return result
    except (OSError, RecursionError):
        pass
    return empty


class Enrollment:
    """Credentials stay on S. A short-lived challenge belongs to one initiating device."""

    def __init__(self, directory, root):
        self.directory, self.root = directory, root
        self.changed = threading.Condition()
        self.active = {}
        self.early_cancels = deque(maxlen=64)
        self.closed = False

    def status(self):
        return {key: _status(self.directory, self.root, key) for key in _FILES}

    def close(self):
        with self.changed:
            self.closed = True
            for flow in self.active.values():
                if not flow.stop.is_set():
                    flow.finish("uncertain" if flow.committed else "cancelled")

    def matches(self, config, digest):
        """A new pairing phrase must not rotate an existing binding generation."""
        with self.changed:
            flow = self.active.get("dingtalk")
            return bool(flow and flow.state == "pair" and time.monotonic() < flow.deadline
                        and flow.generation == config["pairHash"] and hmac.compare_digest(digest, flow.digest))

    def request(self, device, req):
        require(isinstance(req, dict))
        channel, action = req.get("channel"), req.get("action")
        require(isinstance(channel, str) and channel in _FILES and isinstance(action, str) and action in _ACTIONS)
        require(set(req) == ({"channel", "action", "id", "pin"} if action == "pin" else {"channel", "action", "id"}))
        validate_request_id(req["id"])
        if action == "pin":
            require(channel == "weixin" and isinstance(req["pin"], str) and re.fullmatch("[0-9]{1,16}", req["pin"]))
        if action in ("confirm", "permission"):
            require(channel == "dingtalk")
        owner = device, req["id"]
        with self.changed:
            require(self.directory is not None and not self.closed, "此服务未启用消息渠道配置。")
            status = _status(self.directory, self.root, channel)
            response = dict(status, channel=channel, connection=status["state"])
            flow = self.active.get(channel)
            # The desktop sends start and cancel on independent connections.
            # Remember a cancel that overtakes the corresponding start.
            if action == "cancel" and (not flow or flow.owner != owner):
                self.early_cancels.append((channel, owner))
            if action == "start" and (channel, owner) in self.early_cancels:
                return dict(response, state="cancelled")
            # A restarted desktop has lost its in-memory request ID. Resume
            # only its own live pairing step, keeping the original deadline.
            if (channel == "dingtalk" and action == "start" and flow and flow.owner[0] == device
                    and flow.state == "pair" and status["connected"] and not status["paired"]
                    and not flow.stop.is_set() and time.monotonic() < flow.deadline):
                flow.owner = owner
            if not flow or owner != flow.owner:
                if flow and flow.worker.is_alive():
                    # Reopening may overtake the same device's cancel, and an
                    # old QR poll may still be blocked inside the provider.
                    # Keep the worker exclusive and never replay a creation.
                    if action == "start" and flow.owner[0] == device and not flow.committed:
                        return dict(response, state="starting", retryStart=True)
                    return dict(response, state="busy")
                if action != "start":
                    return dict(response, state="timeout")
                if status["configured"]:
                    if status["paired"] and status["connected"]:
                        return dict(response, state="connected")
                    if channel != "dingtalk" or status["paired"] or not status["connected"]:
                        return dict(response, state="occupied")
                flow = _Flow(self, channel, owner, status["configured"])
                self.active[channel] = flow
                try:
                    flow.worker.start()
                except (OSError, RuntimeError):
                    flow.state = "failed"
            if not flow.stop.is_set() and not flow.committed and time.monotonic() >= flow.deadline:
                flow.finish("timeout")
            elif action == "cancel" and not flow.committed and not flow.stop.is_set():
                flow.finish("cancelled")
            elif action in ("pin", "confirm", "permission") and action == flow.state:
                if action == "confirm":
                    # Once a user confirms, keep polling DWS even if the
                    # window closes before the new credentials reach S.
                    flow.committed = True
                    flow.deadline = time.monotonic() + _TTL
                flow.answer = req.get("pin", True)
                flow.state, flow.fields = ("pin_sent" if action == "pin" else "creating"), {}
                self.changed.notify_all()
            # A desktop can retry a lost final poll after the channel has
            # disconnected. Only a live paired heartbeat confirms connection.
            if flow.state in ("saved", "connected") or (flow.state == "pair" and status["paired"]):
                if not status["configured"]:
                    flow.finish("failed")
                else:
                    flow.finish("connected" if status["paired"] and status["connected"] else "saved")
            if flow.state == "pair":
                seconds = math.ceil(flow.deadline - time.monotonic())
                if seconds <= 0:
                    flow.finish("timeout")
                else:
                    response["expiresIn"] = seconds
            return dict(response, state=flow.state, **flow.fields)


class _Flow:
    def __init__(self, manager, channel, owner, resume):
        self.manager, self.channel, self.owner = manager, channel, owner
        self.changed, self.directory = manager.changed, manager.directory
        self.stop = threading.Event()
        self.worker = threading.Thread(target=self.run, name="Jarvis setup " + channel, daemon=True)
        self.deadline = time.monotonic() + _TTL
        self.state, self.fields = "starting", {}
        self.resume, self.committed = resume, False
        self.answer = self.generation = self.digest = None

    def finish(self, state):
        self.stop.set()
        self.state, self.fields = state, {}
        self.answer = self.generation = self.digest = None
        self.changed.notify_all()

    def check(self):
        if self.stop.is_set() or time.monotonic() >= self.deadline:
            raise TimeoutError

    def show(self, state, **fields):
        with self.changed:
            self.check()
            if state == "qr":
                state, fields = "qr", dict(qr=fields["content"])
            elif state in ("expired", "blocked"):
                state, fields = "starting", {}
            self.state, self.fields = state, fields

    def ask(self, state, **fields):
        with self.changed:
            self.show(state, **fields)
            self.changed.wait_for(lambda: self.stop.is_set() or self.answer is not None,
                                  timeout=max(0, self.deadline - time.monotonic()))
            self.check()
            response, self.answer = self.answer, None
            return response

    def pin(self, deadline):
        self.deadline = min(deadline, self.deadline)
        return self.ask("pin")

    def write_weixin(self, data):
        with self.changed:
            self.check()
            config = service.parse_weixin(json.dumps(data).encode())
            service._write(self.directory / service.WEIXIN_CONFIG, config, create=True)
            self.finish("saved")

    def dingtalk(self):
        from . import dingtalk_login

        path = self.directory / service._CONFIG
        if self.resume:
            config, state = service._load(path)
            if not config:
                return "unsafe"
        else:
            if _status(self.directory, self.manager.root, self.channel)["configured"]:
                return "occupied"
            try:
                client, secret, corp = dingtalk_login.run(self.show, self.ask, self.stop)
            except dingtalk_login.Error as error:
                return error.kind
            # The persistent hash identifies a generation. Desktop pairing
            # uses a separate, revocable challenge that never enters storage.
            config = service._parse(json.dumps(dict(clientId=client, clientSecret=secret, corpId=corp,
                                    pairHash=secrets.token_hex(32), pairExpires=1)).encode())
            with self.changed:
                if self.stop.is_set() or not self.committed:
                    return "uncertain"
                service._write(path, config, create=True)
                self.committed = False
                self.deadline = time.monotonic() + _TTL
        with self.changed:
            self.check()
            code = secrets.token_urlsafe(12)
            self.deadline = time.monotonic() + _TTL
            self.generation = config["pairHash"]
            self.digest = hashlib.sha256(code.encode()).hexdigest()
            self.show("pair", phrase="绑定 " + code)
        while not self.stop.wait(1):
            if time.monotonic() >= self.deadline:
                return "timeout"
            status = _status(self.directory, self.manager.root, self.channel)
            if status["paired"]:
                return "connected" if status["connected"] else "saved"
            if not status["configured"]:
                return "failed"
        return "cancelled"

    def run(self):
        try:
            if self.channel == "weixin":
                result = weixin_login.login(self.directory, self.show, self.pin,
                                            lambda delay=0: self.stop.wait(delay), self.write_weixin)
            else:
                result = self.dingtalk()
        except FileExistsError:
            result = "occupied"
        except TimeoutError:
            result = "timeout"
        except ilink.Error as error:
            result = "offline" if error.kind == "offline" else "failed"
        except OSError:
            result = "unsafe"
        except ImportError:
            result = "missing_dependency"
        except Exception:
            # Provider exceptions may contain credentials or authorization URLs.
            result = "failed"
        with self.changed:
            if not self.stop.is_set():
                if self.committed and result not in ("approval", "denied"):
                    result = "uncertain"
                self.finish(result)
