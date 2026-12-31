"""Power management for one authenticated Jarvis endpoint.

To wake an enrolled device via S, pin S and the target registration. While
both are online, call S power.enroll {target, identity, confirmed: true}.
S itself fetches power.adapters directly from that pinned device. Later, even
if the target is offline, call S power.relay {target, identity}. Only with a
ready result and explicit user confirmation, call S power.wake with those
two fields, profile from the current result and confirmed: true. A desktop
can serve as the relay in exactly the same way. Never retry a lost receipt.
"sent" means a single UDP packet, not that the machine came online.

Only a desktop can opt a profile into task-triggered wake (power.automatic).
The task runner on S uses wake_required() after validating that its user
explicitly selected this enrolled target. Scheduled wakes are owned by the
chosen relay (power.schedule_wake and power.cancel_wake).

Endpoints advertising can_postpone accept the current ticket as "replace"
on a schedule request. Only the original caller may move that same action
later. The new ticket invalidates every outstanding request for the old one.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import threading
import time

from . import power_lan as lan, power_native as native, protocol
from .protocol import ResourceError

GRACE = 10
MAX_DELAY = 30 * 86400
PROFILE_TTL = 30 * 86400
SEND_INTERVAL = 15
_LATE_LIMIT = 30
_MAX_AGE = PROFILE_TTL
_TICKET = re.compile("[0-9a-f]{32}")


def _check(value, code="invalid"):
    if not value:
        raise ResourceError(code)


def _ticket(value):
    return isinstance(value, str) and bool(_TICKET.fullmatch(value))


def response_metadata(response, *, write=False):
    """Power RPCs have exactly one metadata dictionary and no binary body."""
    _check(type(response) is tuple and len(response) == 2 and type(response[0]) is dict
           and type(response[1]) is bytes and not response[1], "uncertain" if write else "protocol")
    return response[0]


def _fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate wake profile field")
    return fields


def _compatible_job(job):
    # Version 1 clients reject the entire status (including Cancel) for an
    # unknown operation. Expose hibernation as a sleep mode on status reads
    # only. Scheduling always requires the explicit "hibernate" operation.
    if job and job["operation"] == "hibernate":
        return dict(job, operation="sleep", sleep_mode="hibernate")
    return job


def _adapter(value):
    return (type(value) is dict and value.keys() == {"mac", "lan", "medium", "wake"}
            and value["medium"] in lan.MEDIA and value["wake"] in lan.STATES
            and protocol.valid_binding(value["lan"]) and bool(value["mac"])
            and lan.mac_address(value["mac"]) == value["mac"])


def _match(card, interfaces):
    # Never wake this relay through one of its other interfaces.
    if any(item.mac == card["mac"] for item in interfaces):
        return None
    return next((item for item in interfaces if item.lan == card["lan"]), None)


def wake_required(host, target, identity, relays=None):
    """One attempt from S for a user-approved task requiring a specific offline desktop.

    Run on a worker. Verify the target comes online and is still enrolled
    separately before starting the task. Never retry a lost write receipt.
    """
    _check(target in tuple(protocol.SIBLING) and protocol.valid_binding(identity))
    _check(host is not None and host.role == "server" and host.enabled, "denied")
    lease = protocol.Lease(host)
    candidates = ("server", protocol.SIBLING[target])
    if relays is None:
        relays = candidates
    _check(type(relays) in (list, tuple) and len(relays) <= 2 and all(key in candidates for key in relays))
    server = host.binding("server")

    def verify():
        _check(protocol.authorized() and lease.active(host) and protocol.valid_binding(server), "denied")
        _check(host.binding("server") == server and host.binding(target) == identity, "changed")
        _check(host.transport.status(target) == "offline", "changed")

    verify()
    query = dict(target=target, identity=identity)
    reason = "no_relay"
    for relay in dict.fromkeys(relays):
        binding = host.binding(relay)
        if not protocol.valid_binding(binding):
            continue
        with protocol.pinned({"server": server, target: identity, relay: binding}):
            verify()
            try:
                route = response_metadata(host.call(relay, "power.relay", query))
            except (ResourceError, OSError):
                # A failed read is safe to skip. Never repeat an attempted send.
                continue
            if (route.get("state") != "ready"
                    or route.get("wake", "unknown") not in ("on", "unknown") or not _ticket(route.get("profile"))):
                continue
            if route.get("automatic") is not True:
                reason = "denied"
                continue
            verify()
            _check(host.binding(relay) == binding, "changed")
            try:
                # A task can be cancelled while the local relay is discovering
                # interfaces, or while a remote channel is opening.
                with protocol.guarded(lambda: lease.active(host)):
                    response = host.call(relay, "power.wake_required", dict(query, profile=route["profile"]))
            except OSError:
                raise ResourceError("uncertain") from None
            _check(response_metadata(response, write=True) == {"state": "sent"}, "uncertain")
            return {"state": "sent", "relay": relay}
    verify()
    raise ResourceError(reason)


@dataclass(frozen=True)
class _Job:
    operation: str
    when: int
    source: str
    identity: str
    destination: str
    target: str
    binding: str
    profile: str
    ticket: str = field(default_factory=lambda: secrets.token_hex(16))
    stopped: threading.Event = field(default_factory=threading.Event)
    earliest: float = 0.

    def status(self):
        return dict(operation=self.operation, when=self.when, source=self.source, id=self.ticket)


class Service:
    """One cancellable job per target. Never replay a power action after a restart."""

    def __init__(self, root: Path, role: str):
        self.root, self.role = root, role
        self._identity = lambda role: ""
        self._peer_status = None
        self._call = None
        self._lock = threading.RLock()
        self._enabled = self._closed = self._running = False
        self._generation = 0
        self._jobs, self._last = {}, {}
        self._upgrade_guard = None
        self._lease = ExitStack()
        self._next_send = 0.
        self._next_auto = {}
        self._enrolling = set()

    def set_call(self, call):
        self._call = call

    def set_identity(self, callback):
        self._identity = callback

    def set_status(self, callback):
        self._peer_status = callback

    def set_upgrade_guard(self, guard):
        """The wizard server supplies its installation lock before enabling RPCs."""
        self._upgrade_guard = guard

    def busy(self):
        # A snapshot for UI and maintenance checks. Do not wait for a network
        # adapter or acquire a resource lock while holding the store lock.
        return bool(self._jobs) or self._running

    def close_for_update(self):
        """Commit the desktop handoff only if no accepted plan would be lost."""
        with self._lock:
            if self.busy():
                return False
            self.close()
            return True

    def set_enabled(self, enabled):
        with self._lock:
            if self._enabled != (enabled is True and not self._closed):
                self._generation += 1
            self._enabled = enabled is True and not self._closed
            if not self._enabled:
                for target in tuple(self._jobs):
                    self._finish(target, "cancelled")

    def close(self):
        with self._lock:
            self._closed = True
            self.set_enabled(False)

    def _authorize(self, source, generation):
        _check(generation == self._generation, "denied")
        _check(self._enabled and not self._closed and protocol.authorized(), "denied")
        identity = protocol.registration(source)
        _check(source in protocol.ROLES and protocol.valid_binding(identity)
               and self._identity(source) == identity, "denied")
        owner = self._identity(self.role)
        protocol.expect(self.role, owner)
        return identity, owner

    def dispatch(self, source, action, params, data=b""):
        _check(type(params) is dict and type(data) is bytes and not data)
        with self._lock:
            generation = self._generation
            identity, owner = self._authorize(source, generation)
        if action == "status":
            _check(not params)
            actions = native.capabilities()
            cards = lan.adapters(probe=True)
            first = cards[0] if cards else None
            info = dict(network=bool(first and first.lan), medium=first.medium if first else "",
                        wake=first.wake if first else "")
            with self._lock:
                self._authorize(source, generation)
                result = dict(actions=actions, adapter=info, can_postpone=True, **self._status(self.role))
        elif action == "schedule":
            keys = {"operation", "when", "confirmed"}
            if "replace" in params:
                _check(_ticket(params["replace"]))
                keys.add("replace")
            _check(params.keys() == keys and params["confirmed"] is True)
            operation, when = params["operation"], params["when"]
            _check(operation in native.ACTIONS and type(when) is int and when >= 0)
            state = native.capabilities((operation,))[operation]
            _check(state == "available", state)
            with self._lock:
                _check(self._authorize(source, generation) == (identity, owner), "changed")
                _check(not self._running, "busy")
                result = self._queue(operation, when, source, identity, owner, self.role, owner, "",
                                     params.get("replace"))
        elif action == "cancel":
            _check(params.keys() == {"id", "confirmed"} and params["confirmed"] is True and _ticket(params["id"]))
            with self._lock:
                self._authorize(source, generation)
                result = self._cancel(self.role, params["id"])
        elif action == "adapters":
            _check(params.keys() == {"confirmed", "networks"} and params["confirmed"] is True
                   and source != self.role)
            networks = params["networks"]
            _check(type(networks) is list and 1 <= len(networks) <= 16
                   and all(protocol.valid_binding(value) for value in networks))
            # Return no MAC addresses outside networks the relay already knows.
            cards = [item.profile() for item in lan.adapters(probe=True) if item.lan in networks]
            self._authorize(source, generation)
            result = {"adapters": cards}
        elif action in ("relay", "enroll", "forget", "wake", "automatic", "wake_required",
                        "schedule_wake", "cancel_wake"):
            result = self._relay(source, action, params, owner, generation)
        else:
            raise ResourceError("unsupported")
        return result, b""

    def _status(self, target):
        job = self._jobs.get(target)
        last = self._last.get(target)
        return dict(pending=_compatible_job(job.status()) if job else None,
                    last=_compatible_job(last.copy()) if last else None)

    def _queue(self, operation, when, source, identity, owner, target, binding, profile, replace=None):
        previous = self._jobs.get(target)
        if replace is None:
            _check(previous is None, "busy")
        else:
            _check(previous and previous.ticket == replace and previous.operation == operation
                   and previous.profile == profile and previous.when > time.time(), "changed")
            _check(previous.source == source and previous.identity == identity, "denied")
            _check(previous.destination == owner and previous.binding == binding, "changed")
            _check(when > previous.when, "power_time")
        now = math.ceil(time.time())
        _check(not when or GRACE <= when - now <= MAX_DELAY, "power_time")
        if operation == "wake":
            # All targets share one relay's send interval. Reject a known
            # conflict before replacing a cancellable ticket or promising it.
            _check(when - time.time() >= self._next_send - time.monotonic(), "rate_limited")
            _check(all(other is previous or other.operation != "wake" or abs(other.when - when) >= SEND_INTERVAL
                       for other in self._jobs.values()), "rate_limited")
        job = _Job(operation, when or now + GRACE, source, identity, owner, target, binding, profile,
                   earliest=time.monotonic() + GRACE)
        # Hold one shared lease across all targets and ticket replacements.
        # A server upgrade already in progress wins before we accept a plan.
        if self._upgrade_guard and not self.busy():
            try:
                self._lease.enter_context(self._upgrade_guard())
            except OSError:
                raise ResourceError("busy") from None
        self._jobs[target] = job
        try:
            self._start(job)
        except (OSError, RuntimeError):
            if previous:
                self._jobs[target] = previous
                job.stopped.set()
            else:
                self._finish(target, "power_failed")
            raise ResourceError("busy") from None
        if previous:
            previous.stopped.set()
        self._last.pop(target, None)
        return {"pending": job.status()}

    def _start(self, job):
        threading.Thread(target=self._fire, args=(job,), daemon=True, name="Jarvis power").start()

    def _cancel(self, target, ticket):
        _check(target in self._jobs and self._jobs[target].ticket == ticket, "changed")
        self._finish(target, "cancelled")
        return {"cancelled": True}

    def _finish(self, target, state):
        job = self._jobs.pop(target, None)
        if job:
            job.stopped.set()
            self._last[target] = dict(job.status(), state=state)
            if not self.busy():
                self._lease.close()

    def _valid_job(self, job):
        # The scheduling device may itself be asleep. A live revocation,
        # unlike being offline, invalidates its outstanding requests.
        if self._peer_status:
            self._target_state(job.source)
            if job.operation == "wake" and job.target != job.source:
                # A live denial must cancel the plan even if the target goes
                # offline again before the scheduled instant.
                self._target_state(job.target)
        return (self._jobs.get(job.target) is job and self._enabled and not self._closed
                and self._identity(job.source) == job.identity and self._identity(self.role) == job.destination
                and self._identity(job.target) == job.binding)

    def _fire(self, job):
        # The initiating RPC has ended. Revalidate the service grant and all
        # registrations independently, including after suspend or a clock jump.
        target = job.target
        earliest = job.earliest
        try:
            while True:
                # A wall-clock correction must not shorten the cancellation window.
                delay = max(job.when - time.time(), earliest - time.monotonic())
                if job.stopped.wait(max(0., min(15., delay))):
                    return
                with self._lock:
                    _check(self._valid_job(job), "changed")
                    remaining = job.when - time.time()
                    _check(remaining >= -_LATE_LIMIT, "missed")
                    if remaining > 0 or time.monotonic() < earliest:
                        continue
                    if job.operation != "wake":
                        # Once claimed, cancellation must report a conflict. Do
                        # not hold a lock while the OS suspends this thread.
                        self._running = True
                        self._finish(target, "submitting")
                        break
                interfaces = lan.adapters()
                with self._lock:
                    def due():
                        _check(self._valid_job(job), "changed")
                        _check(job.when <= time.time() <= job.when + _LATE_LIMIT, "missed")

                    due()
                    # A previous scheduled wake can submit a little late.
                    # Wait before this job's first attempt, still cancellable,
                    # then rediscover interfaces and check the deadline again.
                    if time.monotonic() < self._next_send:
                        earliest = self._next_send
                        continue
                    value = self._load(target, job.binding, job.destination)
                    _check(value and value["profile"] == job.profile, "changed")
                    self._send(value, interfaces, automatic=False, authorize=due)
                    self._finish(target, "sent")
                return
        except (ResourceError, OSError, RuntimeError) as error:
            with self._lock:
                if self._jobs.get(target) is job:
                    self._finish(target, error.code if isinstance(error, ResourceError) else "io")
            return
        state = "uncertain"
        try:
            state = native.submit(job.operation)
        except (OSError, RuntimeError, ResourceError):
            # An interrupted native call may already have submitted the job.
            pass
        finally:
            with self._lock:
                self._running = False
                self._last[target] = dict(job.status(), state=state)
                if not self.busy():
                    self._lease.close()

    def _path(self, target):
        return self.root / ("wake-" + target + ".json")

    def _load(self, target, identity, owner):
        path = self._path(target)
        try:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 2048
                    or getattr(info, "st_file_attributes", 0) & 0x400
                    or (os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
                return None
            with path.open("rb") as stream:
                value = json.loads(stream.read(2049), object_pairs_hook=_fields)
            fields = {"owner", "target", "identity", "at", "profile", "card", "approval"}
            if (type(value) is dict and value.keys() == fields
                    and (value["owner"], value["target"], value["identity"]) == (owner, target, identity)
                    and type(value["at"]) is int and 0 < value["at"] <= int(time.time())
                    and _ticket(value["profile"]) and _adapter(value["card"])):
                return value
        except (FileNotFoundError, ValueError, RecursionError):
            pass
        return None

    def _save(self, value):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.root, delete=False)
        try:
            with temp:
                json.dump(value, temp)
                temp.flush()
                os.fsync(temp.fileno())
            os.replace(temp.name, self._path(value["target"]))
        finally:
            Path(temp.name).unlink(missing_ok=True)

    def _automatic(self, record):
        grant = record.get("approval")
        if type(grant) is not dict or record["target"] not in protocol.SIBLING:
            return False
        if grant.keys() == {"source", "identity", "server"}:
            server = grant["server"]
        elif self.role == "server" and grant.keys() == {"source", "identity"}:
            # A legacy server-owned profile already pins the server. An old
            # desktop relay grant cannot prove which server was authorized.
            server = record["owner"]
        else:
            return False
        source = grant["source"]
        if not (protocol.valid_binding(server) and self._identity("server") == server
                and source in tuple(protocol.SIBLING) and protocol.valid_binding(grant["identity"])
                and self._identity(source) == grant["identity"]):
            return False
        # The granting desktop may be asleep. A live withdrawal is distinct
        # from an offline registration and cannot authorize a task wake.
        try:
            self._target_state(source)
        except (ResourceError, OSError):
            return False
        return True

    def _route(self, record, interfaces):
        if not record:
            return {"state": "missing"}, None
        card = record["card"]
        match = _match(card, interfaces)
        if time.time() - record["at"] >= _MAX_AGE:
            state = "expired"
        elif not match:
            state = "wrong_lan"
        elif card["wake"] in ("off", "unsupported"):
            state = "wake_off"
        else:
            state = "ready"
        automatic = state != "expired" and self._automatic(record)
        route = dict(state=state, at=record["at"], profile=record["profile"], can_postpone=True,
                     automatic=automatic, renew=state == "ready" and not automatic and bool(record["approval"]),
                     medium=card["medium"], wake=card["wake"], **self._status(record["target"]))
        remaining = math.ceil(self._next_send - time.monotonic())
        if remaining > 0:
            route["retry_after"] = min(remaining, SEND_INTERVAL)
        return route, match

    def _target_state(self, target):
        _check(callable(self._peer_status), "unsupported")
        state = self._peer_status(target)
        _check(state != "denied", "denied")
        _check(state in ("connected", "server", "direct", "relay", "offline"), "unsupported")
        return state

    def _send(self, record, interfaces, automatic, authorize, *, immediate_source=None):
        target = record["target"]
        route, match = self._route(record, interfaces)
        _check(route["state"] == "ready" and match is not None, route["state"])
        _check(target not in self._enrolling, "busy")
        authorize()
        if automatic:
            _check(route["automatic"] and self._automatic(record), "denied")
        _check(self._target_state(target) == "offline", "already_online")
        if immediate_source is not None:
            _check(protocol.authorized(), "denied")
        _check(self._identity(target) == record["identity"] and self._identity(self.role) == record["owner"], "changed")
        wall = time.time()
        _check(0 <= wall - record["at"] < _MAX_AGE, "expired")
        if immediate_source is not None:
            # An on-demand wake must not consume a previously accepted slot,
            # including while a due job is rediscovering its interfaces.
            _check(not any(job.operation == "wake" and -_LATE_LIMIT <= job.when - wall < SEND_INTERVAL
                           for job in self._jobs.values()), "rate_limited")
        now = time.monotonic()
        _check(now >= self._next_send, "rate_limited")
        if automatic:
            _check(now >= self._next_auto.get(target, 0.), "rate_limited")
            self._next_auto[target] = now + 300.
        self._next_send = now + SEND_INTERVAL
        # An immediate attempt has no queued job. Keep its outcome visible
        # after a lost RPC reply, without touching a separate scheduled wake.
        receipt = None
        if immediate_source is not None:
            receipt = dict(operation="wake", when=int(wall), source=immediate_source,
                           id=secrets.token_hex(16), state="uncertain")
        try:
            lan.send(match, record["card"]["mac"])
        except ResourceError as error:
            if error.code != "uncertain":  # A failed adapter check did not send a packet.
                receipt = None
            raise
        except OSError:
            raise ResourceError("uncertain") from None
        else:
            if receipt:
                receipt["state"] = "sent"
        finally:
            if receipt:
                self._last[target] = receipt
        return {"state": "sent"}

    def _relay(self, source, action, params, owner, generation):
        keys = {"target", "identity"}
        if action not in ("relay", "wake_required"):
            _check(params.get("confirmed") is True)
            keys.add("confirmed")
        if action not in ("relay", "enroll"):
            _check(_ticket(params.get("profile")))
            keys.add("profile")
        if action == "automatic":
            _check(type(params.get("enabled")) is bool)
            keys.add("enabled")
        elif action == "schedule_wake":
            _check(type(params.get("when")) is int and params["when"] > 0)
            keys.add("when")
            if "replace" in params:
                _check(_ticket(params["replace"]))
                keys.add("replace")
        elif action == "cancel_wake":
            _check(_ticket(params.get("id")))
            keys.add("id")
        _check(params.keys() == keys)
        target, identity = params["target"], params["identity"]
        _check(target in protocol.ROLES and target != self.role and protocol.valid_binding(identity))
        if action == "wake_required":
            _check(source == "server" and target in protocol.SIBLING, "denied")
        if action == "automatic":
            _check(source in protocol.SIBLING and target in protocol.SIBLING, "denied")

        def authorize():
            _check(self._authorize(source, generation)[1] == owner and self._identity(target) == identity, "changed")
            protocol.expect(target, identity)

        authorize()
        if action == "enroll":
            # Never accept an address from the caller. Fetch a fresh, bounded
            # list over an authenticated connection to the registered target.
            with self._lock:
                _check(target not in self._enrolling and target not in self._jobs, "busy")
                _check(self._call is not None, "unsupported")
                self._enrolling.add(target)
            try:
                networks = sorted({card.lan for card in lan.adapters() if card.lan})
                _check(networks, "wrong_lan")
                authorize()
                with protocol.pinned({target: identity}):
                    response = self._call(target, "power.adapters", {"confirmed": True, "networks": networks})
                reply = response_metadata(response)
                _check(reply.keys() == {"adapters"})
                cards = reply["adapters"]
                _check(type(cards) is list and len(cards) <= 16
                       and all(_adapter(item) and item["lan"] in networks for item in cards))
                interfaces = lan.adapters()
                card = min((item for item in cards if _match(item, interfaces)),
                           key=lambda item: (lan.STATES.index(item["wake"]), lan.MEDIA.index(item["medium"])),
                           default=None)
                _check(card is not None, "wrong_lan")
                with self._lock:
                    authorize()
                    value = dict(owner=owner, target=target, identity=identity, at=int(time.time()),
                                 profile=secrets.token_hex(16), card=card, approval=None)
                    self._save(value)
                    self._last.pop(target, None)
                    return self._route(value, interfaces)[0]
            finally:
                with self._lock:
                    self._enrolling.discard(target)

        with self._lock:
            value = self._load(target, identity, owner)
            if action != "relay":
                authorize()
                _check(target not in self._enrolling, "busy")
                _check(value and value["profile"] == params["profile"], "changed")
            if action == "forget":
                self._path(target).unlink()
                self._finish(target, "cancelled")
                self._last.pop(target, None)
                return {"state": "missing"}
            if action == "cancel_wake":
                return self._cancel(target, params["id"])
            if action in ("wake", "wake_required"):
                _check(time.monotonic() >= self._next_send, "rate_limited")
        interfaces = lan.adapters()
        with self._lock:
            authorize()
            _check(value == self._load(target, identity, owner), "changed")
            if action == "relay":
                if not value and not any(item.lan for item in interfaces):
                    return {"state": "wrong_lan"}
                return self._route(value, interfaces)[0]
            _check(target not in self._enrolling, "busy")
            if action in ("wake", "wake_required"):
                return self._send(value, interfaces, automatic=action == "wake_required", authorize=authorize,
                                  immediate_source=source)
            route, _ = self._route(value, interfaces)
            if action == "automatic":
                if params["enabled"]:
                    _check(route["state"] == "ready", route["state"])
                    self._target_state(target)
                    server = self._identity("server")
                    _check(protocol.valid_binding(server), "denied")
                    protocol.expect("server", server)
                    value["approval"] = dict(source=source, identity=protocol.registration(source), server=server)
                else:
                    value["approval"] = None
                authorize()
                self._save(value)
                return {"automatic": params["enabled"]}
            _check(action == "schedule_wake")
            _check(route["state"] == "ready", route["state"])
            self._target_state(target)
            _check(params["when"] < value["at"] + _MAX_AGE, "wake_expiry")
            authorize()
            return self._queue("wake", params["when"], source, protocol.registration(source), owner,
                               target, identity, value["profile"], params.get("replace"))
