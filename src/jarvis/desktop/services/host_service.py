"""View-only desktop host. No workspace client, fallback identity or general API."""
from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import dataclass
import http.client
import json
import re
import socket
import ssl
import threading
from time import monotonic
from urllib.parse import urlsplit
import weakref

from jarvis.link import hosts
from . import credentials
from .host_credentials import Account, HostError, invitation, invitation_base


__all__ = ("HostError", "HostService", "invitation", "invitation_base")


@dataclass(frozen=True, repr=False)
class _Grant:
    key: tuple
    token: str
    sponsor: str
    ref: hosts.DeviceRef


def _grant(data, key):
    if (set(data) != {"v", "token", "deviceId", "registrationBinding", "sponsor", "platform", "displayName"}
            or type(data["v"]) is not int or data["v"] != 1 or data["platform"] != key[0]
            or data["sponsor"] not in hosts.PLATFORMS or not hosts.valid_name(data["displayName"])
            or type(data["token"]) is not str or not re.fullmatch("[A-Za-z0-9_-]{1,256}", data["token"])):
        raise HostError("protocol")
    try:
        ref = hosts.DeviceRef.read(data)
    except ValueError:
        raise HostError("protocol") from None
    return _Grant(key, data.pop("token"), data["sponsor"], ref)


def _read(response):
    status = response.status
    if status in (401, 403, 409):
        raise HostError("changed" if status == 409 else "denied")
    if status in (408, 429) or 500 <= status <= 599:
        raise HostError("network")
    size = response.getheader("Content-Length", "")
    if (status != 200 or response.version != 11 or not re.fullmatch("[1-9][0-9]{0,3}", size)
            or int(size) > 4096 or response.getheader("Transfer-Encoding") is not None
            or response.getheader("Content-Encoding", "identity") != "identity"
            or len(response.headers.get_all("Content-Type", [])) != 1
            or response.headers.get_content_type() != "application/json"):
        raise HostError("protocol")
    raw = response.read()
    if len(raw) != int(size):
        raise HostError("network")
    data = credentials._decode(raw)
    if type(data) is not dict:
        raise HostError("protocol")
    return data


class _Request:
    def __init__(self, cancel, account, lock):
        self._account, self._lock = account, lock
        self.cancel = cancel or threading.Event()
        self.sock = self.grant = None
        self._stopped = False

    def stop(self, *, cancel=True):
        self._stopped = True
        if cancel:
            self.cancel.set()
        sock = self.sock
        if sock is not None:
            with suppress(OSError):
                socket.socket.shutdown(sock, socket.SHUT_RDWR)

    def is_set(self):
        return self._stopped or self.cancel.is_set()

    def check(self, record=None):
        with self._lock:
            if self.is_set():
                raise HostError("cancelled")
            if record is not None and self._account.read() is not record:
                raise HostError("changed")

    def exchange(self, record, grant=None, body=None):
        host = urlsplit(record.base).netloc
        conn = http.client.HTTPConnection(host, timeout=10)
        conn.auto_open = False  # Never open a cleartext replacement.
        headers = {"Host": host, "Connection": "close"}
        try:
            self.check()
            self.sock = conn.sock = record.connect(conn.timeout)
            self.check(record)  # DNS and TLS can outlive a local credential.
            if grant is None:
                headers["X-Jarvis-Host-Stats"] = "1"
                headers["X-Jarvis-Host-File"] = "1"
                conn.request("GET", "/api/desktop-host", headers=headers)
            else:
                headers.update({"Origin": record.base, "Content-Type": "application/json",
                                "X-Jarvis-Token": grant.token})
                if body.get("action") in ("start", "sample", "stop"):
                    path = "/api/desktop-host/stats"
                else:
                    path = "/api/desktop-host/revoke" if "confirm" in body else "/api/desktop/v2"
                conn.request("POST", path, json.dumps(body, separators=(",", ":")).encode(), headers)
            with conn.getresponse() as response:
                return _read(response)
        except HostError:
            raise
        except ssl.SSLCertVerificationError:
            raise HostError("identity") from None
        except credentials.ProtocolError:
            raise HostError("protocol") from None
        except ssl.SSLError as exc:
            # TLS 1.3 may reject our certificate on the first HTTP read.
            reason = getattr(exc, "reason", "") or ""
            denied = "_ALERT_" in reason and reason.endswith((
                "UNKNOWN_CA", "ACCESS_DENIED", "CERTIFICATE_REQUIRED", "BAD_CERTIFICATE",
                "UNSUPPORTED_CERTIFICATE", "CERTIFICATE_REVOKED", "CERTIFICATE_EXPIRED", "CERTIFICATE_UNKNOWN"))
            raise HostError("denied" if denied else "network") from None
        except (TimeoutError, socket.timeout):
            raise HostError("timeout") from None
        except (http.client.IncompleteRead, http.client.RemoteDisconnected, OSError):
            raise HostError("network") from None
        except (http.client.HTTPException, ValueError, OverflowError):
            raise HostError("protocol") from None
        finally:
            self.sock = None
            conn.close()


