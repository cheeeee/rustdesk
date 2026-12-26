#!/usr/bin/env python3
"""The Android application in an emulator, on both sides of a connection.

android.py <name> <apk>
client: the application controls the Linux host on this machine. Passes if the host sends video, and
        if taps in the application move the pointer of the host's X server there and click.
host:   e2e-client connects to the application: a desktop session, then a file down and up.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import run

ADB = os.environ["ADB"]
APP = "com.carriez.flutter_hbb"
DATA = f"/data/data/{APP}"
FILES = f"/storage/emulated/0/Android/data/{APP}/files"
FORWARDED = 21119
MIB = int(os.environ.get("E2E_ANDROID_MIB", "256"))
ROUNDS = int(os.environ.get("E2E_ANDROID_ROUNDS", "3"))


def adb(*args):
    return run.output(ADB, *args)


def shell(command):
    return adb("shell", command).strip()


def pointer():
    return run.output("xdotool", "getmouselocation").split(" screen")[0]


def tap(x, y):
    # Through the emulator's touch screen. What `input tap` injects has the size 1, and the application
    # adds a second pointer to such a touch (AccessibilityListener), which makes it a two-finger tap.
    adb("emu", "event", "mouse", x, y, 0, 1)
    time.sleep(0.1)
    adb("emu", "event", "mouse", x, y, 0, 0)


def screenshot(name):
    with open(run.RESULTS / f"{name}.png", "wb") as file:
        subprocess.run([ADB, "exec-out", "screencap", "-p"], stdout=file)


def app_only():
    pid = shell(f"pidof {APP}")
    return [f"--pid={pid}"] if pid else []


def save_log(name, host_log=""):
    text = run.redacted("\n".join(host_log.splitlines()[-120:]))
    text += "\n== logcat\n" + run.redacted("\n".join(adb("logcat", "-d", *app_only()).splitlines()[-400:]))
    text += "\n== crashes\n" + run.redacted("\n".join(adb("logcat", "-b", "crash", "-d").splitlines()[-200:]))
    ours = [line for line in adb("logcat", "-d").splitlines() if "flutter" in line or "ActivityManager" in line]
    text += "\n== application\n" + run.redacted("\n".join(ours[-200:]))
    (run.RESULTS / f"{name}-log.txt").write_text(text, encoding="utf-8")


def as_client(name):
    result = {"build": name, "mode": "client", "ok": False}
    # In touch mode a tap moves the pointer to its place and clicks there.
    write(f"{DATA}/app_flutter/RustDesk_local.toml", "[options]\ntouch-mode = 'Y'\n")
    host = run.start_host("after")
    clicks = run.WORK / "clicks.txt"
    try:
        with run.moving_picture(), open(clicks, "wb") as file:
            xinput = subprocess.Popen(["stdbuf", "-oL", "xinput", "test-xi2", "--root"], stdout=file)
            adb("logcat", "-c")
            link = f"rustdesk://connection/new/10.0.2.2:{run.PORT}?password={os.environ['E2E_PASSWORD']}"
            shell(f"am start -W -a android.intent.action.VIEW -d '{link}' {APP}")
            result["video"] = run.wait_for(lambda: "initial quality: " in run.host_log(), 120)
            time.sleep(12)
            width, height = map(int, shell("wm size").split()[-1].split("x"))
            places = [pointer()]
            # The picture is as wide as the screen, so a tap's column on the host is known.
            wanted = []
            for x, y in ((0.3, 0.45), (0.7, 0.55)):
                tap(int(width * x), int(height * y))
                time.sleep(3)
                places.append(pointer())
                wanted.append(int(1280 * x))
            columns = [int(place.split()[0][2:]) for place in places[1:]]
            xinput.terminate()
            xinput.wait()
            result["pointer"] = places
            result["moved"] = all(abs(got - want) < 6 for got, want in zip(columns, wanted))
            events = clicks.read_text(errors="replace")
            result["clicked"] = events.count("(RawButtonPress)") >= 2
            screenshot(f"android-{name}-client")
            time.sleep(20)
            tail = run.host_log().rpartition("initial quality: ")[2]
            result["lasted"] = "Connection closed: " not in tail and host.running()
            result["app_running"] = bool(shell(f"pidof {APP}"))
        checks = ("video", "moved", "clicked", "lasted", "app_running")
        result["ok"] = all(result[key] for key in checks)
    finally:
        if not result["ok"]:
            save_log(f"android-{name}-client", run.host_log())
        shell(f"am force-stop {APP}")
        run.kill_rustdesk()
    return result


def write(path, text):
    """A file of the application's own. adbd runs as root here."""
    local = run.WORK / "pushed"
    local.write_text(text)
    shell(f"mkdir -p {os.path.dirname(path)}")
    adb("push", local, path)
    own(os.path.dirname(path))


def own(directory):
    # The label has the categories of this installation, which restorecon leaves alone in /data/data.
    user, label = shell(f"stat -c '%u %C' {DATA}").split()
    shell(f"chown -R {user}:{user} {directory}")
    if directory.startswith(DATA):
        shell(f"chcon -R {label} {directory}")


