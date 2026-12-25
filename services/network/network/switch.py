"""One bounded, restartable check of two local network selectors.

The caller holds the same lock as the pool installer and keeps state per pool
generation. The controller cannot compare-and-swap or distinguish two different
configurations using exactly the same node aliases.
"""
import re
from copy import deepcopy

from . import policy


_LIVE, _TEST = "JarvisLive", "JarvisTest"
_RESULTS = {"ok", "region", "down", "unknown", "tls", "rate_limit", "service",
            "denied", "auth", "restricted"}
_STATES = {"healthy", "degraded", "testing", "rejected", "pending", "switched",
           "rolled_back", "changed"}


def _result(value):
    return value if type(value) is str and value in _RESULTS else "unknown"


def _delay(verdict, candidate):
    if {verdict, candidate} & {"rate_limit", "service"}:
        return 180
    return 120 if verdict == "ok" else 30


def _selectors(control):
    current, nodes = control.read(_LIVE)
    test, choices = control.read(_TEST)
    if (type(nodes) is not list or not 1 <= len(nodes) <= 999
            or any(type(n) is not str or not re.fullmatch("N[0-9]{3}", n) or n == "N000"
                   for n in nodes)
            or len(set(nodes)) != len(nodes) or nodes != choices
            or current not in nodes or test not in nodes):
        raise RuntimeError("invalid_selectors")
    return current, test, nodes.copy()


class _Changed(Exception):
    """The original assumptions are stale. Never replay writes to a new pool."""


