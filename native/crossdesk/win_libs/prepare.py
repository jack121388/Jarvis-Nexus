"""Build a local Windows x64 dependency SDK. No installers or registry edits."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
from zipfile import ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "dl"
LOCK = json.loads((ROOT / "downloads.lock.json").read_text("utf-8"))
GTK = "GTK4_Gvsbuild_2026.12.0_x64.zip"
REDIST = "Microsoft.VC.14.44.17.14.CRT.Redist.X64.base.vsix"
VC_PATH = "Contents/VC/Redist/MSVC/14.44.35112/x64/Microsoft.VC143.CRT/vcruntime140.dll"
VC_SHA = "d5e4d9a3e835fa679450145d6a7d94e36573a509317111904d9b3712c30d9066"
DLLS = {
    "gio-2.0": "gio-2.0-0", "glib-2.0": "glib-2.0-0",
    "gmodule-2.0": "gmodule-2.0-0", "gobject-2.0": "gobject-2.0-0",
    "gthread-2.0": "gthread-2.0-0", "ffi": "ffi-8", "iconv": "iconv",
    "intl": "intl", "zlib1": "zlib1",
}
SOURCES = (
    "gvsbuild-2026.12.0.tar.gz", "glib-2.90.3.tar.xz", "gettext-0.21.tar.xz",
    "pcre2-10.50.tar.gz", "libffi-3.8.3.tar.gz", "win-iconv-0.0.11.tar.gz",
    "zlib-1.4.tar.xz",
)


def sha256(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def fetch(offline):
    CACHE.mkdir(exist_ok=True)
    for name, item in LOCK.items():
        dest = CACHE / name
        if not dest.exists():
            if offline:
                raise FileNotFoundError(dest)
            part = dest.with_suffix(dest.suffix + ".part")
            print("Downloading", name, flush=True)
            subprocess.run([
                "curl.exe", "--fail", "--location", "--show-error", "--silent",
                "--proto", "=https", "--proto-redir", "=https", "--retry", "3",
                "--connect-timeout", "30", "--max-time", "1200",
                "--output", str(part), item["url"],
            ], check=True)
            if sha256(part) != item["sha256"]:
                raise ValueError(f"SHA-256 mismatch for {part}")
            part.replace(dest)
        elif sha256(dest) != item["sha256"]:
            raise ValueError(f"SHA-256 mismatch for {dest}")
    print(f"Verified {len(LOCK)} pinned downloads.", flush=True)


def notices(sdk):
    folder = sdk / "licenses"
    folder.mkdir(exist_ok=True, parents=True)
    shutil.copyfile(ROOT / "NOTICE.txt", folder / "WinLibs-NOTICE.txt")
    with ZipFile(CACHE / GTK) as z:
        files = {
            "share/doc/libffi/LICENSE": "libffi-LICENSE.txt",
            "share/doc/pcre2/LICENCE.md": "PCRE2-LICENCE.md",
            "share/doc/win-iconv/COPYING": "win-iconv-COPYING.txt",
            "share/doc/zlib/README": "zlib-README.txt",
        }
        for n in z.namelist():
            if n.startswith("share/doc/glib/") and n.endswith(".txt"):
                files[n] = "GLib-" + Path(n).name
        for n, out in files.items():
            (folder / out).write_bytes(z.read(n))
    for name, src, dest in (
        ("openssl-3.5.10.tar.gz", "openssl-3.5.10/LICENSE.txt", "OpenSSL-LICENSE.txt"),
        ("gettext-0.21.tar.xz", "gettext-0.21/gettext-runtime/intl/COPYING.LIB",
         "gettext-COPYING.LIB"),
    ):
        with tarfile.open(CACHE / name) as archive:
            (folder / dest).write_bytes(archive.extractfile(src).read())


def source_bundle(dest):
    # Fixed entry times, order and raw archive bytes give a stable bundle hash.
    with ZipFile(dest, "w") as archive:
        archive.writestr(ZipInfo("README.txt"), (ROOT / "sources.txt").read_bytes())
        lock = {name: LOCK[name] for name in SOURCES}
        archive.writestr(ZipInfo("sources.json"), json.dumps(lock, indent=2) + "\n")
        for name in SOURCES:
            archive.writestr(ZipInfo(name), (CACHE / name).read_bytes())


def shared_libraries(sdk):
    for subdir in ("include", "lib", "bin"):
        (sdk / subdir).mkdir(parents=True, exist_ok=True)
    with ZipFile(CACHE / GTK) as z:
        for lib, dll in DLLS.items():
            z.extract(f"lib/{lib}.lib", sdk)
            z.extract(f"bin/{dll}.dll", sdk)
        for n in z.namelist():
            if n.startswith(("include/glib-2.0/", "lib/glib-2.0/include/",
                             "include/gio-win32-2.0/")) and n.endswith((".h", ".c")):
                z.extract(n, sdk)
        for n in ("ffi.h", "ffitarget.h", "libintl.h", "iconv.h", "zlib.h", "zconf.h"):
            z.extract("include/" + n, sdk)
    runtime = sdk / "bin" / "vcruntime140.dll"
    with ZipFile(CACHE / REDIST) as z:
        runtime.write_bytes(z.read(VC_PATH))
    if sha256(runtime) != VC_SHA:
        raise ValueError("Incorrect Visual C++ redistributable")


def compile_static(work):
    tools = work / "tools"
    tools.mkdir()
    for name, entries in (
        ("strawberry-perl-5.42.2.1-64bit-portable.zip", ["perl/bin", "perl/lib"]),
        ("nasm-3.01-win64.zip", ["nasm-3.01/nasm.exe"]),
        ("jom_1_1_7.zip", ["jom.exe"]),
    ):
        subprocess.run(["tar.exe", "-xf", str(CACHE / name), "-C", str(tools), *entries],
                       check=True, cwd=work)
    for archive, script in (("openssl-3.5.10.tar.gz", "build_openssl.cmd"),
                            ("pcre2-10.50.tar.gz", "build_pcre2.cmd")):
        subprocess.run(["tar.exe", "-xf", str(CACHE / archive)], check=True, cwd=work)
        shutil.copyfile(ROOT / script, work / script)
        log = ROOT / (Path(script).stem + ".log")
        print(f"Running {script}, see {log}", flush=True)
        with log.open("wb") as out:
            subprocess.run(["cmd.exe", "/d", "/c", script], check=True, cwd=work,
                           stdout=out, stderr=subprocess.STDOUT)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="use only the verified dl cache")
    parser.add_argument("--notices-only", action="store_true",
                        help="regenerate notices and the source bundle, without recompiling")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("Windows x64 is required")
    os.environ["TMP"] = os.environ["TEMP"] = str(ROOT)
    fetch(args.offline)
    with tempfile.TemporaryDirectory(dir=ROOT, prefix="work-") as tmp:
        work = Path(tmp).resolve()
        if work.parent != ROOT:
            raise ValueError("Invalid build directory")
        sdk = work / "sdk"
        if not args.notices_only:
            shared_libraries(sdk)
            compile_static(work)
        notices(sdk)
        source_bundle(work / "lgpl-sources.zip")
        shutil.copytree(sdk, ROOT / "sdk", dirs_exist_ok=True)
        (work / "lgpl-sources.zip").replace(ROOT / "lgpl-sources.zip")
    print("Prepared", ROOT / "sdk")


if __name__ == "__main__":
    main()
