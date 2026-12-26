#!/bin/bash
# Usage: android-package.sh <official.apk> <librustdesk.so> <new.apk>
# The official package with its library replaced, signed with a throwaway key.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
work=$(mktemp -d)
cp "$1" "$work/unsigned.apk"
mkdir -p "$work/lib/x86_64"
cp "$2" "$work/lib/x86_64/librustdesk.so"
unzip -l "$1" | grep -q ' lib/x86_64/librustdesk.so$' || fail "$1 has no library to replace"
exported() { nm -D --defined-only "$1" | awk '{print $NF}' | grep -E '^(wire_|Java_)' | sort -u; }
unzip -p "$1" lib/x86_64/librustdesk.so >"$work/official.so"
missing=$(comm -23 <(exported "$work/official.so") <(exported "$2"))
[ -n "$(exported "$2")" ] && [ -z "$missing" ] || fail "$2 lacks functions of the official library: $(head -5 <<<"$missing" | tr '\n' ' ')"
# apksigner replaces the old signature. META-INF also has service files that the application needs.
(cd "$work" && zip -q -0 unsigned.apk lib/x86_64/librustdesk.so)
[ -f e2e.keystore ] || keytool -genkeypair -keystore e2e.keystore -storepass android -keypass android -alias e2e \
  -keyalg RSA -keysize 2048 -validity 30 -dname CN=e2e >/dev/null 2>&1
"$BUILD_TOOLS/zipalign" -p -f 4 "$work/unsigned.apk" "$3"
"$BUILD_TOOLS/apksigner" sign --ks e2e.keystore --ks-pass pass:android "$3"
rm -rf "$work"
sha256 "$3"
