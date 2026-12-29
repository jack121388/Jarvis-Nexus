"""Private Linux desktop worker. Only desktop_linux.serve starts this process."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from io import BytesIO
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

from PIL import Image, ImageChops
from Xlib import X, XK, Xatom, display, error, protocol
from Xlib.ext import xtest

from jarvis import remote
from jarvis.video import Encoder, VideoError
from .desktop_linux import _grant, _RESULTS


_WIDTH, _HEIGHT = 1920, 1200
# Canvas dimensions, JPEG quality and AV1 bitrate in bits per second.
_MODES = {"smooth": (960, 600, 58, 2_000_000), "auto": (1280, 800, 76, 4_000_000),
          "sharp": (1920, 1200, 88, 8_000_000)}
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
        self.root = self.x.screen().root
        self.root.change_attributes(background_pixel=0x253449, event_mask=X.StructureNotifyMask)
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


_KEYS = {
    "Shift": "Shift_L", "Ctrl": "Control_L", "Alt": "Alt_L", "Meta": "Super_L", "Space": "space",
    "Backspace": "BackSpace", "Esc": "Escape", "PageUp": "Prior", "PageDown": "Next",
    "Minus": "minus", "Equal": "equal", "BracketLeft": "bracketleft", "BracketRight": "bracketright",
    "Backslash": "backslash", "Semicolon": "semicolon", "Apostrophe": "apostrophe",
    "Comma": "comma", "Period": "period", "Slash": "slash", "Grave": "grave",
}


class _Input:
    def __init__(self, x):
        self.x = x
        if not x.has_extension("XTEST"):
            raise PermissionError
        self.keys = {}
        self.buttons = set()
        self.scroll = {"dx": 0, "dy": 0}
        self.codes = {key: x.keysym_to_keycode(XK.string_to_keysym(_KEYS.get(key, key)))
                      for key in remote.KEYS}
        # Reserve virtual keycodes outside the control vocabulary for committed
        # Unicode text. Never change any real keyboard, clipboard or selection.
        reserved = set(self.codes.values())
        for modifiers in x.get_modifier_mapping():
            reserved.update(modifiers)
        self.slots = [code for code in range(x.display.info.max_keycode, 127, -1)
                      if code not in reserved]
        self.index = 0

    def send(self, kind, code):
        xtest.fake_input(self.x, kind, code)

    def text(self, text):
        if len(self.slots) < len(text) or self.keys.keys() & {"Ctrl", "Alt", "Meta"}:
            raise ValueError
        codes = []
        for char in text:
            value = ord(char)
            symbol = value if value < 256 else 0x01000000 | value
            slot = self.slots[self.index]
            self.index = (self.index + 1) % len(self.slots)
            self.x.change_keyboard_mapping(slot, [(symbol, symbol)])
            codes.append(slot)
        self.x.sync()
        for code in codes:
            self.send(X.KeyPress, code)
            self.send(X.KeyRelease, code)

    def apply(self, event):
        kind = remote.validate_input(event)["type"]
        if kind in ("move", "button", "wheel"):
            xtest.fake_input(self.x, X.MotionNotify, root=self.x.screen().root,
                             x=round(event["x"] * (_WIDTH - 1)), y=round(event["y"] * (_HEIGHT - 1)))
        if kind == "button":
            button = {"left": 1, "middle": 2, "right": 3}[event["button"]]
            if event["down"] and button not in self.buttons:
                self.buttons.add(button)
                self.send(X.ButtonPress, button)
            elif not event["down"] and button in self.buttons:
                self.buttons.remove(button)
                self.send(X.ButtonRelease, button)
        elif kind == "wheel":
            for axis, positive, negative in (("dy", 4, 5), ("dx", 7, 6)):
                amount = self.scroll[axis] + event[axis]
                steps = int(amount / 120)
                self.scroll[axis] = amount - 120 * steps
                button = positive if steps > 0 else negative
                for _ in range(abs(steps)):
                    self.send(X.ButtonPress, button)
                    self.send(X.ButtonRelease, button)
        elif kind == "key":
            key = event["key"]
            if event["down"] and key not in self.keys:
                chord = self.keys.keys() | {key}
                if {"Ctrl", "Alt"} <= chord and (
                    chord & {"Delete", "Backspace"} or any(k.startswith("F") and len(k) > 1 for k in chord)
                ):
                    return
                code = self.codes[key]
                if not code:
                    raise ValueError
                self.keys[key] = code
                self.send(X.KeyPress, code)
            elif not event["down"] and key in self.keys:
                self.send(X.KeyRelease, self.keys.pop(key))
        elif kind == "text":
            self.text(event["text"])
        elif kind == "release":
            self.release()
        self.x.flush()

    def release(self):
        for button in self.buttons:
            self.send(X.ButtonRelease, button)
        for code in reversed(self.keys.values()):
            self.send(X.KeyRelease, code)
        self.keys.clear()
        self.buttons.clear()
        self.scroll = {"dx": 0, "dy": 0}
        self.x.flush()


def _encode(encoder, image, bitrate, seq):
    # libyuv ignores the fourth byte. Avoid a full RGBA copy on each update.
    try:
        pixels = image.tobytes("raw", "BGRX")
    except ValueError:  # Older Pillow builds may lack the RGB to BGRX packer.
        pixels = image.convert("RGBA").tobytes("raw", "BGRA")
    data = encoder.encode(image.width, image.height, pixels, bitrate)
    return remote.video_frame(seq, image.width, image.height, data)


class _Video:
    def __init__(self, x, video):
        self.x = x
        self.root = x.screen().root
        self.mode = "auto"
        self.previous = None
        self.pointer = None
        self.flow = remote.FrameFlow(video)
        self.encoder = self.worker = self.job = None
        self.pending = {}
        self.delay = 0.1
        self.rescan = 0
        self.damage = None
        if x.has_extension("DAMAGE"):
            x.damage_query_version()
            self.damage = self.root.damage_create(2)  # DamageReportBoundingBox
        screen = x.screen()
        if ((screen.width_in_pixels, screen.height_in_pixels, screen.root_depth) != (_WIDTH, _HEIGHT, 24)
                or x.display.info.image_byte_order != X.LSBFirst):
            raise RuntimeError

        if video:
            with suppress(VideoError):
                self.encoder = Encoder()
                self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="JarvisVideo")

    def close_encoder(self):
        if self.encoder:
            self.encoder.close()
            self.worker.shutdown(wait=False, cancel_futures=True)
            self.encoder = self.worker = self.job = None
            # On downgrade, the first JPEG must replace the entire canvas.
            self.previous = None

    def feedback(self, event):
        self.flow.feedback(event)
        seq = event["seq"]
        if event["type"] == "discard":
            self.close_encoder()
        else:
            lag = min(1.0, monotonic() - self.pending[seq])
            self.delay = 0.7 * self.delay + 0.3 * lag
        self.pending = {k: t for k, t in self.pending.items() if k > seq}

    def _track(self, packet):
        self.flow.frame(packet)
        self.pending[self.flow.seq] = monotonic()
        return packet

    def poll(self):
        if self.job is None or not self.job.done():
            return
        job, self.job = self.job, None
        try:
            packet = job.result()
        except (VideoError, ValueError, OSError, RuntimeError):
            self.close_encoder()
            return
        return self._track(packet)

    def interval(self):
        fps = 24 if self.encoder else 16
        if self.delay > 0.22:
            fps = 6 if self.delay > 0.45 else 10
        return 1 / (fps if self.damage else min(fps, 6))

    def cursor(self):
        point = self.root.query_pointer()
        pos = max(0, min(_WIDTH - 1, point.root_x)), max(0, min(_HEIGHT - 1, point.root_y))
        if pos != self.pointer:
            self.pointer = pos
            return remote.message("cursor", x=pos[0] / (_WIDTH - 1), y=pos[1] / (_HEIGHT - 1))

    def _area(self):
        # Subtract before the read, then include notifications already in
        # flight. Newer changes stay pending for the next acknowledged frame.
        # Occasionally compare the entire canvas even on a quiet display.
        full = self.previous is None or not self.damage or monotonic() >= self.rescan
        if not full and not self.x.pending_events():
            return
        if self.damage:
            self.x.damage_subtract(self.damage)
            self.x.sync()
        x1, y1, x2, y2 = _WIDTH, _HEIGHT, 0, 0
        for _ in range(self.x.pending_events()):
            event = self.x.next_event()
            if event.type == X.ConfigureNotify and (event.width, event.height) != (_WIDTH, _HEIGHT):
                raise RuntimeError
            if self.damage and getattr(event, "damage", None) == self.damage:
                area = event.area
                x1, y1 = min(x1, area.x), min(y1, area.y)
                x2, y2 = max(x2, area.x + area.width), max(y2, area.y + area.height)
        if full:
            self.rescan = monotonic() + 3
            return 0, 0, _WIDTH, _HEIGHT
        if x1 < x2 and y1 < y2:
            # Align the source to the same JPEG blocks at every scale.
            return (max(0, (x1 - 2) // 48 * 48), max(0, (y1 - 2) // 48 * 48),
                    min(_WIDTH, (x2 + 49) // 48 * 48), min(_HEIGHT, (y2 + 49) // 48 * 48))

    def picture(self):
        if self.job is not None or len(self.pending) >= 2:
            return
        region = self._area()
        if not region:
            return
        left, top, right, bottom = region
        size = right - left, bottom - top
        data = self.root.get_image(left, top, *size, X.ZPixmap, 0xffffffff)
        tile = Image.frombytes("RGB", size, data.data, "raw", "BGRX")
        cw, ch, quality, bitrate = _MODES[self.mode]
        x, y, x2, y2 = (n * cw // _WIDTH for n in region)
        if cw != _WIDTH:
            tile = tile.resize((x2 - x, y2 - y), getattr(Image, "Resampling", Image).BILINEAR)
        if self.previous is None:
            self.previous = tile
        else:
            old = self.previous.crop((x, y, x2, y2))
            changed = ImageChops.difference(old, tile).getbbox()
            if not changed:
                return
            self.previous.paste(tile, (x, y))
            if self.encoder is None:
                a, b, c, d = changed
                a, b = a // 16 * 16, b // 16 * 16
                tile = tile.crop((a, b, min(tile.width, (c + 15) // 16 * 16),
                                  min(tile.height, (d + 15) // 16 * 16)))
                x, y = x + a, y + b
        if self.encoder:
            # Only the normalized canvas reaches the encoder. No further
            # edits are made until poll consumes the result. A quality
            # change replaces the canvas without dropping a reference frame.
            try:
                self.job = self.worker.submit(_encode, self.encoder, self.previous, bitrate, self.flow.seq + 1)
            except RuntimeError:
                self.close_encoder()
            return
        quality -= 18 if self.delay > 0.45 else 8 if self.delay > 0.22 else 0
        for level, subsampling in ((quality, 0 if quality >= 70 else 2), (42, 2)):
            buffer = BytesIO()
            tile.save(buffer, "JPEG", quality=level, subsampling=subsampling)
            jpeg = buffer.getvalue()
            if len(jpeg) <= remote.MAX_PACKET - 17:
                return self._track(remote.frame(self.flow.seq + 1, cw, ch, x, y, tile.width, tile.height, jpeg))
        raise RuntimeError


class _Session:
    def __init__(self, sock, control, video):
        self.sock = sock
        self.control = control
        self.video = video
        self.inbox = queue.Queue(maxsize=96)
        self.send_lock = threading.Lock()
        self.last_seen = monotonic()
        self.failure = None

    def send(self, packet):
        if packet:
            with self.send_lock:
                if not self.failure and not _stopped():
                    remote.send(self.sock, packet)

    def receive(self):
        """The reader never touches Tk, X11 or the process supervisor."""
        try:
            while True:
                event = remote.parse(remote.receive(self.sock))
                self.last_seen = monotonic()
                if event == {"type": "ping"}:
                    self.send(remote.message("pong"))
                elif event["type"] == "end":
                    self.failure = "ended"
                    return
                elif event != {"type": "pong"}:
                    self.inbox.put(event, timeout=1)
        except TimeoutError:
            self.failure = "timeout"
        except (OSError, EOFError):
            self.failure = "network"
        except (ValueError, queue.Full):
            self.failure = "protocol"

    def handle(self, event, video, controls):
        kind = event["type"]
        if kind in ("ack", "discard"):
            video.feedback(event)
        elif kind == "quality" and len(event) == 2:
            value = event.get("value")
            if not isinstance(value, str) or value not in _MODES:
                raise ValueError
            if value != video.mode:
                video.mode, video.previous = value, None
        elif kind in remote.INPUT_TYPES:
            if not controls or not video.flow.ack:
                if event == {"type": "release"}:
                    return
                raise PermissionError
            controls.apply(event)
        else:
            raise ValueError

    def run(self):
        desktop = _Desktop(lambda: self.failure or _stopped())
        controls = video = None
        self.sock.settimeout(12)
        threading.Thread(target=self.receive, daemon=True).start()
        try:
            self.send(remote.message("ping"))
            desktop.start(self.control)
            video = _Video(desktop.x, self.video)
            if self.control:
                controls = _Input(desktop.x)
            tick = ping = picture = 0
            while not self.failure:
                if _stopped():
                    return "ended"
                if any(child.poll() is not None for child in desktop.essential):
                    return "unready"
                now = monotonic()
                # A minimized viewer can stop painting. Its two outstanding
                # pictures pause capture, while heartbeats keep the apps open.
                if now - self.last_seen > 12:
                    return "timeout"
                if now >= tick:
                    os.write(1, b".")
                    desktop.reap()
                    tick = now + 1
                if now >= ping:
                    self.send(remote.message("ping"))
                    ping = now + 3
                desktop.panel.update()
                if desktop.done:
                    return "ended"
                try:
                    for index in range(32):
                        event = self.inbox.get(timeout=0.015 if not index else 0)
                        if self.failure or _stopped():
                            return self.failure or "ended"
                        self.handle(event, video, controls)
                except queue.Empty:
                    pass
                if self.failure or _stopped():
                    return self.failure or "ended"
                self.send(video.poll())
                now = monotonic()
                if now >= picture and not self.failure:
                    picture = now + video.interval()
                    self.send(video.picture())
                    self.send(video.cursor())
            return self.failure
        finally:
            if controls:
                with suppress(error.ConnectionClosedError, OSError):
                    controls.release()
            if video:
                video.close_encoder()
            desktop.close()


def _main():
    if (len(sys.argv) != 4 or any(flag not in ("0", "1") for flag in sys.argv[2:]) or _grant() is None
            or os.getsid(0) != os.getpid() or "DISPLAY" in os.environ):
        return "disabled"
    try:
        with socket.socket(fileno=int(sys.argv[1])) as sock:
            sock.set_inheritable(False)
            return _Session(sock, sys.argv[2] == "1", sys.argv[3] == "1").run()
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
