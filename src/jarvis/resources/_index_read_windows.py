"""Windows OCR via a private, low-priority instance of the system WinRT host."""
from __future__ import annotations

from contextlib import contextmanager, suppress
import ctypes as c
from pathlib import Path
import stat
import struct
import subprocess
import sys
import threading
import time

# A constant command, never a file or a command constructed from indexed data.
# Images and results travel only through private length-prefixed binary pipes.
_HOST = r"""
$ErrorActionPreference = 'Stop'
$PSModuleAutoLoadingPreference = 'None'
$source = [IO.BinaryReader]::new([Console]::OpenStandardInput())
if ($source.ReadByte() -ne 1) { exit 1 }
$sink = [IO.BinaryWriter]::new([Console]::OpenStandardOutput())
$null = [Reflection.Assembly]::Load('System.Runtime.WindowsRuntime, Version=4.0.0.0, Culture=neutral, PublicKeyToken=b77a5c561934e089')
$engine = [Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]::TryCreateFromUserProfileLanguages()
if (!$engine) { exit 1 }
$decoder = [Windows.Graphics.Imaging.BitmapDecoder,Windows.Foundation,ContentType=WindowsRuntime]
$bitmap = [Windows.Graphics.Imaging.SoftwareBitmap,Windows.Foundation,ContentType=WindowsRuntime]
$result = [Windows.Media.Ocr.OcrResult,Windows.Foundation,ContentType=WindowsRuntime]
foreach ($method in [System.WindowsRuntimeSystemExtensions].GetMethods()) {
    if ($method.Name -eq 'AsTask' -and $method.IsGenericMethod -and
        $method.GetParameters().Length -eq 1 -and $method.GetGenericArguments().Length -eq 1 -and
        $method.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation' + [char]96 + '1') {
        $decode = $method.MakeGenericMethod($decoder)
        $pixels = $method.MakeGenericMethod($bitmap)
        $recognize = $method.MakeGenericMethod($result)
        break
    }
}
if (!$recognize) { exit 1 }
while ($true) {
    try { $count = $source.ReadInt32() } catch { break }
    if ($count -lt 32 -or $count -gt 4194304) { break }
    $payload = $source.ReadBytes($count)
    if ($payload.Length -ne $count) { break }
    $memory = $stream = $image = $null
    $bytes = [byte[]]::new(0)
    try {
        $memory = [IO.MemoryStream]::new($payload, $false)
        $stream = [IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($memory)
        $id = if ($payload[0] -eq 137) { $decoder::PngDecoderId } else { $decoder::JpegDecoderId }
        $op = $decoder::CreateAsync($id, $stream)
        $frame = $decode.Invoke($null, @($op)).GetAwaiter().GetResult()
        $w = $frame.PixelWidth
        $h = $frame.PixelHeight
        if ($w -ge 48 -and $h -ge 48 -and $w -le 4096 -and $h -le 4096 -and $w * $h -le 8000000) {
            $op = $frame.GetSoftwareBitmapAsync([Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8,
                                               [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied)
            $image = $pixels.Invoke($null, @($op)).GetAwaiter().GetResult()
            $op = $engine.RecognizeAsync($image)
            $text = $recognize.Invoke($null, @($op)).GetAwaiter().GetResult().Text
            if ($text -and $text.Length -le 8192) { $bytes = [Text.Encoding]::UTF8.GetBytes($text) }
        }
    } catch {
        $Error.Clear()
    } finally {
        if ($image) { $image.Dispose() }
        if ($stream) { $stream.Dispose() }
        if ($memory) { $memory.Dispose() }
    }
    $sink.Write([int]$bytes.Length)
    $sink.Write($bytes)
    $sink.Flush()
}
exit 0
"""


def system_tools():
    """Probe the existing system host and model files without starting it."""
    system = c.create_unicode_buffer(32768)
    kernel = c.WinDLL("kernel32", winmode=0x800)
    if not 0 < kernel.GetSystemDirectoryW(system, len(system)) < len(system):
        raise OSError
    folder = Path(system.value)
    # The child inherits SetDllDirectory. Never trust a caller-selected search
    # directory or alter the GUI process's loader state while it is running.
    inherited = c.create_unicode_buffer(32768)
    if kernel.GetDllDirectoryW(len(inherited), inherited):
        bundle = getattr(sys, "_MEIPASS", None)
        if not getattr(sys, "frozen", False) or not bundle or Path(inherited.value) != Path(bundle):
            raise OSError
    shell = folder / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    models = folder.parent / "OCR"
    if (not shell.is_file() or any(
            path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            for path in (shell, shell.parent, shell.parent.parent, folder, folder / "Windows.Media.Ocr.dll", models))):
        raise OSError
    if not any(not p.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
               and (p / "MsOcrRes.orp").is_file() for p in models.iterdir()):
        raise OSError
    return folder, shell


def _start():
    folder, shell = system_tools()
    # Never inherit user module paths, application secrets or a document directory.
    env = dict(SystemRoot=str(folder.parent), WINDIR=str(folder.parent), PATH=str(folder),
               PSModulePath=str(shell.parent / "Modules"))
    command = [str(shell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _HOST]
    return subprocess.Popen(command, cwd=folder, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, close_fds=True,
                            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS)


def _receive(process, data, result, done):
    try:
        process.stdin.write(struct.pack("<I", len(data)))
        process.stdin.write(data)
        process.stdin.flush()
        size, = struct.unpack("<I", process.stdout.read(4))
        if size <= 32768:
            raw = process.stdout.read(size)
            if len(raw) == size:
                result.append(raw.decode("utf8"))
    except (OSError, ValueError, struct.error):
        pass
    finally:
        done.set()


@contextmanager
def open_reader():
    from ._recipe_runner import _job
    from .protocol import ResourceError

    # Bound the entire exchange, including blocked pipe writes and native decoding.
    # Closing the job releases both pipe ends even on cancellation or parent exit.
    worker = None
    with _start() as process:
        try:
            with _job(process, active=1, memory=384 << 20):
                process.stdin.write(b"\x01")

                def read(data, timeout, check):
                    nonlocal worker
                    check()
                    result, done = [], threading.Event()
                    deadline = time.monotonic() + timeout
                    worker = threading.Thread(target=_receive, args=(process, data, result, done),
                                              name="jarvis-ocr-pipe", daemon=True)
                    worker.start()
                    while not done.wait(.05):
                        check()
                        if time.monotonic() >= deadline:
                            raise TimeoutError
                    check()
                    if not result:
                        raise OSError
                    return result[0]
                yield read
        except ResourceError as exc:
            if exc.code != "unsupported":
                raise
            raise OSError from None
        finally:
            if process.poll() is None:
                with suppress(OSError):
                    process.kill()
            if worker and worker.ident is not None:
                worker.join(1)
