"""Private, explicitly selected models. Independent of the Codex composer."""
import threading

from ...resources.protocol import valid_binding
from ..values import require, validate_request_id
from . import _profile, _registry
from ._transport import Call


class _State:
    def __init__(self):
        self.lock = threading.Lock()
        self.active = {}
        self.media = {}
        self.closed = False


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
        state.media.clear()
        for call in state.active.values():
            call.cancel()


def _identity(store, device, authorize):
    if authorize is not None and authorize() is False:
        raise PermissionError
    identity = getattr(store, "employee_identity", None)
    owner = identity(device) if identity else None
    if not valid_binding(owner):
        raise PermissionError
    return owner


def handle(store, device, req, *, authorize=None):
    """POST /api/models. A grant never follows a recycled desktop role."""
    require(device in ("windows", "mac") and isinstance(req, dict))
    action = req.get("action")
    media = isinstance(action, str) and action.startswith("media.")
    require(media or action in ("read", "save", "remove", "ask", "cancel"))
    owner = _identity(store, device, authorize)

    def check():
        if _identity(store, device, authorize) != owner:
            raise PermissionError

    if media:
        from . import _media_api
        return _media_api.handle(_state(store), store.root, device, owner, req, check)

    if action == "read":
        require(req == {"action": "read"})
    if action == "ask":
        content = _profile.content(req)
    if action == "cancel":
        require(set(req) == {"action", "requestId"})
        validate_request_id(req["requestId"])

    state = _state(store)
    with state.lock:
        check()
        require(not state.closed, "服务暂不可用，请稍后重试")
        live = state.active.get(device)
        if live and live.owner != owner:
            live.cancel()
            live = None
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
            if live and action in ("save", "remove"):
                key = req["id"] if action == "remove" else result["id"]
                if key == live.model_id:
                    live.cancel()
            return result
        state.active[device] = call

    try:
        answer = call.run(selected, content, check)
        # Only the chosen profile reached the transport. Also refuse echoes
        # of this registration's other saved keys before returning any text.
        require(not any(_profile.contains_key(p["apiKey"], answer) for p in rows.values()
                        if p["id"] != selected["id"]), "模型没有返回有效的文本回答")
        with state.lock:
            check()
            call.check()
            # Completing a request and clearing its cancellation target are
            # one transition. A late cancel cannot claim success afterward.
            del state.active[device]
            return dict(id=selected["id"], requestId=call.request_id, answer=answer)
    finally:
        with state.lock:
            if state.active.get(device) is call:
                del state.active[device]
