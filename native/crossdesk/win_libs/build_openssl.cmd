@echo off
setlocal
cd /d "%~dp0"
set "ROOT=%CD%"
if not defined WINLIBS_VCVARS set "WINLIBS_VCVARS=%ProgramFiles%\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat"
call "%WINLIBS_VCVARS%" -vcvars_ver=14.41 || exit /b 1
set "PATH=%ROOT%\tools\perl\bin;%ROOT%\tools\nasm-3.01;%ROOT%\tools;%PATH%"
set "TMP=%ROOT%"
set "TEMP=%ROOT%"
set "LC_ALL=C"
set "LC_CTYPE=C"
set "LANG=C"
set "CL=/FS"
cd /d "%ROOT%\openssl-3.5.10"
perl Configure VC-WIN64A no-shared no-tests no-apps no-docs no-module no-dso no-engine no-autoload-config no-legacy no-makedepend --prefix="%ROOT%\sdk" --libdir=lib || exit /b 1
jom -j 8 build_generated || exit /b 1
if not exist "%ROOT%\sdk\include\openssl" mkdir "%ROOT%\sdk\include\openssl"
copy /Y "include\openssl\*.h" "%ROOT%\sdk\include\openssl\" >nul || exit /b 1
jom -j 12 build_libs_nodep || exit /b 1
copy /Y libssl.lib "%ROOT%\sdk\lib\" || exit /b 1
copy /Y libcrypto.lib "%ROOT%\sdk\lib\" || exit /b 1
if exist ossl_static.pdb copy /Y ossl_static.pdb "%ROOT%\sdk\lib\" || exit /b 1
