# Jarvis CrossDesk engine

Jarvis starts an isolated native peer for each approved desktop session and a data-only peer for each connected device. It uses [CrossDesk](https://github.com/kunkundi/crossdesk/tree/1c43b24c94ebd95339ab70a307167004d7efbe14) and [MiniRTC](https://github.com/kunkundi/minirtc/tree/1bd859b1b92b029b4793e07f1be7a4e4f772ea0e). The server authenticates devices with mutual TLS, binds grants to observed addresses, and exchanges ICE candidates and session descriptions. ICE selects a direct route or uses the installation’s authenticated TURN service. The server monitors device membership for the lifetime of each grant.

Use matching Jarvis builds on each device. The `crossdesk/3` protocol isolates reliable data streams from AV1 desktop sessions. Desktop peers include a capture generation in each AV1 temporal unit, using a padding OBU inside the protected payload. Minimizing pauses capture. Restoring the viewer requires a new keyframe from the resumed generation and a successful paint before control returns. The host checks that acknowledgments on the ordered input stream are recent using its own monotonic clock.

The local application continues to authorize capture and each input event. A dedicated pipe revokes the peer even if commands remain queued. Linux uses a dedicated Xvfb display owned by the Jarvis session.

See [NOTICE.txt](NOTICE.txt) for source revisions, modifications and license terms. The standalone engine is licensed under GPL-3.0-only. Obtain the files from the same commit as the installer.

## Prepare the sources

Run from `native/crossdesk` in a clean checkout. Use CMake 3.21 or newer, Git, a C++20 compiler, Python 3.11+, Perl and a tar implementation with xz support. x86-64 builds also require NASM. Check the source archives against the adjacent SHA-256 files.

```sh
cmake -E make_directory vendor
tar -xJf sources.tar.xz -C vendor
tar -xJf upstream.tar.xz -C vendor
tar -xzf nice/nice-source.tar.gz
```

The archives expand to `vendor/aom`, `vendor/libyuv`, `vendor/crossdesk` and `nice`. The MiniRTC sources are under `vendor/crossdesk/deps/submodules/minirtc`. The build verifies the pinned subset and applies the port in `engine_build/prepare.py` to a private copy in the build directory. For local MiniRTC modifications, edit that port or update its source digest after inspecting your source changes. [Common libraries](common_libs/README.md) are built from the included archives.

## Windows x64

Use the x64 developer command prompt for Visual Studio 2022 with the 14.41 tools, Windows SDK, Ninja and CMake. The default SDK preparation path targets the Community edition. Set `WINLIBS_VCVARS` to your `vcvars64.bat` if needed. The first command downloads and checks the archives in `win_libs/downloads.lock.json` and builds the dependency SDK. Subsequent runs can use `--offline` with the populated cache.

```bat
python win_libs\prepare.py
cmake -S . -B out -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build out --target crossdesk-engine --parallel
```

Put `out/crossdesk-engine.exe`, its adjacent runtime DLLs and `NOTICE.txt` together in `_internal/crossdesk`. Keep the Microsoft runtime unmodified and follow the [Visual Studio redistribution terms](https://learn.microsoft.com/en-us/visualstudio/releases/2022/redistribution). The source and patches for the bundled library builds are in `win_libs/lgpl-sources.zip`.

## Apple Silicon

Use the macOS command line tools. The pinned SDK is included. The recipe in `mac_libs/prepare.py` can recreate it from the locked downloads. See `mac_libs/SOURCE-NOTES.txt` and `mac_libs/LGPL-sources.zip` for library source and build recipes.

```sh
cmake -S . -B out -DCMAKE_BUILD_TYPE=Release -DCMAKE_OSX_ARCHITECTURES=arm64 -DCMAKE_OSX_DEPLOYMENT_TARGET=15.0
cmake --build out --target crossdesk-engine --parallel
```

Place `out/crossdesk-engine` and the adjacent dylibs in `Jarvis.app/Contents/Helpers`. Keep all sibling references relative to `@loader_path`. Place `NOTICE.txt` in `Contents/Resources/crossdesk`. Sign modified libraries before the helper and the containing app. macOS manages Screen Recording and Accessibility for the installed application.

## Ubuntu Linux

Build natively on each target architecture. Use GCC 12 or later with the development packages for GLib, OpenSSL 3, X11, Xext and XTest.

```sh
sudo apt-get install build-essential cmake ninja-build git pkg-config nasm perl libglib2.0-dev libssl-dev libx11-dev libxext-dev libxtst-dev
cmake -S . -B out -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build out --target crossdesk-engine --parallel
```

Install the two release builds as `jarvis/crossdesk/crossdesk-engine-x86_64` and `jarvis/crossdesk/crossdesk-engine-aarch64` in the server package alongside `NOTICE.txt`. The binaries must be executable by the service user. Keep that directory and the files writable only by their owner.
