"""Issue a short-lived CrossDesk ICE grant to each authenticated endpoint."""
from __future__ import annotations

import base64
from contextlib import ExitStack
import hmac
import json
import os
from pathlib import Path
import re
import time

from .. import remote
from . import enrollment, setup
from .values import uid


def _read(path):
    """Load the current policy and private TURN settings for a new call."""
    try:
        config = setup.checked(json.loads(setup.read_config(path) or b"{}", object_pairs_hook=setup._unique))
        policy = config.get("ice", {})
        if not isinstance(policy, dict) or policy.keys() - {"relay_only"}:
            raise ValueError
        relay_only = policy.get("relay_only", False)
        if type(relay_only) is not bool:
            raise ValueError
        with enrollment.directory(path.parent / "link") as folder, ExitStack() as files:
            if os.fstat(folder).st_mode & 0o077:
                raise ValueError
            # Same ownership, file size and no-link protections as the TLS key.
            body = os.read(enrollment._file(files, folder, "turn.json"), 8193)
            secret = os.read(enrollment._file(files, folder, "turn.secret"), 65)
        if len(body) > 8192:
            raise ValueError
        endpoints = json.loads(body, object_pairs_hook=setup._unique)
        if (not isinstance(endpoints, dict) or endpoints.keys() != {"public", "local"}
                or not re.fullmatch(b"[0-9a-f]{64}", secret)):
            raise ValueError
        public, local = endpoints["public"], endpoints["local"]
        if not isinstance(public, str) or not isinstance(local, str):
            raise ValueError
        return public, local, secret, relay_only
    except (OSError, RuntimeError, ValueError, OverflowError):
        raise ValueError("Invalid ICE configuration") from None


def _servers(host, secret, expires):
    # coturn's REST protocol hashes the ASCII secret, not the decoded hex.
    username = f"{expires}:{uid()}"
    credential = base64.b64encode(hmac.digest(secret, username.encode("ascii"), "sha1")).decode("ascii")
    return [
        {"urls": f"stun:{host}:3478"},
        {"urls": [f"turn:{host}:3478?transport=udp", f"turn:{host}:3478?transport=tcp"],
         "username": username, "credential": credential, "expires_at": expires},
    ]


class Ice:
    def __init__(self, config_path: Path | None):
        self.path = Path(config_path) if config_path is not None else None

    def grants(self, viewer_ip: str, host_ip: str | None, *, data_only=False,
               sibling=False) -> tuple[dict, dict]:
        """IPs are observed on authenticated TLS sockets. None denotes this Linux server."""
        if (self.path is None or not isinstance(viewer_ip, str) or type(data_only) is not bool
                or type(sibling) is not bool or sibling != (data_only and host_ip is not None)
                or (host_ip is not None and not isinstance(host_ip, str))):
            raise ValueError("Invalid ICE request")
        public, local, secret, relay_only = _read(self.path)
        controller, desktop, session = uid(), uid(), uid()
        expires = int(time.time()) + 3600
        allow_lan = not relay_only and host_ip is not None and viewer_ip == host_ip

        def grant(here, there, local_id, remote_id):
            # Only the Linux endpoint receives its own private interface.
            address = local if here is None else here
            servers = _servers(local if here is None else public, secret, expires)
            ice = dict(version=1, id=session, expires_at=expires, servers=servers,
                       relay_address=public, local_public_address=public if here is None else here,
                       allow_lan=allow_lan)
            direct = dict(local_id=local_id, remote_id=remote_id, session_id=session,
                          local_address=address, remote_address=public if there is None else there,
                          data_only=data_only, relay_only=relay_only, ice=ice)
            return remote.validate_direct(direct, data_only=data_only)

        return grant(viewer_ip, host_ip, controller, desktop), grant(host_ip, viewer_ip, desktop, controller)
