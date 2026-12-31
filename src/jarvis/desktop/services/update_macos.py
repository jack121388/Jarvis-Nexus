"""Hand an authenticated Mac release to the current user's system installer."""
from __future__ import annotations

from contextlib import suppress
import hashlib
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from xml.parsers.expat import ExpatError

from .. import VERSION
from .release import ReleaseError


_IMAGE = "Jarvis-macOS-arm64.dmg"
_PKG = "Jarvis-macOS-arm64.pkg"
_CLIENT = "com.jarvisdesktop.client"
_HDI = "/usr/bin/hdiutil"

# This supervisor outlives the frozen interpreter. Arguments are always separate
# from the script. Never terminate a process or interrupt an in-flight installer.
_SUPERVISOR = r"""
set -u
umask 077
parent=$1
owner=$2
dir=$3
package="$dir/Jarvis-macOS-arm64.pkg"
app="$HOME/Applications/Jarvis.app"
old=$4
new=$5
expected=$6
mode=${7-install}
private() {
    [ -d "$dir" ] && [ ! -L "$dir" ] && [ "$(/usr/bin/stat -f %u "$dir")" = "$owner" ]
}
cleanup() {
    private || return
    /bin/rm -f "$package" "$dir/Jarvis-macOS-arm64.dmg"
    /bin/rmdir "$dir"
}
[ "$mode" = resume ] || trap cleanup EXIT
console() { [ "$(/usr/bin/stat -f %u /dev/console)" = "$owner" ]; }
idle() {
    /usr/bin/pgrep -u "$owner" -x 'Jarvis|JarvisInstaller'
    [ "$?" -eq 1 ]
}
running() {
    pid=$(/usr/bin/pgrep -u "$owner" -x Jarvis) || return 1
    case "$pid" in ''|*[!0-9]*) return 1 ;; esac
    [ "$(/bin/ps -ww -p "$pid" -o comm=)" = "$app/Contents/MacOS/Jarvis" ]
}
matches() {
    [ -f "$1" ] && [ ! -L "$1" ] &&
        hash=$(/usr/bin/shasum -a 256 < "$1") && [ "${hash%% *}" = "$2" ]
}
valid() {
    [ -d "$1" ] && [ ! -L "$1" ] &&
        [ "$(/usr/bin/stat -f %u "$1")" = "$owner" ] &&
        matches "$1/Contents/MacOS/Jarvis" "$2" &&
        /usr/bin/codesign --verify --strict --deep "$1"
}
resume() {
    console && idle && valid "$app" "$1" && /usr/bin/open "$app"
}
count=0
while kill -0 "$parent" 2>/dev/null; do
    [ "$count" -lt 60 ] || exit 1
    count=$((count+1))
    /bin/sleep 1
done
if [ "$mode" = resume ]; then
    resume "$old"
    exit $?
fi
console && idle && valid "$app" "$old" || exit 1
work=$(/usr/bin/mktemp -d "$HOME/Applications/.Jarvis-update-XXXXXXXX") ||
    { resume "$old"; exit 1; }
backup="$work/Jarvis.app"
if ! /usr/bin/ditto "$app" "$backup" || ! valid "$backup" "$old" ||
   ! valid "$app" "$old" || ! console || ! idle || ! private || ! matches "$package" "$expected"; then
    /bin/rm -rf "$backup"
    /bin/rmdir "$work"
    resume "$old"
    exit 1
fi
if /usr/sbin/installer -pkg "$package" -target CurrentUserHomeDirectory && valid "$app" "$new"; then
    # LaunchServices can accept a request even if the client immediately crashes.
    # Keep the backup until the same installed process survives startup.
    console && idle || exit 1
    if /usr/bin/open "$app"; then
        count=0
        while [ "$count" -lt 10 ]; do
            /bin/sleep 1 || exit 1
            console || exit 1
            if running; then
                first=$pid
                /bin/sleep 10 || exit 1
                console && valid "$app" "$new" || exit 1
                if running && [ "$pid" = "$first" ]; then
                    /bin/rm -rf "$backup"
                    /bin/rmdir "$work"
                    exit 0
                fi
                break
            fi
            count=$((count+1))
        done
    fi
fi
# Recover only our verified bundle. If another instance starts or a different
# build appears, leave the backup intact instead of replacing the other build.
console && idle && valid "$backup" "$old" || exit 1
if valid "$app" "$old"; then
    /bin/rm -rf "$backup"
else
    if [ -e "$app" ] || [ -L "$app" ]; then
        [ -d "$app" ] && [ ! -L "$app" ] &&
            [ "$(/usr/bin/stat -f %u "$app")" = "$owner" ] || exit 1
        if /usr/bin/codesign --verify --strict --deep "$app"; then
            valid "$app" "$new" || exit 1
        fi
        console && idle && /bin/mv "$app" "$work/failed.app" || exit 1
    fi
    /bin/mv "$backup" "$app" && valid "$app" "$old" || exit 1
    if valid "$work/failed.app" "$new"; then
        /bin/rm -rf "$work/failed.app"
    fi
fi
/bin/rmdir "$work"
resume "$old"
exit 1
"""


