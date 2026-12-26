#!/usr/bin/env python3
"""The Android application in an emulator, as the controlling side of a desktop session.

android.py <name> <apk>: installs the package and connects it to the Linux host on this machine by
a link. Passes if the host sends video, and if a tap in the application moves the host's pointer.
"""
import json
import os
import sys
import time
from pathlib import Path

import run

ADB = os.environ["ADB"]
APP = "com.carriez.flutter_hbb"


def adb(*args):
    return run.output(ADB, *args)


def pointer():
    return run.output("xdotool", "getmouselocation").split(" screen")[0]


def main():
    name, apk = sys.argv[1:3]
    for directory in (run.WORK, run.RESULTS):
        directory.mkdir(exist_ok=True)
    adb("uninstall", APP)
    installed = adb("install", "-g", apk)
    version = adb("shell", "dumpsys", "package", APP)
    version = next((line.strip() for line in version.splitlines() if "versionName" in line), "?")
    result = {"build": name, "installed": "Success" in installed, "version": version, "ok": False}
    host = run.start_host("after")
    picture = run.RESULTS / f"android-{name}.png"
    try:
        with run.moving_picture():
            adb("logcat", "-c")
            link = f"rustdesk://connection/new/10.0.2.2:{run.PORT}?password={os.environ['E2E_PASSWORD']}"
            adb("shell", f"am start -W -a android.intent.action.VIEW -d '{link}' {APP}")
            result["video"] = run.wait_for(lambda: "initial quality: " in run.host_log(), 120)
            time.sleep(12)
            before = pointer()
            size = adb("shell", "wm", "size").split()[-1].split("x")
            width, height = map(int, size)
            moved = []
            for x, y in ((0.35, 0.30), (0.65, 0.45), (0.5, 0.6)):
                adb("shell", "input", "tap", str(int(width * x)), str(int(height * y)))
                time.sleep(2)
                moved.append(pointer())
            result["pointer"] = [before, *moved]
            result["input"] = len({before, *moved}) > 1
            with open(picture, "wb") as file:
                import subprocess

                subprocess.run([ADB, "exec-out", "screencap", "-p"], stdout=file)
            time.sleep(20)
            tail = run.host_log().rpartition("initial quality: ")[2]
            result["lasted"] = "Connection closed: " not in tail and host.running()
            result["app_running"] = bool(adb("shell", "pidof", APP).strip())
        result["ok"] = all(result[key] for key in ("installed", "video", "input", "lasted", "app_running"))
    finally:
        if not result["ok"]:
            text = run.redacted("\n".join(run.host_log().splitlines()[-120:]))
            text += "\n== logcat\n" + run.redacted("\n".join(adb("logcat", "-d").splitlines()[-250:]))
            (run.RESULTS / f"android-{name}-log.txt").write_text(text, encoding="utf-8")
        run.log(json.dumps(result))
        (run.RESULTS / f"android-{name}.json").write_text(json.dumps(result, indent=2) + "\n")
        adb("shell", "am", "force-stop", APP)
        run.kill_rustdesk()
    return result["ok"]


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
