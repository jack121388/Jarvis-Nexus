"""Private Linux desktop worker. Only desktop_linux.serve starts this process."""
from __future__ import annotations

from contextlib import closing, suppress
import os
from pathlib import Path
import queue
import secrets
import select
import socket
import struct
import subprocess
import sys
import threading
from time import monotonic, sleep
import tkinter as tk

from Xlib import X, Xatom, display, error, protocol

from jarvis import crossdesk, remote
from .desktop_linux import _grant, _linux_grant, _RESULTS


_WIDTH, _HEIGHT = 1920, 1200
_IDLE, _SETUP = 12, 30
_FILES = "/usr/bin/pcmanfm"


def _stopped():
    return bool(select.select([0], [], [], 0)[0])


def _authority(path, cookie, number=b""):
    # One FamilyLocal MIT-MAGIC-COOKIE-1 record. Xvfb chooses the number,
    # then we scope the client copy to that exact display.
    fields = (socket.gethostname().encode(), number, b"MIT-MAGIC-COOKIE-1", cookie)
    with path.open("xb") as output:
        output.write(struct.pack("!H", 256))
        for field in fields:
            output.write(struct.pack("!H", len(field)) + field)


class _Desktop:
    def __init__(self, cancelled):
        self.cancelled = cancelled
        self.children = []
        self.essential = []
        self.done = False
        self.files_configured = False
        self.panel = self.x = None

    def launch(self, *args, pipe=False):
        if self.cancelled():
            raise EOFError
        child = subprocess.Popen(args, cwd=Path.home(), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE if pipe else subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, close_fds=True)
        self.children.append(child)
        return child

    def start(self, control):
        cookie = secrets.token_bytes(16)
        auth = Path(os.environ["XAUTHORITY"])
        _authority(auth, cookie)
        # Key repeats come from the focused viewer. Never repeat a held
        # key locally during network stalls.
        server = self.launch("/usr/bin/Xvfb", "-displayfd", "1", "-screen", "0",
                             f"{_WIDTH}x{_HEIGHT}x24", "-nolisten", "tcp", "-auth", str(auth),
                             "-dpi", "132", "-noreset", "-s", "0", "-r", pipe=True)
        self.essential.append(server)
        with server.stdout as pipe:
            if not select.select([pipe], [], [], 4)[0]:
                raise TimeoutError
            number = pipe.readline(8).strip()
        if not number.isdigit() or server.poll() is not None:
            raise RuntimeError
        client_auth = auth.with_name("client.auth")
        _authority(client_auth, cookie, number)
        os.environ["XAUTHORITY"] = str(client_auth)
        os.environ["DISPLAY"] = ":" + number.decode("ascii")
        # Force Unix transport and verify the actual peer before any X input
        # or screen read. No discovery of, or fallback to, a login display.
        self.x = display.Display("unix/" + os.environ["DISPLAY"])
        peer = self.x.display.socket.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        pid, uid, _ = struct.unpack("iII", peer)
        if (pid, uid) != (server.pid, os.geteuid()) or server.poll() is not None:
            raise PermissionError
        self.server = server
        screen = self.x.screen()
        if ((screen.width_in_pixels, screen.height_in_pixels, screen.root_depth) != (_WIDTH, _HEIGHT, 24)
                or self.x.display.info.image_byte_order != X.LSBFirst):
            raise RuntimeError
        self.root = screen.root
        self.root.change_attributes(background_pixel=0x253449)
        self.root.clear_area()
        self.x.sync()

        address = os.environ["DBUS_SESSION_BUS_ADDRESS"]
        bus = self.launch("/usr/bin/dbus-daemon", "--session", "--nofork", "--nopidfile",
                          "--address=" + address, "--print-address=1", pipe=True)
        self.essential.append(bus)
        with bus.stdout as pipe:
            if not select.select([pipe], [], [], 2)[0] or not pipe.readline(256):
                raise RuntimeError
        self._panel(control)
        manager = self.launch("/usr/bin/openbox")
        self.essential.append(manager)
        ready = self.x.intern_atom("_NET_SUPPORTING_WM_CHECK")
        deadline = monotonic() + 2
        while not self.root.get_full_property(ready, Xatom.WINDOW):
            if self.cancelled() or manager.poll() is not None or monotonic() > deadline:
                raise RuntimeError
            sleep(0.025)
        # Give the first file window time to appear without making it a
        # prerequisite for displaying the panel or using the terminal.
        files = self.files()
        if files is None:
            return
        clients = self.x.intern_atom("_NET_CLIENT_LIST")
        deadline = monotonic() + 2
        while monotonic() < deadline:
            windows = self.root.get_full_property(clients, Xatom.WINDOW)
            if windows is not None and any(xid != self.panel_id for xid in windows.value):
                break
            if self.cancelled():
                raise EOFError
            if files.poll() is not None:
                break
            self.panel.update()
            sleep(0.025)

    def engine_env(self):
        # The native peer independently checks its parent and the X server
        # process. Never export these identifiers into the desktop apps.
        return dict(LANG="C.UTF-8", DISPLAY=os.environ["DISPLAY"], XAUTHORITY=os.environ["XAUTHORITY"],
                    XDG_RUNTIME_DIR=os.environ["XDG_RUNTIME_DIR"], JARVIS_XVFB_PID=str(self.server.pid),
                    JARVIS_X11_OWNER_PID=str(os.getpid()))

    def ready(self):
        if (any(child.poll() is not None for child in self.essential)
                or not self.panel.winfo_viewable() or not self.finish.winfo_viewable()):
            return False
        left, top = self.finish.winfo_rootx(), self.finish.winfo_rooty()
        if not (0 <= left < left + self.finish.winfo_width() <= _WIDTH
                and 0 <= top < top + self.finish.winfo_height() <= _HEIGHT):
            return False
        geometry = self.root.get_geometry()
        return (geometry.width, geometry.height, geometry.depth) == (_WIDTH, _HEIGHT, 24)

    def _panel(self, control):
        panel = self.panel = tk.Tk(screenName=os.environ["DISPLAY"], className="Jarvis")
        panel.title("Jarvis · Ubuntu")
        panel.geometry(f"{_WIDTH}x72+0+0")
        panel.wm_attributes("-type", "dock")
        panel.wm_attributes("-topmost", True)
        panel.configure(bg="#152132")
        panel.protocol("WM_DELETE_WINDOW", self.end)
        font = ("Noto Sans CJK SC", -20)

        def label(text, color):
            tk.Label(panel, text=text, font=font, bg="#152132", fg=color).pack(side="left", padx=22)

        def button(text, action, side="left"):
            widget = tk.Button(panel, text=text, command=action, font=font, relief="flat", bd=0,
                               highlightthickness=0, padx=18, pady=6,
                               bg="#33465b" if side == "left" else "#8b3844",
                               fg="white", activebackground="#426282", activeforeground="white")
            widget.pack(side=side, padx=8)
            return widget

        label("Jarvis   /   Ubuntu", "#ffffff")
        label("●  可控制   Control" if control else "●  仅查看   View only", "#7be4c1")
        self.file_button = button("文件   Files", self.files)
        button("终端   Terminal", self.terminal)
        button("切换窗口   Switch window", self.windows)
        self.finish = button("结束会话   End", self.end, "right")
        self.confirm_at = 0
        panel.update()
        # Set the reserved edge on Tk's wrapper before Openbox reparents it.
        outer = self.x.create_resource_object("window", panel.winfo_id()).query_tree().parent
        self.panel_id = outer.id
        outer.change_property(self.x.intern_atom("_NET_WM_STRUT"), Xatom.CARDINAL, 32, [0, 0, 72, 0])
        self.x.sync()

    def _configure_files(self):
        profile = Path(os.environ["XDG_CONFIG_HOME"]) / "pcmanfm" / "default"
        profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = profile / "pcmanfm.conf"
        config = path.open("x", encoding="utf-8")
        try:
            with config:
                config.write("[volume]\nmount_on_startup=0\nmount_removable=0\nautorun=0\n"
                             "[ui]\nwin_width=1280\nwin_height=820\nsplitter_pos=240\n")
        except OSError:
            with suppress(OSError):
                path.unlink()
            raise
        self.files_configured = True

    def _files_failed(self):
        self.file_button.configure(text="重试文件   Retry Files", bg="#864619")

    def files(self):
        try:
            if not self.files_configured:
                self._configure_files()
            process = self.launch(_FILES, "--no-desktop", "--new-win", str(Path.home()))
        except (OSError, subprocess.SubprocessError):
            self._files_failed()
            return None
        self.file_button.configure(text="文件   Files", bg="#33465b")
        return process

    def reap(self):
        live = []
        for child in self.children:
            status = child.poll()
            if status is None:
                live.append(child)
            elif status and child.args[0] == _FILES:
                self._files_failed()
        self.children = live

    def terminal(self):
        self.launch("/usr/bin/xterm", "-u8", "-fa", "Monospace", "-fs", "13",
                    "-fg", "#e1eaf5", "-bg", "#121d2d", "-geometry", "94x28")

    def windows(self):
        clients = self.root.get_full_property(self.x.intern_atom("_NET_CLIENT_LIST"), Xatom.WINDOW)
        if clients is None:
            return
        menu = tk.Menu(self.panel, tearoff=False, font=("Noto Sans CJK SC", -18))
        for xid in clients.value:
            if xid == self.panel_id:
                continue
            with suppress(error.BadWindow):
                win = self.x.create_resource_object("window", xid)
                title = win.get_property(self.x.intern_atom("_NET_WM_NAME"), X.AnyPropertyType, 0, 40)
                name = bytes(title.value).decode("utf-8", "replace") if title else str(xid)
                menu.add_command(label=name[:72], command=lambda w=win: self.activate(w))
        menu.bind("<Unmap>", lambda _: menu.after_idle(menu.destroy))
        menu.tk_popup(self.panel.winfo_pointerx(), 72)

    def activate(self, window):
        request = protocol.event.ClientMessage(window=window, client_type=self.x.intern_atom("_NET_ACTIVE_WINDOW"),
                                               data=(32, [2, X.CurrentTime, 0, 0, 0]))
        self.root.send_event(request, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
        self.x.flush()

    def end(self):
        # Keep the frame loop and its watchdog alive during confirmation.
        now = monotonic()
        if now < self.confirm_at:
            return
        if self.confirm_at and now < self.confirm_at + 6:
            self.done = True
            return
        self.confirm_at = now + .4
        self.finish.config(text="再次点击关闭桌面和程序   Click again to close desktop and apps")
        self.panel.after(6400, lambda: self.finish.config(text="结束会话   End"))

    def close(self):
        if self.panel is not None:
            with suppress(tk.TclError):
                self.panel.destroy()
            self.panel = None
        if self.x is not None:
            with suppress(error.ConnectionClosedError, OSError):
                self.x.close()
        for child in reversed(self.children):
            if child.poll() is None:
                with suppress(ProcessLookupError):
                    child.terminate()
        deadline = monotonic() + 0.45
        for child in self.children:
            try:
                child.wait(timeout=max(0, deadline - monotonic()))
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


class _Session:
    def __init__(self, sock, control, grant, direct):
        self.sock = sock
        self.control = control
        self.grant = grant
        self.direct = direct
        self.flow = remote.SignalFlow(direct, viewer=False)
        self.inbox = queue.Queue(maxsize=256)
        self.outbox = queue.Queue(maxsize=256)
        self.last_seen = monotonic()
        self.setup_deadline = self.last_seen + _SETUP
        self.connected = False
        self.failure = None

    def network(self):
        """Only this thread touches the socket or advances either signaling sequence."""
        try:
            ping = 0
            while not self.failure and not _stopped():
                now = monotonic()
                if now - self.last_seen >= _IDLE:
                    raise TimeoutError
                if now >= ping:
                    remote.send(self.sock, remote.message("ping"))
                    ping = now + 3
                try:
                    for _ in range(32):
                        packet = self.outbox.get_nowait()
                        self.flow.check(packet, incoming=False)
                        if self.failure or _stopped():
                            return
                        remote.send(self.sock, packet)
                except queue.Empty:
                    pass
                if not select.select([self.sock], [], [], 0.02)[0]:
                    continue
                packet = remote.receive(self.sock, deadline=self.last_seen + _IDLE)
                now = monotonic()
                if now - self.last_seen >= _IDLE:
                    raise TimeoutError
                self.last_seen = now
                if packet.startswith(b"S"):
                    self.flow.check(packet, incoming=True)
                    self.inbox.put_nowait(packet)
                    continue
                event = remote.parse(packet)
                if event == {"type": "ping"}:
                    remote.send(self.sock, remote.message("pong"))
                elif event["type"] == "end" and len(event) == 2 and isinstance(event.get("code"), str):
                    self.failure = "ended"
                    return
                elif event != {"type": "pong"}:
                    raise ValueError
        except TimeoutError:
            self.failure = "timeout"
        except (OSError, EOFError):
            self.failure = "network"
        except (ValueError, queue.Full):
            self.failure = "protocol"
        except Exception:
            self.failure = "failed"

    def stopped(self, desktop, *, verify=True):
        # Recheck liveness and deadlines after potentially blocking X11 or
        # filesystem calls, immediately before allowing capture or input.
        if verify and not desktop.done:
            if not desktop.ready():
                return "unready"
            if _grant() != self.grant:
                return "disabled"
        if self.failure or _stopped() or desktop.done:
            return self.failure or "ended"
        now = monotonic()
        if now - self.last_seen >= _IDLE or (not self.connected and now >= self.setup_deadline):
            return "timeout"
        return None

    def stream(self, desktop, engine):
        tick = picture = 0
        displays = {}
        selected = None
        while True:
            desktop.panel.update()
            now = monotonic()
            if reason := self.stopped(desktop, verify=now >= tick):
                return reason
            if now >= tick:
                os.write(1, b".")
                desktop.reap()
                tick = now + 1
            try:
                for _ in range(32):
                    engine.send(self.inbox.get_nowait())
            except queue.Empty:
                pass
            for _ in range(64):
                packet = engine.receive()
                if packet is None:
                    break
                if packet.startswith(b"S"):
                    self.outbox.put_nowait(packet)
                    continue
                event = remote.parse(packet)
                if event["type"] == "end":
                    code = event.get("code")
                    return code if code in _RESULTS else "failed"
                if event == {"type": "connected"} and not self.connected:
                    self.connected = True
                    continue
                if self.connected and event["type"] in ("displays", "display"):
                    # The private X server remains the same. Selecting a
                    # RandR monitor is allowed without a keyboard grant.
                    if reason := self.stopped(desktop):
                        return reason
                    if event["type"] == "displays":
                        inventory = remote.validate_displays(event)
                        if displays and (list(inventory.items()) != list(displays.items())
                                         or selected != event["selected"]):
                            raise ValueError
                        displays, selected = inventory, event["selected"]
                    else:
                        selected = remote.validate_display(event, displays)
                    continue
                if not self.connected or not self.control or event["type"] not in remote.INPUT_TYPES:
                    raise PermissionError
                # Native input also requires a painted frame and a matching
                # FIFO approval. The End button belongs to the disposable
                # desktop itself, so retain its two-click confirmation.
                desktop.panel.update()
                if reason := self.stopped(desktop):
                    return reason
                engine.send(remote.message("apply", event=remote.validate_input(event)))
            if self.connected and monotonic() >= picture:
                if reason := self.stopped(desktop):
                    return reason
                engine.capture()
                picture = monotonic() + remote.CAPTURE_INTERVAL
            delay = min(0.01, max(0, picture - monotonic())) if self.connected else 0.01
            if select.select([0], [], [], delay)[0]:
                return "ended"

    def run(self):
        desktop = _Desktop(lambda: self.failure or _stopped())
        self.sock.settimeout(_IDLE)
        threading.Thread(target=self.network, daemon=True).start()
        try:
            desktop.start(self.control)
            desktop.panel.update()
            if reason := self.stopped(desktop):
                return reason
            os.write(1, b".")
            with closing(crossdesk.Engine(self.direct, viewer=False, control=self.control,
                                          env=desktop.engine_env())) as engine:
                return self.stream(desktop, engine)
        except (EOFError, RuntimeError):
            if self.failure or _stopped():
                return self.failure or "ended"
            raise
        except queue.Full:
            return "network"
        finally:
            self.failure = "ended"
            desktop.close()


def _main():
    grant = _grant()
    if (len(sys.argv) != 2 or grant is None or os.getsid(0) != os.getpid() or "DISPLAY" in os.environ):
        return "disabled"
    try:
        record = sys.stdin.buffer.readline(remote.MAX_JSON + 1)
        if not record.endswith(b"\n") or _stopped():
            return "disabled"
        start = remote.parse(record[:-1])
        if (start["type"] != "start" or len(start) != 4 or type(start.get("control")) is not bool
                or start.get("grant") != list(grant) or _grant() != grant):
            return "disabled"
        with socket.socket(fileno=int(sys.argv[1])) as sock:
            sock.set_inheritable(False)
            direct = _linux_grant(start.get("direct"))
            return _Session(sock, start["control"], grant, direct).run()
    except PermissionError:
        return "denied"
    except TimeoutError:
        return "timeout"
    except ValueError:
        return "protocol"
    except (EOFError, ConnectionError):
        return "network"
    except Exception:
        # A virtual X display has no screen-recording permission to grant.
        # Error text can contain display paths, window data or input.
        return "unready"


if __name__ == "__main__":
    sys.exit(_RESULTS.index(_main()))
