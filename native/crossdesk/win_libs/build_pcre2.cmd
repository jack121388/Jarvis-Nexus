@echo off
setlocal
cd /d "%~dp0"
if not defined WINLIBS_VCVARS set "WINLIBS_VCVARS=%ProgramFiles%\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat"
call "%WINLIBS_VCVARS%" -vcvars_ver=14.41 || exit /b 1
set "PATH=%VSINSTALLDIR%Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin;%VSINSTALLDIR%Common7\IDE\CommonExtensions\Microsoft\CMake\Ninja;%PATH%"
set "TMP=%CD%"
set "TEMP=%CD%"
cmake -S pcre2-10.50 -B pcre2-build -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreaded -DBUILD_SHARED_LIBS=OFF -DPCRE2_BUILD_TESTS=OFF -DPCRE2_BUILD_PCRE2GREP=OFF -DPCRE2_BUILD_PCRE2_8=ON -DPCRE2_BUILD_PCRE2_16=OFF -DPCRE2_BUILD_PCRE2_32=OFF || exit /b 1
cmake --build pcre2-build --target pcre2-8-static -j 8 || exit /b 1
copy /Y pcre2-build\pcre2-8-static.lib sdk\lib\ || exit /b 1
copy /Y pcre2-build\interface\pcre2.h sdk\include\ || exit /b 1