def start_android_host():
    shell(f"am force-stop {APP}; rm -rf {DATA}/app_flutter {DATA}/shared_prefs")
    write(f"{DATA}/app_flutter/RustDesk.toml", f"id = '{run.HOST_ID}'\npassword = '{os.environ['E2E_PASSWORD']}'\n")
    write(
        f"{DATA}/app_flutter/RustDesk2.toml",
        "[options]\ndirect-server = 'Y'\ncustom-rendezvous-server = '127.0.0.1'\n",
    )
    write(
        f"{DATA}/shared_prefs/KEY_SHARED_PREFERENCES.xml",
        "<?xml version='1.0' encoding='utf-8' standalone='yes' ?>\n<map>\n"
        '<boolean name="KEY_START_ON_BOOT_OPT" value="true" />\n'
        f'<string name="KEY_APP_DIR_CONFIG_PATH">{DATA}/app_flutter</string>\n</map>\n',
    )
    # What a person allows in the application, the consent to screen capture included.
    for operation in ("SYSTEM_ALERT_WINDOW", "PROJECT_MEDIA"):
        shell(f"appops set {APP} {operation} allow")
    shell(f"dumpsys deviceidle whitelist +{APP}")
    adb("logcat", "-c")
    action = f"{APP}.DEBUG_BOOT_COMPLETED"
    shell(f"am broadcast -f 32 -a {action} -n {APP}/{APP}.BootReceiver")
    port = f":{run.PORT:04X}"
    if not run.wait_for(lambda: port in shell("cat /proc/net/tcp /proc/net/tcp6"), 60):
        raise run.Failure(f"the application does not listen on port {run.PORT}")
    adb("forward", f"tcp:{FORWARDED}", f"tcp:{run.PORT}")
    time.sleep(10)


def cpu_ms():
    stat = shell(f"cat /proc/$(pidof {APP})/stat").rpartition(")")[2].split()
    return (int(stat[11]) + int(stat[12])) * 10


def as_host(name):
    run.ADDRESS = f"127.0.0.1:{FORWARDED}"
    results = []
    try:
        start_android_host()
        # Something has to change on the screen, or there is only one frame to send.
        script = "while :; do input swipe 500 1200 500 400 300; input swipe 500 400 500 1200 300; done"
        shell("am start -W -a android.settings.SETTINGS")
        moving = subprocess.Popen([ADB, "shell", script])
        try:
            before = cpu_ms()
            result = run.run_client("after", "session", timeout=150)
            result["app_cpu_ms"] = cpu_ms() - before
        finally:
            moving.terminate()
            shell("pkill -f 'input swipe'")
        results.append(result | {"build": name, "mode": "host session"})
        run.log(json.dumps(results[-1]))
        screenshot(f"android-{name}-host")
        payload, digest = run.make_payload(MIB)
        shell(f"mkdir -p {FILES}")
        adb("push", payload, f"{FILES}/payload.zip")
        own(FILES)
        received = run.WORK / "received.zip"
        for number in range(1, ROUNDS + 1):
            for mode in ("download", "upload"):
                remote = f"{FILES}/{'payload' if mode == 'download' else 'received'}.zip"
                local = received if mode == "download" else payload
                before = cpu_ms()
                result = run.run_client("after", mode, remote, local, timeout=300)
                result["app_cpu_ms"] = cpu_ms() - before
                if mode == "download":
                    got = run.sha256(received) if received.exists() else "nothing"
                else:
                    got = shell(f"sha256sum {remote}").split(" ")[0]
                result["sha256_ok"] = got == digest
                result["ok"] = result["ok"] and result["sha256_ok"]
                result.pop("sha256_local", None)
                received.unlink(missing_ok=True)
                shell(f"rm -f {FILES}/received.zip")
                results.append(result | {"build": name, "mode": f"host {mode}", "round": number})
                run.log(json.dumps(results[-1]))
    except run.Failure as error:
        results.append({"build": name, "mode": "host", "ok": False, "error": str(error)})
    finally:
        if not results or not all(result["ok"] for result in results):
            save_log(f"android-{name}-host")
            screenshot(f"android-{name}-host-failed")
        shell(f"am force-stop {APP}")
    return results


def main():
    name, apk = sys.argv[1:3]
    for directory in (run.WORK, run.RESULTS):
        directory.mkdir(exist_ok=True)
    adb("root")
    adb("wait-for-device")
    adb("logcat", "-G", "16M")
    adb("logcat", "-b", "crash", "-c")
    adb("uninstall", APP)
    installed = adb("install", "-g", apk)
    if "Success" not in installed:
        sys.exit(f"the package was not installed: {installed}")
    results = [as_client(name)]
    run.log(json.dumps(results[0]))
    results += as_host(name)
    (run.RESULTS / f"android-{name}.json").write_text(json.dumps(results, indent=2) + "\n")
    return all(result["ok"] for result in results)


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
