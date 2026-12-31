"""Shared endpoint for local tools and enrolled resource links."""
from __future__ import annotations

import logging
from pathlib import Path
import threading

from . import capabilities, clipboard, files, index, power, protocol, recipes, stats
from .protocol import ResourceError


_SERVICES = {
    "files": files.Service, "stats": stats.Service, "index": index.Service,
    "power": power.Service, "capabilities": capabilities.Service, "clipboard": clipboard.Service,
    "recipes": recipes.Service,
}


def supported(role):
    return [name for name in _SERVICES if name != "clipboard" or role != "server"]


class Host:
    """A separate host per registration. No service runs before enrollment."""

    def __init__(self, root: Path, role: str, transport):
        self.role, self.transport = role, transport
        self._lock = threading.RLock()
        self._enabled = self._closed = False
        self._revoked = None
        self._epoch = 0
        self.services = {}
        if role not in protocol.ROLES or not root.is_absolute():
            raise ValueError("Invalid resource host")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.is_symlink() or not root.is_dir() or root.resolve() != root:
            raise ResourceError("denied")
        try:
            for key in supported(role):
                folder = root / key
                folder.mkdir(mode=0o700, exist_ok=True)
                if folder.is_symlink() or folder.resolve() != folder or not folder.is_dir():
                    raise ResourceError("denied")
                service = _SERVICES[key](folder, role)
                self.services[key] = service
                if hasattr(service, "set_identity"):
                    service.set_identity(self.binding)
                if hasattr(service, "set_status"):
                    service.set_status(self.transport.status)
                if hasattr(service, "set_call"):
                    service.set_call(self.call)
        except BaseException:
            self.close()
            raise

    def binding(self, role):
        return self.transport.binding(role) if not self._closed else ""

    def status(self, role):
        return self.transport.status(role) if self.enabled else "denied"

    def available(self, role):
        return self.enabled and self.transport.available(role)

    @property
    def enabled(self):
        revoked = self._revoked
        return self._enabled and not self._closed and (revoked is None or not revoked.is_set())

    @property
    def epoch(self):
        return self._epoch

    def set_enabled(self, enabled, *, revoked=None):
        with self._lock:
            if self._closed:
                return
            enabled = bool(enabled and (revoked is None or not revoked.is_set()))
            if self._enabled and enabled and self._revoked is not revoked:
                # Off and on may both happen between two desktop refreshes.
                self.set_enabled(False)
            if self._enabled == enabled:
                return
            self._epoch += 1
            self._enabled = False
            self._revoked = revoked if enabled else None
            try:
                for service in self.services.values():
                    if hasattr(service, "set_enabled"):
                        service.set_enabled(enabled)
                self._enabled = enabled
            except Exception:
                self.close()
                raise

    def dispatch(self, source, action, params, data=b""):
        if not self.enabled or source not in protocol.ROLES or not protocol.authorized():
            raise ResourceError("denied")
        key, _, method = action.partition(".")
        service = self.services.get(key)
        if not service or not method:
            raise ResourceError("unsupported")
        if not isinstance(params, dict) or not isinstance(data, bytes):
            raise ResourceError("invalid")
        return service.dispatch(source, method, params, data)

    def call(self, role, action, params, data=b""):
        """Treat even local transfers as belonging to a specific registration."""
        epoch = self._epoch
        if not self.enabled:
            raise ResourceError("denied")
        if role != self.role:
            return self.transport.call(role, action, params, data)
        identity = self.binding(role)
        protocol.expect(role, identity)

        def allowed():
            return self.enabled and self._epoch == epoch and self.binding(role) == identity

        return protocol.dispatch(self, (role, identity), action, params, data, allowed)

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._epoch += 1
        for service in reversed(tuple(self.services.values())):
            try:
                service.close()
            except Exception:
                logging.warning("Resource service did not shut down cleanly")
