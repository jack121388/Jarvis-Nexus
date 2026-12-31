"""Run a fixed recipe in a private copy. Keep diagnostics out of the resource link."""
from __future__ import annotations

from contextlib import contextmanager, suppress
import ctypes as c
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from . import files_native
from ._recipe_artifacts import safe_part
from ._recipe_sources import _ordinary
from .files_paths import component, directory, regular, require, verify, version
from .protocol import ResourceError


# This constant program runs under an installed isolated interpreter, including
# when the desktop client itself is frozen. No input is interpolated into code.
_WORKER = r"""
import importlib.util, json, os, py_compile, subprocess, sys, unittest
from pathlib import Path

def run():
    recipe = sys.argv[1]
    source = Path('source').absolute()
    output = Path('output').absolute()
    if recipe == 'python-build':
        names = json.loads(Path('sources.json').read_bytes())
        for index, name in enumerate(names):
            dest = output / (str(index) + '.pyc')
            py_compile.compile(str(source / name), str(dest), doraise=True)
            with dest.open('rb') as f:
                if f.read(4) != importlib.util.MAGIC_NUMBER or dest.stat().st_size < 17:
                    return 0
        return len(names)
    if recipe == 'python-test':
        os.chdir(source)
        sys.path.extend([str(source), str(source / 'src')])
        tests = 'tests' if Path('tests').is_dir() else '.'
        suite = unittest.defaultTestLoader.discover(tests, pattern='test*.py')
        result = unittest.TestResult()
        suite.run(result)
        return result.testsRun - len(result.skipped) if result.wasSuccessful() else 0
    if recipe not in ('cmake-build', 'cmake-test'):
        return 0
    cmake = sys.argv[2]
    subprocess.run([cmake, '-S', 'source', '-B', 'output', '-DCMAKE_BUILD_TYPE=Release',
                    '-DFETCHCONTENT_FULLY_DISCONNECTED=ON', '-DCMAKE_FIND_USE_PACKAGE_REGISTRY=OFF',
                    '-DCMAKE_FIND_USE_SYSTEM_PACKAGE_REGISTRY=OFF'], check=True)
    subprocess.run([cmake, '--build', 'output', '--config', 'Release', '--parallel', '2'], check=True)
    if recipe == 'cmake-test':
        subprocess.run([sys.argv[3], '--test-dir', 'output', '-C', 'Release',
                        '--no-tests=error', '--timeout', '30', '--output-junit', str(output / 'results.xml')],
                       check=True)
    return 1

def main():
    receipt = Path('result').absolute()
    os.close(0)
    if os.open(os.devnull, os.O_RDONLY) != 0:
        return 1
    count = run()
    if not 0 < count <= 1000000:
        return 1
    with receipt.open('xb') as result:
        result.write(str(count).encode('ascii'))
        result.flush()
        os.fsync(result.fileno())
    return 0

def supervise():
    if sys.version_info < (3, 9) or os.read(0, 1) != b'1':
        return 2
    # Only the fixed worker runs after assignment to the host's job object.
    if os.name == 'nt':
        return main()
    import resource, select, signal, time
    pid = os.fork()
    if pid == 0:
        os.setpgid(0, 0)
        for what, limit in ((resource.RLIMIT_CPU, 60), (resource.RLIMIT_CORE, 0),
                            (resource.RLIMIT_NOFILE, 256), (resource.RLIMIT_FSIZE, 256 << 20),
                            (resource.RLIMIT_NPROC, 512)):
            maximum = resource.getrlimit(what)[1]
            if maximum != resource.RLIM_INFINITY:
                limit = min(limit, maximum)
            resource.setrlimit(what, (limit, limit))
        if sys.platform == 'linux':
            resource.setrlimit(resource.RLIMIT_AS, (2 << 30, 2 << 30))
        os._exit(main())
    try:
        # A broken pipe includes abrupt loss of the service process.
        end = time.monotonic() + 75
        while time.monotonic() < end:
            if select.select([0], [], [], .1)[0]:
                return 2
            done, result = os.waitpid(pid, os.WNOHANG)
            if done:
                return 0 if result == 0 else 1
        return 2
    finally:
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            if not os.waitpid(pid, os.WNOHANG)[0]:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
        except (ChildProcessError, ProcessLookupError):
            pass

raise SystemExit(supervise())
"""


