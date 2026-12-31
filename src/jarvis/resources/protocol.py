"""One authenticated resource operation on one bounded data channel."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import math
import re
import select
import socket
import struct
import threading
from time import monotonic


MAX_JSON = 1024 * 1024
MAX_DATA = 2 * 1024 * 1024
ROLES = ("mac", "windows", "server")
SIBLING = {"mac": "windows", "windows": "mac"}
HEADER = "X-Jarvis-Resources"
VERSION = "1"
_CODE = re.compile(r"[a-z0-9_]{1,48}")
_BINDING = re.compile(r"[0-9a-f]{64}")
_ACTION = re.compile(r"[a-z][a-z0-9_]{0,31}\.[a-z][a-z0-9_]{0,47}")
_HEADER = struct.Struct("!4sII")
_MAGIC = b"JRS1"
_TRANSFER = 45
# A resumed begin/abort can also hash a published file to recover a lost receipt.
_LONG = frozenset(("files.digest", "files.commit", "files.begin", "files.abort"))
_caller = ContextVar("resource_caller", default=None)
_pins = ContextVar("resource_pins", default={})
_cancel = ContextVar("resource_digest_cancel", default=None)
_guards = ContextVar("resource_guards", default=())
_checking = ContextVar("resource_guard_check", default=False)


class ResourceError(Exception):
    """Only a short, stable error code may travel back to a caller."""

    def __init__(self, code: str):
        self.code = code if isinstance(code, str) and _CODE.fullmatch(code) else "io"
        super().__init__(self.code)


class Lease:
    """A disable followed by a new grant must not revive an old request."""

    def __init__(self, host):
        self.host = host
        self.epoch = host.epoch if host is not None else -1

    def active(self, current):
        return (current is not None and current is self.host
                and current.enabled and current.epoch == self.epoch)


def binding(scope: str) -> str:
    """An opaque registration identifier, independent of a connection or token."""
    if not isinstance(scope, str) or not _BINDING.fullmatch(scope):
        raise ResourceError("denied")
    return hashlib.sha256(b"Jarvis Resources 1\0" + scope.encode("ascii")).hexdigest()


def valid_binding(identity) -> bool:
    return isinstance(identity, str) and bool(_BINDING.fullmatch(identity))


def expect(role: str, identity: str):
    """Enforce the initiating job's identity again on the selected route."""
    if role not in ROLES or not valid_binding(identity):
        raise ResourceError("offline")
    if _pins.get().get(role, identity) != identity:
        raise ResourceError("changed")


@contextmanager
def pinned(registrations):
    """Bind a multi-operation transfer to its original enrolled devices."""
    for role, identity in registrations.items():
        expect(role, identity)
    token = _pins.set({**_pins.get(), **registrations})
    try:
        yield
    finally:
        _pins.reset(token)


@contextmanager
def cancel_digest(event: threading.Event):
    """Let the transfer queue interrupt read-only hashing, never a mutation."""
    token = _cancel.set(event)
    try:
        yield
    finally:
        _cancel.reset(token)


@contextmanager
def guarded(allowed: Callable[[], bool]):
    """Restrict work to a live workflow step, including any nested RPCs.

    Predicates run without a protocol lock. Use local checks, never another
    RPC. Only True grants access. A new grant cannot revive a revoked scope.
    """
    if not callable(allowed):
        raise ResourceError("denied")
    revoked = threading.Event()
    token = _guards.set(((allowed, revoked), *_guards.get()))
    try:
        yield
    finally:
        # A copied context can outlive the worker that created it.
        revoked.set()
        _guards.reset(token)


def _active(guards):
    if not guards:
        return not _checking.get()
    if _checking.get() or any(revoked.is_set() for _, revoked in guards):
        return False
    token = _checking.set(True)
    try:
        # Check the innermost transport first. An outer workflow may have
        # been cancelled during a blocking registration lookup.
        for allowed, revoked in guards:
            try:
                valid = allowed() is True
            except Exception:
                valid = False
            if not valid:
                revoked.set()
                return False
        # A copied scope may have expired while a different guard ran.
        return not any(revoked.is_set() for _, revoked in guards)
    finally:
        _checking.reset(token)


