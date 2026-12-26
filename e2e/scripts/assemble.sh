#!/bin/bash
# Usage: assemble.sh <linux|windows|macos>
# Makes apps/before and apps/after, the official 1.5.5 package with its library replaced by the
# ones from libs/, and apps/old, the official 1.2.3 package. Nothing gets installed.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

# fetch <version> <file> <SHA-256>
fetch() {
  curl -sSfL --retry 3 -o "pkg/$2" "https://github.com/rustdesk/rustdesk/releases/download/$1/$2"
  [ "$(sha256 "pkg/$2" | cut -d' ' -f1)" = "$3" ] || fail "$2: SHA-256 mismatch"
  echo "$2: SHA-256 matches"
}

# exports <library>: the functions it defines for others.
exports() {
  if [ "$RUNNER_OS" = macOS ]; then nm -gU "$1"; else nm -D --defined-only "$1"; fi |
    awk '{print $NF}' | sort -u
}

# same_exports <official library> <own library>
# The Dart code looks these functions up by name, so a library that lacks one cannot stand in.
same_exports() {
  local official own missing
  official=$(exports "$1")
  own=$(exports "$2")
  grep -q wire_ <<<"$official" || fail "$1: no functions found"
  missing=$(comm -23 <(echo "$official") <(echo "$own"))
  [ -z "$missing" ] || fail "$2 lacks functions of the official library: $(head -5 <<<"$missing" | tr '\n' ' ')"
}

# unpack_portable <package> <directory>: the portable .exe unpacks itself and starts the app with
# the same arguments, which exits at once.
unpack_portable() {
  local unpacked
  unpacked=$(cygpath -u "$LOCALAPPDATA")/rustdesk
  rm -rf "$unpacked"
  "./pkg/$1" --version
  for _ in $(seq 60); do
    sleep 1
    grep -qi rustdesk <<<"$(tasklist)" || break
  done
  [ -f "$unpacked/rustdesk.exe" ] && [ -f "$unpacked/librustdesk.dll" ] || fail "$1 did not unpack"
  cp -R "$unpacked" "$2"
  rm -rf "$unpacked"
}

rm -rf pkg apps
mkdir -p pkg apps
exe=
case "$1" in
  linux)
    fetch 1.5.5 rustdesk-1.5.5-x86_64.deb 351ad84e10042e061170287ef5332c9fd8d2c8a41596441ea1fefbc452f4f26f
    fetch 1.2.3 rustdesk-1.2.3-x86_64.deb bfa6ba63b2745ace87b2cdd4900de59dca339272a8fdf60a80f1702036b71178
    dpkg-deb -x pkg/rustdesk-1.5.5-x86_64.deb pkg/new
    dpkg-deb -x pkg/rustdesk-1.2.3-x86_64.deb pkg/old
    mv pkg/old/usr/lib/rustdesk apps/old
    curl -sSfL --retry 3 -o pkg/server.zip \
      https://github.com/rustdesk/rustdesk-server/releases/download/1.1.16/rustdesk-server-linux-amd64.zip
    [ "$(sha256 pkg/server.zip | cut -d' ' -f1)" = 0565c41affe6c3f409b0bddfaf5a24ccbf3f64f5f8e3fec250b69a0d5f6bdbcf ] ||
      fail "the server package: SHA-256 mismatch"
    unzip -q pkg/server.zip -d pkg/server
    mv pkg/server/amd64 apps/server
    chmod +x apps/server/*
    for build in before after; do
      cp -a pkg/new/usr/share/rustdesk "apps/$build"
      same_exports "apps/$build/lib/librustdesk.so" "libs/$build/librustdesk.so"
      cp "libs/$build/librustdesk.so" "apps/$build/lib/librustdesk.so"
    done
    ;;
  windows)
    exe=.exe
    # In session 0 there would be no desktop to share. Only for the log.
    query session || true
    fetch 1.5.5 rustdesk-1.5.5-x86_64.exe 24102101febd3cecd44a31b015c36221bb21bd5369a580435252b43353888cd9
    fetch 1.2.3 rustdesk-1.2.3-x86_64.exe 23b661d7bc171cd500d5096456905283ffe06479582b62d3bd5066633935d43e
    unpack_portable rustdesk-1.2.3-x86_64.exe apps/old
    unpack_portable rustdesk-1.5.5-x86_64.exe pkg/new
    for build in before after; do
      cp -R pkg/new "apps/$build"
      cp "libs/$build/librustdesk.dll" "apps/$build/librustdesk.dll"
    done
    # Otherwise the first listening socket opens a dialog.
    for build in before after old; do
      netsh advfirewall firewall add rule "name=e2e $build" dir=in action=allow \
        "program=$(cygpath -w "$PWD/apps/$build/rustdesk.exe")" >/dev/null
    done
    ;;
  macos)
    fetch 1.5.5 rustdesk-1.5.5-aarch64.dmg 9ba7e31579d205f8e45aa2701f476f0bd42800f816a98167adec51202c98eb0a
    mkdir pkg/mnt
    hdiutil attach -quiet -nobrowse -readonly -mountpoint pkg/mnt pkg/rustdesk-1.5.5-aarch64.dmg
    for build in before after; do
      app=apps/$build/RustDesk.app
      dylib=$app/Contents/Frameworks/liblibrustdesk.dylib
      mkdir "apps/$build"
      ditto pkg/mnt/RustDesk.app "$app"
      same_exports "$dylib" "libs/$build/liblibrustdesk.dylib"
      cp "libs/$build/liblibrustdesk.dylib" "$dylib"
      install_name_tool -id @rpath/liblibrustdesk.dylib "$dylib"
      codesign --force --deep --sign - "$app"
      codesign --verify --deep --strict "$app"
    done
    hdiutil detach -quiet pkg/mnt
    ;;
  *) fail "unknown system '$1'" ;;
esac

# Artifacts do not keep the executable bit.
chmod +x "libs/before/e2e-client$exe" "libs/after/e2e-client$exe"
rm -rf pkg