@contextmanager
def _job(process, *, active=16, memory=2 << 30):
    if os.name != "nt":
        yield
        return
    # Retain the only handle in the service. Closing it kills the entire job,
    # even if the service crashes. The worker waits for a one-byte start signal.
    from ctypes import wintypes as w

    class Limits(c.Structure):
        _fields_ = [("process_time", c.c_longlong), ("job_time", c.c_longlong),
                    ("flags", w.DWORD), ("min_ws", c.c_size_t), ("max_ws", c.c_size_t),
                    ("active", w.DWORD), ("affinity", c.c_size_t), ("priority", w.DWORD),
                    ("scheduling", w.DWORD)]

    class Extended(c.Structure):
        _fields_ = [("basic", Limits), ("io", c.c_ulonglong * 6), ("process_memory", c.c_size_t),
                    ("job_memory", c.c_size_t), ("peak_process", c.c_size_t), ("peak_job", c.c_size_t)]

    kernel = c.WinDLL("kernel32", use_last_error=True, winmode=0x800)
    kernel.CreateJobObjectW.argtypes = (w.LPVOID, w.LPCWSTR)
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.SetInformationJobObject.argtypes = (w.HANDLE, c.c_int, w.LPVOID, w.DWORD)
    kernel.AssignProcessToJobObject.argtypes = (w.HANDLE, w.HANDLE)
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    job = kernel.CreateJobObjectW(None, None)
    require(job, "unsupported")
    try:
        limits = Extended()
        limits.basic.flags = 0x2000 | 0x8 | 0x200  # Kill on close, active processes, job memory.
        limits.basic.active = active
        limits.job_memory = memory
        require(kernel.SetInformationJobObject(job, 9, c.byref(limits), c.sizeof(limits))
                and kernel.AssignProcessToJobObject(job, int(process._handle)), "unsupported")
        yield
    finally:
        kernel.CloseHandle(job)


def _environment(work, tools):
    # Do not inherit loader hooks, user search paths, tokens or browser sessions.
    root = str(work)
    env = {"HOME": root, "TMPDIR": root, "TMP": root, "TEMP": root,
           "LC_ALL": "C", "LANG": "C", "GIT_TERMINAL_PROMPT": "0"}
    paths = [str(Path(path).parent) for path, _ in tools]
    if os.name == "nt":
        import winreg

        system = c.create_unicode_buffer(32768)
        kernel = c.WinDLL("kernel32", winmode=0x800)
        require(0 < kernel.GetSystemWindowsDirectoryW(system, len(system)) < len(system), "unsupported")
        windows = Path(system.value)
        env.update(SystemRoot=str(windows), WINDIR=str(windows), USERPROFILE=root,
                   LOCALAPPDATA=root, APPDATA=root, COMSPEC=str(windows / "System32/cmd.exe"))
        if len(tools) > 1:
            # Visual Studio discovery needs machine installation locations.
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"SOFTWARE\Microsoft\Windows\CurrentVersion") as key:
                for name, var in (("ProgramFilesDir", "ProgramFiles"),
                                  ("ProgramFilesDir (x86)", "ProgramFiles(x86)")):
                    with suppress(OSError):
                        location = Path(winreg.QueryValueEx(key, name)[0])
                        if location.is_absolute() and re.fullmatch(r"[a-zA-Z]:", location.drive):
                            env[var] = str(location)
        paths.extend([str(windows / "System32"), str(windows)])
    else:
        paths.extend(("/usr/bin", "/bin"))
    env["PATH"] = os.pathsep.join(paths)
    return env


def _process(work, recipe, tools, check):
    command = [tools[0][0], "-I", "-B", "-S", "-X", "utf8", "-c", _WORKER,
               recipe, *(path for path, _ in tools[1:])]
    check(launch=True)
    with subprocess.Popen(command, cwd=work, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, env=_environment(work, tools), close_fds=True,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                          start_new_session=os.name != "nt") as process:
        try:
            with _job(process):
                check(launch=True)
                process.stdin.write(b"1")
                process.stdin.flush()
                while process.poll() is None:
                    check()
                    with suppress(subprocess.TimeoutExpired):
                        process.wait(timeout=.15)
                return process.returncode
        finally:
            # Closing stdin wakes the POSIX supervisor even when the worker is blocked.
            with suppress(OSError):
                process.stdin.close()
            try:
                process.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)


def _read(base, name, limit):
    with directory(base) as folder:
        info = folder.stat(name)
        _ordinary(info)
        regular(info)
        require(0 < info.st_size <= limit, "verification")
        before = version(info)
        with folder.file(name) as fd:
            verify(files_native.snapshot(fd), before)
            data = os.read(fd, limit + 1)
            require(len(data) == info.st_size, "verification")
            verify(files_native.snapshot(fd), before)
        verify(folder.stat(name), before)
        folder.check()
        return data


