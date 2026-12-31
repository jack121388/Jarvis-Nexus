"""One trusted adapter invocation over an inherited pipe. No Qt or user code."""
from __future__ import annotations

from contextlib import suppress
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
import time

# A source installation uses the same isolated worker as the packaged entry.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from multiprocessing import connection

from jarvis.desktop.extensions import adapters, manifest as spec

_HANDLE = "JARVIS_PLUGIN_PIPE"
_TIMEOUT = 15
_TIMEOUT_ERROR = "插件运行超时，已停止。"


def _execute(req):
    raw = req["manifest"]
    if raw is not None:
        item = spec.describe(spec.parse(raw))
    else:
        item = next(it for it in adapters.catalog() if it["id"] == req["id"])
    spec.require(item["id"] == req["id"] and spec.fingerprint(item) == req["fingerprint"], spec.CHANGED)
    action = spec.validate(item, req["action"], req["values"], req["grants"])
    if raw is not None:
        # Only the chosen action can supply slots. Omitted optional fields render as empty strings.
        values = {field["id"]: req["values"].get(field["id"], "") for field in action["fields"]}
        result = spec.render(spec.template_for(item, action), values)
    else:
        result = adapters.run(req["id"], req["action"], req["values"])
    if isinstance(result, tuple):
        spec.require((req["id"], req["action"]) == ("office", "workbook")
                     and len(result) == 2 and type(result[1]) is bytes
                     and 0 < len(result[1]) <= spec.MAX_WORKBOOK, spec.FAILED)
        text = result[0]
    else:
        text = result
    spec.require(isinstance(text, str) and len(text.encode("utf-8")) <= spec.MAX_RESULT, spec.TOO_LONG)
    return result


def _lease(pipe):
    # No further messages are legal. EOF, parent failure and a hung operation
    # all end the worker, including when the GUI cannot run its own timeout.
    try:
        pipe.poll(_TIMEOUT + 2)
    finally:
        os._exit(2)


def _inherited_pipe():
    handle = int(os.environ.pop(_HANDLE))
    if sys.platform == "win32":
        import _winapi
        if _winapi.GetFileType(handle) != _winapi.FILE_TYPE_PIPE:
            raise ValueError
        return connection.PipeConnection(handle)
    if handle < 3 or not stat.S_ISSOCK(os.fstat(handle).st_mode):
        raise ValueError
    import socket

    with socket.socket(fileno=os.dup(handle)) as endpoint:
        if endpoint.family != socket.AF_UNIX:
            raise ValueError
    return connection.Connection(handle)


def main():
    """Bounded JSON, with one optional workbook frame on the private pipe."""
    try:
        pipe = _inherited_pipe()
        pipe.send_bytes(b"ready")
        if not pipe.poll(_TIMEOUT):
            return 2
        raw = pipe.recv_bytes(spec.MAX_WIRE)
        threading.Thread(target=_lease, args=(pipe,), daemon=True).start()
        workbook = None
        try:
            output = _execute(spec.decode(raw, spec.MAX_WIRE))
            if isinstance(output, tuple):
                text, workbook = output
                result = {"result": text, "workbook": len(workbook)}
            else:
                result = {"result": output}
        except (adapters.AdapterError, spec.PluginError) as exc:
            result = {"error": str(exc)}
        except Exception:
            result = {"error": spec.FAILED}
        wire = spec.encode(result)
        if len(wire) > spec.MAX_WIRE:
            wire = spec.encode({"error": spec.TOO_LONG})
            workbook = None
        pipe.send_bytes(wire)
        if workbook is not None:
            pipe.send_bytes(workbook)
        return 0
    except Exception:
        return 2


def _spawn(pipe):
    handle = pipe.fileno()
    if os.name == "posix" and handle < 3:
        # Windowed launchers can close standard streams. Keep our socket
        # clear of fd 0..2 before replacing those streams with /dev/null.
        import fcntl

        fd = fcntl.fcntl(handle, fcntl.F_DUPFD_CLOEXEC, 3)
        with connection.Connection(fd) as duplicate:
            return _launch(duplicate.fileno())
    return _launch(handle)


def _launch(handle):
    program = Path(sys.executable).absolute()
    if getattr(sys, "frozen", False):
        args = [str(program), "--plugin-worker"]
    else:
        args = [str(program), "-IBSX", "utf8", str(Path(__file__).resolve())]
    # Retain only the OS paths needed to recognize private files and load
    # system libraries. No credentials, proxies, plugin paths or user packages.
    if sys.platform == "win32":
        keys = ("SystemRoot", "SystemDrive", "WINDIR", "USERPROFILE", "LOCALAPPDATA", "TMP", "TEMP")
        path = str(Path(os.environ["SystemRoot"]) / "System32")
        startup = subprocess.STARTUPINFO()
        startup.lpAttributeList = {"handle_list": [handle]}
        options = dict(startupinfo=startup, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        keys = ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "TMPDIR", "LANG")
        path = "/usr/bin:/bin"
        options = dict(pass_fds=(handle,))
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env.update(PATH=path, OPENSSL_CONF=os.devnull)
    env[_HANDLE] = str(handle)
    if sys.platform == "win32":
        os.set_handle_inheritable(handle, True)
    return subprocess.Popen(args, close_fds=True, cwd=program.parent, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, **options)


def invoke(request, check):
    """Blocking call on a GUI worker thread. check() raises on revocation."""
    wire = spec.encode(request)
    spec.require(len(wire) <= spec.MAX_WIRE, spec.INPUT)
    deadline = time.monotonic() + _TIMEOUT

    def receive(limit):
        while True:
            spec.require(time.monotonic() < deadline, _TIMEOUT_ERROR)
            check()
            if parent.poll(.08):
                data = parent.recv_bytes(limit)
                spec.require(time.monotonic() < deadline, _TIMEOUT_ERROR)
                return data

    try:
        parent, child = connection.Pipe()
        with parent:
            with child:
                process = _spawn(child)
            try:
                spec.require(receive(16) == b"ready", spec.FAILED)
                check()
                parent.send_bytes(wire)
                result = spec.decode(receive(spec.MAX_WIRE), spec.MAX_WIRE)
                check()
                spec.require(isinstance(result, dict), spec.FAILED)
                workbook = None
                if "workbook" in result:
                    size = result.pop("workbook")
                    spec.require((request["id"], request["action"]) == ("office", "workbook")
                                 and result.keys() == {"result"} and type(size) is int
                                 and 0 < size <= spec.MAX_WORKBOOK, spec.FAILED)
                    workbook = receive(size)
                    spec.require(len(workbook) == size and workbook.startswith(b"PK\x03\x04"), spec.FAILED)
                    check()
                # Give a successful worker a chance to release its runtime.
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=.2)
                spec.require(len(result) == 1, spec.FAILED)
                if "error" in result:
                    key = result["error"]
                    spec.require(isinstance(key, str) and 0 < len(key) <= 256 and key.isprintable(), spec.FAILED)
                    raise spec.PluginError(key)
                text = result.get("result")
                spec.require(isinstance(text, str) and len(text.encode("utf-8")) <= spec.MAX_RESULT, spec.FAILED)
                return (text, workbook) if workbook is not None else text
            finally:
                with suppress(OSError):
                    if process.poll() is None:
                        process.kill()
                process.wait(timeout=1)
    except (OSError, ValueError, EOFError, KeyError, TypeError, subprocess.SubprocessError):
        raise spec.PluginError(spec.FAILED) from None


if __name__ == "__main__":
    raise SystemExit(main())
