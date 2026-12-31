"""The live credentials for one file transfer. Never expose a workspace API."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import ssl
import threading
from typing import TYPE_CHECKING

from . import credentials

if TYPE_CHECKING:
    from ...link.file_offer import LinuxFileRef
    from ...link.hosts import DeviceRef


@dataclass(frozen=True, repr=False)
class FilePeer:
    base: str
    token: str
    ref: DeviceRef | LinuxFileRef
    connector: Callable[..., ssl.SSLSocket]
    current: Callable[[], bool]


def sponsor_peer(base, token, ref, revoked):
    """Pin the sponsor's local TLS context in the worker, away from the GUI."""
    lock = threading.Lock()
    session = None

    def current():
        nonlocal session
        with lock:
            if revoked.is_set():
                return False
            try:
                active = credentials._session(base)
            except (ValueError, OSError, RuntimeError):
                revoked.set()
                return False
            if session is None:
                session = active
            if session != active:
                revoked.set()
            return not revoked.is_set()

    def connect(address, timeout=10):
        if address != base or not current():
            raise PermissionError
        return credentials._connect_pinned(base, *session, timeout)

    return FilePeer(base, token, ref, connect, current)
