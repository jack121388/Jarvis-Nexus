# SPDX-License-Identifier: GPL-3.0-only
cmake_minimum_required(VERSION 3.20)
project(crossdesk_video LANGUAGES C CXX)

# Both dependencies are distributed in source form. No package registry,
# machine-specific SDK, remote desktop service or network is needed to build.
set(sources "${CMAKE_CURRENT_SOURCE_DIR}/sources.tar.xz")
file(SHA256 "${sources}" fingerprint)
if(NOT fingerprint STREQUAL "17b2b5e7a2a979c53f7b21330aa69e16a22496fd828799ba80e077b9b3e2de23")
  message(FATAL_ERROR "Unexpected video dependency archive")
endif()
set(deps "${CMAKE_CURRENT_BINARY_DIR}/deps-${fingerprint}")
if(NOT EXISTS "${deps}/complete")
  file(ARCHIVE_EXTRACT INPUT "${sources}" DESTINATION "${deps}")
  file(TOUCH "${deps}/complete")
endif()

set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")
set(BUILD_SHARED_LIBS OFF CACHE BOOL "" FORCE)
foreach(option ENABLE_TESTS ENABLE_APPS ENABLE_EXAMPLES ENABLE_DOCS ENABLE_TOOLS
               CONFIG_WEBM_IO CONFIG_AV1_HIGHBITDEPTH CONFIG_LIBYUV UNIT_TEST)
  set(${option} 0 CACHE BOOL "" FORCE)
endforeach()
set(LIBYUV_DISABLE_JPEG ON CACHE BOOL "" FORCE)
set(ENABLE_NASM ON CACHE BOOL "" FORCE)
set(CONFIG_REALTIME_ONLY 1 CACHE STRING "" FORCE)
set(CONFIG_SIZE_LIMIT 1 CACHE STRING "" FORCE)
set(DECODE_WIDTH_LIMIT 2560 CACHE STRING "" FORCE)
set(DECODE_HEIGHT_LIMIT 1600 CACHE STRING "" FORCE)
if(CMAKE_C_COMPILER_ID STREQUAL "MSVC")
  # MSVC 19.38 emits unguarded EVEX instructions in libaom's AVX2
  # variance and convolution routines. Disabling AVX-512 alone does
  # not remove those instructions from the AVX2 translation units.
  set(ENABLE_AVX512 OFF CACHE BOOL "" FORCE)
  if(CMAKE_C_COMPILER_VERSION VERSION_LESS 19.41)
    set(ENABLE_AVX2 OFF CACHE BOOL "" FORCE)
  endif()
endif()
add_subdirectory("${deps}/aom" aom-build EXCLUDE_FROM_ALL)
add_subdirectory("${deps}/libyuv" yuv-build EXCLUDE_FROM_ALL)

add_executable(crossdesk-video main.cpp encoder.cpp)
target_compile_features(crossdesk-video PRIVATE cxx_std_17)
target_include_directories(crossdesk-video PRIVATE "${deps}/aom" "${deps}/libyuv/include")
target_link_libraries(crossdesk-video PRIVATE aom yuv)
install(TARGETS crossdesk-video RUNTIME DESTINATION bin)
install(FILES NOTICE.txt DESTINATION share/crossdesk-video)
