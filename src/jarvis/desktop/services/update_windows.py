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

from .. import VERSION


_NAME = "Jarvis-Setup-Windows-x64.exe"
_UNINSTALL = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Jarvis.Desktop.Windows.x64_is1"

# The installer cannot replace the running program. Keep the supervisor outside
# the application directory, with no script on disk or user data in its code.
# The Inno transaction waits for the offline check and a supervised launch.
_SUPERVISOR = r"""
$ErrorActionPreference = 'Stop'
$setup = $env:JARVIS_UPDATE_PACKAGE
$app = $env:JARVIS_UPDATE_APP
$folder = [IO.Path]::GetDirectoryName($app)
$manifest = [IO.Path]::Combine($folder, '.setup', 'files.sha256')
$version = [version]($env:JARVIS_UPDATE_VERSION + '.0')
$previous = [version]($env:JARVIS_UPDATE_PREVIOUS + '.0')
$stage = [IO.Path]::GetDirectoryName($setup)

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
function Test-JarvisIdle {
    foreach ($name in 'Jarvis', 'Jarvis-Setup-Windows-x64') {
        foreach ($client in [Diagnostics.Process]::GetProcessesByName($name)) {
            try {
                if ($client.HasExited) { continue }
                if ($name -eq 'Jarvis') {
                    if ($client.MainModule.FileName -eq $app) { return $false }
                } elseif ($client.SessionId -eq [int]$env:JARVIS_UPDATE_SESSION -and
                          (!$child -or $client.Id -ne $child.Id)) { return $false }
            } catch { return $false }
            finally { $client.Dispose() }
        }
    }
    return $true
}
function Start-JarvisProcess($path, $arguments, $where) {
    $info = [Diagnostics.ProcessStartInfo]::new($path, $arguments)
    $info.UseShellExecute = $false
    $info.WorkingDirectory = $where
    foreach ($key in @($info.EnvironmentVariables.Keys)) {
        if ($key.StartsWith('JARVIS_UPDATE_') -or $key.StartsWith('_PYI_')) {
            $info.EnvironmentVariables.Remove($key)
        }
    }
    $info.EnvironmentVariables['PYINSTALLER_RESET_ENVIRONMENT'] = '1'
    if ($arguments -eq '--check') {
        $info.EnvironmentVariables['QT_QPA_PLATFORM'] = 'offscreen'
        foreach ($key in 'TEMP', 'TMP', 'APPDATA', 'LOCALAPPDATA', 'USERPROFILE') {
            $info.EnvironmentVariables[$key] = $stage
        }
    }
    return [Diagnostics.Process]::Start($info)
}

# Hold the receipt and every verified file until the launch request returns.
# A newer or unrelated installation must never be rolled back or relaunched.
function Invoke-JarvisClient($expected, $receiptHash, $mode) {
    if (!(Test-JarvisPath $manifest) -or !(Test-JarvisPath $app) -or !(Test-JarvisIdle)) { return }
    $held = [Collections.Generic.List[IO.Stream]]::new()
    try {
        $receipt = [IO.File]::OpenRead($manifest)
        $held.Add($receipt)
        if ($receipt.Length -gt 1048576 -or (Get-JarvisHash $receipt) -ne $receiptHash) { return }
        $rows = [IO.File]::ReadAllLines($manifest, [Text.UTF8Encoding]::new($false, $true))
        if ($rows[0] -cne 'Jarvis x64 payload 2') { return }
        $names = @{}
        for ($i = 1; $i -lt $rows.Length; $i++) {
            $row = $rows[$i]
            if ($row -cnotmatch '^[0-9a-f]{64} (Jarvis\.exe|_internal\\[^:/]+)$') { return }
            $name = $row.Substring(65)
            if ($names.ContainsKey($name) -or $name -match '(^|\\)(\\|\.{1,2}(\\|$))|[. ](\\|$)') { return }
            $names[$name] = $true
            $path = [IO.Path]::Combine($folder, $name)
            if (!(Test-JarvisPath $path)) { return }
            $file = [IO.File]::OpenRead($path)
            $held.Add($file)
            if ((Get-JarvisHash $file) -ne $row.Substring(0, 64)) { return }
        }
        if (!$names['Jarvis.exe'] -or (Get-JarvisVersion $app) -ne $expected -or !(Test-JarvisIdle)) { return }
        if ($mode -eq 'verify') { return $true }
        if ($expected -eq $version -and (!$child -or $child.HasExited)) { return }
        try {
            $launched = Start-JarvisProcess $app $mode $folder
            if ($launched) { return $launched }
        } catch {}
        throw [InvalidOperationException]::new('Client launch failed')
    } finally {
        foreach ($file in $held) { $file.Dispose() }
    }
}

function Invoke-JarvisTrial {
    if (!(Test-JarvisPath $manifest) -or !(Test-JarvisIdle)) { return }
    $receipt = [IO.File]::OpenRead($manifest)
    try {
        if ($receipt.Length -gt 1048576) { return }
        $hash = Get-JarvisHash $receipt
        if ($hash -eq $env:JARVIS_UPDATE_OLD) { return }
        foreach ($mode in '--check', '') {
            try { $trial = Invoke-JarvisClient $version $hash $mode }
            catch [InvalidOperationException] {
                if (Test-JarvisIdle) { return 'failed' }
                return
            }
            if (!$trial) { return }
            try {
                if ($mode -eq '--check') {
                    if (!$trial.WaitForExit(45000)) { return }
                } elseif (!$trial.WaitForExit(10000)) { return 'accepted' }
                # A clean early exit may be the user's explicit Close.
                if ($trial.ExitCode -ne 0) {
                    if (Test-JarvisIdle) { return 'failed' }
                    return
                }
            } finally { $trial.Dispose() }
        }
        return 'accepted'
    } finally { $receipt.Dispose() }
}

$parent = $package = $child = $gate = $null
$locked = $false
$signals = @{}
try {
    try { $parent = [Diagnostics.Process]::GetProcessById([int]$env:JARVIS_UPDATE_PARENT) }
    catch [ArgumentException] {}
    if ($parent -and !$parent.WaitForExit(60000)) { return }
    $gate = [Threading.Mutex]::new($false, 'Local\Jarvis.Desktop.Windows.x64.Update')
    try { $locked = $gate.WaitOne(0) }
    catch [Threading.AbandonedMutexException] { $locked = $true }
    if (!$locked -or $previous -ge $version -or
        !(Invoke-JarvisClient $previous $env:JARVIS_UPDATE_OLD 'verify')) { return }

    # Inno owns the rollback copies until the same client survives startup.
    # Never kill a slow installer or overwrite a running client on timeout.
    try {
        if (!(Test-JarvisPath $setup) -or [IO.Directory]::GetFileSystemEntries($stage).Length -ne 1) {
            throw 'Invalid setup'
        }
        $package = [IO.File]::OpenRead($setup)
        if ((Get-JarvisHash $package) -ne $env:JARVIS_UPDATE_SHA256 -or
            (Get-JarvisVersion $setup) -ne $version) { throw 'Package changed' }
        $token = [guid]::NewGuid().ToString('N')
        foreach ($key in 'ready', 'done', 'accepted', 'failed') {
            $signals[$key] = [Threading.EventWaitHandle]::new($false, 'ManualReset', ('Local\Jarvis.Update.' + $token + '.' + $key))
        }
        $flags = '/SP- /SILENT /SUPPRESSMSGBOXES /NORESTART /NOCLOSEAPPLICATIONS /NORESTARTAPPLICATIONS'
        $flags += ' /LANG=' + $env:JARVIS_UPDATE_LANG + ' /DIR=' + [char]34 + $folder + [char]34
        $flags += ' /JARVISFROM=' + $env:JARVIS_UPDATE_OLD + ' /JARVISWATCH=' + $token
        if (!(Test-JarvisIdle)) { return }
        $child = Start-JarvisProcess $setup $flags $stage
        while (!$child.WaitForExit(100)) {
            if (!$signals.ready.WaitOne(0)) { continue }
            try {
                $result = Invoke-JarvisTrial
                if ($result) { $null = $signals[$result].Set() }
            } finally { $null = $signals.done.Set() }
            $child.WaitForExit()
            break
        }
    } catch {
        if ($child -and !$child.HasExited) { return }
    }
    if (!$child -or $child.ExitCode -ne 0) {
        $null = Invoke-JarvisClient $previous $env:JARVIS_UPDATE_OLD ''
    }
} finally {
    if ($package) { $package.Dispose() }
    foreach ($event in $signals.Values) { $event.Dispose() }
    if ($locked) { $gate.ReleaseMutex() }
    if ($gate) { $gate.Dispose() }
    try {
        if ((!$child -or $child.HasExited) -and (Test-JarvisPath $setup)) {
            $copy = [IO.File]::OpenRead($setup)
            try { $ours = (Get-JarvisHash $copy) -eq $env:JARVIS_UPDATE_SHA256 }
            finally { $copy.Dispose() }
            if ($ours) {
                [IO.File]::Delete($setup)
                [IO.Directory]::Delete($stage, $false)
            }
        }
    } catch {}
    if ($child) { $child.Dispose() }
    if ($parent) { $parent.Dispose() }
}
"""


