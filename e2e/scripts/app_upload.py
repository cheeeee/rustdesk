#!/usr/bin/env python3
"""app_upload.py <build>: the real application uploads a file, with its window open, minimized and
open again. Prints MB/s for each. The job is put into the peer's settings, the application offers to
continue it."""

import base64
import ctypes
import json
import os
import sys
import time
from ctypes import wintypes
from pathlib import Path

import run

user32 = ctypes.windll.user32
SIZE = 6 << 30


def windows():
    """The visible windows of all RustDesk processes, but not of the connection manager."""
    pids = set()
    for line in run.output("tasklist", "/FI", "IMAGENAME eq rustdesk.exe", "/FO", "CSV", "/NH").splitlines():
        parts = [part.strip('"') for part in line.split('","')]
        if len(parts) > 1 and parts[1].isdigit():
            pids.add(int(parts[1]))
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(window, _):
        handle, pid, area = wintypes.HWND(window), wintypes.DWORD(), wintypes.RECT()
        user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        user32.GetWindowRect(handle, ctypes.byref(area))
        if pid.value in pids and user32.IsWindowVisible(handle) and area.right - area.left > 200:
            title, name = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(handle, title, 256)
            user32.GetClassNameW(handle, name, 256)
            found.append((window, f"{pid.value} {name.value}: {title.value} {area.right - area.left}x{area.bottom - area.top}"))
        return True

    user32.EnumWindows(visit, wintypes.LPARAM(0))
    return found


def to_front(shown):
    # The start menu opens by itself on this machine. Escape closes it.
    user32.keybd_event(0x1B, 0, 0, 0)
    user32.keybd_event(0x1B, 0, 2, 0)
    for window, _ in shown:
        user32.SetWindowPos(wintypes.HWND(window), wintypes.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002)


def picture(name):
    path = run.RESULTS / f"{name}.png"
    run.output("powershell", "-ExecutionPolicy", "Bypass", "-File", run.SCRIPTS / "screenshot.ps1", path)


def received(folder):
    sizes = []
    for path in folder.iterdir():
        try:
            with open(path, "rb") as file:
                sizes.append(file.seek(0, os.SEEK_END))
        except OSError:
            pass
    return max(sizes, default=0)


def rate(folder, seconds):
    before, start = received(folder), time.monotonic()
    time.sleep(seconds)
    return round((received(folder) - before) / (time.monotonic() - start) / 1e6, 1)


def main():
    build = sys.argv[1]
    for directory in (run.WORK, run.RESULTS):
        directory.mkdir(exist_ok=True)
    # The questions of the first sign-in cover the screen, and a covered window draws nothing.
    run.output("reg", "add", r"HKLM\SOFTWARE\Policies\Microsoft\Windows\OOBE", "/v", "DisablePrivacyExperience", "/t", "REG_DWORD", "/d", "1", "/f")
    for name in ("WWAHost.exe", "CloudExperienceHostBroker.exe", "UserOOBEBroker.exe"):
        run.log(run.output("taskkill", "/F", "/IM", name).strip())
    time.sleep(3)
    picture(f"{sys.argv[1]}-0-desktop")
    payload, folder = run.WORK / "big.zip", run.WORK / f"to-{build}"
    folder.mkdir()
    with open(payload, "wb") as file:
        file.truncate(SIZE)
    host = run.start_host("before")
    peers = run.config_dir() / "peers"
    peers.mkdir(exist_ok=True)
    name = "base64_" + base64.b64encode(run.ADDRESS.encode()).decode()
    job = {"id": 1, "remote": str(folder / "big.zip"), "to": str(payload), "show_hidden": True, "file_num": 0, "is_remote": False}
    (peers / f"{name}.toml").write_text(f"[info]\nusername = 'runneradmin'\nhostname = 'host'\nplatform = 'Windows'\n\n[transfer]\nwrite_jobs = []\nread_jobs = ['{json.dumps(job)}']\n")
    password = os.environ["E2E_PASSWORD"]
    app = run.Process([run.executable(build), "--file-transfer", run.ADDRESS, "--password", password])
    connected = run.wait_for(lambda: "Connection opened" in run.host_log(), 60)
    time.sleep(12)
    to_front(windows())
    time.sleep(2)
    picture(f"{build}-1-connected")
    result = {"build": build, "connected": connected, "windows": [title for _, title in windows()]}
    # The button that continues the job, on this machine's screen of 1024x768.
    user32.SetCursorPos(932, 102)
    time.sleep(0.3)
    user32.mouse_event(2, 0, 0, 0, 0)
    user32.mouse_event(4, 0, 0, 0, 0)
    result["started"] = run.wait_for(lambda: received(folder) > 0, 40)
    result["windows_after"] = [title for _, title in windows()]
    result["peer_file"] = (peers / f"{name}.toml").exists()
    picture(f"{build}-2-transfer")
    if result["started"]:
        shown = windows()
        to_front(shown)
        time.sleep(2)
        result["open"] = rate(folder, 6)
        for window, _ in shown:
            user32.ShowWindow(wintypes.HWND(window), 6)
        time.sleep(1)
        result["minimized"] = rate(folder, 12)
        picture(f"{build}-3-minimized")
        for window, _ in shown:
            user32.ShowWindow(wintypes.HWND(window), 9)
        time.sleep(1)
        result["open_again"] = rate(folder, 6)
        result["windows_then"] = [title for _, title in shown]
        picture(f"{build}-4-open-again")
    result["ok"] = result["started"]
    run.log("RESULT " + json.dumps(result))
    logs = "\n".join(run.host_log().splitlines()[-60:])
    for path in run.log_dir().rglob("*.log"):
        if path.parent.name != "server":
            logs += f"\n== {path.parent.name}\n" + "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-60:])
    (run.RESULTS / f"{build}-log.txt").write_text(run.redacted(logs), encoding="utf-8")
    (run.RESULTS / f"{build}.json").write_text(json.dumps(result, indent=1))
    del app
    run.kill_rustdesk()
    return result["ok"]


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