@contextmanager
def _monitor(action, allowed):
    event = _cancel.get() if action == "files.digest" else None

    def connected():
        if event is None:
            return allowed()
        return not event.is_set() and allowed() and not event.is_set()

    def live():
        # Honor guards added inside this operation. A bare callback passed
        # to a different worker cannot authorize work outside its context.
        guards = _guards.get()
        return any(check is connected for check, _ in guards) and _active(guards)

    with guarded(connected):
        try:
            yield live
        except ResourceError:
            if event is not None and event.is_set():
                raise ResourceError("cancelled") from None
            raise


def registration(source: str) -> str:
    """Return the authenticated caller's registration inside a dispatch."""
    context = _caller.get()
    return context[1] if context and source == context[0] and not context[2].is_set() else ""


def authorized() -> bool:
    """Long operations can recheck their initiating grant before mutating state."""
    return _active(_guards.get())


@contextmanager
def caller(role, identity, allowed, *, action=None):
    ended = threading.Event()
    with _monitor(action, allowed) as live:
        token = _caller.set((role, identity, ended))
        try:
            yield live
        finally:
            ended.set()
            _caller.reset(token)


def dispatch(host, source, action, params, data, allowed):
    """Enter the host only with a transport-proven role and live registration."""
    role, identity = source
    with caller(role, identity, allowed, action=action) as live:
        if not live():
            raise ResourceError("denied")
        with pinned({role: identity}):
            result = host.dispatch(role, action, params, data)
        if not live():
            raise ResourceError("uncertain")
        return result


def _require(test):
    if not test:
        raise ResourceError("invalid")


def _unique(pairs):
    value = dict(pairs)
    _require(len(value) == len(pairs))
    return value


def _tree(value):
    # Check containers and strings on both sides. In particular, a compact
    # object with repeated references must not expand without bound in dumps.
    nodes, budget = 65536, MAX_JSON

    def visit(item, depth):
        nonlocal nodes, budget
        nodes -= 1
        _require(nodes >= 0 and depth <= 32)
        kind = type(item)
        if kind is dict:
            for key, child in item.items():
                _require(type(key) is str)
                visit(key, depth + 1)
                visit(child, depth + 1)
        elif kind in (list, tuple):
            for child in item:
                visit(child, depth + 1)
        elif kind is str:
            budget -= len(item)
            _require(budget >= 0)
            item.encode("utf-8")
        elif kind is int:
            _require(item.bit_length() <= 64)
        elif kind is float:
            _require(math.isfinite(item))
        else:
            _require(item is None or kind is bool)

    _require(type(value) is dict)
    visit(value, 0)


def pack(value: dict, data: bytes = b"") -> bytes:
    """Encode one header, JSON document and optional uninterpreted byte block."""
    _require(type(data) is bytes and len(data) <= MAX_DATA)
    try:
        _tree(value)
        raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise ResourceError("invalid") from None
    _require(0 < len(raw) <= MAX_JSON)
    return _HEADER.pack(_MAGIC, len(raw), len(data)) + raw + data


