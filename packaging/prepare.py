"""Stage native installer resources in a new directory with Python 3.9+.

    python packaging/prepare.py windows path/to/dist/Jarvis build/win
    ISCC.exe build/win/setup.iss
    python packaging/prepare.py macos path/to/Jarvis.app path/to/Jarvis.pkg build/mac

Pass the final payload, including any code signatures, before compiling
the installer. Keep it unchanged until the installer has been verified.
"""
import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import localize


HERE = Path(__file__).resolve().parent


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def check_windows_executable(path, version):
    import ctypes

    with path.open("rb") as stream:
        header = stream.read(64)
        if len(header) != 64 or header[:2] != b"MZ":
            raise ValueError("Expected a Windows executable.")
        stream.seek(int.from_bytes(header[60:64], "little"))
        if stream.read(6) != b"PE\0\0\x64\x86":
            raise ValueError("Expected an x64 Windows executable.")

    # Check both numeric versions, independent of the PE translation table.
    api = ctypes.WinDLL("version.dll")
    size = api.GetFileVersionInfoSizeW(str(path), None)
    if size <= 0:
        raise ValueError("Missing Windows executable version.")
    data = ctypes.create_string_buffer(size)
    fixed = ctypes.POINTER(ctypes.c_uint32)()
    length = ctypes.c_uint()
    if (not api.GetFileVersionInfoW(str(path), 0, size, data)
            or not api.VerQueryValueW(data, "\\", ctypes.byref(fixed), ctypes.byref(length))
            or length.value < 52 or fixed[0] != 0xFEEF04BD):
        raise ValueError("Invalid Windows executable version.")
    major, minor, patch = map(int, version.split("."))
    if (max(major, minor, patch) > 65535
            or fixed[2:6] != [major << 16 | minor, patch << 16] * 2):
        raise ValueError("Jarvis.exe file and product versions must match this release.")


def windows(source, output, version, rows):
    if os.name != "nt":
        raise ValueError("Prepare Windows installers on Windows.")
    inventory = {}
    directories = {Path(".setup")}
    size = 0
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        name = str(relative)
        if path.is_symlink() or path.resolve(strict=True) != path or any(c in name for c in '"{}:\r\n'):
            raise ValueError(f"Unsupported payload path {name}")
        if relative.parts[0] != "_internal" and name != "Jarvis.exe":
            raise ValueError(f"Unexpected payload entry {name}")
        if path.is_dir():
            continue
        if not path.is_file() or path.name.lower() in {
            "auth.json", "connection.json", "server.json"
        } or path.suffix.lower() in {".pfx", ".key", ".pem", ".lnk"}:
            raise ValueError(f"Unexpected payload file {name}")
        inventory[name] = digest(path)
        size += path.stat().st_size
        directories.update(parent for parent in relative.parents if parent.parts)
    if "Jarvis.exe" not in inventory or len(inventory) < 10:
        raise ValueError("Expected Jarvis.exe and its packaged dependencies.")
    check_windows_executable(source / "Jarvis.exe", version)
    owned = "".join(
        f'Name: "{{app}}\\{folder}"; Flags: uninsalwaysuninstall\n'
        for folder in sorted(directories, key=lambda p: (len(p.parts), str(p)))
    )
    manifest = "Jarvis x64 payload 2\n" + "".join(
        f"{value} {name}\n" for name, value in inventory.items()
    )
    data = manifest.replace("\n", "\r\n").encode("utf-8-sig")
    values = dict(
        ProductId="Jarvis.Desktop.Windows.x64", MainHash=inventory["Jarvis.exe"], AppVer=version,
        ManifestHash=hashlib.sha256(data).hexdigest(), Payload=source, ArtDir=HERE / "windows",
        ProductIcon=localize.DESKTOP / "assets/jarvis.ico", OutDir=output, CreateReg="yes",
        DefaultHome=r"{localappdata}\Programs\Jarvis", MenuDir="{userprograms}",
        IncomingBytes=size, DeskDir="{userdesktop}", MaxRoot=246 - max(map(len, inventory)),
    )
    if values["MaxRoot"] <= 0:
        raise ValueError("Packaged paths exceed the installer length limit.")
    defines = "".join(f'#define {key} "{value}"\n' for key, value in values.items())
    output.mkdir(parents=True)
    for name in ("files.sha256", "incoming.sha256"):
        (output / name).write_bytes(data)
    (output / "paths.iss").write_text(defines, encoding="utf-8-sig")
    (output / "owned-dirs.iss").write_text(owned, encoding="utf-8-sig")
    (output / "InstallerLanguages.iss").write_bytes(localize.windows(rows).encode("utf-8-sig"))
    shutil.copyfile(HERE / "windows/Jarvis.iss", output / "setup.iss")


