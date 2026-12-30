cmake_minimum_required(VERSION 3.21)
if(CMAKE_SOURCE_DIR STREQUAL CMAKE_CURRENT_SOURCE_DIR)
  project(MiniRtcCommon LANGUAGES C CXX)
endif()
if(CMAKE_CURRENT_SOURCE_DIR STREQUAL CMAKE_CURRENT_BINARY_DIR)
  message(FATAL_ERROR "Use a separate build directory for MiniRTC dependencies.")
endif()

include("${CMAKE_CURRENT_LIST_DIR}/Sources.cmake")
find_package(Threads REQUIRED)
find_package(Git REQUIRED)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(BUILD_SHARED_LIBS OFF)
set(BUILD_TESTING OFF)

# Patch only the expanded, checksum-pinned source. Do not discover or write a
# surrounding checkout, even when the generated build tree is inside one.
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${SRTP_PATCH}")
file(SHA256 "${SRTP_DIR}/srtp/srtp.c" source_hash)
if(NOT source_hash STREQUAL "4754f5af8f749c896cc6d3090481d6cda57dcbc0d31af9cef14fce71c5cd3f26")
  execute_process(
    COMMAND "${CMAKE_COMMAND}" -E env --unset=GIT_DIR --unset=GIT_WORK_TREE
            "GIT_CEILING_DIRECTORIES=${CMAKE_CURRENT_BINARY_DIR}/src"
            "${GIT_EXECUTABLE}" apply --whitespace=nowarn "${SRTP_PATCH}"
    WORKING_DIRECTORY "${SRTP_DIR}" COMMAND_ERROR_IS_FATAL ANY)
  file(SHA256 "${SRTP_DIR}/srtp/srtp.c" source_hash)
  if(NOT source_hash STREQUAL "4754f5af8f749c896cc6d3090481d6cda57dcbc0d31af9cef14fce71c5cd3f26")
    message(FATAL_ERROR "MiniRTC's libSRTP lifetime patch was not applied.")
  endif()
endif()

# Honour the outer project's imported crypto target without discovering a
# second OpenSSL on the build host. This edit only affects the build copy.
if(NOT TARGET OpenSSL::Crypto)
  find_package(OpenSSL 1.1.0 REQUIRED COMPONENTS Crypto)
endif()
file(READ "${SRTP_DIR}/CMakeLists.txt" original)
string(REPLACE "find_package(OpenSSL 1.1.0 REQUIRED)" "# OpenSSL::Crypto is supplied by the parent."
       adjusted "${original}")
if(NOT adjusted STREQUAL original)
  file(WRITE "${SRTP_DIR}/CMakeLists.txt" "${adjusted}")
endif()
set(ENABLE_OPENSSL ON)
set(OPENSSL ON)
set(GCM ON)
set(ENABLE_MBEDTLS OFF)
set(ENABLE_NSS OFF)
set(ENABLE_WARNINGS OFF)
set(ENABLE_WARNINGS_AS_ERRORS OFF)
set(LIBSRTP_TEST_APPS OFF)
add_subdirectory("${SRTP_DIR}" srtp EXCLUDE_FROM_ALL)

# Opus 1.5.1 has a legacy policy minimum. Keep parent CRT settings on MSVC
# and avoid old CMake policies that were removed in CMake 4.
set(CMAKE_POLICY_VERSION_MINIMUM 3.21)
set(CMAKE_POLICY_DEFAULT_CMP0091 NEW)
set(CMAKE_POLICY_DEFAULT_CMP0077 NEW)
set(OPUS_PACKAGE_VERSION "1.5.1")
set(OPUS_BUILD_SHARED_LIBRARY OFF)
set(OPUS_BUILD_FRAMEWORK OFF)
set(OPUS_BUILD_PROGRAMS OFF)
set(OPUS_BUILD_TESTING OFF)
set(OPUS_INSTALL_PKG_CONFIG_MODULE OFF)
set(OPUS_INSTALL_CMAKE_CONFIG_MODULE OFF)
set(OPUS_DRED OFF)
set(OPUS_OSCE OFF)
set(OPUS_DEEP_PLC OFF)
if(APPLE)
  # This build has no audio track. Opus 1.5.1's ARM runtime feature
  # detection is unavailable on Darwin. Keep only its portable routines.
  set(OPUS_DISABLE_INTRINSICS ON)
endif()
add_subdirectory("${OPUS_DIR}" opus EXCLUDE_FROM_ALL)

