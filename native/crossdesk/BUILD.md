# crossdesk-video

This stand-alone filter converts packed BGRA to AV1 in an IVF stream and back. It has no network, device discovery, input, screen capture or credential APIs. It uses CrossDesk's pixel conversion and a port of the MiniRTC realtime screen encoder. [NOTICE.txt](NOTICE.txt) identifies the source revisions and licenses.

Use a C++17 compiler, CMake 3.20 or newer, Perl and NASM on x86. On Windows, use the x64 Native Tools command prompt. Build out of tree with Ninja or the default generator.

For Windows release builds use MSVC 19.41 or later. The filter disables libaom's AVX2 kernels on earlier MSVC toolsets because the 19.38 compiler emitted AVX-512 instructions in an AVX2 routine. Use a clean build directory when changing toolsets.

```sh
cmake -S . -B out -DCMAKE_BUILD_TYPE=Release
cmake --build out --config Release --target crossdesk-video --parallel
cmake --install out --config Release --prefix stage
```

The build reads the accompanying [source archive](sources.tar.xz) offline. It contains the libaom and libyuv sources, CMake inputs and license files used by the filter. To rebuild with local changes, extract the archive in a working directory, edit the sources and repack the two directories `aom` and `libyuv` into the archive. Update the SHA-256 value in [CMakeLists.txt](CMakeLists.txt) and configure a fresh build directory.

## Stream format

```sh
crossdesk-video encode 1280 720 4000000 24 < desktop.bgra > desktop.ivf
crossdesk-video decode < desktop.ivf > restored.bgra
```

Encoding accepts full top-down frames with four bytes per pixel in B, G, R, X order and no row padding. Use even dimensions from 64 × 64 through 2560 × 1600, a bitrate of 100000 through 20000000 bits per second and 15 through 30 frames per second. The filter emits one IVF header followed by one AV1 temporal unit per input frame. Decoding accepts fixed-size, 8-bit, 4:2:0 AV1 with one visible frame per temporal unit and emits opaque BGRA. The filter flushes each frame. Close standard input to finish.

## Native distribution

The Windows build targets x86-64 with the static MSVC runtime. macOS uses arm64 and macOS 15 as the deployment target. Linux x86-64 and AArch64 use static musl builds. Install the executable alongside its notices. Each operating system may require a rebuilt application bundle to be signed again before use.

The filter runs independently of Jarvis and can be replaced with an interface-compatible build. Jarvis uses the original desktop transport when the filter is absent.
