#!/bin/bash
# Usage: build-libs.sh <linux|windows|macos>
# Builds RustDesk's library twice in one target directory, without and with the patch, with the
# features of the 1.5.5 release (get_features in build.py and flutter-build.yml at that tag).
# Run from the root of the RustDesk checkout.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
. "$here/common.sh"
. "$here/patch.sh"

case "$1" in
  linux)
    # Cargo adds "lib" to the crate's name "librustdesk"; the package has it under the short name.
    built=liblibrustdesk.so
    lib=librustdesk.so
    features=hwcodec,flutter,unix-file-copy-paste,drm,drm-wake
    ;;
  windows)
    lib=librustdesk.dll
    features=hwcodec,vram,flutter
    ;;
  macos)
    lib=liblibrustdesk.dylib
    features=hwcodec,flutter,unix-file-copy-paste,screencapturekit
    export MACOSX_DEPLOYMENT_TARGET=12.3
    ;;
  *) fail "unknown system '$1'" ;;
esac

pin_build_date
for build in before after; do
  patch_tree "$build"
  cargo build --locked --lib --release --features "$features"
  mkdir -p "e2e-out/$build"
  cp "target/release/${built:-$lib}" "e2e-out/$build/$lib"
done
! cmp -s "e2e-out/before/$lib" "e2e-out/after/$lib" || fail "the two libraries are identical"

cd e2e-out
{
  echo "features: $features"
  echo "compiler: $(rustc -V)"
  for file in before/* after/*; do echo "$file: $(sha256 "$file" | cut -d' ' -f1)"; done
} >build-info.txt
cat build-info.txt
