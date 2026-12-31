"""Offline OCR of prevalidated PNG/JPEG bytes through fixed system programs."""
from __future__ import annotations

from contextlib import contextmanager
import os
import selectors
import stat
import subprocess
import sys
import time


# JXA only bridges Foundation and Vision. No Apple Events or script interpolation.
_VISION = r"""
ObjC.import("Foundation");
ObjC.import("Vision");
(function () {
    const data = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;
    const request = $.VNRecognizeTextRequest.alloc.init;
    request.recognitionLevel = 0;  // accurate
    if (request.revision >= 3) {
        request.automaticallyDetectsLanguage = true;
    } else if (request.revision >= 2) {
        request.recognitionLanguages = $(["zh-Hans", "en-US"]);
    }
    const handler = $.VNImageRequestHandler.alloc.initWithDataOptions(data, $({}));
    if (!handler.performRequestsError($([request]), null)) return "";
    const items = request.results;
    let text = "";
    for (let i = 0; i < Math.min(items.count, 8192) && text.length < 8192; i++) {
        const candidates = items.objectAtIndex(i).topCandidates(1);
        if (candidates.count) text += ObjC.unwrap(candidates.firstObject.string) + "\n";
    }
    return text.slice(0, 8192);
})();
"""
_TESSDATA = ("/usr/share/tesseract-ocr/5/tessdata", "/usr/share/tesseract-ocr/4.00/tessdata",
             "/usr/share/tessdata", "/usr/share/tesseract/tessdata", "/usr/share/tesseract-ocr/tessdata")
_MAX_OUTPUT = 64 << 10


def _system_file(path):
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022


def _command():
    if sys.platform == "darwin" and _system_file("/usr/bin/osascript"):
        return ("/usr/bin/osascript", "-l", "JavaScript", "-e", _VISION)
    if sys.platform == "linux" and _system_file("/usr/bin/tesseract"):
        for folder in _TESSDATA:
            languages = [lang for lang in ("chi_sim", "eng", "chi_tra")
                         if _system_file(folder + "/" + lang + ".traineddata")]
            if languages:
                return ("/usr/bin/tesseract", "stdin", "stdout", "--tessdata-dir", folder,
                        "-l", "+".join(languages))
    raise OSError


def _exchange(process, data, deadline, check):
    # Bound output during collection and observe revocation even if the child
    # stops draining its input. Only pipes are passed to the OCR engine.
    pending, output = memoryview(data), bytearray()
    with selectors.DefaultSelector() as pipes:
        for stream, event in ((process.stdin, selectors.EVENT_WRITE), (process.stdout, selectors.EVENT_READ)):
            os.set_blocking(stream.fileno(), False)
            pipes.register(stream, event)
        while pipes.get_map() or process.poll() is None:
            check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            for key, event in pipes.select(min(.05, remaining)):
                if event == selectors.EVENT_WRITE:
                    try:
                        pending = pending[os.write(key.fd, pending[:65536]):]
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        return ""
                    if not pending:
                        pipes.unregister(process.stdin)
                        process.stdin.close()
                else:
                    try:
                        chunk = os.read(key.fd, 8192)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        pipes.unregister(process.stdout)
                    elif len(output) + len(chunk) > _MAX_OUTPUT:
                        return ""
                    else:
                        output.extend(chunk)
    check()
    if sys.platform == "linux" and process.returncode == 1:
        # Tesseract also uses 1 for a corrupt raster. Discard any partial
        # text from this image without disabling OCR for the whole scan.
        return ""
    if process.returncode:
        raise OSError
    return output.decode("utf-8", "replace").strip()[:8192]


@contextmanager
def open_reader():
    command = _command()
    env = {"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8",
           "OMP_THREAD_LIMIT": "1"}

    def read(data, timeout, check):
        # The shared reader has already checked dimensions and format. Also
        # exclude plain text here: Tesseract accepts lists of filenames on stdin.
        if not (33 <= len(data) <= 4 << 20 and
                data.startswith((b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR", b"\xff\xd8\xff"))):
            return ""
        check()
        if not timeout > 0:
            raise TimeoutError
        deadline = time.monotonic() + min(timeout, 10.)
        with subprocess.Popen(command, cwd="/", env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, bufsize=0) as process:
            try:
                return _exchange(process, data, deadline, check)
            finally:
                if process.poll() is None:
                    process.kill()

    yield read
