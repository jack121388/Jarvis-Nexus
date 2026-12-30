# Imported macOS 15+ arm64 libraries for the standalone MiniRTC engine.
# Include after project() and before add_subdirectory(nice ...) or common_libs.
include_guard(GLOBAL)
if(CMAKE_VERSION VERSION_LESS 3.18 OR NOT CMAKE_SYSTEM_NAME STREQUAL "Darwin")
  message(FATAL_ERROR "MacDeps needs CMake 3.18+ targeting macOS")
endif()
if(CMAKE_OSX_ARCHITECTURES AND NOT CMAKE_OSX_ARCHITECTURES STREQUAL "arm64")
  message(FATAL_ERROR "MacDeps is arm64 only. Set -DCMAKE_OSX_ARCHITECTURES=arm64")
elseif(NOT CMAKE_OSX_ARCHITECTURES AND NOT CMAKE_SYSTEM_PROCESSOR STREQUAL "arm64")
  message(FATAL_ERROR "On a non-arm64 host explicitly select -DCMAKE_OSX_ARCHITECTURES=arm64")
endif()
if(CMAKE_OSX_DEPLOYMENT_TARGET AND CMAKE_OSX_DEPLOYMENT_TARGET VERSION_LESS 15.0)
  message(FATAL_ERROR "MacDeps needs -DCMAKE_OSX_DEPLOYMENT_TARGET=15.0 or newer")
endif()
if(TARGET OpenSSL::Crypto OR TARGET OpenSSL::SSL OR TARGET GLib::GIO)
  message(FATAL_ERROR "Include MacDeps before any other OpenSSL or GLib discovery")
endif()

option(MAC_DEPS_STATIC_GLIB "Link GLib, libintl and PCRE2 statically. See relinking notes." OFF)
set(_mac_archive "${CMAKE_CURRENT_LIST_DIR}/macos15-arm64-sdk.tar.gz")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS
             "${_mac_archive}" "${_mac_archive}.sha256")
file(READ "${_mac_archive}.sha256" _mac_checksum)
string(REGEX MATCH "^[0-9a-f]+" _mac_expected "${_mac_checksum}")
file(SHA256 "${_mac_archive}" _mac_hash)
if(NOT _mac_hash STREQUAL _mac_expected)
  message(FATAL_ERROR "SHA-256 mismatch in ${_mac_archive}")
endif()
set(_mac_sdk "${CMAKE_CURRENT_BINARY_DIR}/mac-deps/${_mac_hash}")
file(MAKE_DIRECTORY "${_mac_sdk}")
file(ARCHIVE_EXTRACT INPUT "${_mac_archive}" DESTINATION "${_mac_sdk}")

# Work on copies in the build tree. The plan is derived from the Mach-O
# load commands of the verified bottles. It omits Apple system libraries.
function(_minirtc_mac_stage)
  set(_mac_runtime)
  if(NOT MAC_DEPS_STATIC_GLIB)
    file(MAKE_DIRECTORY "${_mac_sdk}/runtime")
    file(STRINGS "${_mac_sdk}/install-names.txt" _mac_plan)
    foreach(row IN LISTS _mac_plan)
      string(REPLACE "|" ";" fields "${row}")
      list(POP_FRONT fields name)
      set(copy "${_mac_sdk}/runtime/${name}")
      configure_file("${_mac_sdk}/lib/${name}" "${copy}" COPYONLY)
      set(changes -id "@loader_path/${name}")
      foreach(old IN LISTS fields)
        get_filename_component(base "${old}" NAME)
        list(APPEND changes -change "${old}" "@loader_path/${base}")
      endforeach()
      execute_process(COMMAND /usr/bin/install_name_tool ${changes} "${copy}"
                      RESULT_VARIABLE rc ERROR_VARIABLE detail)
      if(NOT rc STREQUAL "0")
        message(FATAL_ERROR "install_name_tool on ${name}: ${detail}")
      endif()
      execute_process(COMMAND /usr/bin/otool -L "${copy}"
                      RESULT_VARIABLE rc OUTPUT_VARIABLE links ERROR_VARIABLE detail)
      if(NOT rc STREQUAL "0" OR links MATCHES "@@HOMEBREW|/opt/homebrew/|@rpath/")
        message(FATAL_ERROR "Unresolved library path in ${name}: ${detail}\n${links}")
      endif()
      foreach(expected IN LISTS fields)
        get_filename_component(base "${expected}" NAME)
        string(FIND "${links}" "@loader_path/${base} (" pos)
        if(pos EQUAL -1)
          message(FATAL_ERROR "Missing sibling reference in ${name}: ${base}")
        endif()
      endforeach()
      string(FIND "${links}" "@loader_path/${name} (" pos)
      if(pos EQUAL -1)
        message(FATAL_ERROR "Missing relocated identifier for ${name}")
      endif()
      list(APPEND _mac_runtime "${copy}")
    endforeach()
  endif()
  set_property(GLOBAL PROPERTY MINIRTC_MAC_SDK_DIR "${_mac_sdk}")
  set_property(GLOBAL PROPERTY MINIRTC_MAC_RUNTIME_FILES "${_mac_runtime}")
endfunction()
_minirtc_mac_stage()

