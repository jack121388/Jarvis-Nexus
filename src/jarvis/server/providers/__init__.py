"""Private, explicitly selected models. Independent of the Codex composer."""
from contextlib import ExitStack
import threading
import time

from ...resources.protocol import valid_binding
from ..values import require, validate_request_id
from . import _profile, _registry
from ._transport import Call


_LIFETIME = 300
_PER_DEVICE = 8
_INVALID = "模型没有返回有效的文本回答"


class _State:
    def __init__(self):
        self.lock = threading.Lock()
        self.active = {}
        self.grants = {}
        self.revisions = {}
        self.answers = {}
        self.answer_lease = None
        self.media = {}
        self.closed = False

    def release_if_empty(self):
        if self.answer_lease is not None and not any(self.answers.values()):
            self.answer_lease.close()
            self.answer_lease = None

    def revoke(self, device):
        self.grants.pop(device, None)
        self.revisions.pop(device, None)
        self.answers.pop(device, None)
        self.release_if_empty()
        self.media.pop(device, None)
        live = self.active.pop(device, None)
        if live:
            live.cancel()

    def bind(self, device, owner, epoch):
        require(not self.closed, "服务暂不可用，请稍后重试")
        if device in self.grants and self.grants[device] != (owner, epoch):
            self.revoke(device)
        self.grants[device] = owner, epoch

    def expire(self):
        now = time.monotonic()
        for answers in self.answers.values():
            for key, (until, _, _) in tuple(answers.items()):
                if now >= until:
                    del answers[key]
        self.release_if_empty()

    def remember(self, device, call, answer, lease=None):
        # Immutable, validated text only. Never retain a Call, profile, original
        # request, image, transport exception, or reference to the HTTP handler.
        answers = self.answers.setdefault(device, {})
        if len(answers) >= _PER_DEVICE:
            del answers[next(iter(answers))]
        answers[call.request_id] = (time.monotonic() + _LIFETIME, call.model_id, answer)
        # Transfer one live directory lock to the entire recovery cache under
        # state.lock. Other calls keep their own locks until they finish.
        if lease is not None and self.answer_lease is None:
            self.answer_lease = lease.pop_all()

    def status(self, device, request):
        live = self.active.get(device)
        if live and live.request_id == request:
            return dict(requestId=request, status="pending", id=live.model_id)
        entry = self.answers.get(device, {}).get(request)
        if entry:
            return dict(requestId=request, status="completed", id=entry[1], answer=entry[2])
        # A durable reservation proves neither delivery nor billing. Absence
        # also includes a racing ask. Neither case is permission to resend.
        return dict(requestId=request, status="unknown")


def _state(store):
    # Never hold the conversation lock during model storage or networking.
    with store.lock:
        if not hasattr(store, "_provider_state"):
            store._provider_state = _State()
        return store._provider_state


def close(store):
    state = _state(store)
    with state.lock:
        state.closed = True
        state.answers.clear()
        state.release_if_empty()
        state.grants.clear()
        state.revisions.clear()
        state.media.clear()
        for call in state.active.values():
            call.cancel()


def expire(store):
    """Release idle answers without blocking the server's accept loop."""
    state = getattr(store, "_provider_state", None)
    if state and state.lock.acquire(False):
        try:
            state.expire()
        finally:
            state.lock.release()


def revoke(store, device, *, grant=None):
    state = getattr(store, "_provider_state", None)
    if state:
        with state.lock:
            current = state.grants.get(device)
            # Late rejection of a previous grant cannot cancel its successor.
            if grant is None or (current and current[1] == grant[1] and grant[0] in (None, current[0])):
                state.revoke(device)


def _identity(store, device, authorize):
    if authorize is not None and authorize() is False:
        raise PermissionError
    identity = getattr(store, "employee_identity", None)
    owner = identity(device) if identity else None
    if not valid_binding(owner):
        raise PermissionError
    return owner


