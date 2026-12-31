"""A bounded source download lease for each authenticated execution device."""
from __future__ import annotations

from base64 import b64encode
from dataclasses import dataclass, field
from hashlib import sha256
import threading
from time import monotonic

from ...resources import _workflow_source as wire
from ...resources.files_paths import require
from ...resources.protocol import ResourceError
from ..values import uid
from ._source_target import Target, lookup
from .validation import identifier


def _validate(req):
    fields = {"action", "run", "version", "step"}
    identifier(req.get("run"))
    identifier(req.get("version"))
    if req["action"] == "source":
        require(req.keys() == fields)
        return
    fields.add("token")
    identifier(req.get("token"))
    if req["action"] == "source_read":
        require(req.keys() == fields | {"offset"} and type(req["offset"]) is int
                and 0 <= req["offset"] < wire.MAX_REVIEW and req["offset"] % wire.CHUNK == 0)
    else:
        require(req["action"] == "source_confirm"
                and req.keys() == fields | {"digest", "origin", "commit"})


def _grant(service, target, host):
    """No HTTP callback or database transaction survives on the download thread."""
    device = target.fields["role"]
    require(not service.scheduler.stopped.is_set() and host is service.store.resources and host.enabled
            and all(host.binding(k) == pin for k, pin in target.pins.items()), "denied")
    status = getattr(getattr(host, "transport", None), "task_status", None)
    if callable(status):
        state, stamp = status(device, target.pins[device])
    else:
        state, stamp = host.status(device), None
    if state != "server":
        raise ResourceError(state if state in ("denied", "changed", "unsupported") else "offline")
    require(host.available(device) and host.available("server"), "offline")
    return host.epoch, stamp


@dataclass(repr=False)
class _Ticket:
    target: Target
    host: object
    grant: tuple
    token: str = field(default_factory=uid)
    stop: threading.Event = field(default_factory=threading.Event)
    pending: bool = True
    error: str = ""
    raw: bytes = b""
    checksum: str = ""
    sent: int = 0
    delivered: bool = False
    until: float = 0

    def clear(self):
        self.stop.set()
        self.raw = b""

    def poll(self):
        # A large archive can take minutes. Continue only while an authorized
        # reviewer is polling. A closed window must not keep consuming traffic.
        if self.target.large:
            now = monotonic()
            if self.until and self.until <= now:
                self.clear()
                raise ResourceError("changed")
            self.until = now + 30
        return {"pending": self.token}


class Reviews:
    """One in-flight fetch per target, never a command or a grant endpoint."""

    def __init__(self, service):
        self.service = service
        self.lock = threading.Lock()
        self.slots = {}
        self.closed = False

    def close(self):
        with self.lock:
            self.closed = True
            for ticket in self.slots.values():
                ticket.clear()
            self.slots.clear()

    def invalidate(self, run, version):
        """Discard the transfer when the owner changes this exact run."""
        with self.lock:
            for device, ticket in tuple(self.slots.items()):
                fields = ticket.target.fields
                if fields["run"] == run and fields["version"] == version:
                    ticket.clear()
                    del self.slots[device]

    def _prepare(self, device, ticket):
        def allowed():
            try:
                return (not ticket.stop.is_set()
                        and (not ticket.target.large or monotonic() < ticket.until)
                        and _grant(self.service, ticket.target, ticket.host) == ticket.grant)
            except (OSError, ValueError, ResourceError):
                return False

        try:
            review = ticket.target.read(allowed)
            raw = wire.encode_review(review)
            checksum = sha256(raw).hexdigest()
            require(allowed(), "denied")
        except Exception as exc:
            with self.lock:
                ticket.pending = False
                ticket.error = exc.code if isinstance(exc, ResourceError) else "io"
            return
        with self.lock:
            if ticket.stop.is_set():
                return
            ticket.pending = False
            ticket.raw, ticket.checksum = raw, checksum
            ticket.until = monotonic() + 300
        # Do not retain an unapproved archive if the reviewer closed the app.
        del raw, review
        if not ticket.stop.wait(300):
            with self.lock:
                if self.slots.get(device) is ticket and not ticket.delivered:
                    ticket.clear()
                    self.slots.pop(device)

    def _start(self, device, target, host, grant):
        current = self.slots.get(device)
        if current:
            if current.pending and not current.stop.is_set():
                require(current.target == target and current.host is host and current.grant == grant,
                        "busy")
                return current.poll()
            current.clear()
        ticket = self.slots[device] = _Ticket(target, host, grant)
        reply = ticket.poll()
        try:
            threading.Thread(target=self._prepare, args=(device, ticket),
                             name="jarvis-source-review", daemon=True).start()
        except RuntimeError:
            self.slots.pop(device)
            raise ResourceError("busy") from None
        return reply

    def _serve(self, device, req, target, host, grant):
        with self.lock:
            require(not self.closed, "denied")
            if req["action"] == "source":
                return self._start(device, target, host, grant)
            ticket = self.slots.get(device)
            require(ticket and req["token"] == ticket.token and ticket.target == target
                    and ticket.host is host and ticket.grant == grant, "changed")
            if ticket.error:
                self.slots.pop(device)
                raise ResourceError(ticket.error)
            if req["action"] == "source_confirm":
                require(ticket.delivered and monotonic() < ticket.until
                        and all(req[k] == target.fields[k] for k in ("digest", "origin", "commit")),
                        "changed")
                return dict(target.fields, confirmed=True)
            offset = req["offset"]
            if ticket.pending:
                require(offset == 0)
                return ticket.poll()
            size = len(ticket.raw)
            require(monotonic() < ticket.until and offset <= ticket.sent and offset < size, "changed")
            data = ticket.raw[offset:offset + wire.CHUNK]
            ticket.sent = max(ticket.sent, offset + len(data))
            if ticket.sent == size:
                ticket.delivered = True
                ticket.until = monotonic() + 1800
                ticket.clear()
        return dict(token=ticket.token, offset=offset, size=size, sha256=ticket.checksum,
                    data=b64encode(data).decode("ascii"))

    def handle(self, device, req, authorize):
        service = self.service

        def current():
            with service.store.lock:
                pins = service._viewer(device, authorize)[1]
                return lookup(service.db, pins, device, req["run"], req["step"], req["version"])

        try:
            _validate(req)
            target = current()
            host = service.store.resources
            grant = _grant(service, target, host)
            reply = self._serve(device, req, target, host, grant)
            try:
                require(target == current() and grant == _grant(service, target, host), "changed")
            except (ResourceError, ValueError, PermissionError):
                # A concurrent control can commit between lookup and _start.
                if req["action"] == "source":
                    with self.lock:
                        ticket = self.slots.get(device)
                        if ticket and reply["pending"] == ticket.token:
                            ticket.clear()
                            del self.slots[device]
                raise
            return reply
        except ResourceError as exc:
            return {"unavailable": exc.code}
