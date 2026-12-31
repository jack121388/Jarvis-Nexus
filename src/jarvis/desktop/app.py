"""Jarvis desktop startup."""
from __future__ import annotations

import argparse
from contextlib import contextmanager, suppress
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import urlsplit


from . import VERSION
from .i18n import LANGUAGES, initialize, tr


def _loopback(value: str) -> str:
    from .services.transport import normalize_base

    try:
        base = normalize_base(value)
        if ipaddress.ip_address(urlsplit(base).hostname).is_loopback:
            return base
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(tr("--server 仅用于本机回环测试"))


@contextmanager
def _gui_collection():
    """Give the standalone GUI ownership of automatic cyclic collection."""
    import gc
    from time import monotonic
    from PySide6.QtCore import QTimer

    budget = gc.get_threshold()[0]
    if not gc.isenabled() or not budget:
        yield
        return
    last = full = monotonic()
    pressure = 0

    def collect():
        nonlocal last, full, pressure
        now = monotonic()
        busy = gc.get_count()[0] >= budget
        # Repeated navigation promotes rows before their deferred deletion.
        # Clear them in smaller batches when allocations stay high.
        if now - full >= 45 or (busy and pressure >= 8 and now - full >= 8):
            last = full = now
            pressure = 0
            gc.collect(2)
        elif now - last >= 5 or busy:
            last = now
            pressure = pressure + 1 if busy else 0
            gc.collect(0)

    timer = QTimer()
    timer.timeout.connect(collect)
    # Worker JSON decoding can otherwise traverse Python wrappers while Qt is
    # handling their C++ counterparts. Ordinary reference counting stays on.
    completed = False
    gc.disable()
    try:
        timer.start(500)
        yield
        completed = True
    finally:
        try:
            timer.stop()
            gc.collect(2)
        except Exception:
            if completed:
                raise
        finally:
            gc.enable()


def _installed_language(executable):
    # A verified install may need a manual first launch. Keep the macOS
    # fallback outside the signed application bundle.
    if sys.platform == "darwin":
        from .services.connection import settings_directory
        marker = settings_directory() / "installer-language.sha256"
    else:
        marker = executable.parent / ".setup" / "language.sha256"
    with suppress(OSError, RuntimeError, UnicodeError):
        if marker.resolve(strict=True) == marker and marker.is_file():
            with marker.open("rb") as stream:
                code, _, digest = stream.read(81).partition(b"\n")
            tag = code.decode("ascii")
            if tag in LANGUAGES and hashlib.sha256(code).hexdigest() == digest.decode("ascii").lower():
                return tag
    return None


def _run(server: str, check: bool, temporary: str = "", *, install_language=None,
         settings=False, chat="") -> int:
    from PySide6.QtCore import QSettings, QStandardPaths
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication

    if temporary:
        QStandardPaths.setTestModeEnabled(True)
        fmt = QSettings.Format.IniFormat
        QSettings.setDefaultFormat(fmt)
        for scope in (QSettings.Scope.UserScope, QSettings.Scope.SystemScope):
            QSettings.setPath(fmt, scope, temporary)

    args = [sys.argv[0]]
    if sys.platform == "win32" and os.environ.get("QT_QPA_PLATFORM", "") in ("", "windows"):
        # Use Qt's grayscale glyph rendering. Keep explicit platform options intact.
        args.extend(["-platform", "windows:fontengine=freetype"])
    app = QApplication(args)
    if temporary:
        app.setProperty("temporarySettings", temporary)
    app.setOrganizationName("Jarvis")
    app.setApplicationName("Jarvis")
    app.setApplicationVersion(VERSION)
    app.setApplicationDisplayName("Jarvis")
    executable = Path(sys.executable)
    if not temporary:
        preference = QSettings().value("language")
        if isinstance(preference, str) and (preference in LANGUAGES or preference == "system"):
            # Retain the user's preference on upgrades, including "system".
            install_language = None
        elif sys.platform in ("win32", "darwin") and not install_language and getattr(sys, "frozen", False):
            install_language = _installed_language(executable)
    initialize(app, install_language)
    if (sys.platform == "darwin" and getattr(sys, "frozen", False)
            and executable.parent.parts[-2:] == ("Contents", "MacOS")):
        # Leave the Dock icon to the bundle. The offscreen check has no Dock.
        icon_path = executable.parents[1] / "Resources" / "Jarvis.icns"
        if check and QIcon(str(icon_path)).pixmap(32).isNull():
            return 1
    else:
        app.setWindowIcon(QIcon(str(Path(__file__).with_name("assets") / "jarvis.ico")))
        if check and app.windowIcon().pixmap(32).isNull():
            return 1

    with _gui_collection():
        return _launch(app, server, check, settings=settings, chat=chat)


