#!/bin/bash
# Builds the test client without and with the patch: when it uploads, it is the sending side.
# Run from the root of the RustDesk checkout.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
. "$here/common.sh"
. "$here/patch.sh"

exe=
[ "${RUNNER_OS:-}" = Windows ] && exe=.exe
builds=${E2E_BUILDS:-before after}
for build in $builds; do
  patch_tree "$build"
  cargo build --locked --release --manifest-path e2e/client/Cargo.toml
  mkdir -p "e2e-out/$build"
  cp "e2e/client/target/release/e2e-client$exe" "e2e-out/$build/"
done
patch_tree before
[ "$builds" != "before after" ] || ! cmp -s "e2e-out/before/e2e-client$exe" "e2e-out/after/e2e-client$exe" ||
  fail "the two clients are identical"