def handle(store, device, req, *, authorize=None, epoch=None):
    """POST /api/models. A grant never follows a recycled desktop role."""
    require(device in ("windows", "mac") and isinstance(req, dict))
    action = req.get("action")
    require(isinstance(action, str) and (action.startswith("media.")
            or action in ("read", "save", "remove", "ask", "cancel", "status")))
    owner = None
    try:
        owner = _identity(store, device, authorize)
        if action == "ask" and (guard := getattr(store, "_provider_upgrade_guard", None)):
            # Acquire before opening the model DB. A wizard already holding the
            # exclusive lock wins without consuming the request ID.
            with ExitStack() as lease:
                try:
                    lease.enter_context(guard())
                except OSError:
                    raise ValueError("服务暂不可用，请稍后重试") from None
                return _dispatch(store, device, req, authorize, owner, epoch, lease)
        return _dispatch(store, device, req, authorize, owner, epoch)
    except PermissionError:
        revoke(store, device, grant=(owner, epoch))
        raise


def _dispatch(store, device, req, authorize, owner, epoch, lease=None):
    action = req["action"]

    def check():
        if _identity(store, device, authorize) != owner:
            raise PermissionError

    if action.startswith("media."):
        from . import _media_api
        state = _state(store)
        with state.lock:
            check()
            state.bind(device, owner, epoch)
        return _media_api.handle(state, store.root, device, owner, req, check)

    if action == "read":
        require(req == {"action": "read"})
    if action == "ask":
        content = _profile.content(req)
    if action in ("cancel", "status"):
        require(set(req) == {"action", "requestId"})
        validate_request_id(req["requestId"])

    state = _state(store)
    with state.lock:
        check()
        state.bind(device, owner, epoch)
        state.expire()
        if action == "status":
            result = state.status(device, req["requestId"])
            check()
            return result
        live = state.active.get(device)
        if live and action == "cancel" and live.request_id == req["requestId"]:
            live.cancel()
            return dict(cancelled=True)

        with _registry.database(store.root) as db:
            revision, rows = _registry.load(db, device, owner)
            if action == "read":
                result = _registry.reply(revision, rows)
            elif action == "cancel":
                # The stop request can overtake the ask on a separate socket.
                early = _registry.reserve(db, owner, req["requestId"], cancel=True)
                result = dict(cancelled=early)
            else:
                _registry.check_revision(req, revision)
                if action == "ask":
                    require(not live, "已有问题等待模型回复，请先停止或等待完成")
                    selected = _profile.select(req, rows)
                    _registry.reserve(db, owner, req["requestId"])
                    call = Call(owner, req["requestId"], selected["id"])
                else:
                    result = _registry.save(db, device, owner, req, revision, rows)
            check()
        if action != "ask":
            if action in ("save", "remove"):
                key = req["id"] if action == "remove" else result["id"]
                # Retire this profile immediately. An unrelated profile can
                # also introduce a protected key after a reply was validated.
                secret = rows[key]["apiKey"] if key in rows else ""
                answers = state.answers.get(device, {})
                for request, (_, model, text) in tuple(answers.items()):
                    if model == key or _profile.contains_key(secret, text):
                        del answers[request]
                state.release_if_empty()
                state.revisions[device] = result["revision"]
                if live and key == live.model_id:
                    live.cancel()
            return result
        state.active[device] = call
        state.revisions[device] = revision

    try:
        answer = call.run(selected, content, check)
        # Validate before publishing either the response or the recovery copy.
        require(isinstance(answer, str) and 0 < len(answer) <= 65536 and answer.strip()
                and "\0" not in answer and not any(_profile.contains_key(p["apiKey"], answer)
                                                  for p in rows.values()), _INVALID)
        answer.encode("utf-8")
        with state.lock:
            check()
            call.check()
            if state.closed or state.active.get(device) is not call:
                raise PermissionError
            if state.revisions[device] != revision:
                # An unrelated profile may have changed during the network
                # call. Check its new key without holding it in the receipt.
                with _registry.database(store.root) as db:
                    _, latest = _registry.load(db, device, owner)
                    require(latest.get(call.model_id) == selected
                            and not any(_profile.contains_key(p["apiKey"], answer)
                                        for p in latest.values()), _INVALID)
                    check()
                    call.check()
            # Completing a request and clearing its cancellation target are
            # one transition. A late cancel cannot claim success afterward.
            state.remember(device, call, answer, lease)
            del state.active[device]
            return dict(id=selected["id"], requestId=call.request_id, answer=answer)
    finally:
        with state.lock:
            if state.active.get(device) is call:
                del state.active[device]
