"""Narrow library maintenance helper for the authenticated wizard service."""

SCRIPT = r'''"""Read only service metadata. The only changes allowed are explicit OS package installs."""
import ctypes
import json
import os
from pathlib import Path
import re
import runpy
import select
import subprocess
import sys
from types import SimpleNamespace


GLIB = ("libgio-2.0.so.0", "libgobject-2.0.so.0", "libglib-2.0.so.0")
XTEST = ("libX11.so.6", "libXtst.so.6", "libXext.so.6")
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}
APT = ("/usr/bin/apt-get", "-o", "DPkg::Lock::Timeout=30", "-o", "Acquire::Retries=1",
       "-o", "Acquire::http::Timeout=20", "-o", "Acquire::https::Timeout=20")
INSTALL = ("--no-remove", "--no-upgrade", "--no-install-recommends", "install")
SUDO = ("/usr/bin/sudo", "-n", "DEBIAN_FRONTEND=noninteractive",
        "NEEDRESTART_MODE=l", "LC_ALL=C")


def available(names):
    try:
        for name in names:
            ctypes.CDLL(name)
        return True
    except OSError:
        return False


def missing():
    # The layout guard already verifies Ubuntu >= 22.04. Never take a package
    # name, repository, option or command from the client.
    match = re.search(r'(?m)^VERSION_ID="?([0-9]+)\.([0-9]+)"?$',
                      Path("/etc/os-release").read_text(encoding="utf-8"))
    g.require(match and os.uname().machine in ("x86_64", "aarch64")
              and available(("libssl.so.3", "libcrypto.so.3", "libstdc++.so.6", "libgcc_s.so.1")), "system")
    names = []
    if not available(GLIB):
        names.append("libglib2.0-0t64" if tuple(map(int, match.groups())) >= (24, 4) else "libglib2.0-0")
    if not available(XTEST):
        names.append("libxtst6")
    return names


def snapshot(request, bundled, tree):
    pid, state, sub = g.layout()
    g.require(not os.path.lexists(g.JOURNAL), "busy")
    g.require((state, sub) == ("active", "running") and pid > 0, "service")
    g.require((Path("/proc") / str(pid) / "cwd").samefile(g.LIVE), "service")
    release = g.inspect_tree(g.LIVE)
    g.require(release.version == request["previous"] and release.build == request["build"], "identity")
    expected = tree if release.version == bundled else g.PREVIOUS.get(release.version)
    g.require(release.tree == expected and (2, 4, 0) <= g.number(release.version) <= g.number(bundled))
    endpoint = g.registry(request)
    g.health(pid, endpoint)
    # Detect a restart, replacement, re-pair or different SSH account between
    # the check and confirmation. Keep the underlying metadata on this host.
    started = (Path("/proc") / str(pid) / "stat").read_bytes().rsplit(b") ", 1)[1].split()[19]
    return (os.getuid(), pid, started, endpoint, release, sorted(g.seal().items()))


def command(args, seconds, *, capture=False):
    try:
        proc = subprocess.run(args, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                              cwd="/", env=ENV, timeout=seconds)
        g.require(proc.returncode == 0, "deps")
        return proc.stdout
    except (OSError, subprocess.TimeoutExpired):
        raise g.Refused("deps") from None


def install(packages, check):
    try:
        command(("/usr/bin/sudo", "-n", "--", "/usr/bin/true"), 10)
    except g.Refused:
        raise g.Refused("sudo") from None
    command((*SUDO, *APT, "update"), 150)
    # Refuse solutions involving removals, upgrades or unfinished package work.
    plan = command((*APT, "--simulate", *INSTALL, *packages), 30, capture=True)
    g.require(re.search(rb"(?m)^0 upgraded, [1-9][0-9]* newly installed, 0 to remove and [0-9]+ not upgraded\.$", plan)
              and not re.search(rb"(?m)^(?:Remv |Inst \S+ \[|\d+ not fully installed)", plan), "deps")
    check()
    command((*SUDO, *APT, "-y", *INSTALL, *packages), 240)


def run(bundled, tree):
    request = g.request()
    approval = json.loads(g.line(512), object_pairs_hook=g.unique)
    g.require(approval is None or isinstance(approval, dict), "invalid")
    if approval is None:
        g.require(select.select([0], [], [], 2)[0] and os.read(0, 1) == b"", "invalid")
    with g.exclusive(g.BASE):
        before = snapshot(request, bundled, tree)
        names = missing()
        if not names:
            return {"status": "healthy"}
        ticket = g.sha(repr((before, names, sorted(request.items()))).encode())
        proposal = dict(packages=names, ticket=ticket)
        if approval is None:
            return dict(status="missing", **proposal)
        g.require(approval == proposal, "changed")

        def check():
            g.require(before == snapshot(request, bundled, tree) and names == missing(), "changed")

        g.confirm()
        check()
        install(names, check)
        g.require(before == snapshot(request, bundled, tree), "changed")
        g.require(not missing(), "deps")
        return {"status": "installed"}


def main():
    os.umask(0o077)
    try:
        g.require(len(sys.argv) == 3 and g.NUMBER.fullmatch(sys.argv[1])
                  and (sys.argv[2] == "-" or g.HEX.fullmatch(sys.argv[2])), "invalid")
        g.emit(**run(*sys.argv[1:]))
        return 0
    except g.Refused as error:
        code = str(error)
    except BlockingIOError:
        code = "busy"
    except Exception:
        code = "service"
    g.emit(status="error", code=code)
    return 1


if __name__ == "__main__":
    g = SimpleNamespace(**runpy.run_path("guard.py", run_name="jarvis_guard"))
    sys.exit(main())
'''
