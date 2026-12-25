"""Per-user settings location and the confirmed server address."""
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


def read_server() -> str:
    try:
        with _connection_file().open("rb") as stream:
            raw = stream.read(4097)
        if len(raw) <= 4096:
            settings = json.loads(raw.decode("utf-8-sig"))
            if isinstance(settings, dict):
                return normalize_base(settings.get("server"))
    except (OSError, ValueError, RecursionError):
        pass
    return ""


def save_server(base: str) -> None:
    """Remember only the confirmed address. Device tokens stay in memory."""
    value = normalize_base(base)
    path = _connection_file()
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