class _Stream:
    """One owner per app socket. Bound stalls, partial reads and grant lifetime."""

    def __init__(self, sock, allowed):
        self.sock = sock
        self.allowed = allowed
        self.written = False
        self.check_at = 0.

    def _timeout(self, deadline):
        now = monotonic()
        if now >= self.check_at:
            if not self.allowed():
                raise PermissionError
            self.check_at = now + .75
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.sock.settimeout(min(1., remaining))

    def write(self, packet, timeout=_TRANSFER):
        deadline = monotonic() + timeout
        view = memoryview(packet)
        self.check_at = 0.
        while view:
            self._timeout(deadline)
            try:
                count = self.sock.send(view)
            except socket.timeout:
                continue
            if not count:
                raise EOFError
            self.written = True
            view = view[count:]

    def _read(self, length, deadline):
        data = bytearray(length)
        view = memoryview(data)
        while view:
            self._timeout(deadline)
            try:
                count = self.sock.recv_into(view)
            except socket.timeout:
                continue
            if not count:
                raise EOFError
            view = view[count:]
        return bytes(data)

    def read(self, wait=0):
        self.check_at = 0.
        deadline = monotonic() + _TRANSFER + wait
        magic, size, count = _HEADER.unpack(self._read(_HEADER.size, deadline))
        _require(magic == _MAGIC and 0 < size <= MAX_JSON and count <= MAX_DATA)
        deadline = min(deadline, monotonic() + _TRANSFER)
        try:
            value = json.loads(self._read(size, deadline).decode("utf-8"), object_pairs_hook=_unique)
            _tree(value)
        except (ValueError, OverflowError, RecursionError):
            raise ResourceError("invalid") from None
        return value, self._read(count, deadline)

    def live(self):
        # No second operation belongs on this stream. An EOF or extra bytes
        # also let a long-running handler notice a closed or malformed caller.
        try:
            return self.allowed() and not select.select([self.sock], [], [], 0)[0]
        except (OSError, ValueError):
            return False


def _validate(target, identity, action, params):
    _require(target in ROLES and valid_binding(identity) and isinstance(action, str)
             and _ACTION.fullmatch(action) and type(params) is dict)


def request(sock, target, identity, action, params, data, allowed, *, source=None):
    """Consume an allocated channel once. Never retry an ambiguous request."""
    initiating = _guards.get()
    with sock, _monitor(action, allowed) as live:
        expect(target, identity)
        _validate(target, identity, action, params)
        body = dict(target=target, binding=identity, action=action, params=params)
        if source is not None:  # The authenticated server alone can vouch for an origin.
            body.update(source=source[0], origin=source[1])
        packet = pack(body, data)
        wire = _Stream(sock, live)
        try:
            wire.write(packet)
            reply, block = wire.read(3600 if action in _LONG else 90)
            if not live():
                raise PermissionError
        except (EOFError, OSError, ResourceError):
            if not wire.written and not _active(initiating):
                raise ResourceError("denied") from None
            raise ResourceError("uncertain" if wire.written else "offline") from None
        if set(reply) == {"result"} and type(reply["result"]) is dict:
            return reply["result"], block
        if (not block and set(reply) == {"error"} and isinstance(reply["error"], str)
                and _CODE.fullmatch(reply["error"])):
            raise ResourceError(reply["error"])
        raise ResourceError("uncertain")


def _serve(sock, source, allowed, route):
    """Source is fixed by the link, except on a server-to-desktop forwarding hop."""
    with sock:
        wire = _Stream(sock, allowed)
        try:
            body, data = wire.read()
            if source is None:
                source = body.pop("source", None), body.pop("origin", None)
                _require(source[0] in ROLES and valid_binding(source[1]))
            _require(set(body) == {"target", "binding", "action", "params"})
            args = body["target"], body["binding"], body["action"], body["params"]
            _validate(*args)
            if not wire.live():
                return
            try:
                result, block = route(source, *args, data, wire.live)
            except OSError:
                raise ResourceError("io") from None
            try:
                _require(type(result) is dict)
                response = pack({"result": result}, block)
            except ResourceError:
                raise ResourceError("uncertain") from None
        except ResourceError as exc:
            response = pack({"error": ResourceError(exc.code).code})
        except (EOFError, OSError):
            return
        except Exception:
            # Never disclose handler messages, file paths, or credential data.
            response = pack({"error": "uncertain"})
        if wire.live():
            try:
                wire.write(response)
            except (EOFError, OSError):
                pass


class Receiver:
    """Bound all workers across reconnects, even when a handler takes a long time."""

    def __init__(self, limit=10):
        self.slots = threading.BoundedSemaphore(limit)

    def accept(self, sock, source, allowed, route):
        if not self.slots.acquire(False):
            raise OSError("Resource capacity reached")

        def run():
            try:
                _serve(sock, source, allowed, route)
            finally:
                self.slots.release()

        try:
            threading.Thread(target=run, daemon=True, name="Jarvis resource").start()
        except RuntimeError:
            self.slots.release()
            raise OSError("Resource capacity reached") from None
