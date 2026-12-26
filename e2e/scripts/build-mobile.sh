#!/bin/bash
# Usage: build-mobile.sh <android|ios>. Run from the root of the RustDesk checkout.
# Android: the x86_64 library without and with the patch. iOS: with the patch, left in target/.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
. "$here/common.sh"
. "$here/patch.sh"
pin_build_date
case "$1" in
  android)
    for build in before after; do
      patch_tree "$build"
      ./flutter/ndk_x64.sh
      mkdir -p "e2e-out/$build"
      cp target/x86_64-linux-android/release/liblibrustdesk.so "e2e-out/$build/librustdesk.so"
    done
    ! cmp -s e2e-out/before/librustdesk.so e2e-out/after/librustdesk.so || fail "the two libraries are identical"
    sha256 e2e-out/*/librustdesk.so
    ;;
  ios)
    patch_tree after
    git apply e2e/client-timer.patch; git diff --stat -- src
    cargo build --locked --features flutter,hwcodec --release --target aarch64-apple-ios --lib
    ;;
  *) fail "unknown system '$1'" ;;
esac
