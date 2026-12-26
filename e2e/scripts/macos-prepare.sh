#!/bin/bash
# Lets the two test builds record the screen and send input, which macOS otherwise asks a person.
# Runs after assemble.sh. Works where System Integrity Protection is off, as on GitHub's images.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

csrutil status
db="/Library/Application Support/com.apple.TCC/TCC.db"
# grant <client> <0 for a bundle ID, 1 for a path>
grant() {
  local service
  for service in ScreenCapture Accessibility PostEvent ListenEvent; do
    sudo sqlite3 "$db" "INSERT OR REPLACE INTO access
      (service, client, client_type, auth_value, auth_reason, auth_version)
      VALUES ('kTCCService$service', '$1', $2, 2, 4, 1);" ||
      echo "::warning::could not grant $service; the desktop session may see no video"
  done
}
grant com.carriez.rustdesk 0
for build in before after; do
  grant "$PWD/apps/$build/RustDesk.app/Contents/MacOS/RustDesk" 1
done
sudo killall tccd || true
nohup caffeinate -dimsu >/dev/null 2>&1 &
