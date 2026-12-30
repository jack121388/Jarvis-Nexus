"""Build the offline macOS SDK from pinned public bottles, using Python 3.9+."""

import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import struct
import subprocess
import tarfile
import zipfile


ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "_prepare"
LOCK = ROOT / "macos15-arm64.lock.json"
SDK = ROOT / "macos15-arm64-sdk.tar.gz"
LGPL = ROOT / "LGPL-sources.zip"
GLIB_LIBS = ("glib", "gobject", "gmodule", "gthread", "gio")
LIBS = {
    "openssl@3": ("libssl.a", "libcrypto.a"),
    "glib": tuple("lib%s-2.0%s" % (stem, ext)
                  for stem in GLIB_LIBS for ext in (".a", ".0.dylib")),
    "gettext": ("libintl.a", "libintl.8.dylib"),
    "pcre2": ("libpcre2-8.a", "libpcre2-8.0.dylib"),
}
HEADERS = {
    "openssl@3": ("include/openssl/",),
    "glib": ("include/glib-2.0/", "include/gio-unix-2.0/", "lib/glib-2.0/include/"),
    "gettext": ("include/libintl.h",),
    "pcre2": ("include/pcre2.h",),
}
SOURCE_NOTICES = {
    "glib": {"LICENSES/LGPL-2.1-or-later.txt": "GLib-LGPL-2.1.txt",
             "gmodule/AUTHORS": "GModule-AUTHORS.txt"},
    "gettext": {"gettext-runtime/intl/COPYING.LIB": "libintl-LGPL-2.1.txt",
                "gettext-runtime/intl/AUTHORS": "libintl-AUTHORS.txt"},
    "pcre2": {"LICENCE.md": "PCRE2-LICENCE.md", "deps/sljit/LICENSE": "SLJIT-LICENSE.txt"},
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def obtain(name, spec, offline):
    path = CACHE / name
    if not path.is_file():
        if offline:
            raise FileNotFoundError(path)
        curl = ["curl", "--disable", "--fail", "--show-error", "--silent", "--location",
                "--proto", "=https", "--proto-redir", "=https", "--retry", "2",
                "--connect-timeout", "30", "--max-time", "240"]
        if spec["url"].startswith("https://ghcr.io/"):
            # The Homebrew public registry accepts this fixed anonymous value.
            curl += ["-H", "Authorization: Bearer QQ=="]
        tmp = path.with_name(path.name + ".part")
        subprocess.run(curl + ["--output", str(tmp), spec["url"]], check=True)
        if digest(tmp.read_bytes()) != spec["sha256"]:
            raise ValueError("Unexpected download SHA-256: " + name)
        tmp.replace(path)
    if digest(path.read_bytes()) != spec["sha256"]:
        raise ValueError("Unexpected cached SHA-256: " + name)
    return path


def macho(blob, path, filetype):
    magic, arch, _, kind, ncmds, nbytes = struct.unpack_from("<6I", blob)
    if (magic, arch, kind) != (0xFEEDFACF, 0x0100000C, filetype):
        raise ValueError("Expected thin arm64 Mach-O: " + path)
    off = 32
    build = False
    ident = []
    needed = []
    for _ in range(ncmds):
        cmd, size = struct.unpack_from("<2I", blob, off)
        if size < 8 or off + size > 32 + nbytes:
            raise ValueError("Invalid load command: " + path)
        if cmd == 0x32:  # LC_BUILD_VERSION
            platform, minimum = struct.unpack_from("<2I", blob, off + 8)
            if platform != 1 or minimum > 0x000F0000:
                raise ValueError("Not compatible with macOS 15.0: " + path)
            build = True
        if cmd in (0xD, 0xC, 0x80000018, 0x8000001F, 0x80000023, 0x20):
            begin = off + struct.unpack_from("<I", blob, off + 8)[0]
            value = blob[begin:off + size].split(b"\0", 1)[0].decode("ascii")
            (ident if cmd == 0xD else needed).append(value)
        if cmd == 0x8000001C:
            raise ValueError("Unexpected LC_RPATH: " + path)
        off += size
    if not build or off != 32 + nbytes:
        raise ValueError("Incomplete Mach-O load commands: " + path)
    if filetype == 6 and (len(ident) != 1 or PurePosixPath(ident[0]).name != path):
        raise ValueError("Unexpected LC_ID_DYLIB: " + path)
    return needed


def inspect_archive(data, path):
    if not data.startswith(b"!<arch>\n"):
        raise ValueError("Not an ar archive: " + path)
    count = 0
    off = 8
    while off < len(data):
        member = data[off:off + 16].rstrip()
        length = int(data[off + 48:off + 58])
        start = off + 60
        end = start + length
        if member.startswith(b"#1/"):
            n = int(member[3:])
            member = data[start:start + n].rstrip(b"\0")
            start += n
        if not member.startswith(b"__.SYMDEF"):
            macho(data[start:end], path + ":" + member.decode("ascii"), 1)
            count += 1
        off = end + (length % 2)
    if off != len(data) or not count:
        raise ValueError("Broken or empty archive: " + path)
    return count


def collect(offline):
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    extra = {name: obtain(name, item, offline).read_bytes() for name, item in lock["extra"].items()}
    sdk = {}
    source = {
        "LICENSE.txt": extra["homebrew-LICENSE.txt"],
        "Patches/glib/hardcoded-paths.diff": extra["homebrew-hardcoded-paths.diff"],
        LOCK.name: LOCK.read_bytes(),
        "README.txt": (ROOT / "SOURCE-NOTES.txt").read_bytes(),
    }
    notices = {
        "Homebrew-LICENSE.txt": extra["homebrew-LICENSE.txt"],
        "THIRD-PARTY.txt": (ROOT / "THIRD-PARTY.txt").read_bytes(),
        LOCK.name: LOCK.read_bytes(),
    }
    for key, spec in lock["packages"].items():
        bottle = obtain(key + ".tar.gz", spec["bottle"], offline)
        prefix = key + "/" + spec["version"] + "/"
        with tarfile.open(bottle, mode="r:gz") as archive:
            for entry in archive:
                if not entry.isfile() or not entry.name.startswith(prefix):
                    continue
                relative = entry.name[len(prefix):]
                if ".." in PurePosixPath(relative).parts or "\\" in relative:
                    raise ValueError(entry.name)
                if ((relative.startswith(HEADERS[key]) and relative.endswith(".h"))
                        or relative in {"lib/" + name for name in LIBS[key]}):
                    if relative in sdk:
                        raise ValueError("Duplicate SDK file: " + relative)
                    sdk[relative] = archive.extractfile(entry).read()
                elif key in ("glib", "gettext") and relative == ".brew/" + key + ".rb":
                    source["Formula/g/" + key + ".rb"] = archive.extractfile(entry).read()
                elif key == "openssl@3" and relative in ("LICENSE.txt", "AUTHORS.md"):
                    notices["OpenSSL-" + relative] = archive.extractfile(entry).read()
        if key not in SOURCE_NOTICES:
            continue
        src = obtain(key + ".source", spec["source"], offline)
        if key in ("glib", "gettext"):
            source[spec["source"]["url"].split("/")[-1]] = src.read_bytes()
        with tarfile.open(src, mode="r:*") as archive:
            for member, dest in SOURCE_NOTICES[key].items():
                name = key + "-" + spec["version"] + "/" + member
                notices[dest] = archive.extractfile(name).read()

    for header in ("include/openssl/ssl.h", "include/openssl/crypto.h", "include/openssl/configuration.h",
                   "include/glib-2.0/glib.h", "include/glib-2.0/gio/gio.h", "include/glib-2.0/gmodule.h",
                   "lib/glib-2.0/include/glibconfig.h", "include/libintl.h", "include/pcre2.h"):
        if not sdk.get(header):
            raise ValueError("Missing " + header)
    for file in ("Formula/g/glib.rb", "Formula/g/gettext.rb"):
        if not source.get(file):
            raise ValueError("Missing " + file)
    for file in ("OpenSSL-LICENSE.txt", "OpenSSL-AUTHORS.md"):
        if not notices.get(file):
            raise ValueError("Missing " + file)
    names = sorted(name for items in LIBS.values() for name in items)
    plan = []
    count = 0
    for name in names:
        blob = sdk["lib/" + name]
        if name.endswith(".a"):
            count += inspect_archive(blob, name)
            continue
        changes = [name]
        for needed in macho(blob, name, 6):
            if needed.startswith(("/usr/lib/", "/System/Library/")):
                continue
            if (not needed.startswith(("@@HOMEBREW_PREFIX@@/", "@@HOMEBREW_CELLAR@@/"))
                    or PurePosixPath(needed).name not in names or not needed.endswith(".dylib")):
                raise ValueError("Missing dependency of " + name + ": " + needed)
            changes.append(needed)
        plan.append("|".join(changes))
    sdk["install-names.txt"] = ("\n".join(plan) + "\n").encode("ascii")
    sdk["gio/modules/README.txt"] = b"No external GIO modules are required for ICE. Keep this directory alongside the engine.\n"
    sdk.update({"MacDepsNotices/" + name: data for name, data in notices.items()})
    print("%d arm64 objects, %d shared libraries, %d SDK files" % (count, len(plan), len(sdk)))
    return sdk, source


def write_output(path, content):
    tmp = path.with_name(path.name + ".part")
    tmp.write_bytes(content)
    tmp.replace(path)
    sha = digest(content)
    (path.with_name(path.name + ".sha256")).write_bytes((sha + "  " + path.name + "\n").encode("ascii"))
    print(path.name, len(content), sha)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="use existing verified _prepare/ cache only")
    args = parser.parse_args()
    CACHE.mkdir(exist_ok=True)
    sdk, source = collect(args.offline)
    output = io.BytesIO()
    with gzip.GzipFile(filename="", fileobj=output, mode="wb", mtime=0, compresslevel=9) as stream:
        with tarfile.open(fileobj=stream, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for name, data in sorted(sdk.items()):
                entry = tarfile.TarInfo(name)
                entry.mode = 0o755 if name.endswith(".dylib") else 0o644
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))
    write_output(SDK, output.getvalue())
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, data in sorted(source.items()):
            entry = zipfile.ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, data)
    write_output(LGPL, output.getvalue())


if __name__ == "__main__":
    main()