def _artifact_count(work, check, capture=None):
    """An empty CMake project can exit zero without building anything."""
    output = work / "output"
    with directory(output) as folder:
        device = folder.info.st_dev
    reply = output / ".cmake/api/v1/reply"
    with directory(reply) as folder, folder.scan() as scan:
        names = []
        for i, item in enumerate(scan):
            require(i < 4096, "verification")
            if re.fullmatch(r"codemodel-v2-[a-z0-9-]+\.json", item.name):
                names.append(item.name)
    require(len(names) == 1, "verification")
    model = json.loads(_read(reply, names[0], 2 << 20))
    count, seen = 0, set()
    require(len(model["configurations"]) <= 32, "verification")
    for config in model["configurations"]:
        if config.get("name") not in ("Release", ""):
            continue
        targets = config["targets"]
        require(len(targets) <= 1024, "verification")
        for target in targets:
            check()
            name = target["jsonFile"]
            require(re.fullmatch(r"target-[^/\\:]+\.json", name), "verification")
            component(name)
            info = json.loads(_read(reply, name, 2 << 20))
            if info.get("type") not in ("EXECUTABLE", "STATIC_LIBRARY", "SHARED_LIBRARY",
                                        "MODULE_LIBRARY", "OBJECT_LIBRARY"):
                continue
            artifacts = info.get("artifacts", [])
            require(len(artifacts) <= 2048, "verification")
            found = False
            kind = info["type"].lower()
            for artifact in artifacts:
                check()
                raw = artifact["path"]
                require(type(raw) is str and 0 < len(raw) <= 2048, "verification")
                path = Path(raw)
                require(not path.anchor and path.name and len(path.parts) <= 64, "verification")
                require(".." not in path.parts and path.as_posix() == raw.replace(os.sep, "/"),
                        "verification")
                for part in path.parts:
                    component(part)
                    if capture:
                        require(safe_part(part), "verification")
                # A target can also advertise debug symbols, import libraries
                # and other sidecars. Retain only the named binary or objects.
                if capture and kind != "object_library" and info.get("nameOnDisk") != path.name:
                    continue
                with directory(output / path.parent) as folder:
                    _ordinary(folder.info)
                    require(folder.info.st_dev == device, "verification")
                    item = folder.maybe(path.name)
                    if item is not None:
                        regular(item)
                        require(item.st_size > 0, "verification")
                        if capture and not capture.limited:
                            require(path not in seen, "verification")
                            seen.add(path)
                            capture.binary(folder, path.name, item, kind, check)
                        found = True
                        if not capture or capture.limited or kind != "object_library":
                            break
            count += int(found)
    require(count > 0, "verification")
    return count


def _test_count(work):
    import xml.etree.ElementTree as xml

    body = _read(work / "output", "results.xml", 2 << 20)
    require(b"<!DOCTYPE" not in body.upper() and b"<!ENTITY" not in body.upper()
            and b"\x00" not in body, "verification")
    try:
        suite = xml.fromstring(body)
    except xml.ParseError:
        raise ResourceError("verification") from None
    require(suite.tag == "testsuite" and not suite.findall(".//failure")
            and not suite.findall(".//error") and int(suite.get("failures", "0")) == 0
            and int(suite.get("errors", "0")) == 0, "verification")
    tests = suite.findall("testcase")
    require(len(tests) == int(suite.get("tests", "-1")), "verification")
    count = sum(1 for case in tests if case.find("skipped") is None
                and case.get("status", "run") in ("run", "passed"))
    require(count > 0, "verification")
    return count


def execute(private, snapshot, recipe, tools, check, *, capture=None):
    with directory(private), tempfile.TemporaryDirectory(prefix="run-", dir=private) as folder:
        work = Path(folder)
        source = work / "source"
        source.mkdir(mode=0o700)
        (work / "output").mkdir(mode=0o700)
        for relative, data in snapshot.files:
            check()
            path = source / relative
            with directory(path.parent, create=True) as parent, parent.file(path.name, "create") as fd:
                view = memoryview(data)
                while view:
                    size = os.write(fd, view)
                    require(size > 0, "io")
                    view = view[size:]
        if recipe == "python-build":
            with (work / "sources.json").open("xb") as stream:
                stream.write(json.dumps([name for name, _ in snapshot.files]).encode())
        elif recipe.startswith("cmake-"):
            query = work / "output/.cmake/api/v1/query"
            query.mkdir(parents=True, mode=0o700)
            (query / "codemodel-v2").touch(exist_ok=False)
        check()
        code = _process(work, recipe, tools, check)
        check()
        require(code != 2, "timeout")
        require(code in (0, 1), "verification")
        if code:
            return {"status": "failed", "code": "recipe_failed", "count": 0}
        raw = _read(work, "result", 7)
        require(re.fullmatch(rb"[1-9][0-9]{0,6}", raw), "verification")
        count = int(raw)
        if recipe == "python-build":
            require(count == len(snapshot.files), "verification")
        if recipe.startswith("cmake-"):
            count = _artifact_count(work, check, capture if recipe == "cmake-build" else None)
            if recipe == "cmake-test":
                count = _test_count(work)
        require(0 < count <= 1000000, "verification")
        check()
        return {"status": "completed", "code": "verified", "count": count}
