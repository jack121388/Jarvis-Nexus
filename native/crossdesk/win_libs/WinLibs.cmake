# Portable, local SDK. Include after project(), before adding libnice.
if(NOT WIN32 OR NOT MSVC OR NOT CMAKE_SIZEOF_VOID_P EQUAL 8)
  message(FATAL_ERROR "WinLibs requires an x64 MSVC build on Windows.")
endif()
set(WINLIBS_ROOT "${CMAKE_CURRENT_LIST_DIR}/sdk")
set(WINLIBS_LICENSE_DIR "${WINLIBS_ROOT}/licenses")
set(NICE_GLIB_TARGET WinLibs::GLib)
set(OPENSSL_ROOT_DIR "${WINLIBS_ROOT}")
set(OPENSSL_INCLUDE_DIR "${WINLIBS_ROOT}/include")
set(OPENSSL_SSL_LIBRARY "${WINLIBS_ROOT}/lib/libssl.lib")
set(OPENSSL_CRYPTO_LIBRARY "${WINLIBS_ROOT}/lib/libcrypto.lib")
set(OPENSSL_VERSION "3.5.10")
set(OPENSSL_USE_STATIC_LIBS TRUE)
set(OPENSSL_MSVC_STATIC_RT TRUE)

# List the runtime closure explicitly. CMake's TARGET_RUNTIME_DLLS alone cannot
# discover transitive imports of the prebuilt DLLs (e.g. intl and iconv).
set(WINLIBS_RUNTIME_DLLS
    gio-2.0-0.dll glib-2.0-0.dll gmodule-2.0-0.dll gobject-2.0-0.dll
    gthread-2.0-0.dll ffi-8.dll intl.dll iconv.dll zlib1.dll vcruntime140.dll)
list(TRANSFORM WINLIBS_RUNTIME_DLLS PREPEND "${WINLIBS_ROOT}/bin/")
if(TARGET WinLibs::GLib)
  return()
endif()

foreach(_path IN ITEMS ${WINLIBS_RUNTIME_DLLS}
        "${OPENSSL_SSL_LIBRARY}" "${OPENSSL_CRYPTO_LIBRARY}"
        "${OPENSSL_INCLUDE_DIR}/openssl/ssl.h"
        "${WINLIBS_ROOT}/lib/glib-2.0/include/glibconfig.h")
  if(NOT EXISTS "${_path}")
    message(FATAL_ERROR "Missing ${_path}. Run python prepare.py in ${CMAKE_CURRENT_LIST_DIR}.")
  endif()
endforeach()
unset(_path)

if(TARGET OpenSSL::SSL OR TARGET OpenSSL::Crypto)
  message(FATAL_ERROR "Include WinLibs.cmake before loading other OpenSSL packages.")
endif()
add_library(OpenSSL::Crypto STATIC IMPORTED GLOBAL)
set_target_properties(OpenSSL::Crypto PROPERTIES
  IMPORTED_LOCATION "${OPENSSL_CRYPTO_LIBRARY}"
  INTERFACE_INCLUDE_DIRECTORIES "${OPENSSL_INCLUDE_DIR}"
  INTERFACE_LINK_LIBRARIES "ws2_32;gdi32;advapi32;crypt32;user32")
add_library(OpenSSL::SSL STATIC IMPORTED GLOBAL)
set_target_properties(OpenSSL::SSL PROPERTIES
  IMPORTED_LOCATION "${OPENSSL_SSL_LIBRARY}"
  INTERFACE_INCLUDE_DIRECTORIES "${OPENSSL_INCLUDE_DIR}"
  INTERFACE_LINK_LIBRARIES "OpenSSL::Crypto")

function(_winlibs_dll target implib dll)
  add_library(WinLibs::${target} SHARED IMPORTED GLOBAL)
  set_target_properties(WinLibs::${target} PROPERTIES
    IMPORTED_IMPLIB "${WINLIBS_ROOT}/lib/${implib}.lib"
    IMPORTED_LOCATION "${WINLIBS_ROOT}/bin/${dll}.dll"
    INTERFACE_INCLUDE_DIRECTORIES "${WINLIBS_ROOT}/include")
endfunction()
_winlibs_dll(FFI ffi ffi-8)
_winlibs_dll(Zlib zlib1 zlib1)
_winlibs_dll(Intl intl intl)
_winlibs_dll(Iconv iconv iconv)
add_library(WinLibs::PCRE2 STATIC IMPORTED GLOBAL)
set_target_properties(WinLibs::PCRE2 PROPERTIES
  IMPORTED_LOCATION "${WINLIBS_ROOT}/lib/pcre2-8-static.lib"
  INTERFACE_COMPILE_DEFINITIONS "PCRE2_STATIC;PCRE2_CODE_UNIT_WIDTH=8"
  INTERFACE_INCLUDE_DIRECTORIES "${WINLIBS_ROOT}/include")
foreach(_component IN ITEMS gio gobject gmodule gthread glib)
  _winlibs_dll(${_component} ${_component}-2.0 ${_component}-2.0-0)
  set_target_properties(WinLibs::${_component} PROPERTIES
    INTERFACE_INCLUDE_DIRECTORIES "${WINLIBS_ROOT}/include/glib-2.0;${WINLIBS_ROOT}/lib/glib-2.0/include;${WINLIBS_ROOT}/include/gio-win32-2.0")
endforeach()
unset(_component)
add_library(WinLibs::GLib INTERFACE IMPORTED GLOBAL)
set_target_properties(WinLibs::GLib PROPERTIES INTERFACE_LINK_LIBRARIES
  "WinLibs::gio;WinLibs::gobject;WinLibs::gmodule;WinLibs::gthread;WinLibs::glib")
