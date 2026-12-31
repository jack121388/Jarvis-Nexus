"""Short-lived Codex role layers for one private app-server process."""
from contextlib import ExitStack, contextmanager
import errno
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile


_ERROR = "无法准备员工配置，请检查服务器的临时存储。"
_DESCRIPTION = "Use only for the selected staff assignment matching this role."


class RoleConfigError(ValueError):
    """A fixed public failure with no paths or private instructions."""


def _layers(profiles):
    if type(profiles) is not tuple or len(profiles) > 6:
        raise ValueError
    layers = {}
    remaining = 256 * 1024
    for pair in profiles:
        if type(pair) is not tuple or len(pair) != 2:
            raise ValueError
        alias, guidance = pair
        if (type(alias) is not str or not re.fullmatch(r"jarvis_staff_[0-9a-f]{24}", alias)
                or alias in layers or type(guidance) is not str or not 1 <= len(guidance) <= 12000
                or "\0" in guidance or not guidance.strip()):
            raise ValueError
        # JSON basic-string escapes also work in TOML, except DEL must be escaped
        # and supplementary characters need literal UTF-8, not surrogate pairs.
        value = json.dumps(guidance, ensure_ascii=False).replace("\x7f", "\\u007f")
        data = f"developer_instructions = {value}\n".encode("utf-8")
        remaining -= len(data)
        if remaining < 0:
            raise ValueError
        layers[alias] = data
    return layers


def _roots():
    if os.name == "nt":
        # Earlier Windows builds ignore mkdir(0700), even for mkdtemp.
        if sys.version_info.micro < {9: 20, 10: 15, 11: 10, 12: 4}.get(sys.version_info.minor, 0):
            raise OSError
        return (os.environ.get("TEMP", ""), os.environ.get("TMP", ""))
    return ("/dev/shm", "/tmp") if sys.platform == "linux" else ("/tmp",)


def _directory():
    # Avoid tempfile's implicit cwd fallback or probing user/project directories.
    home = Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME") else Path.home() / ".codex"
    excluded = [Path(__file__).resolve().parents[2], home.resolve()]
    cwd = Path.cwd().resolve()
    if cwd.parent != cwd:
        excluded.append(cwd)
    for root in _roots():
        base = Path(root)
        if not base.is_absolute() or base.drive.startswith("\\\\"):
            continue
        try:
            base = base.resolve(strict=True)
            if any(base.is_relative_to(path) for path in excluded):
                continue
            if any(p.name.lower() == ".codex" or (p / ".git").exists() for p in (base, *base.parents)):
                continue
            return Path(tempfile.mkdtemp(prefix="jarvis-staff-", dir=base))
        except OSError:
            continue
    raise OSError


def _remove_dir(folder, identity):
    try:
        if os.path.samestat(identity, folder.lstat()):
            folder.rmdir()  # Never recurse into unexpected entries.
    except OSError as error:
        if error.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
            raise


def _remove_file(fd, target, parent):
    # Pin the original inode until cleanup, even if a caller replaced the name.
    try:
        original = os.fstat(fd)
        if parent is None:  # Windows disallows unlinking an open file.
            os.close(fd)
            fd = None
        if os.path.samestat(original, os.stat(target, dir_fd=parent, follow_symlinks=False)):
            os.unlink(target, dir_fd=parent)
    except FileNotFoundError:
        pass
    finally:
        if fd is not None:
            os.close(fd)


def _prepare(resources, layers):
    if not layers:
        return {}
    folder = _directory()
    identity = folder.lstat()
    if not stat.S_ISDIR(identity.st_mode) or not identity.st_ino:
        raise OSError
    resources.callback(_remove_dir, folder, identity)
    parent = None
    if os.name == "posix":
        parent = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        resources.callback(os.close, parent)
        if (not os.path.samestat(identity, os.fstat(parent))
                or identity.st_uid != os.geteuid() or identity.st_mode & 0o777 != 0o700):
            raise OSError
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    config = {}
    for index, (alias, data) in enumerate(layers.items()):
        path = folder / f"{index}.toml"
        target = path if parent is None else path.name
        fd = os.open(target, flags, 0o600, dir_fd=parent)
        resources.callback(_remove_file, fd, target, parent)
        if not os.path.samestat(identity, folder.lstat()):
            raise OSError
        if parent is not None:
            os.fchmod(fd, 0o600)
        if os.write(fd, data) != len(data) or not os.path.samestat(os.fstat(fd), path.lstat()):
            raise OSError
        config[f"agents.{alias}.description"] = _DESCRIPTION
        config[f"agents.{alias}.config_file"] = str(path)
    return config


@contextmanager
def employee_roles(profiles: tuple[tuple[str, str], ...]):
    """Keep the role files available for lazy loading until the CLI has closed."""
    resources = ExitStack()
    try:
        try:
            config = _prepare(resources, _layers(profiles))
        except Exception:
            config = None
        if config is None:
            raise RoleConfigError(_ERROR) from None
        yield config
    finally:
        try:
            resources.close()
        except Exception:
            cleanup_failed = True
        else:
            cleanup_failed = False
        if cleanup_failed and sys.exc_info()[0] is None:
            raise RoleConfigError(_ERROR) from None