# Mirror the public install layout expected by MiniRTC.
set(public "${CMAKE_CURRENT_BINARY_DIR}/include")
configure_file("${SRTP_DIR}/include/srtp.h" "${public}/srtp2/srtp.h" COPYONLY)
foreach(header IN ITEMS auth cipher crypto_types)
  configure_file("${SRTP_DIR}/crypto/include/${header}.h" "${public}/srtp2/${header}.h" COPYONLY)
endforeach()
foreach(header IN ITEMS opus opus_defines opus_types opus_multistream opus_projection)
  configure_file("${OPUS_DIR}/include/${header}.h" "${public}/opus/${header}.h" COPYONLY)
endforeach()

# spdlog's actual compiled sources, including the bundled fmt version. Keep
# unrelated install, tool and example targets out of the embedding project.
add_library(common_spdlog STATIC
  "${SPDLOG_DIR}/src/spdlog.cpp" "${SPDLOG_DIR}/src/stdout_sinks.cpp"
  "${SPDLOG_DIR}/src/color_sinks.cpp" "${SPDLOG_DIR}/src/file_sinks.cpp"
  "${SPDLOG_DIR}/src/async.cpp" "${SPDLOG_DIR}/src/cfg.cpp"
  "${SPDLOG_DIR}/src/bundled_fmtlib_format.cpp")
target_include_directories(common_spdlog SYSTEM PUBLIC "${SPDLOG_DIR}/include")
target_compile_definitions(common_spdlog PUBLIC SPDLOG_COMPILED_LIB)
target_link_libraries(common_spdlog PUBLIC Threads::Threads)
if(MSVC)
  target_compile_options(common_spdlog PRIVATE /utf-8 /Zc:__cplusplus)
endif()

add_library(common_kcp STATIC "${KCP_DIR}/ikcp.c")
target_include_directories(common_kcp SYSTEM PUBLIC "${KCP_DIR}")

# MiniRTC uses only OF_CODEC_REED_SOLOMON_GF_2_M_STABLE. Select it using
# OpenFEC's documented profile in the build tree and compile only its sources.
set(profile "${OPENFEC_DIR}/src/lib_common/of_openfec_profile.h")
file(READ "${profile}" original)
set(adjusted "${original}")
foreach(codec IN ITEMS reed-solomon_gf_2_8 ldpc_staircase 2d_parity_matrix)
  string(REPLACE "#include \"../lib_stable/${codec}/of_codec_profile.h\"" ""
         adjusted "${adjusted}")
endforeach()
if(NOT adjusted STREQUAL original)
  file(WRITE "${profile}" "${adjusted}")
endif()
set(rs "${OPENFEC_DIR}/src/lib_stable/reed-solomon_gf_2_m")
set(openfec_sources
  "${OPENFEC_DIR}/src/lib_common/of_mem.c"
  "${OPENFEC_DIR}/src/lib_common/of_openfec_api.c"
  "${rs}/of_reed-solomon_gf_2_m_api.c"
  "${rs}/galois_field_codes_utils/of_galois_field_code.c"
  "${rs}/galois_field_codes_utils/algebra_2_4.c"
  "${rs}/galois_field_codes_utils/algebra_2_8.c")
set_source_files_properties(${openfec_sources} PROPERTIES OBJECT_DEPENDS "${profile}")
add_library(common_openfec STATIC ${openfec_sources})
target_include_directories(common_openfec SYSTEM PUBLIC
  "${OPENFEC_DIR}/src" "${OPENFEC_DIR}/src/lib_common")
if(UNIX)
  target_link_libraries(common_openfec PUBLIC m)
endif()

add_library(common_libs INTERFACE)
add_library(Common::Common ALIAS common_libs)
target_compile_features(common_libs INTERFACE cxx_std_17)
target_compile_definitions(common_libs INTERFACE ASIO_STANDALONE)
target_include_directories(common_libs SYSTEM INTERFACE
  "${public}" "${ASIO_DIR}/asio/include" "${JSON_DIR}/single_include" "${QUEUE_DIR}")
target_link_libraries(common_libs INTERFACE common_spdlog common_kcp common_openfec
  Opus::opus libSRTP::srtp2 Threads::Threads)
if(WIN32)
  target_compile_definitions(common_libs INTERFACE NOMINMAX WIN32_LEAN_AND_MEAN)
  target_link_libraries(common_libs INTERFACE ws2_32 mswsock)
endif()

if(CMAKE_SOURCE_DIR STREQUAL CMAKE_CURRENT_SOURCE_DIR)
  add_custom_target(common_dependencies ALL
    DEPENDS common_spdlog common_kcp common_openfec opus srtp2)
endif()
