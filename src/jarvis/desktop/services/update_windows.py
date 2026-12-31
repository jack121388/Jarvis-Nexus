"""Hand a verified release to the per-user Windows installer after Qt exits."""
from __future__ import annotations

import ctypes as ct
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from typing import Callable


_NAME = "Jarvis-Setup-Windows-x64.exe"
_UNINSTALL = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Jarvis.Desktop.Windows.x64_is1"

# The installer cannot replace the running program. Keep the supervisor outside
# the application directory, with no script on disk or user data in its code.
# Inno verifies and rolls back its own payload, and does not relaunch in silent mode.
_SUPERVISOR = r"""
$ErrorActionPreference = 'Stop'
$setup = $env:JARVIS_UPDATE_PACKAGE
$app = $env:JARVIS_UPDATE_APP
$folder = [IO.Path]::GetDirectoryName($app)
$version = [version]($env:JARVIS_UPDATE_VERSION + '.0')

function Get-JarvisHash($stream) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '') }
    finally { $sha.Dispose() }
}
function Get-JarvisVersion($path) {
    $v = [Diagnostics.FileVersionInfo]::GetVersionInfo($path)
    return [version]::new($v.FileMajorPart, $v.FileMinorPart, $v.FileBuildPart, $v.FilePrivatePart)
}
function Test-JarvisPath($path) {
    while ($path) {
        if ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint) { return $false }
        $path = [IO.Path]::GetDirectoryName($path)
    }
    return $true
}
function Start-JarvisProcess($path, $arguments, $where) {
    $info = [Diagnostics.ProcessStartInfo]::new($path, $arguments)
    $info.UseShellExecute = $false
    $info.WorkingDirectory = $where
    foreach ($key in @($info.EnvironmentVariables.Keys)) {
        if ($key.StartsWith('JARVIS_UPDATE_')) { $info.EnvironmentVariables.Remove($key) }
    }
    return [Diagnostics.Process]::Start($info)
}

$parent = $null
$package = $child = $null
$success = $false
try {
    try { $parent = [Diagnostics.Process]::GetProcessById([int]$env:JARVIS_UPDATE_PARENT) }
    catch [ArgumentException] {}
    if ($parent -and !$parent.WaitForExit(60000)) { return }

    # Deny replacement and writes from the second hash through setup exit.
    if (Test-JarvisPath $setup) { $package = [IO.File]::OpenRead($setup) }
    if ($package -and (Get-JarvisHash $package) -eq $env:JARVIS_UPDATE_SHA256 -and
        (Test-JarvisPath $app) -and
        (Get-JarvisVersion $setup) -eq $version -and (Get-JarvisVersion $app) -lt $version) {
        $flags = '/SP- /SILENT /SUPPRESSMSGBOXES /NORESTART /NOCLOSEAPPLICATIONS /NORESTARTAPPLICATIONS'
        $flags += ' /LANG=' + $env:JARVIS_UPDATE_LANG + ' /DIR=' + [char]34 + $folder + [char]34
        $child = Start-JarvisProcess $setup $flags ([IO.Path]::GetDirectoryName($setup))
        if (!$child.WaitForExit(300000)) { return }
        $success = $child.ExitCode -eq 0
    }
} catch {
    $success = $false
} finally {
    if ($package) { $package.Dispose() }
    try {
        if ((!$child -or $child.WaitForExit(10000)) -and (Test-JarvisPath $setup)) {
            [IO.File]::Delete($setup)
            [IO.Directory]::Delete([IO.Path]::GetDirectoryName($setup), $false)
        }
    } catch {}
}

# On error only restart an intact previous install, never a partial rollback.
$manifest = [IO.Path]::Combine($folder, '.setup', 'files.sha256')
if (!(Test-JarvisPath $manifest) -or !(Test-JarvisPath $app)) { return }
$receipt = [IO.File]::ReadAllBytes($manifest)
if ($success) {
    if ((Get-JarvisVersion $app) -ne $version) { return }
} elseif ((Get-JarvisHash $receipt) -ne $env:JARVIS_UPDATE_OLD) { return }
$rows = [Text.Encoding]::UTF8.GetString($receipt).TrimStart([char]0xfeff).TrimEnd() -split '\r?\n'
if ($rows[0] -cne 'Jarvis x64 payload 2') { return }
$main = $false
$hold = [IO.File]::OpenRead($app)
try {
    for ($i = 1; $i -lt $rows.Length; $i++) {
        $row = $rows[$i]
        if ($row -cnotmatch '^[0-9a-f]{64} (Jarvis\.exe|_internal\\[^:/]+)$') { return }
        $name = $row.Substring(65)
        if ($name.Contains('..\')) { return }
        $path = [IO.Path]::Combine($folder, $name)
        if (!(Test-JarvisPath $path)) { return }
        $file = [IO.File]::OpenRead($path)
        try { if ((Get-JarvisHash $file) -ne $row.Substring(0, 64)) { return } }
        finally { $file.Dispose() }
        if ($name -ceq 'Jarvis.exe') { $main = $true }
    }
    if ($main) { $null = Start-JarvisProcess $app '' $folder }
} finally { $hold.Dispose() }
"""


