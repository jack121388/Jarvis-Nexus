# Include after project(). Link PkgConfig::GLIB, PkgConfig::X11, OpenSSL::SSL and OpenSSL::Crypto.
include_guard(GLOBAL)
find_package(OpenSSL 3 REQUIRED COMPONENTS SSL Crypto)
find_package(PkgConfig REQUIRED)
pkg_check_modules(GLIB REQUIRED IMPORTED_TARGET GLOBAL glib-2.0 gio-2.0 gio-unix-2.0 gobject-2.0 gthread-2.0)
pkg_check_modules(X11 REQUIRED IMPORTED_TARGET GLOBAL x11 xtst xext)
set(NICE_GLIB_TARGET PkgConfig::GLIB)
