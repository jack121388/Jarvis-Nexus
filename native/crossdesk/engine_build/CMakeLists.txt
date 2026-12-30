# SPDX-License-Identifier: LGPL-3.0-only
cmake_minimum_required(VERSION 3.21)
if(CMAKE_SOURCE_DIR STREQUAL CMAKE_CURRENT_SOURCE_DIR)
  project(minirtc_direct LANGUAGES C CXX)
  set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")
  if(WIN32)
    include("${CMAKE_CURRENT_LIST_DIR}/../win_libs/WinLibs.cmake")
  elseif(APPLE)
    include("${CMAKE_CURRENT_LIST_DIR}/../mac_libs/MacDeps.cmake")
  elseif(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    include("${CMAKE_CURRENT_LIST_DIR}/../linux_libs/LinuxDeps.cmake")
  endif()
  add_subdirectory(../nice nice-build EXCLUDE_FROM_ALL)
  add_subdirectory(../common_libs common-build EXCLUDE_FROM_ALL)
endif()

foreach(dep IN ITEMS Nice::Nice Common::Common OpenSSL::SSL OpenSSL::Crypto)
  if(NOT TARGET ${dep})
    message(FATAL_ERROR "Define ${dep} before adding engine_build")
  endif()
endforeach()
find_package(Threads REQUIRED)
find_package(Python3 3.8 REQUIRED COMPONENTS Interpreter)

set(MINIRTC_SOURCE_ROOT "${CMAKE_CURRENT_LIST_DIR}/../../crossdesk/deps/submodules/minirtc"
    CACHE PATH "MiniRTC 1bd859b source tree, including src/")
set(MINIRTC_VIDEO_ROOT "${CMAKE_CURRENT_LIST_DIR}/../../native/vendor"
    CACHE PATH "Source directory containing libyuv/ and aom/")

# Stage the reviewed MiniRTC sources without editing the checkout. This step
# uses only Python. The separate common_libs project uses Git for its SRTP patch.
set(rtc_source "${CMAKE_CURRENT_BINARY_DIR}/src")
file(GLOB_RECURSE rtc_inputs CONFIGURE_DEPENDS LIST_DIRECTORIES false
     "${MINIRTC_SOURCE_ROOT}/src/*")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS
    "${CMAKE_CURRENT_LIST_DIR}/prepare.py" ${rtc_inputs})
execute_process(
  COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_LIST_DIR}/prepare.py"
          "${MINIRTC_SOURCE_ROOT}" "${rtc_source}"
  OUTPUT_VARIABLE rtc_files OUTPUT_STRIP_TRAILING_WHITESPACE
  COMMAND_ERROR_IS_FATAL ANY)
if(NOT WIN32)
  list(REMOVE_ITEM rtc_files "common/rtc_base/win32.cc")
endif()
list(TRANSFORM rtc_files PREPEND "${rtc_source}/")

# Use the existing Jarvis source builds, including AV1 main profile and the
# sequence/frame limits in libaom, before decoder buffers can be allocated.
set(BUILD_SHARED_LIBS OFF CACHE BOOL "" FORCE)
foreach(opt IN ITEMS ENABLE_TESTS ENABLE_APPS ENABLE_EXAMPLES ENABLE_DOCS ENABLE_TOOLS
                     CONFIG_WEBM_IO CONFIG_AV1_HIGHBITDEPTH CONFIG_LIBYUV
                     FORCE_HIGHBITDEPTH_DECODING UNIT_TEST)
  set(${opt} 0 CACHE BOOL "" FORCE)
endforeach()
set(LIBYUV_DISABLE_JPEG ON CACHE BOOL "" FORCE)
set(ENABLE_NASM ON CACHE BOOL "" FORCE)
set(CONFIG_AV1_DECODER 1 CACHE STRING "" FORCE)
set(CONFIG_AV1_ENCODER 1 CACHE STRING "" FORCE)
set(CONFIG_REALTIME_ONLY 1 CACHE STRING "" FORCE)
set(CONFIG_MAX_DECODE_PROFILE 0 CACHE STRING "" FORCE)
set(CONFIG_SIZE_LIMIT 1 CACHE STRING "" FORCE)
set(DECODE_WIDTH_LIMIT 2560 CACHE STRING "" FORCE)
set(DECODE_HEIGHT_LIMIT 1600 CACHE STRING "" FORCE)
if(CMAKE_C_COMPILER_ID STREQUAL "MSVC")
  set(ENABLE_AVX512 OFF CACHE BOOL "" FORCE)
  if(CMAKE_C_COMPILER_VERSION VERSION_LESS 19.41)
    set(ENABLE_AVX2 OFF CACHE BOOL "" FORCE)
  endif()