class HostService:
    """One visible dialog. Screen and optional aggregate requests never replay a POST."""

    def __init__(self, directory=None):
        self._account = Account(directory)
        self._lock = threading.RLock()
        self._pending = self._stream = self._grant = self._last = self._offer = None
        self._stats = False
        self._files = False
        self._file_epoch = None
        self._feed = None
        self.base = ""

    def _transport(self, cancel=None):
        return _Request(cancel, self._account, self._lock)

    @property
    def stats_supported(self):
        return self._last is not None and self._stats

    @property
    def files_supported(self):
        return self._last is not None and self._files

    def file_peer(self):
        """The companion connector can never fall back to the primary identity."""
        from .host_peer import FilePeer
        with self._lock:
            if not self.files_supported or self._active() or self._pending:
                raise HostError("changed")
            grant = self._last
            self._file_epoch = epoch = object()
            connector = self._account.connector(grant.key)

        def current():
            with self._lock:
                if self._file_epoch is not epoch or self._last is not grant or not self._files:
                    return False
                try:
                    if self._account.read().key == grant.key:
                        return True
                except HostError:
                    pass
                self._file_epoch = None
                self._files = False
                return False

        return FilePeer(self.base, grant.token, grant.ref, connector, current)

    def stats_feed(self):
        """Called only after the local user confirms sharing with this sponsor."""
        from .host_stats import Feed
        with self._lock:
            if not self.stats_supported:
                raise HostError("unsupported")
            if self._feed and self._feed.active:
                raise HostError("busy")
            self._feed = Feed(self, self._last)
            return self._feed

    def _stop_feed(self):
        feed, self._feed = self._feed, None
        if feed:
            feed.stop()

    def has_credentials(self):
        with self._lock:
            try:
                self.base = self._account.read().base
            except HostError as exc:
                self.base = ""
                self._last = None
                self.stop()
                return exc.code != "missing"
            return True

    def _active(self):
        stream = self._stream() if self._stream else None
        if stream is not None and stream.active:
            return stream

    def current(self):
        """Recheck local ownership while sharing, even when the media path is direct."""
        with self._lock:
            if self._grant:
                try:
                    if self._grant.key == self._account.read().key:
                        return True
                except HostError:
                    pass
                self._last = self._grant = self._offer = None
                self._stop_feed()
            return False

    def _idle(self):
        if self._pending:
            if not self._pending.is_set():
                raise HostError("busy")
            self._pending.stop()
            self._pending = None
        if self._active():
            raise HostError("busy")

    @contextmanager
    def _request(self, cancel, *, body=None, revoke=False):
        request = self._transport(cancel)
        with self._lock:
            request.check()
            if body is not None:
                request.grant = self._last if revoke else self._grant
                if not request.grant:
                    raise HostError("denied")
                if revoke:
                    self.stop()
                    self._last = None  # A second attempt requires a fresh status.
            self._idle()
            if body is not None and not revoke:
                action = body["action"]
                if action != "listen" and (not self._offer or self._offer != body.get("id")
                                           or (action == "check" and self._used)):
                    raise HostError("changed")
                if action in ("listen", "decline"):
                    # A decline is final locally even if its receipt is lost.
                    self._offer = None
            self._pending = request
        try:
            yield request
        except HostError as exc:
            with self._lock:
                request.check()
                if exc.code not in ("busy", "cancelled"):
                    self._grant = self._offer = None
                    self._stats = False
                    self._files = False
                    self._stop_feed()
                    if exc.code not in ("network", "timeout"):
                        self._last = None
            raise
        finally:
            with self._lock:
                if self._pending is request:
                    self._pending = None

    def stop(self):
        """Drop local approvals. Keep the last identity for explicit actions."""
        with self._lock:
            self._file_epoch = None
            self._stop_feed()
            self._grant = self._offer = None
            if self._pending:
                self._pending.stop()
                self._pending = None
            stream = self._active()
            self._stream = None
            if stream is not None:
                with suppress(RuntimeError):
                    stream.close("denied")

    def forget(self):
        """Local deletion only. A lost server receipt is never treated as success."""
        with self._lock:
            self.stop()
            self._last = None
            self._account.forget()
            self.base = ""

    def pair(self, invite, cancel=None):
        with self._request(cancel) as request:
            base = self._account.pair(invite, request, self._lock)
            with self._lock:
                request.check()
                self.base = base
                return base

    def status(self, cancel=None):
        with self._request(cancel) as request:
            with self._lock:
                request.check()
                self._grant = self._offer = None
                record = self._account.read()
            data = request.exchange(record)
            # An unsupported optional feed cannot disable the original desktop grant.
            version = data.pop("statsVersion", None)
            stats = type(version) is int and version == 1
            file_version = data.pop("fileVersion", None)
            grant = _grant(data, record.key)
            with self._lock:
                request.check(record)
                if self._last and (grant.ref != self._last.ref or grant.sponsor != self._last.sponsor):
                    raise HostError("changed")
                if not stats or self._last != grant:
                    self._stop_feed()
                self._stats = stats
                self._files = type(file_version) is int and file_version == 1
                self.base = record.base
                self._grant = self._last = grant
                return data

    @contextmanager
    def _post(self, cancel, *, revoke=False, **body):
        with self._request(cancel, body=body, revoke=revoke) as request:
            with self._lock:
                request.check()
                grant = request.grant
                record = self._account.read()
                if grant.key != record.key:
                    raise HostError("changed")
                if revoke:
                    body = dict(grant.ref.fields(), confirm=True)
            data = request.exchange(record, grant, body)
            with self._lock:
                request.check(record)
                if not revoke and self._grant is not grant:
                    raise HostError("changed")
                yield data

    def revoke(self, cancel=None):
        with self._post(cancel, revoke=True) as data:
            if set(data) != {"ok"} or data["ok"] is not True:
                raise HostError("protocol")
            self._account.forget()
            self.base = ""

    def listen(self, cancel=None):
        with self._post(cancel, action="listen") as data:
            if data:
                if (set(data) != {"id", "from", "control", "remaining"}
                        or type(data["id"]) is not str or not credentials._ID.fullmatch(data["id"])
                        or data["from"] != self._grant.sponsor or data["control"] is not False
                        or type(data["remaining"]) is not int or not 0 < data["remaining"] <= 45):
                    raise HostError("protocol")
                self._offer = data["id"]
                self._expires = monotonic() + data["remaining"]
                self._used = False
            return data

    def check(self, offer_id, cancel=None):
        with self._post(cancel, action="check", id=offer_id) as data:
            if set(data) != {"pending"} or type(data["pending"]) is not bool:
                raise HostError("protocol")
            if not data["pending"] or monotonic() >= self._expires:
                self._offer = None
                return False
            return True

    def decline(self, offer_id, reason="declined", cancel=None):
        if reason not in ("declined", "unready", "locked", "screen", "permission", "updated", "unsupported"):
            raise HostError("invalid")
        with self._post(cancel, action="decline", id=offer_id, reason=reason) as data:
            if data:
                raise HostError("protocol")

    def stream(self, offer_id, parent=None):
        """Consume one locally accepted prompt. The caller must display Stop before start()."""
        from ..remote.stream import Stream
        with self._lock:
            self._idle()
            grant = self._grant
            if (not grant or not self._offer or self._offer != offer_id or self._used
                    or monotonic() >= self._expires):
                raise HostError("changed")
            self._used = True
            record = self._account.read()
            if grant.key != record.key:
                raise HostError("changed")
            body = dict(grant.ref.fields(), role="host", id=offer_id, control=False)
            stream = Stream(record.base, grant.token, body, parent, companion=True,
                            connector=self._account.connector(record.key))
            self._stream = weakref.ref(stream)
            return stream
