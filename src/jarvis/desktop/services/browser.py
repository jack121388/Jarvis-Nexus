"""Open trusted links in the installed Google Chrome browser."""
from http.server import BaseHTTPRequestHandler
import os
from pathlib import Path
import re
import secrets
import socket
from socketserver import TCPServer
import sys
import threading
import time

from PySide6.QtCore import QProcess, QUrl


def open_chrome(url: str) -> bool:
    """Launch a user-selected HTTPS link without a shell or browser fallback."""
    if not isinstance(url, str) or not url.startswith("https://") or "\\" in url:
        return False
    parsed = QUrl(url, QUrl.ParsingMode.StrictMode)
    if not parsed.isValid() or not parsed.host() or parsed.userInfo():
        return False
    return _launch(bytes(parsed.toEncoded()).decode("ascii"))


def _launch(target, private=False):
    args = ["--incognito", "--new-window", target] if private else [target]
    if sys.platform == "darwin":
        for folder in (Path("/Applications"), Path.home() / "Applications"):
            app = folder / "Google Chrome.app"
            if app.is_dir():
                if private:
                    binary = app / "Contents/MacOS/Google Chrome"
                    if binary.is_file():
                        return QProcess.startDetached(str(binary), args)[0]
                    continue
                return QProcess.startDetached("/usr/bin/open", ["-a", str(app), target])[0]
    elif sys.platform == "win32":
        for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            folder = os.environ.get(key)
            if folder:
                app = Path(folder) / "Google/Chrome/Application/chrome.exe"
                if app.is_absolute() and app.is_file():
                    return QProcess.startDetached(str(app), args)[0]
    return False


class _Jump(BaseHTTPRequestHandler):
    timeout = 1

    def log_message(self, *args):
        pass

    def do_GET(self):
        server = self.server
        if (self.client_address[0] != "127.0.0.1" or self.path != server.path
                or self.headers.get_all("Host") != [server.host]
                or time.monotonic() >= server.deadline or not server.target):
            self.send_error(404)
            return
        target, server.target = server.target, None
        self.send_response_only(302)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Location", target)
        self.send_header("Content-Length", "0")
        self.end_headers()


class _Loopback(TCPServer):
    timeout = 0.25

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, *args):
        pass

    def serve(self):
        with self:
            try:
                while self.target and time.monotonic() < self.deadline:
                    self.handle_request()
            finally:
                self.target = None


def open_chrome_private(url: str) -> bool:
    """Keep DingTalk challenges out of Chrome's command line and normal history."""
    if (not isinstance(url, str) or len(url) > 8192 or "\\" in url
            or not re.fullmatch(r"https://(?:[a-zA-Z0-9-]+\.)*dingtalk\.com/[!-~]*", url)
            or not QUrl(url, QUrl.ParsingMode.StrictMode).isValid()):
        return False
    server = None
    try:
        server = _Loopback(("127.0.0.1", 0), _Jump)
        server.host = "127.0.0.1:" + str(server.server_address[1])
        server.path = "/" + secrets.token_urlsafe(32)
        server.deadline = time.monotonic() + 15
        server.target = url
        if not _launch("http://" + server.host + server.path, private=True):
            return False
        threading.Thread(target=server.serve, daemon=True).start()
        server = None
        return True
    except (OSError, RuntimeError, ValueError):
        return False
    finally:
        if server is not None:
            server.server_close()
