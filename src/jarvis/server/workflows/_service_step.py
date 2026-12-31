"""Workflow step for the one approved Jarvis user service."""
from __future__ import annotations

import sqlite3
import subprocess
import time

from ...resources import protocol
from ..values import validate_request_id
from . import _systemd
from ._maintenance_log import Records, digest


def _pending():
    return dict(status="running", code="service_pending", delay=5)


def _unclear():
    return dict(status="waiting_user", code="service_uncertain")


class ProbeBusy(ValueError):
    """A short read is in progress. The workflow can safely recheck later."""


class ServiceSteps(Records):
    @staticmethod
    def _consent(row, key, now):
        return (row["approval"] == key and bool(row["instance"])
                and 0 <= now - row["granted"] < 600)

    def _active(self, ctx, pins):
        return (self._matches(ctx.pins) and self._granted(pins) and ctx.active() is True
                and protocol.authorized())

    def _restart_gate(self, ctx, pins, row):
        now = time.time()
        if not self._consent(row, ctx.key, now):
            return dict(status="waiting_user", code="service_approval")
        if self._cooldown(pins["server"], now):
            return dict(status="waiting_user", code="service_backoff")
        if not self._idle(ctx):
            return dict(status="waiting_user", code="service_busy")
        return None

    def _outcome(self, ctx, row, receipt, state, instance):
        if not receipt or receipt["scope"] != row["scope"] or ctx.checkpoint != {"service": ctx.key}:
            return _unclear()
        now = time.time()
        # An unrelated restart days later must not resolve an old ambiguous request.
        if (state == "verified" and instance and instance != receipt["instance"]
                and 0 <= self._started - receipt["issued"] <= 120):
            with self._write():
                self.db.execute("UPDATE maintenance_commands SET verified=? WHERE key=?", (now, ctx.key))
                self._event(row, now, "restarted")
            return dict(status="completed", code="service_restarted")
        if 0 <= now - receipt["issued"] < 45:
            return _pending()
        return _unclear()

    def _step(self, ctx, verify):
        params = ctx.step["params"]
        restart = params["operation"] == "restart"
        if (ctx.step["action"] != "service" or ctx.step["role"] != "server"
                or ctx.device not in ("mac", "windows")
                or params not in (dict(service="jarvis-server", operation="restart"),
                                  dict(service="jarvis-server", operation="health"))):
            raise PermissionError
        validate_request_id(ctx.key)
        pins = {role: ctx.pins[role] for role in (ctx.device, "server")}
        scope = digest(pins)
        with self.store.lock:
            if not self._matches(ctx.pins) or not ctx.active():
                raise PermissionError
            if not self._granted(pins):
                return dict(status="waiting_device", code="offline", delay=15)
            row = self._profile(ctx.device, scope)
            receipt = self._receipt(ctx.key)
            if receipt and receipt["scope"] == scope and receipt["verified"]:
                return dict(status="completed", code="service_restarted")
            recovering = bool(ctx.checkpoint or receipt)
            if recovering and (not restart or not receipt or receipt["scope"] != scope):
                return _unclear()
            if not row["enabled"]:
                return dict(status="waiting_user", code="service_disabled")
            if restart and not recovering:
                blocked = self._restart_gate(ctx, pins, row)
                if blocked:
                    return blocked
            if verify and not recovering:
                return dict(status="ready")

        host = self.store.resources
        epoch = getattr(host, "epoch", None)

        def live():
            with self.store.lock:
                return (self.store.resources is host and getattr(host, "epoch", None) == epoch
                        and self._active(ctx, pins)
                        and self._profile(ctx.device, scope)["revision"] == row["revision"])

        with self._probe():
            state, instance = _systemd.wizard(live)
            with self.store.lock:
                if not live():
                    raise PermissionError
                if recovering:
                    return self._outcome(ctx, row, receipt, state, instance)
                if state != "verified" or not instance:
                    with self._write():
                        self._event(row, time.time(), state)
                    return dict(status="failed", code="service_unverified")
                if not restart:
                    return dict(status="completed", code="service_healthy")
                blocked = self._restart_gate(ctx, pins, row)
                if blocked:
                    return blocked
                if instance != row["instance"]:
                    return dict(status="failed", code="service_revoked")
                expires = row["granted"] + 600
                # Durable intent precedes the single-use receipt, which precedes dispatch.
                ctx.save({"service": ctx.key})
                with self._write():
                    if not live() or self._restart_gate(ctx, pins, row):
                        raise PermissionError
                    row = self._profile(ctx.device, scope)
                    self._reserve(row, pins["server"], ctx.key, instance, time.time())

            def submit():
                with self.store.lock:
                    return live() and time.time() < expires and self._idle(ctx)

            try:
                _systemd.restart(submit)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass  # A failed or lost reply is not evidence of a safe retry.
            return _pending()

    def _run_step(self, ctx, verify):
        try:
            with protocol.pinned(ctx.pins):
                return self._step(ctx, verify)
        except (PermissionError, protocol.ResourceError, KeyError, TypeError):
            return dict(status="failed", code="service_revoked")
        except ProbeBusy:
            return dict(status="running", code="service_busy", delay=3)
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            if ctx.checkpoint:
                return _unclear()
            return dict(status="waiting_user", code="service_busy")

    def execute(self, ctx):
        return self._run_step(ctx, False)

    def verify(self, ctx):
        return self._run_step(ctx, True)