class _Step:
    def __init__(self, now, control, check, save, screen):
        self.screen = screen
        self.now, self.control, self.check, self.save = now, control, check, save
        self.current, self.test, self.nodes = _selectors(control)
        self.plan = policy.committed({}, self.current, now)
        self.verdict = "unknown"

    def require(self, live, test):
        if _selectors(self.control) != (live, test, self.nodes):
            raise _Changed

    def write(self, status, *, candidate=None, pending=None):
        state = dict(status=status, current=self.current, nodes=self.nodes,
                     count=len(self.nodes), verdict=self.verdict, policy=self.plan,
                     checked=self.now, next=self.now + _delay(self.verdict, candidate))
        if candidate:
            state["candidate_verdict"] = candidate
        if pending:
            state["pending"] = pending
        self.save(deepcopy(state))
        return state

    def changed(self):
        self.current, self.test, self.nodes = _selectors(self.control)
        self.plan = policy.committed({}, self.current, self.now)
        self.verdict = "unknown"
        return self.write("changed")

    def run(self, state):
        if type(state) is not dict:
            state = {}
        if state and state.get("nodes") != self.nodes:
            return self.changed()
        previous = state.get("current", self.current)
        if previous not in self.nodes:
            return self.changed()
        plan = policy.validated(state.get("policy"), self.nodes, previous, self.now)
        if plan is not None:
            self.plan = plan
        last = state.get("checked")
        verdict = _result(state.get("verdict"))
        candidate = _result(state.get("candidate_verdict"))
        status = state.get("status")
        due = last + _delay(verdict, candidate) if type(last) is int and last >= 0 else None
        # An interrupted transaction takes precedence over any retry deadline.
        if "pending" in state:
            intent = state["pending"]
            if (plan is None or type(intent) is not dict or set(intent) != {"from", "to", "rollback"}
                    or type(intent["rollback"]) is not bool or status != "pending"
                    or state.get("count") != len(self.nodes) or state.get("current") != previous
                    or due is None or state.get("next") != due
                    or intent["from"] != previous or intent["to"] == previous
                    or intent["to"] not in self.nodes or self.test != intent["to"]
                    or self.current not in (previous, intent["to"])):
                return self.changed()
            actual, self.current = self.current, previous
            if actual == previous:
                return self.write("rolled_back", candidate=candidate)
            if intent["rollback"]:
                return self.rollback(self.test, candidate)
            return self.verify(self.test, resume=True)
        if self.current != previous or status == "pending":
            return self.changed()

        if (plan is not None and due is not None and last <= self.now < due and state.get("next") == due
                and type(status) is str and status in _STATES):
            # Do not extend a cooldown on every timer activation.
            result = dict(status=status, verdict=verdict, current=self.current, nodes=self.nodes,
                          count=len(self.nodes), checked=last, next=due, policy=self.plan)
            if "candidate_verdict" in state:
                result["candidate_verdict"] = candidate
            return result

        self.verdict = _result(self.check(False))
        self.require(self.current, self.test)
        self.plan, target = policy.plan(self.plan, self.nodes, self.current, self.verdict, self.now)
        if not target:
            return self.write("healthy" if self.verdict == "ok" else "degraded")
        # After one unsuccessful sweep, spend the same three requests on up to
        # three candidates. The live route always receives its full, fresh check.
        screen = (self.screen is not None and len(self.nodes) >= 12 and self.verdict == "down"
                  and plan is not None and plan["rounds"] > 0)
        before = None
        for slot in range(3):
            self.write("testing")  # Advance durably before touching each candidate.
            self.require(self.current, self.test)
            if self.test != target:
                self.control.select(_TEST, target)
            self.require(self.current, target)
            trial = self.screen(slot) if screen else self.check(True)
            self.require(self.current, target)
            self.test = target
            if screen and slot and trial == "recheck":
                # Replay this position on the next timer. A partial check
                # can never authorize a switch or reset a failure streak.
                self.plan = before
                return self.write("rejected", candidate="unknown")
            if screen and trial == "unreachable" and slot < 2:
                before = self.plan
                self.plan, target = policy.followup(before, self.nodes, self.current, self.now)
                if target:
                    continue
            if slot or trial != "ok":
                return self.write("rejected", candidate=_result(trial))
            break

        # The original route may have recovered while we checked the alternative.
        again = _result(self.check(False))
        self.require(self.current, target)
        if again != "region" and not (again == self.verdict == "down"):
            self.verdict = again
            self.plan, _ = policy.plan(self.plan, self.nodes, self.current, again, self.now)
            return self.write("healthy" if again == "ok" else "degraded")
        self.verdict = again
        self.write("pending", pending={"from": self.current, "to": target, "rollback": False})
        self.require(self.current, target)
        return self.verify(target, resume=False)

    def verify(self, target, resume):
        try:
            if not resume:
                self.control.select(_LIVE, target)
            self.require(target, target)
            result = _result(self.check(False))
            self.require(target, target)
            if result == "ok":
                original = self.current, self.plan, self.verdict
                self.current, self.verdict = target, "ok"
                self.plan = policy.committed(self.plan, target, self.now)
                try:
                    return self.write("switched")
                except Exception:
                    self.current, self.plan, self.verdict = original
                    raise
        except _Changed:
            raise
        except Exception:
            # PUT may have taken effect before a response was lost.
            self.rollback(target, "unknown")
            raise
        return self.rollback(target, result)

    def rollback(self, target, result):
        intent = {"from": self.current, "to": target, "rollback": True}
        try:
            self.write("pending", candidate=result, pending=intent)
        except Exception:
            # The original intent is already durable. Try to restore service
            # even if storage became read-only during the switch.
            pass
        live, test, nodes = _selectors(self.control)
        if nodes != self.nodes or test != target or live not in (target, self.current):
            raise _Changed
        if live == target:
            try:
                self.control.select(_LIVE, self.current)
            except Exception:
                # The read-back is authoritative, including after a timeout.
                pass
            live, test, nodes = _selectors(self.control)
            if nodes != self.nodes or test != target or live not in (target, self.current):
                raise _Changed
            if live != self.current:
                raise RuntimeError("rollback_pending")
        return self.write("rolled_back", candidate=result)


def tick(state: dict, now: int, control, check, save, *, screen=None) -> dict:
    """Use one candidate request budget. Reload durable state after any exception."""
    if type(now) is not int or now < 0:
        raise ValueError("invalid_clock")
    try:
        step = _Step(now, control, check, save, screen)
        try:
            return step.run(state)
        except _Changed:
            return step.changed()
    except Exception:
        # The controller, filesystem and probes may include private details.
        raise RuntimeError("network_check_failed") from None