def _launch(app, server, check, *, settings=False, chat=""):
    from PySide6.QtCore import QSettings, QTimer
    from PySide6.QtWidgets import QMessageBox

    from .design import apply_theme
    from .services.connection import read_server, save_server
    from .services.session import Session
    from .shell.onboarding import setup
    from .shell.window import Window

    apply_theme(app, QSettings().value("theme", "system"))
    if not server:
        # A saved address can resume setup, but device and account access may have changed.
        previous = read_server()
        server = setup(parent=None, base=previous, startup=True)
        if not server:
            return 0
        if server != previous:
            # A conversation belongs to the paired workspace that launched us.
            chat = ""
            try:
                save_server(server)
            except (OSError, ValueError):
                QMessageBox.warning(None, "Jarvis", tr("未能保存连接设置，请检查本机配置目录的写入权限。"))
                return 1

    session = Session(server)
    if check:
        # Exercise the packaged widget tree without opening a socket or reading a chat.
        from .shell.onboarding import SetupDialog

        setup_screen = SetupDialog()
        setup_screen.ensurePolished()
        session.api.close()
        window = Window(session)
        window.ensurePolished()
        session.close()
        return 0 if window.centralWidget() else 1

    window = Window(session)
    scheduled = []
    window.updates.install.connect(scheduled.append)
    app.aboutToQuit.connect(session.close)
    app.aboutToQuit.connect(window.deleteLater)
    app.aboutToQuit.connect(session.deleteLater)
    try:
        window.show()
        session.start(chat)
        if settings:
            QTimer.singleShot(0, window, lambda: window.run("settings"))
        code = app.exec()
        return scheduled.pop().launch(code) if scheduled else code
    except BaseException:
        # aboutToQuit is not emitted if session startup fails.
        with suppress(Exception):
            session.close()
        raise


def main(argv=None) -> int:
    if sys.platform == "linux":
        from .linux_viewer import main as viewer_main
        return viewer_main(argv)

    parser = argparse.ArgumentParser(prog="Jarvis", allow_abbrev=False)
    parser.add_argument("--server", type=_loopback, metavar="ADDRESS", help=tr("连接本机测试服务"))
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--resume", metavar="CHAT_ID", help=tr("对话"))
    options.add_argument("--chat", metavar="ID", help=argparse.SUPPRESS)
    options.add_argument("--check", action="store_true", help=tr("离线检查桌面组件"))
    options.add_argument("--settings", action="store_true", help=tr("打开设置"))
    options.add_argument("--install-language", choices=tuple(LANGUAGES), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    # A real conversation always uses normal pairing and startup. The isolated
    # client has its own mutually exclusive option and cannot target a peer.
    if args.resume is not None and (args.server or not re.fullmatch(r"[0-9a-f]{32}", args.resume)):
        parser.error("--resume CHAT_ID")
    if args.chat is not None and (not args.server or not re.fullmatch(r"[0-9a-f]{32}", args.chat)):
        parser.error("--server ADDRESS --chat ID")
    if args.server and (args.check or args.install_language):
        parser.error("--server ADDRESS [--settings | --chat ID]")
    if args.check:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    if args.check or args.server:
        with tempfile.TemporaryDirectory(prefix="jarvis-check-") as temporary:
            return _run(args.server or "http://127.0.0.1:1", args.check, temporary,
                        settings=args.settings, chat=args.chat or "")
    return _run("", False, install_language=args.install_language, settings=args.settings,
                chat=args.resume or "")