endif()
add_subdirectory("${MINIRTC_VIDEO_ROOT}/aom" aom-build EXCLUDE_FROM_ALL)
add_subdirectory("${MINIRTC_VIDEO_ROOT}/libyuv" yuv-build EXCLUDE_FROM_ALL)
file(READ "${CMAKE_CURRENT_BINARY_DIR}/aom-build/config/aom_config.h" aom_config)
foreach(flag IN ITEMS CONFIG_MAX_DECODE_PROFILE CONFIG_SIZE_LIMIT DECODE_WIDTH_LIMIT
                      DECODE_HEIGHT_LIMIT CONFIG_AV1_HIGHBITDEPTH CONFIG_REALTIME_ONLY)
  if(NOT aom_config MATCHES "#define ${flag} ${${flag}}[\r\n]")
    message(FATAL_ERROR "Unexpected libaom configuration for ${flag}")
  endif()
endforeach()

add_library(minirtc STATIC ${rtc_files} ports/aom_factories.cpp ports/aom_decoder.cpp)
add_library(MiniRTC::MiniRTC ALIAS minirtc)
target_compile_features(minirtc PUBLIC cxx_std_17)
set_target_properties(minirtc PROPERTIES CXX_STANDARD 17 CXX_STANDARD_REQUIRED ON
                      POSITION_INDEPENDENT_CODE ON)
target_include_directories(minirtc PUBLIC "${rtc_source}/api" "${MINIRTC_VIDEO_ROOT}/libyuv/include"
                                   PRIVATE "${MINIRTC_VIDEO_ROOT}/aom" "${CMAKE_CURRENT_LIST_DIR}/ports")
foreach(dir IN ITEMS common log frame fec statistics ringbuffer thread ice srtp ws
                     pc rtc rtp/rtp_packet rtp/rtp_packetizer rtcp rtcp/rtcp_packet
                     rtcp/rtcp_sender rtcp/rtp_feedback qos transport transport/channel
                     transport/paced_sender media media/resolution_adapter shared
                     media/audio/encode media/audio/decode media/video/assemble_frame
                     media/video/encode media/video/encode/aom media/video/decode
                     media/video/decode/aom)
  target_include_directories(minirtc PRIVATE "${rtc_source}/${dir}")
endforeach()
target_compile_definitions(minirtc PRIVATE
    ASIO_STANDALONE USE_CUDA=0
    MINIRTC_MAX_WIDTH=${DECODE_WIDTH_LIMIT} MINIRTC_MAX_HEIGHT=${DECODE_HEIGHT_LIMIT}
    "$<$<CONFIG:Debug>:SPDLOG_ACTIVE_LEVEL=SPDLOG_LEVEL_DEBUG>")
target_link_libraries(minirtc PUBLIC Common::Common yuv
    PRIVATE aom Nice::Nice OpenSSL::SSL OpenSSL::Crypto Threads::Threads)
if(MSVC)
  target_compile_options(minirtc PRIVATE /utf-8 /bigobj /EHsc)
endif()
if(WIN32)
  target_compile_definitions(minirtc PRIVATE NOMINMAX WIN32_LEAN_AND_MEAN _WIN32_WINNT=0x0A00)
  target_link_libraries(minirtc PRIVATE winmm iphlpapi ws2_32 advapi32 dnsapi
                        shell32 user32 secur32 crypt32 bcrypt shlwapi)
elseif(APPLE)
  target_link_libraries(minirtc PRIVATE "-framework CoreFoundation"
                        "-framework SystemConfiguration" "-framework Security")
endif()
