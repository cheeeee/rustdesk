#!/bin/bash
# A desktop without a screen: display :99 for the host, :98 for the 1.2.3 application.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

# The packages' dependencies, then what the test itself uses.
sudo apt-get update -q
sudo apt-get install -y -q --no-install-recommends \
  libgtk-3-0t64 libxcb-randr0 libxdo3 libxfixes3 libxcb-shape0 libxcb-xfixes0 libasound2t64 \
  libva2 libva-drm2 libva-x11-2 libvdpau1 libgstreamer-plugins-base1.0-0 libpam0g \
  gstreamer1.0-pipewire libayatana-appindicator3-1 libegl1 libgles2 libgl1-mesa-dri libpulse0 \
  libxkbcommon0 libxtst6 \
  xvfb x11-utils x11-xserver-utils unzip dbus openbox xterm xdotool xclip xinput imagemagick

# The host asks logind who uses the local seat. On a runner nobody does, 1.5.5 takes that for a
# login screen and never starts its connection manager. Answer as on a desktop with X11.
sudo dpkg-divert --local --rename --divert /usr/bin/loginctl.real --add /usr/bin/loginctl
sudo tee /usr/bin/loginctl >/dev/null <<SHIM
#!/bin/sh
case "\$*" in
  "" | list-sessions*) echo "1 $(id -u) $(id -un) seat0 1 user tty7 no -" ;;
  "show-session -p State "*) echo State=active ;;
  "show-session -p Type "*) echo Type=x11 ;;
  "show-session -p TTY "*) echo TTY=tty7 ;;
  *LockedHint*) echo LockedHint=no ;;
  show-session*) printf 'Id=1\nName=%s\nSeat=seat0\nType=x11\nClass=user\nState=active\n' "$(id -un)" ;;
esac
SHIM
sudo chmod +x /usr/bin/loginctl

for display in :99 :98; do
  setsid nohup Xvfb "$display" -screen 0 1280x800x24 -nolisten tcp >/dev/null 2>&1 &
  for _ in $(seq 30); do
    xdpyinfo -display "$display" >/dev/null 2>&1 && break
    sleep 1
  done
  xdpyinfo -display "$display" >/dev/null || fail "Xvfb $display did not start"
  DISPLAY=$display setsid nohup openbox >/dev/null 2>&1 &
done

{
  echo "DISPLAY=:99"
  echo "E2E_OLD_APP_DISPLAY=:98"
  echo "DBUS_SESSION_BUS_ADDRESS=$(dbus-daemon --session --fork --print-address)"
  echo "XDG_SESSION_TYPE=x11"
  echo "RUSTDESK_FORCED_DISPLAY_SERVER=x11"
  echo "NO_AT_BRIDGE=1"
} >>"$GITHUB_ENV"

# The relay test runs the application as another user. It may use display :98, read the packages and
# nothing else. The display has no other user's windows.
sudo ip link add e2e0 type dummy
sudo ip address add 10.99.0.1/24 dev e2e0
sudo ip link set e2e0 up
sudo useradd --create-home --shell /bin/bash viewer
DISPLAY=:98 xhost +si:localuser:viewer >/dev/null
dir=$PWD
while [ "$dir" != / ]; do
  [ -O "$dir" ] && chmod o+x "$dir"
  dir=$(dirname "$dir")
done