def _require(condition):
    if not condition:
        raise OSError("Invalid Jarvis update")


def _digest(path):
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.resolve(strict=True) == path
             and 0 < info.st_size <= 512 << 20)
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            value.update(chunk)
    return value.hexdigest()


def _run(env, *args):
    result = subprocess.run(args, cwd="/", env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=90, check=True)
    return result.stdout


def _bundle(env, app, identifier, executable, version):
    _require(app.resolve(strict=True) == app)
    _run(env, "/usr/bin/codesign", "--verify", "--deep", "--strict", app)
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    _require(info["CFBundleIdentifier"] == identifier and info["CFBundleExecutable"] == executable
             and info["CFBundleVersion"] == info["CFBundleShortVersionString"] == version)
    return _digest(app / "Contents/MacOS" / executable)


def _unpack(env, image, version):
    """Unmount before the GUI can request an exit, including failed inspections."""
    mount = image.parent / "volume"
    mount.mkdir(mode=0o700)
    try:
        data = _run(env, _HDI, "attach", "-readonly", "-nobrowse", "-noautoopen",
                    "-mountpoint", mount, "-plist", image)
        entries = plistlib.loads(data)["system-entities"]
        points = [Path(item["mount-point"]).resolve(strict=True) for item in entries if item.get("mount-point")]
        _require(points == [mount]
                 and mount.is_mount() and os.statvfs(mount).f_flag & os.ST_RDONLY)
        installer = mount / "Install Jarvis.app"
        _bundle(env, installer, "com.jarvisdesktop.installer", "JarvisInstaller", version)
        source = installer / "Contents/Resources" / _PKG
        package = image.parent / _PKG
        expected = _digest(source)
        _run(env, "/usr/bin/ditto", source, package)
        _require(_digest(package) == expected)
        return expected
    finally:
        for attempt in range(3):
            if not mount.is_mount():
                break
            try:
                _run(env, _HDI, "detach", mount)
            except (OSError, subprocess.SubprocessError):
                if attempt < 2:
                    time.sleep(1)
        _require(not mount.is_mount())
        with suppress(FileNotFoundError):
            mount.rmdir()


def _inspect(env, package, version):
    # Validate the same script-free, home-only package as the interactive installer.
    with tempfile.TemporaryDirectory(dir=package.parent) as folder:
        expanded = Path(folder) / "expanded"
        _run(env, "/usr/sbin/pkgutil", "--expand-full", package, expanded)
        dist = ET.parse(expanded / "Distribution").getroot()
        options = dist.find("options")
        domains = dist.find("domains")
        _require(domains is not None and domains.attrib == {
            "enable_currentUserHome": "true", "enable_localSystem": "false", "enable_anywhere": "false"})
        _require(options is not None and options.get("hostArchitectures") == "arm64"
                 and options.get("require-scripts") == options.get("allow-external-scripts") == "false"
                 and not dist.findall(".//script"))
        component, = expanded.glob("*.pkg")
        refs = dist.findall(".//pkg-ref")
        _require(all(ref.get("id") == _CLIENT + ".pkg" for ref in refs)
                 and [ref.get("version") for ref in refs if ref.get("version")] == [version]
                 and [ref.text.strip().removeprefix("#") for ref in refs if (ref.text or "").strip()]
                 == [component.name])
        meta = ET.parse(component / "PackageInfo").getroot()
        _require(meta.get("version") == version and meta.get("identifier") == _CLIENT + ".pkg"
                 and meta.get("install-location") == "/Applications" and meta.find("scripts") is None
                 and not (component / "Scripts").exists())
        client, = (component / "Payload").iterdir()
        _require(client.name == "Jarvis.app")
        digest = _bundle(env, client, _CLIENT, "Jarvis", version)
        # Run the authenticated payload in the update worker, before Qt can
        # close. --check constructs the widget tree offline with test settings.
        home = Path(folder) / "home"
        home.mkdir(mode=0o700)
        isolated = dict(env, HOME=str(home), CFFIXED_USER_HOME=str(home), TMPDIR=str(home),
                        QT_QPA_PLATFORM="offscreen", PYINSTALLER_RESET_ENVIRONMENT="1")
        try:
            subprocess.run([client / "Contents/MacOS/Jarvis", "--check"], env=isolated, cwd=home,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=45, check=True)
        except (OSError, subprocess.SubprocessError):
            raise ReleaseError("Mac update failed its offline startup check", "verification") from None
        return digest


