#!/bin/bash
# Usage: build-upload.sh <before|after>. Builds e2e_upload as an example of RustDesk's own crate, so
# with the release profile and the features of the Windows package. Run from the root of the checkout.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
. "$here/common.sh"
. "$here/patch.sh"
pin_build_date
patch_tree "$1"
cp e2e/upload/e2e_upload.rs examples/
features=hwcodec,flutter
[ "$(uname -m)" != x86_64 ] || features=$features,vram
cargo build --locked --release --example e2e_upload --features "$features"
mkdir -p "e2e-out/$1"
cp target/release/examples/e2e_upload.exe "e2e-out/$1/"
sha256 "e2e-out/$1/e2e_upload.exe"
