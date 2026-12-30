# Offline by default. Run cmake -DCOMMON_FETCH=ON -P Sources.cmake to refill missing archives.
cmake_minimum_required(VERSION 3.21)

if(NOT COMMON_ARCHIVES)
  set(COMMON_ARCHIVES "${CMAKE_CURRENT_LIST_DIR}/archives")
endif()

function(common_source key archive dirname url sha256)
  set(path "${COMMON_ARCHIVES}/${archive}.tar.gz")
  if(NOT EXISTS "${path}" AND CMAKE_SCRIPT_MODE_FILE AND COMMON_FETCH)
    file(MAKE_DIRECTORY "${COMMON_ARCHIVES}")
    message(STATUS "Downloading ${url}")
    file(DOWNLOAD "${url}" "${path}.part" TLS_VERIFY ON EXPECTED_HASH "SHA256=${sha256}"
         TIMEOUT 240 INACTIVITY_TIMEOUT 40)
    file(RENAME "${path}.part" "${path}")
  endif()
  if(NOT EXISTS "${path}")
    message(FATAL_ERROR "Missing ${path}. Run cmake -DCOMMON_FETCH=ON -P \"${CMAKE_CURRENT_FUNCTION_LIST_FILE}\".")
  endif()
  file(SHA256 "${path}" actual)
  if(NOT actual STREQUAL sha256)
    message(FATAL_ERROR "SHA-256 mismatch for ${path}. Expected ${sha256}, got ${actual}.")
  endif()
  if(CMAKE_SCRIPT_MODE_FILE)
    message(STATUS "${archive}.tar.gz  ${actual}  ${url}")
    return()
  endif()

  set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${path}")
  set(root "${CMAKE_CURRENT_BINARY_DIR}/src/${dirname}")
  set(stamp "${root}/.unpacked-${sha256}")
  if(NOT EXISTS "${stamp}")
    set(patterns)
    foreach(item IN LISTS ARGN)
      list(APPEND patterns "${dirname}/${item}")
    endforeach()
    file(ARCHIVE_EXTRACT INPUT "${path}" DESTINATION "${CMAKE_CURRENT_BINARY_DIR}/src"
         PATTERNS ${patterns})
    if(NOT IS_DIRECTORY "${root}")
      message(FATAL_ERROR "Unexpected directory layout in ${path}")
    endif()
    file(TOUCH "${stamp}")
  endif()
  set(${key}_DIR "${root}" PARENT_SCOPE)
endfunction()

common_source(ASIO asio-1.32.0 asio-asio-1-32-0
  https://codeload.github.com/chriskohlhoff/asio/tar.gz/refs/tags/asio-1-32-0
  f1b94b80eeb00bb63a3c8cef5047d4e409df4d8a3fe502305976965827d95672
  asio/include)
common_source(JSON json-3.11.3 json-3.11.3
  https://codeload.github.com/nlohmann/json/tar.gz/refs/tags/v3.11.3
  0d8ef5af7f9794e3263480193c491549b2ba6cc74bb018906202ada498a79406
  single_include/nlohmann)
common_source(SPDLOG spdlog-1.14.1 spdlog-1.14.1
  https://codeload.github.com/gabime/spdlog/tar.gz/refs/tags/v1.14.1
  1586508029a7d0670dfcb2d97575dcdc242d3868a259742b69f100801ab4e16b
  include src)
common_source(QUEUE concurrentqueue-1.0.4 concurrentqueue-1.0.4
  https://codeload.github.com/cameron314/concurrentqueue/tar.gz/refs/tags/v1.0.4
  87fbc9884d60d0d4bf3462c18f4c0ee0a9311d0519341cac7cbd361c885e5281
  concurrentqueue.h)
common_source(KCP kcp-1.7 kcp-1.7
  https://codeload.github.com/skywind3000/kcp/tar.gz/refs/tags/1.7
  b4d26994d95599ab0c44e1f93002f9fda275094a879d66c192d79d596529199e
  ikcp.c ikcp.h)
common_source(OPENFEC openfec-1.4.2 openfec-1.4.2
  https://codeload.github.com/kunkundi/openfec/tar.gz/refs/tags/1.4.2
  5aa19dc56038f4b19927efb53ca28e896fb05f068a4715de512f0709420f03be
  src)
common_source(SRTP libsrtp-2.7.0 libsrtp-2.7.0
  https://codeload.github.com/cisco/libsrtp/tar.gz/refs/tags/v2.7.0
  54facb1727a557c2a76b91194dcb2d0a453aaf8e2d0cbbf1e3c2848c323e28ad
  cmake CMakeLists.txt Config.cmake.in config_in_cmake.h crypto include srtp)
common_source(OPUS opus-1.5.1 opus-1.5.1
  https://codeload.github.com/xiph/opus/tar.gz/refs/tags/v1.5.1
  7ce44ef3d335a3268f26be7d53bb3bed7205b34eaf80bf92a99e69d490afe9d9
  cmake CMakeLists.txt configure.ac Makefile.am "*.mk" celt silk src dnn include)

set(SRTP_PATCH "${CMAKE_CURRENT_LIST_DIR}/patches/shared_init_2.7.0.patch")
file(SHA256 "${SRTP_PATCH}" SRTP_PATCH_SHA256)
if(NOT SRTP_PATCH_SHA256 STREQUAL "f9834784a8e0664c25040ac2cbec382933fb463db93e718b8ed537b3b80df363")
  message(FATAL_ERROR "MiniRTC libSRTP patch checksum mismatch. Keep the original LF line endings.")
endif()
