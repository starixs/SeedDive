#!/bin/sh
# Run the Swift test suite.
#
# With full Xcode, plain `swift test` works. With Command Line Tools only,
# SwiftPM cannot locate swift-testing's Testing.framework for the test runner
# it synthesises, so plain `swift test` builds but runs zero tests. Passing the
# framework path to every target fixes that. Newer Command Line Tools (Swift
# 6.3) also keep the framework's lib_TestingInterop.dylib in a separate lib
# folder, which needs its own rpath. Extra arguments go to swift test
# (for example: scripts/test.sh --filter ParserTests).
set -eu
# Never the real com.starixs.StarDive Keychain items: a suite that forgets to set
# KeychainStore.service still reads and writes a throwaway one.
export FREEFALL_KEYCHAIN_SERVICE="${FREEFALL_KEYCHAIN_SERVICE:-com.starixs.StarDive.tests}"
cd "$(dirname "$0")/.."
# Isolate both shell paths and Foundation's memory and history locations.
test_home=$(mktemp -d)
trap 'rm -rf "$test_home"' EXIT
export HOME="$test_home" CFFIXED_USER_HOME="$test_home"

CLT_FW=/Library/Developer/CommandLineTools/Library/Developer/Frameworks
CLT_LIB=/Library/Developer/CommandLineTools/Library/Developer/usr/lib
if [ -d "$CLT_FW/Testing.framework" ] && ! xcrun --show-sdk-platform-path >/dev/null 2>&1; then
  set -- \
    -Xswiftc -F -Xswiftc "$CLT_FW" \
    -Xlinker -rpath -Xlinker "$CLT_FW" \
    -Xlinker -rpath -Xlinker "$CLT_LIB" \
    "$@"
fi
swift test "$@"
