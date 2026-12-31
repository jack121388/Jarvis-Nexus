"""Per-user settings and separate confirmed and unfinished connections."""
from contextlib import suppress
import json
import os
from pathlib import Path
import sys
import tempfile

from PySide6.QtCore import QCoreApplication

from .transport import normalize_base


def settings_directory() -> Path:
    app = QCoreApplication.instance()
    temporary = app.property("temporarySettings") if app else None
    if temporary:
        root = Path(temporary)
    elif sys.platform == "win32":
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return root / "Jarvis"


def _connection_file() -> Path:
    return settings_directory() / "connection.json"


def _pending_file() -> Path:
    return settings_directory() / "pending-connection.json"


def _read(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            raw = stream.read(4097)
        if len(raw) <= 4096:
            settings = json.loads(raw.decode("utf-8-sig"))
            if isinstance(settings, dict):
                return normalize_base(settings.get("server"))
    except (OSError, ValueError, RecursionError):
        pass
    return ""


def read_server() -> str:
    return _read(_connection_file())


def pending_server() -> str:
    """A form prefill only. Never use it for automatic connection or consent."""
    value = _read(_pending_file())
    return value if value.startswith("https://") else ""


def _write(path: Path, base: str) -> None:
    value = normalize_base(base)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    pending = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with pending:
            json.dump({"server": value}, pending)
            pending.flush()
            os.fsync(pending.fileno())
        os.replace(pending.name, path)
    finally:
        Path(pending.name).unlink(missing_ok=True)


def remember_enrollment(base: str) -> None:
    """Keep only the address if setup stops after a single-use enrollment."""
    if base.startswith("https://"):
        _write(_pending_file(), base)


def save_server(base: str) -> None:
    """Remember only the confirmed address. Device tokens stay in memory."""
    _write(_connection_file(), base)
    with suppress(OSError):
        _pending_file().unlink(missing_ok=True)
