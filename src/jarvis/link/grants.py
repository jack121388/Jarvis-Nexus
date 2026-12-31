"""Bind a grant from Jarvis to the interface and server of its TLS socket."""
from __future__ import annotations

from .. import remote


def localize(direct: dict, local_ip: str, server_ip: str, *, data_only: bool, sibling=False) -> dict:
    """Keep the public address for signaling, but bind ICE to our real interface."""
    remote.validate_direct(direct, data_only=data_only)
    ice = direct["ice"]
    if (type(data_only) is not bool or type(sibling) is not bool or (sibling and not data_only)
            or ice["relay_address"] != server_ip
            or direct["local_address"] != ice["local_public_address"]
            or (data_only and not sibling and (direct["remote_address"] != server_ip or ice["allow_lan"]))):
        raise ValueError("ICE grant does not match the connection")
    return remote.validate_direct(dict(direct, local_address=local_ip), data_only=data_only)
