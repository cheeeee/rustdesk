#!/bin/bash
# Downloads the official packages once per run. assemble.sh checks their SHA-256.
set -euo pipefail
get() { mkdir -p "packages/$1" && curl -sSfL --retry 3 -o "packages/$1/${2##*/}" "https://github.com/rustdesk/$2"; }
release=rustdesk/releases/download
get nightly "$release/nightly/rustdesk-1.5.5-x86_64.deb"
get nightly "$release/nightly/rustdesk-1.5.5-x86_64.exe"
get nightly "$release/nightly/rustdesk-1.5.5-aarch64.dmg"
get 1.2.3 "$release/1.2.3/rustdesk-1.2.3-x86_64.deb"
get 1.2.3 "$release/1.2.3/rustdesk-1.2.3-x86_64.exe"
get server rustdesk-server/releases/download/1.1.16/rustdesk-server-linux-amd64.zip
sha256sum packages/*/*
