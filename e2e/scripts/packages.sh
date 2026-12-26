#!/bin/bash
# Downloads the official packages once per run. assemble.sh checks their SHA-256.
set -euo pipefail
get() { mkdir -p "packages/$1" && curl -sSfL --retry 3 -o "packages/$1/${2##*/}" "https://github.com/rustdesk/$2"; }
release=rustdesk/releases/download
get nightly "$release/nightly/rustdesk-1.5.5-aarch64.exe"
# There is no 1.2.3 for Windows on ARM, this one runs emulated.
get 1.2.3 "$release/1.2.3/rustdesk-1.2.3-x86_64.exe"
sha256sum packages/*/*