function(_minirtc_mac_import target stem version)
  if(MAC_DEPS_STATIC_GLIB OR "${version}" STREQUAL "")
    add_library(${target} STATIC IMPORTED GLOBAL)
    set(lib "${_mac_sdk}/lib/lib${stem}.a")
  else()
    add_library(${target} SHARED IMPORTED GLOBAL)
    set(soname "lib${stem}.${version}.dylib")
    set(lib "${_mac_sdk}/runtime/${soname}")
    set_property(TARGET ${target} PROPERTY IMPORTED_SONAME "@loader_path/${soname}")
  endif()
  if(NOT EXISTS "${lib}")
    message(FATAL_ERROR "Missing ${target} library: ${lib}")
  endif()
  set_target_properties(${target} PROPERTIES IMPORTED_LOCATION "${lib}"
      INTERFACE_INCLUDE_DIRECTORIES "${_mac_sdk}/include")
endfunction()

_minirtc_mac_import(OpenSSL::Crypto crypto "")
_minirtc_mac_import(OpenSSL::SSL ssl "")
target_link_libraries(OpenSSL::SSL INTERFACE OpenSSL::Crypto)
set(OPENSSL_INCLUDE_DIR "${_mac_sdk}/include")
set(OPENSSL_CRYPTO_LIBRARY "${_mac_sdk}/lib/libcrypto.a")
set(OPENSSL_SSL_LIBRARY "${_mac_sdk}/lib/libssl.a")
set(OPENSSL_LIBRARIES "${OPENSSL_SSL_LIBRARY};${OPENSSL_CRYPTO_LIBRARY}")
set(OPENSSL_VERSION "3.5.10")
set(OPENSSL_FOUND TRUE)
set(OpenSSL_FOUND TRUE)

_minirtc_mac_import(MacDeps::Intl intl 8)
_minirtc_mac_import(MacDeps::PCRE2 pcre2-8 0)
_minirtc_mac_import(GLib::GLib glib-2.0 0)
_minirtc_mac_import(GLib::GObject gobject-2.0 0)
_minirtc_mac_import(GLib::GModule gmodule-2.0 0)
_minirtc_mac_import(GLib::GThread gthread-2.0 0)
_minirtc_mac_import(GLib::GIO gio-2.0 0)
target_include_directories(GLib::GLib INTERFACE
    "${_mac_sdk}/include/glib-2.0" "${_mac_sdk}/lib/glib-2.0/include")
target_include_directories(GLib::GIO INTERFACE "${_mac_sdk}/include/gio-unix-2.0")
target_link_libraries(GLib::GLib INTERFACE MacDeps::Intl)
target_link_libraries(GLib::GModule INTERFACE GLib::GLib)
target_link_libraries(GLib::GThread INTERFACE GLib::GLib)
target_link_libraries(GLib::GObject INTERFACE GLib::GLib)
target_link_libraries(GLib::GIO INTERFACE GLib::GObject GLib::GModule GLib::GLib)
set(NICE_GLIB_TARGET GLib::GIO GLib::GThread)
if(MAC_DEPS_STATIC_GLIB)
  # These are private dependencies in the macOS bottle .pc files. Apple's
  # SDK supplies libffi, iconv, libz, libresolv and the system frameworks.
  target_link_libraries(MacDeps::Intl INTERFACE iconv "-framework CoreFoundation"
                        "-framework CoreServices")
  target_link_libraries(GLib::GLib INTERFACE MacDeps::PCRE2 iconv m objc
                        "-framework Foundation" "-framework CoreFoundation"
                        "-framework AppKit" "-framework Carbon" "-framework CoreServices")
  target_link_libraries(GLib::GObject INTERFACE ffi)
  target_link_libraries(GLib::GIO INTERFACE z resolv objc
                        "-framework Foundation" "-framework CoreFoundation"
                        "-framework AppKit" "-framework CoreServices")
endif()

# Call once, on the final helper executable or shared library, in the
# directory that declares it. Signing belongs to the outer packaging step.
function(mac_deps_bundle target)
  get_target_property(kind "${target}" TYPE)
  if(NOT kind MATCHES "^(EXECUTABLE|SHARED_LIBRARY|MODULE_LIBRARY)$")
    message(FATAL_ERROR "mac_deps_bundle requires the final executable or shared library")
  endif()
  get_property(sdk GLOBAL PROPERTY MINIRTC_MAC_SDK_DIR)
  get_property(runtime GLOBAL PROPERTY MINIRTC_MAC_RUNTIME_FILES)
  if(runtime)
    add_custom_command(TARGET "${target}" POST_BUILD
        COMMAND "${CMAKE_COMMAND}" -E copy_if_different ${runtime} "$<TARGET_FILE_DIR:${target}>"
        VERBATIM)
  endif()
  add_custom_command(TARGET "${target}" POST_BUILD
      COMMAND "${CMAKE_COMMAND}" -E copy_directory "${sdk}/MacDepsNotices"
              "$<TARGET_FILE_DIR:${target}>/MacDepsNotices"
      COMMAND "${CMAKE_COMMAND}" -E copy_directory "${sdk}/gio/modules"
              "$<TARGET_FILE_DIR:${target}>/gio/modules"
      VERBATIM)
endfunction()
