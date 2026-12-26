#!/bin/bash
# Usage: build-upload.sh <before|after>[-fixed]. "fixed" adds client-timer.patch. Builds e2e_upload as an example of RustDesk's own crate, so
# with the release profile and the features of the Windows package. Run from the root of the checkout.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
. "$here/common.sh"
. "$here/patch.sh"
pin_build_date
patch_tree "${1%-fixed}"
case "$1" in *-fixed) git apply e2e/client-timer.patch; git diff --stat -- src ;; esac
cp e2e/upload/e2e_upload.rs examples/
# As upstream builds it for Intel: without screencapturekit.
features=hwcodec,flutter,unix-file-copy-paste
export MACOSX_DEPLOYMENT_TARGET=12.3
cargo build --locked --release --example e2e_upload --features "$features"
mkdir -p "e2e-out/$1"
cp target/release/examples/e2e_upload "e2e-out/$1/"
sha256 "e2e-out/$1/e2e_upload"