def _digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            sha.update(chunk)
    return sha.hexdigest()


def _resume_previous(app: Path, receipt: Path, old: str, original, env):
    """Only after PowerShell failed to start. Match the supervisor's full receipt check."""
    if (not os.path.samestat(original, app.stat()) or receipt.resolve(strict=True) != receipt
            or not receipt.is_file() or receipt.stat().st_size > 1024 * 1024):
        return
    inventory = receipt.read_bytes()
    if hashlib.sha256(inventory).hexdigest() != old:
        return
    rows = inventory.decode("utf-8-sig").splitlines()
    if rows[:1] != ["Jarvis x64 payload 2"]:
        return
    main = False
    with app.open("rb"):
        for row in rows[1:]:
            if not re.fullmatch(r"[0-9a-f]{64} (Jarvis\.exe|_internal\\[^:/]+)", row):
                return
            name = row[65:]
            if "..\\" in name:
                return
            path = app.parent / name
            if path.resolve(strict=True) != path or not path.is_file() or _digest(path) != row[:64]:
                return
            main |= name == "Jarvis.exe"
        if main:
            subprocess.Popen([str(app)], env=env, cwd=app.parent, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _checked_package(installer: Path, digest: str) -> Path:
    folder = installer.parent
    if (installer.name != _NAME or not re.fullmatch(r"Jarvis-update-[a-z0-9_]{8,32}", folder.name)
            or folder.parent.resolve(strict=True) != Path(tempfile.gettempdir()).resolve(strict=True)
            or any(p.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT for p in (folder, installer))
            or not installer.is_file() or installer.stat().st_nlink != 1
            or not re.fullmatch("[0-9a-f]{64}", digest)):
        raise OSError("Invalid Windows update directory")
    if _digest(installer) != digest:
        raise OSError("Windows update package changed")
    return installer.resolve(strict=True)


def prepare(installer: Path, digest: str, version: str) -> Callable[[], None]:
    """Validate before the GUI closes. The returned action never waits for this process."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        raise OSError("Windows update requires the installed client")
    import winreg
    from .. import i18n
    from ..remote.windows import _windows

    app = Path(sys.executable)
    if (not _windows().ordinary_token() or app.name != "Jarvis.exe"
            or app.resolve(strict=True) != app or app.parent == app.parent.parent
            or not re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5}){2}", version)
            or max(map(int, version.split("."))) > 65535):
        raise OSError("Windows update requires an ordinary per-user installation")
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _UNINSTALL, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
        if Path(winreg.QueryValueEx(key, "InstallLocation")[0]) != app.parent:
            raise OSError("Unrecognized installation path")
    receipt = app.parent / ".setup" / "files.sha256"
    if receipt.resolve(strict=True) != receipt or not receipt.is_file() or receipt.stat().st_size > 1024 * 1024:
        raise OSError("Invalid installation receipt")
    original = app.stat()
    old = hashlib.sha256(receipt.read_bytes()).hexdigest()
    package = _checked_package(installer, digest)
    kernel = ct.WinDLL("kernel32", winmode=0x800)
    directory = ct.create_unicode_buffer(1024)
    if not 0 < kernel.GetSystemDirectoryW(directory, len(directory)) < len(directory):
        raise OSError("Windows system directory unavailable")
    shell = Path(directory.value) / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if not shell.is_file():
        raise OSError("Windows PowerShell unavailable")

    def start():
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("_PYI_", "JARVIS_UPDATE_"))}
        clean["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        env = dict(clean, JARVIS_UPDATE_PARENT=str(os.getpid()), JARVIS_UPDATE_PACKAGE=str(package),
                   JARVIS_UPDATE_APP=str(app), JARVIS_UPDATE_OLD=old, JARVIS_UPDATE_SHA256=digest,
                   JARVIS_UPDATE_VERSION=version,
                   JARVIS_UPDATE_LANG=i18n.resolve(i18n._active).replace("-", "").lower())
        # PyInstaller's DLL search directory is inherited by child processes.
        if not kernel.SetDllDirectoryW(None):
            raise OSError("Cannot restore Windows DLL search path")
        try:
            subprocess.Popen([str(shell), "-NoProfile", "-NoLogo", "-NonInteractive", "-Command", _SUPERVISOR],
                             env=env, cwd=directory.value, creationflags=subprocess.CREATE_NO_WINDOW,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            start.resume = lambda: _resume_previous(app, receipt, old, original, clean)
            raise
        finally:
            kernel.SetDllDirectoryW(sys._MEIPASS)

    return start
