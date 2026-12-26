#!/usr/bin/env python3
"""android_upload.py <name> <apk>: a person's way through the Android application's file manager: choose a
file on the device, paste it on the Linux host. Prints the time and compares the checksum."""
import json
import re
import sys
import time
from pathlib import Path

import android
import run
from android import APP, FILES, adb, shell


def nodes():
    for _ in range(5):
        shell("uiautomator dump /sdcard/tree.xml")
        text = shell("cat /sdcard/tree.xml")
        if "<node" in text:
            break
        time.sleep(1)
    found = []
    for node in re.findall(r"<node [^>]*>", text):
        label = " ".join(re.findall(r'(?:text|content-desc)="([^"]*)"', node)).strip()
        box = re.search(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', node)
        if box:
            found.append((label.replace("&#10;", "\n"), *map(int, box.groups())))
    return found


def find(text, seconds=20):
    deadline = time.monotonic() + seconds
    while True:
        seen = nodes()
        for label, left, top, right, bottom in seen:
            if label.lower().startswith(text.lower()):
                return left, top, right, bottom
        if time.monotonic() > deadline:
            raise run.Failure(f"'{text}' is not on the screen, only {[n for n in seen if n[0]][:40]}")
        time.sleep(1)


def tap_on(text):
    left, top, right, bottom = find(text)
    android.tap((left + right) // 2, (top + bottom) // 2)
    time.sleep(1.5)
    return left, top, right, bottom


def main():
    name, apk = sys.argv[1:3]
    for directory in (run.WORK, run.RESULTS):
        directory.mkdir(exist_ok=True)
    adb("root")
    adb("wait-for-device")
    adb("uninstall", APP)
    if "Success" not in adb("install", "-g", apk):
        sys.exit("the package was not installed")
    payload, digest = run.make_payload(android.MIB)
    shell(f"mkdir -p {FILES}")
    adb("push", payload, f"{FILES}/payload.zip")
    android.own(FILES)
    target = Path.home() / "payload.zip"
    partial = Path.home() / "payload.zip.download"
    result = {"build": name, "mode": "upload from the application", "ok": False}
    times = []
    run.start_host("before")
    width = int(shell("wm size").split()[-1].split("x")[0])
    try:
        import os

        link = f"rustdesk://file-transfer/10.0.2.2:{run.PORT}?password={os.environ['E2E_PASSWORD']}"
        for number in range(1, android.ROUNDS + 1):
            for path in (target, partial):
                path.unlink(missing_ok=True)
            shell(f"am force-stop {APP}")
            shell(f"am start -W -a android.intent.action.VIEW -d '{link}' {APP}")
            _, top, _, bottom = find("payload.zip", 60)
            android.screenshot(f"upload-{name}-1")
            android.tap(int(width * 0.93), (top + bottom) // 2)
            time.sleep(1.5)
            tap_on("Multi select")
            tap_on("payload.zip")
            tap_on("Remote")
            _, top, _, bottom = find("Paste here?")
            android.screenshot(f"upload-{name}-2")
            android.tap(int(width * 0.818), (top + bottom) // 2)
            if not run.wait_for(lambda: partial.exists() or target.exists(), 20, 0.02):
                raise run.Failure("nothing arrived on the host")
            start = time.monotonic()
            if not run.wait_for(target.exists, 120, 0.02):
                raise run.Failure("the file did not arrive completely")
            times.append(round(time.monotonic() - start, 2))
            if run.sha256(target) != digest:
                raise run.Failure("SHA-256 mismatch")
            time.sleep(1)
            android.screenshot(f"upload-{name}-3")
        result["ok"] = True
    except run.Failure as error:
        result["error"] = str(error)
        android.screenshot(f"upload-{name}-failed")
        android.save_log(f"upload-{name}", run.host_log())
    result["seconds"] = times
    run.log("RESULT " + json.dumps(result))
    (run.RESULTS / f"upload-{name}.json").write_text(json.dumps(result, indent=1))
    target.unlink(missing_ok=True)
    shell(f"am force-stop {APP}")
    run.kill_rustdesk()
    return result["ok"]


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