def _digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            sha.update(chunk)
    return sha.hexdigest()


def _verified_previous(app: Path, receipt: Path, old: str, original, env=None):
    """Require every original file before closing Qt or retrying an unstarted handoff."""
    if (not os.path.samestat(original, app.stat()) or receipt.resolve(strict=True) != receipt
            or not receipt.is_file() or receipt.stat().st_nlink != 1 or receipt.stat().st_size > 1024 * 1024):
        return
    inventory = receipt.read_bytes()
    if hashlib.sha256(inventory).hexdigest() != old:
        return
    rows = inventory.decode("utf-8-sig").splitlines()
    if rows[:1] != ["Jarvis x64 payload 2"]:
        return
    names = set()
    with app.open("rb"):
        for row in rows[1:]:
            if not re.fullmatch(r"[0-9a-f]{64} (Jarvis\.exe|_internal\\[^:/]+)", row):
                return
            name = row[65:]
            if name.casefold() in names or any(not part or part.endswith((".", " ")) for part in name.split("\\")):
                return
            names.add(name.casefold())
            path = app.parent / name
            if (path.resolve(strict=True) != path or not path.is_file() or path.stat().st_nlink != 1
                    or _digest(path) != row[:64]):
                return
        if "jarvis.exe" not in names:
            return
        if env is not None:
            subprocess.Popen([str(app)], env=env, cwd=app.parent, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True


def _checked_package(installer: Path, digest: str) -> Path:
    folder = installer.parent
    if (installer.name != _NAME or not re.fullmatch(r"Jarvis-update-[a-z0-9_]{8,32}", folder.name)
            or folder.parent.resolve(strict=True) != Path(tempfile.gettempdir()).resolve(strict=True)
            or any(p.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT for p in (folder, installer))
            or not installer.is_file() or installer.stat().st_nlink != 1 or list(folder.iterdir()) != [installer]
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
    windows = _windows()
    if (not windows.ordinary_token() or not windows.interactive() or app.name != "Jarvis.exe"
            or app.resolve(strict=True) != app or app.parent == app.parent.parent
            or not isinstance(version, str)
            or not re.fullmatch(r"(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}", version)
            or max(map(int, version.split("."))) > 65535
            or tuple(map(int, version.split("."))) <= tuple(map(int, VERSION.split(".")))):
        raise OSError("Windows update requires an ordinary per-user installation")
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _UNINSTALL, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
        if Path(winreg.QueryValueEx(key, "InstallLocation")[0]) != app.parent:
            raise OSError("Unrecognized installation path")
    receipt = app.parent / ".setup" / "files.sha256"
    if receipt.resolve(strict=True) != receipt or not receipt.is_file() or receipt.stat().st_size > 1024 * 1024:
        raise OSError("Invalid installation receipt")
    original = app.stat()
    old = hashlib.sha256(receipt.read_bytes()).hexdigest()
    if not _verified_previous(app, receipt, old, original):
        raise OSError("Incomplete Windows installation")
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
                   JARVIS_UPDATE_VERSION=version, JARVIS_UPDATE_PREVIOUS=VERSION,
                   JARVIS_UPDATE_SESSION=str(windows.session),
                   JARVIS_UPDATE_LANG=i18n.resolve(i18n._active).replace("-", "").lower())
        # PyInstaller's DLL search directory is inherited by child processes.
        if not windows.ordinary_token() or not windows.interactive():
            raise OSError("Windows session changed")
        if not kernel.SetDllDirectoryW(None):
            start.resume = lambda: _verified_previous(app, receipt, old, original, clean)
            raise OSError("Cannot restore Windows DLL search path")
        try:
            subprocess.Popen([str(shell), "-NoProfile", "-NoLogo", "-NonInteractive", "-Command", _SUPERVISOR],
                             env=env, cwd=directory.value, creationflags=subprocess.CREATE_NO_WINDOW,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            start.resume = lambda: _verified_previous(app, receipt, old, original, clean)
            raise
        finally:
            kernel.SetDllDirectoryW(sys._MEIPASS)

    return start