def check_macos_package(app, package, version):
    import xml.etree.ElementTree as ET

    with tempfile.TemporaryDirectory() as tmp:
        expanded = Path(tmp) / "expanded"
        subprocess.run(["/usr/sbin/pkgutil", "--expand-full", package, expanded], check=True)
        distribution = ET.parse(expanded / "Distribution").getroot()
        components = list(expanded.glob("*.pkg"))
        refs = distribution.findall(".//pkg-ref")
        if (len(components) != 1 or any(r.get("id") != "com.jarvisdesktop.client.pkg" for r in refs)
                or [r.get("version") for r in refs if r.get("version")] != [version]):
            raise ValueError("Expected the Jarvis distribution for this release.")
        component = components[0]
        info = ET.parse(component / "PackageInfo").getroot()
        if info.get("identifier") != "com.jarvisdesktop.client.pkg" or info.get("version") != version:
            raise ValueError("Jarvis package component version mismatch.")
        bundled = component / "Payload/Jarvis.app/Contents"
        for item in ("Info.plist", "MacOS/Jarvis"):
            if digest(bundled / item) != digest(app / "Contents" / item):
                raise ValueError(f"Jarvis package contains a different {item}.")


def macos(app, package, output, version, rows):
    import plistlib

    contents = app / "Contents"
    with (contents / "Info.plist").open("rb") as stream:
        info = plistlib.load(stream)
    if (info.get("CFBundleIdentifier") != "com.jarvisdesktop.client"
            or info.get("CFBundleVersion") != version
            or info.get("CFBundleShortVersionString") != version
            or info.get("CFBundleExecutable") != "Jarvis"):
        raise ValueError("Expected the Jarvis.app bundle for this release.")
    check_macos_package(app, package, version)
    pins = (f'#define JR_VERSION @"{version}"\n'
            f'#define JR_PACKAGE_SHA @"{digest(package)}"\n'
            f'#define JR_EXECUTABLE_SHA @"{digest(contents / "MacOS/Jarvis")}"\n')
    output.mkdir(parents=True)
    (output / "Pins.h").write_bytes(pins.encode("ascii"))
    (output / "InstallerLanguages.h").write_bytes(localize.macos(rows).encode("utf-8"))
    for name in ("Installer.m", "LaunchGate.h"):
        shutil.copyfile(HERE / "macos" / name, output / name)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    targets = parser.add_subparsers(dest="platform", required=True)
    for platform in ("windows", "macos"):
        target = targets.add_parser(platform)
        target.add_argument("app", type=Path)
        if platform == "macos":
            target.add_argument("package", type=Path)
        target.add_argument("output", type=Path)
    args = parser.parse_args()
    metadata = (HERE.parent / "pyproject.toml").read_text(encoding="utf-8")
    versions = re.findall(r'^version[ \t]*=[ \t]*"([0-9]+\.[0-9]+\.[0-9]+)"[ \t]*$', metadata, re.M)
    if len(versions) != 1:
        parser.error("Expected one three-part numeric release version.")
    version = versions[0]
    app = args.app.resolve(strict=True)
    output = args.output.resolve()
    if output.is_relative_to(app) or output.exists():
        parser.error("Choose a new output directory outside the application.")
    rows = list(localize.catalog())
    if args.platform == "windows":
        windows(app, output, version, rows)
    else:
        macos(app, args.package.resolve(strict=True), output, version, rows)


if __name__ == "__main__":
    main()
