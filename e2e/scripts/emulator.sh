#!/bin/bash
# Starts an Android 14 emulator without a window and waits until it is usable.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
sdk=${ANDROID_HOME:-/usr/local/lib/android/sdk}
# The runner image sets XDG_CONFIG_HOME, and the two tools read it differently.
export ANDROID_AVD_HOME=$HOME/.android/avd
mkdir -p "$ANDROID_AVD_HOME"
image="system-images;android-34;google_apis;x86_64"
echo 'KERNEL=="kvm", GROUP="kvm", MODE="0666", OPTIONS+="static_node=kvm"' | sudo tee /etc/udev/rules.d/99-kvm.rules >/dev/null
sudo udevadm control --reload-rules && sudo udevadm trigger --name-match=kvm
tools=$(ls -d "$sdk"/cmdline-tools/*/bin | tail -1)
(yes || true) | "$tools/sdkmanager" --licenses >/dev/null 2>&1 || true
"$tools/sdkmanager" --install "$image" emulator platform-tools >/dev/null
echo no | "$tools/avdmanager" create avd --force --name e2e --package "$image" --device pixel_6 >/dev/null
nohup "$sdk/emulator/emulator" -avd e2e -no-window -no-audio -no-boot-anim -no-snapshot -gpu swiftshader_indirect -memory 4096 >/tmp/emulator.log 2>&1 &
adb=$sdk/platform-tools/adb
timeout 300 "$adb" wait-for-device shell 'while [ "$(getprop sys.boot_completed)" != 1 ]; do sleep 2; done' || { tail -20 /tmp/emulator.log; fail "the emulator did not start"; }
"$adb" shell settings put global window_animation_scale 0
# No system windows above the application: the hint about full screen, and "isn't responding".
"$adb" shell settings put secure immersive_mode_confirmations confirmed
"$adb" shell settings put global hide_error_dialogs 1
"$adb" shell input keyevent 82
sleep 30
echo "ADB=$adb" >>"$GITHUB_ENV"
echo "BUILD_TOOLS=$(ls -d "$sdk"/build-tools/* | sort -V | tail -1)" >>"$GITHUB_ENV"