class _Handoff:
    def __init__(self, image, env, old, new, expected):
        self.image, self.env = image, env
        self.args = ["/bin/sh", "-c", _SUPERVISOR, "Jarvis", str(os.getpid()), str(os.getuid()),
                     image.parent, old, new, expected]

    def cancel(self):
        if self.image and not self.image.parent.is_symlink():
            for path in (self.image.with_name(_PKG), self.image):
                with suppress(OSError):
                    path.unlink()
            with suppress(OSError):
                self.image.parent.rmdir()
        self.image = None

    def _spawn(self, *args):
        subprocess.Popen([*self.args, *args], env=self.env, cwd="/", start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def __call__(self):
        _require(self.image)
        try:
            self._spawn()
        except OSError:
            self.cancel()
            # _Installer invokes this after clearing the pending marker and
            # dismissing the warning. Wait for our exit before reopening.
            self.resume = lambda: self._spawn("resume")
            raise
        self.image = None  # The supervisor now owns the private downloads.


def prepare(installer: Path, digest: str, version: str) -> _Handoff:
    """Validate while Jarvis is open. Run the returned action after the Qt event loop."""
    _require(sys.platform == "darwin" and getattr(sys, "frozen", False))
    import pwd

    uid = os.getuid()
    user = pwd.getpwuid(uid)
    app = Path(user.pw_dir) / "Applications/Jarvis.app"
    _require(uid >= 501 and os.geteuid() == uid == os.stat("/dev/console").st_uid
             and Path.home() == Path(user.pw_dir) and Path(sys.executable) == app / "Contents/MacOS/Jarvis"
             and app.parent.lstat().st_uid == app.lstat().st_uid == uid
             and isinstance(version, str) and re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5}){2}", version)
             and tuple(map(int, version.split("."))) > tuple(map(int, VERSION.split("."))))
    temp = Path(tempfile.gettempdir()).resolve(strict=True)
    folder = installer.parent
    info = folder.lstat()
    _require(installer.name == _IMAGE and re.fullmatch(r"Jarvis-update-[a-z0-9_]{8,32}", folder.name)
             and folder.parent.resolve(strict=True) == temp and stat.S_ISDIR(info.st_mode)
             and not info.st_mode & 0o077 and info.st_uid == installer.lstat().st_uid == uid
             and list(folder.iterdir()) == [installer])
    image = temp / folder.name / _IMAGE
    _require(_digest(image) == digest)
    env = dict(PATH="/usr/bin:/bin:/usr/sbin:/sbin", HOME=user.pw_dir,
               USER=user.pw_name, LOGNAME=user.pw_name, TMPDIR=str(temp))
    try:
        old = _bundle(env, app, _CLIENT, "Jarvis", VERSION)
        expected = _unpack(env, image, version)
        package = image.with_name(_PKG)
        _require(_digest(image) == digest and _digest(package) == expected)
        new = _inspect(env, package, version)
        _require(_digest(package) == expected)
        return _Handoff(image, env, old, new, expected)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, ET.ParseError, ExpatError,
            subprocess.SubprocessError) as error:
        with suppress(OSError):
            image.with_name(_PKG).unlink()
        if isinstance(error, ReleaseError):
            raise
        raise OSError("Unable to prepare the Mac update") from None
