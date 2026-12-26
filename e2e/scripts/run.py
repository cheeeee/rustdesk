#!/usr/bin/env python3
"""End-to-end test of RustDesk builds on one machine. Usage: run.py <phase>

bench       before and after, alternating: a file down and up, with checksums and CPU times
session     before and after: a desktop session with input, clipboard and video
old-host    the official 1.2.3 as the host, the patched client
old-client  the official 1.2.3 application connected to the patched host, with a screenshot
relay       Linux: the patched application to the patched host through hbbs and hbbr, encrypted
report      the results of all phases as Markdown

Expects apps/ from assemble.sh, libs/ from the build job and E2E_PASSWORD. It wipes RustDesk's
settings and kills its processes, so it runs only on a throwaway runner.
"""

import contextlib
import ctypes
import functools
import hashlib
import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import time
from pathlib import Path

OS = {"linux": "linux", "win32": "windows", "darwin": "macos"}[sys.platform]
EXE = ".exe" if OS == "windows" else ""
ROOT = Path.cwd()
SCRIPTS = Path(__file__).resolve().parent
WORK = ROOT / "work"
RESULTS = ROOT / "results"
PORT = 21118
ADDRESS = f"127.0.0.1:{PORT}"
ROUNDS = int(os.environ.get("E2E_ROUNDS", "3"))
PAYLOAD_MIB = int(os.environ.get("E2E_PAYLOAD_MIB", "1024"))
COMPAT_MIB = int(os.environ.get("E2E_COMPAT_MIB", "256"))
VERSIONS = {"before": "1.5.5", "after": "1.5.5", "old": "1.2.3"}
# Made up, so that the machine never gets a real ID and none can show up in a log or a picture.
HOST_ID = "100000001"
OLD_CLIENT_ID = "100000002"
# hbbs and hbbr take what comes from a loopback address for commands of an administrator.
RELAY_IP = "10.99.0.1"
PHASES = ("bench", "session", "old-host", "old-client", "relay")


class Failure(Exception):
    pass


def log(text):
    print(text, flush=True)


def wait_for(condition, seconds, interval=0.5):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(interval)
    return True


# Processes


class Process:
    """A process started here: its CPU time can still be read after it has exited."""

    def __init__(self, args, env=None):
        self.popen = subprocess.Popen(
            [str(arg) for arg in args],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=OS != "windows",
        )
        self.usage = None

    def running(self):
        if OS == "windows":
            return self.popen.poll() is None
        if self.usage is None:
            pid, status, usage = os.wait4(self.popen.pid, os.WNOHANG)
            if pid:
                self.usage = usage
                self.popen.returncode = os.waitstatus_to_exitcode(status)
        return self.usage is None

    def cpu_ms(self, children=False):
        """User and system time. `children` adds those that were waited for, as `wait4` does."""
        if OS == "windows":
            return windows_cpu_ms(self.popen._handle)
        if self.running():
            try:
                if OS == "linux":
                    stat = Path(f"/proc/{self.popen.pid}/stat").read_text()
                    fields = stat.rpartition(")")[2].split()[11 : 15 if children else 13]
                    return sum(map(int, fields)) * 1000 / os.sysconf("SC_CLK_TCK")
                text = output("ps", "-o", "time=", "-p", self.popen.pid).strip()
                parts = [float(part) for part in text.split(":")]
                return sum(part * 60**i for i, part in enumerate(reversed(parts))) * 1000
            except (OSError, ValueError, IndexError):
                # It exited in between.
                if self.running():
                    raise
        return (self.usage.ru_utime + self.usage.ru_stime) * 1000

    def settle(self, seconds):
        """Waits until the work of starting up is over: two seconds in a row almost idle."""
        deadline = time.monotonic() + seconds
        quiet, last = 0, self.cpu_ms()
        while quiet < 2 and time.monotonic() < deadline:
            time.sleep(1)
            now = self.cpu_ms()
            quiet = quiet + 1 if now - last < 50 else 0
            last = now
        return quiet >= 2


def windows_cpu_ms(handle):
    """From the cycle counter: GetProcessTimes counts whole timer ticks and misses short bursts."""
    from ctypes import wintypes

    cycles = ctypes.c_ulonglong()
    if not ctypes.windll.kernel32.QueryProcessCycleTime(
        wintypes.HANDLE(int(handle)), ctypes.byref(cycles)
    ):
        raise ctypes.WinError()
    return cycles.value / windows_cycles_per_ms()


@functools.lru_cache(maxsize=None)
def windows_cycles_per_ms():
    from ctypes import wintypes

    def cycles():
        value = ctypes.c_ulonglong()
        # -2 stands for the calling thread.
        ctypes.windll.kernel32.QueryThreadCycleTime(wintypes.HANDLE(-2), ctypes.byref(value))
        return value.value

    best = 0
    for _ in range(5):
        start, before = time.perf_counter(), cycles()
        while time.perf_counter() - start < 0.1:
            pass
        best = max(best, (cycles() - before) / ((time.perf_counter() - start) * 1000))
    return best


def output(*args):
    done = subprocess.run([str(arg) for arg in args], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return done.stdout.decode(errors="replace")


def kill_rustdesk():
    if OS == "windows":
        output("taskkill", "/F", "/T", "/IM", "rustdesk.exe")
    else:
        pattern = "/apps/(before|after|old)/"
        output("pkill", "-TERM", "-f", pattern)
        if not wait_for(lambda: not output("pgrep", "-f", pattern), 5):
            output("pkill", "-KILL", "-f", pattern)
    if not wait_for(lambda: not listening(), 20):
        raise Failure(f"something still listens on port {PORT}")


def listening():
    # Without connecting: the host would treat that as a peer.
    if OS == "linux":
        lines = []
        for name in ("tcp", "tcp6"):
            lines += Path(f"/proc/net/{name}").read_text().splitlines()[1:]
        sockets = (line.split() for line in lines)
        return any(s[3] == "0A" and s[1].endswith(f":{PORT:04X}") for s in sockets)
    table = output("netstat", "-an")
    return re.search(rf"[.:]{PORT}\s.*LISTEN", table) is not None


# The host


def executable(build):
    if OS == "macos":
        return ROOT / "apps" / build / "RustDesk.app/Contents/MacOS/RustDesk"
    return ROOT / "apps" / build / f"rustdesk{EXE}"


def config_dir(home=None):
    if OS == "windows":
        return Path(os.environ["APPDATA"]) / "RustDesk/config"
    if OS == "macos":
        return Path.home() / "Library/Preferences/com.carriez.RustDesk"
    if home:
        return home / ".config/rustdesk"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "rustdesk"


def log_dir():
    if OS == "windows":
        return Path(os.environ["APPDATA"]) / "RustDesk/log"
    if OS == "macos":
        return Path.home() / "Library/Logs/RustDesk"
    return Path.home() / ".local/share/logs/RustDesk"


def host_log():
    files = sorted((log_dir() / "server").glob("*.log"), key=lambda path: path.stat().st_mtime)
    return "".join(path.read_text(encoding="utf-8", errors="replace") for path in files)


def removed(directory):
    shutil.rmtree(directory, ignore_errors=True)
    return not directory.exists()


def write_host_config():
    for directory in (config_dir(), log_dir()):
        # Windows may hold files of a killed process a little longer. An old log must not stay: the
        # phases look for messages in it.
        if not wait_for(lambda: removed(directory), 20):
            raise Failure(f"cannot remove the old directory '{directory.name}'")
    config_dir().mkdir(parents=True)
    (config_dir() / "RustDesk.toml").write_text(
        f"id = '{HOST_ID}'\npassword = '{os.environ['E2E_PASSWORD']}'\n"
    )
    (config_dir() / "RustDesk2.toml").write_text(
        "[options]\ndirect-server = 'Y'\ncustom-rendezvous-server = '127.0.0.1'\n"
    )


def write_old_client_config(directory):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "RustDesk.toml").write_text(f"id = '{OLD_CLIENT_ID}'\n")
    (directory / "RustDesk2.toml").write_text(
        "[options]\ncustom-rendezvous-server = '127.0.0.1'\n"
    )


def start_host(build):
    kill_rustdesk()
    write_host_config()
    host = Process([executable(build), "--server"])
    if not wait_for(lambda: listening() or not host.running(), 90) or not host.running():
        raise Failure(f"the host '{build}' does not listen on port {PORT}")
    if not host.settle(60):
        log(f"::warning::the host '{build}' is still busy a minute after its start")
    return host


def manager_ready():
    if OS == "windows":
        return any(name.lower() == "rustdesk\\query_cm" for name in os.listdir("\\\\.\\pipe\\"))
    return manager_socket().is_socket()


def manager_socket():
    return Path(f"/tmp/RustDesk-{os.getuid()}/ipc_cm")


def start_manager(build):
    """The host starts its connection manager for a connection if none runs. Starting it before
    keeps the start of its user interface out of the measurement."""
    if OS != "windows":
        manager_socket().unlink(missing_ok=True)
    manager = Process([executable(build), "--cm"])
    if not wait_for(manager_ready, 60, interval=0.1):
        raise Failure(f"the connection manager '{build}' does not start")
    # Without a connection it closes itself after six seconds.
    time.sleep(2)
    return manager


# Test runs


def client_args(build, mode, remote, local, out):
    args = [ROOT / "libs" / build / f"e2e-client{EXE}", "--addr", ADDRESS, "--mode", mode]
    if remote:
        args += ["--remote", remote, "--local", local]
    return [str(arg) for arg in args + ["--out", out]]


def run_client(build, mode, remote=None, local=None, timeout=900, meanwhile=lambda: None):
    out = WORK / "client.json"
    out.unlink(missing_ok=True)
    # Its last lines say what it received; the JSON it prints as well goes to `out`.
    client = subprocess.Popen(
        client_args(build, mode, remote, local, out), stdout=subprocess.DEVNULL
    )
    deadline = time.monotonic() + timeout
    while client.poll() is None:
        if time.monotonic() > deadline:
            client.kill()
            client.wait()
            return {"ok": False, "error": f"the client ran longer than {timeout} s"}
        meanwhile()
        time.sleep(0.2)
    try:
        return json.loads(out.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"ok": False, "error": f"the client exited with {client.returncode}"}


def measured(host, manager, run):
    """`run()` and the CPU time that it cost the host's two processes."""
    started = host_log().count("Start cm")
    counters = macos_counters(host.popen.pid) if OS == "macos" else None
    server_ms, manager_ms = host.cpu_ms(), manager.cpu_ms(children=True)
    result = run()
    if counters:
        now = macos_counters(host.popen.pid)
        result["server_counters"] = now and {key: now[key] - counters[key] for key in now}
    # The connection manager ends with its last connection.
    if not wait_for(lambda: not manager.running(), 15):
        log("::warning::the connection manager is still running after the connection")
    time.sleep(1)
    result["server_cpu_ms"] = round(host.cpu_ms() - server_ms)
    result["manager_cpu_ms"] = round(manager.cpu_ms(children=True) - manager_ms)
    if host_log().count("Start cm") > started:
        log("::warning::the host started a connection manager of its own, which was not measured")
        result["manager_cpu_ms"] = None
    if not host.running():
        fail_result(result, "the host exited")
    return result


def fail_result(result, error):
    result["ok"] = False
    result["error"] = "; ".join(filter(None, [result.get("error"), error]))


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        while chunk := file.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def make_payload(mib):
    # RustDesk does not try to compress a .zip.
    path = WORK / "payload.zip"
    with open(path, "wb") as file:
        for _ in range(mib):
            file.write(os.urandom(1 << 20))
    return path, sha256(path)


def transfer(client_build, mode, payload, expected_sha256):
    target = WORK / "received.zip"
    target.unlink(missing_ok=True)
    remote, local = (payload, target) if mode == "download" else (target, payload)
    result = run_client(client_build, mode, remote, local)
    result["sha256_ok"] = target.exists() and sha256(target) == expected_sha256
    if result["ok"] and not result["sha256_ok"]:
        fail_result(result, "SHA-256 mismatch")
    target.unlink(missing_ok=True)
    return result


def check_version(result, build):
    result.pop("sha256_local", None)
    if result["ok"] and result.get("peer_version") != VERSIONS[build]:
        fail_result(result, f"the host is version {result.get('peer_version')}")
    log(json.dumps(result))
    return result


def macos_counters(pid):
    """Instructions, cycles and wakeups of a process, as far as the machine reports them."""
    buffer = (ctypes.c_uint64 * 64)()
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    if libproc.proc_pid_rusage(pid, 4, ctypes.byref(buffer)):
        return None
    # rusage_info_v4: a 16-byte UUID, then 64-bit fields.
    return {"wakeups": buffer[4] + buffer[5], "instructions": buffer[31], "cycles": buffer[32]}


def bench():
    # Optionally keeps two cores busy, so that the processor does not lower its clock.
    busy = [subprocess.Popen([sys.executable, "-c", "while True: pass"]) for _ in range(int(os.environ.get("E2E_BUSY", "0")))]
    try:
        yield from bench_runs()
    finally:
        for process in busy:
            process.kill()


def bench_runs():
    payload, digest = make_payload(PAYLOAD_MIB)
    for number in range(1, ROUNDS + 1):
        for build in ("before", "after"):
            host = start_host(build)
            for mode in ("download", "upload"):
                manager = start_manager(build)
                result = measured(
                    host, manager, lambda: transfer(build, mode, payload, digest)
                )
                yield check_version({"round": number, "build": build, "mode": mode} | result, build)


@contextlib.contextmanager
def moving_picture():
    if OS == "linux":
        args = ["xterm", "-geometry", "80x20+600+300", "-e"]
        args += ["sh", "-c", "while :; do date +%s.%N; sleep 0.04; done"]
    else:
        browser = {
            "windows": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            "macos": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        }[OS]
        args = [browser, f"--user-data-dir={WORK / 'browser'}", "--no-first-run"]
        args += ["--no-default-browser-check", "--use-mock-keychain", "--window-size=600,400"]
        args += [f"--app={(SCRIPTS / 'animation.html').as_uri()}"]
    process = Process(args)
    time.sleep(5)
    try:
        yield
    finally:
        if process.running():
            process.popen.terminate()


class LinuxObserver:
    """Whether the client's input arrived in the X server, as far as it can be seen there."""

    def __init__(self):
        self.path = WORK / "xinput.txt"
        self.file = open(self.path, "wb")
        self.xinput = subprocess.Popen(
            ["stdbuf", "-oL", "xinput", "test-xi2", "--root"], stdout=self.file
        )
        width, height = output("xdotool", "getdisplaygeometry").split()
        self.goal = f"x:{int(width) // 4} y:{int(height) // 4} "
        self.seen = {"pointer": False, "clipboard": False, "keys": False}
        time.sleep(1)

    def look(self):
        if not self.seen["pointer"]:
            self.seen["pointer"] = self.goal in output("xdotool", "getmouselocation")
        if not self.seen["clipboard"]:
            text = output("timeout", "1", "xclip", "-o", "-selection", "clipboard")
            self.seen["clipboard"] = text == "rustdesk-e2e-clipboard"

    def finish(self):
        self.look()
        self.xinput.terminate()
        self.xinput.wait()
        self.file.close()
        # 11 letters and Return.
        self.seen["keys"] = self.path.read_text(errors="replace").count("(RawKeyPress)") >= 12
        return self.seen


def session():
    for build in ("before", "after"):
        host = start_host(build)
        with moving_picture():
            manager = start_manager(build)
            observer = LinuxObserver() if OS == "linux" else None
            look = observer.look if observer else lambda: None
            result = measured(
                host, manager, lambda: run_client(build, "session", timeout=150, meanwhile=look)
            )
        result = {"build": build, "mode": "session"} | result
        if observer:
            result["seen_on_host"] = observer.finish()
            if not all(result["seen_on_host"].values()):
                log("::warning::not all of the input was seen on the host's display")
        yield check_version(result, build)


def old_host():
    payload, digest = make_payload(COMPAT_MIB)
    start_host("old")
    for mode in ("download", "upload"):
        result = transfer("after", mode, payload, digest)
        yield check_version({"build": "old", "mode": mode} | result, "old")
        time.sleep(5)


def raise_session_window():
    """Puts the 1.2.3 application's session window on top. Returns whether there is one."""
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(window, _):
        title = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(wintypes.HWND(window), title, len(title))
        if "Remote Desktop" in title.value and user32.IsWindowVisible(wintypes.HWND(window)):
            found.append(window)
        return True

    user32.EnumWindows(visit, wintypes.LPARAM(0))
    topmost, no_size_no_move = wintypes.HWND(-1), 0x0001 | 0x0002
    for window in found:
        user32.SetWindowPos(wintypes.HWND(window), topmost, 0, 0, 0, 0, no_size_no_move)
    return bool(found)


def screenshot(path):
    """Returns whether the 1.2.3 application's session window is there and, on Linux, whether it
    shows more than an empty area."""
    if OS == "windows":
        found = raise_session_window()
        time.sleep(1)
        output("powershell", "-ExecutionPolicy", "Bypass", "-File", SCRIPTS / "screenshot.ps1", path)
        return found and path.exists()
    display = os.environ["E2E_OLD_APP_DISPLAY"]
    find = ["env", f"DISPLAY={display}", "xdotool", "search", "--onlyvisible", "--name"]
    windows = output(*find, "Remote Desktop").split()
    output("import", "-display", display, "-window", windows[0] if windows else "root", path)
    if not windows or not path.exists():
        return False
    colors = output("identify", "-format", "%k", path).strip()
    log(f"the session window has {colors} colors")
    return colors.isdigit() and int(colors) > 16


def old_client():
    host = start_host("after")
    args = [executable("old"), "--connect", ADDRESS, "--password", os.environ["E2E_PASSWORD"]]
    env = dict(os.environ)
    if OS == "linux":
        # Its own settings, display and session bus: it is the other computer.
        home = WORK / "old-home"
        write_old_client_config(config_dir(home))
        env |= {"HOME": str(home), "DISPLAY": env["E2E_OLD_APP_DISPLAY"]}
        env |= {"XDG_CONFIG_HOME": f"{home}/.config", "XDG_DATA_HOME": f"{home}/.local/share"}
        args = ["dbus-run-session", "--"] + args
    else:
        # Windows gives both the same settings. The host has read its own by now.
        write_old_client_config(config_dir())
    with moving_picture():
        app = Process(args, env)
        # The host logs this for each new video stream, so only after the login.
        streaming = wait_for(lambda: "initial quality: " in host_log(), 120)
        time.sleep(10)
        shown = screenshot(RESULTS / f"{OS}-1.2.3-connected-to-patched-host.png")
    after_start = host_log().rpartition("initial quality: ")[2]
    result = {"build": "after", "mode": "old-client", "ok": True}
    if not streaming:
        fail_result(result, "the host never sent video to the 1.2.3 application")
    elif "Connection closed: " in after_start or not host.running():
        fail_result(result, "the session did not last")
    elif not shown:
        fail_result(result, "no session window, or no picture of it")
    if OS == "linux" and not app.running():
        fail_result(result, "the 1.2.3 application exited")
    log(json.dumps(result))
    yield result


def relay():
    """The official server on this machine. The host is reachable only by its ID, "/r" makes the
    application ask for the relay, and the server's key turns the encryption on."""
    kill_rustdesk()
    data = WORK / "server"
    data.mkdir()
    logs = {name: data / f"{name}.log" for name in ("hbbs", "hbbr")}
    servers = {}
    try:
        # hbbs first: it creates the key that both use.
        for name, args in (("hbbs", ["-r", RELAY_IP, "-k", "_"]), ("hbbr", ["-k", "_"])):
            with open(logs[name], "wb") as file:
                servers[name] = subprocess.Popen(
                    [str(ROOT / "apps/server" / name), *args],
                    cwd=data,
                    stdin=subprocess.DEVNULL,
                    stdout=file,
                    stderr=subprocess.STDOUT,
                )
            if not wait_for(lambda: "Listening on websocket" in logs[name].read_text(), 20):
                raise Failure(f"{name} does not start")
        key = (data / "id_ed25519.pub").read_text().strip()
        options = f"[options]\ncustom-rendezvous-server = '{RELAY_IP}'\nkey = '{key}'\n"

        write_host_config()
        # Without the direct port, which hbbs needs for itself.
        (config_dir() / "RustDesk2.toml").write_text(options)
        host = Process([executable("after"), "--server"])
        settings = config_dir() / "RustDesk.toml"
        if not wait_for(lambda: "key_confirmed = true" in settings.read_text(), 90):
            raise Failure("the host did not register at hbbs")

        # Another user is another computer: own settings, own IPC, own display.
        viewer_config = "/home/viewer/.config/rustdesk"
        output("sudo", "-u", "viewer", "mkdir", "-p", "-m", "700", viewer_config, "/home/viewer/run")
        for name, text in (
            ("RustDesk.toml", f"id = '{OLD_CLIENT_ID}'\n"),
            ("RustDesk2.toml", options),
        ):
            subprocess.run(
                ["sudo", "-u", "viewer", "tee", f"{viewer_config}/{name}"],
                input=text.encode(),
                stdout=subprocess.DEVNULL,
                check=True,
            )
        display = os.environ["E2E_OLD_APP_DISPLAY"]
        env = ["env", "HOME=/home/viewer", f"DISPLAY={display}", "NO_AT_BRIDGE=1"]
        env += ["XDG_SESSION_TYPE=x11", "RUSTDESK_FORCED_DISPLAY_SERVER=x11"]
        # The runner image sets these for every user, to the first one's directories.
        env += ["XDG_CONFIG_HOME=/home/viewer/.config", "XDG_DATA_HOME=/home/viewer/.local/share"]
        env += ["XDG_CACHE_HOME=/home/viewer/.cache", "XDG_RUNTIME_DIR=/home/viewer/run"]
        app = ["dbus-run-session", "--", executable("after"), "--connect", f"{HOST_ID}/r"]
        app += ["--password", os.environ["E2E_PASSWORD"]]
        with moving_picture():
            viewer = Process(["sudo", "-u", "viewer", *env, *app])
            streaming = wait_for(lambda: "initial quality: " in host_log(), 120)
            time.sleep(10)
            shown = screenshot(RESULTS / f"{OS}-relay-session.png")
        paired = "got paired" in logs["hbbr"].read_text()
        result = {"build": "after", "mode": "relay", "ok": True, "paired_at_relay": paired}
        result["relay_raw"] = "Both are raw" in logs["hbbr"].read_text()
        if not streaming:
            fail_result(result, "the host never sent video")
        elif "Connection closed: " in host_log().rpartition("initial quality: ")[2]:
            fail_result(result, "the session did not last")
        elif not host.running() or not viewer.running():
            fail_result(result, "the host or the application exited")
        elif not shown:
            fail_result(result, "no session window, or no picture of it")
        if not paired:
            fail_result(result, "the connection did not go through hbbr")
        if not result["ok"]:
            text = "\n".join(path.read_text()[-4000:] for path in logs.values())
            find = ["sudo", "find", "/home/viewer/.local/share/logs", "-name", "*.log"]
            text += "\n== application\n" + output(*find, "-exec", "tail", "-n", "80", "{}", "+")
            (RESULTS / f"{OS}-relay-server-log.txt").write_text(redacted(text), encoding="utf-8")
        log(json.dumps(result))
        yield result
    finally:
        output("sudo", "pkill", "-KILL", "-u", "viewer")
        for server in servers.values():
            server.kill()
            server.wait()


def redacted(text):
    text = text.replace(os.environ["E2E_PASSWORD"], "<password>")
    text = re.sub(r"[A-Za-z0-9+/=_-]{24,}", "<long>", text)
    text = re.sub(r"\b\d{9,10}\b", "<id>", text)
    return re.sub(r"\b(?!127\.|0\.0\.)\d{1,3}(\.\d{1,3}){3}\b", "<ip>", text)


def run_phase(phase):
    for directory in (WORK, RESULTS):
        directory.mkdir(exist_ok=True)
    generator = {"bench": bench, "session": session, "old-host": old_host, "old-client": old_client}
    generator["relay"] = relay
    results, error = [], None
    try:
        for result in generator[phase]():
            results.append(result)
    except Exception as err:  # Whatever went wrong belongs into the results.
        error = f"{type(err).__name__}: {err}"
    ok = error is None and bool(results) and all(result["ok"] for result in results)
    report = {"system": OS, "phase": phase, "ok": ok, "error": error, "runs": results}
    (RESULTS / f"{OS}-{phase}.json").write_text(json.dumps(report, indent=2) + "\n")
    if not ok:
        for problem in filter(None, [error] + [result.get("error") for result in results]):
            log(f"::error::{phase}: {problem}")
        with contextlib.suppress(OSError):
            tail = "\n".join(host_log().splitlines()[-200:])
            (RESULTS / f"{OS}-{phase}-host-log.txt").write_text(redacted(tail), encoding="utf-8")
    with contextlib.suppress(Failure):
        kill_rustdesk()
    shutil.rmtree(WORK, ignore_errors=True)
    return ok


# The report


def time_table(runs):
    yield "| Transfer | Before, s (median) | After, s (median) | Change |"
    yield "|---|---|---|---|"
    for mode in ("download", "upload"):
        cells, medians = [], []
        for build in ("before", "after"):
            numbers = [
                run["seconds"] for run in runs if (run["mode"], run["build"]) == (mode, build) and run["ok"]
            ]
            if not numbers:
                break
            medians.append(statistics.median(numbers))
            cells.append(f"{', '.join(f'{n:.1f}' for n in numbers)} (**{medians[-1]:.1f}**)")
        else:
            yield f"| {mode} | {cells[0]} | {cells[1]} | {(medians[1] / medians[0] - 1) * 100:+.0f} % |"


def cpu_table(runs):
    yield "| Transfer | Process | Before, ms (median) | After, ms (median) | Change |"
    yield "|---|---|---|---|---|"
    names = {"server_cpu_ms": "host: server", "manager_cpu_ms": "host: connection manager"}
    names["client_cpu_ms"] = "test client"
    for mode in ("download", "upload"):
        for key, name in names.items():
            values = {
                build: [
                    run[key]
                    for run in runs
                    if (run["mode"], run["build"]) == (mode, build)
                    and run["ok"]
                    and run[key] is not None
                ]
                for build in ("before", "after")
            }
            if not all(values.values()):
                continue
            cells, medians = [], []
            for numbers in values.values():
                medians.append(statistics.median(numbers))
                cells.append(f"{', '.join(map(str, numbers))} (**{medians[-1]:.0f}**)")
            change = f"{(medians[1] / medians[0] - 1) * 100:+.0f} %" if medians[0] else ""
            yield f"| {mode} | {name} | {cells[0]} | {cells[1]} | {change} |"


def describe(result):
    if not result["ok"]:
        return f"FAILED: {result['error']}"
    if result["mode"] == "session":
        text = f"{result['frames']} video frames, {result['bytes']} bytes received, input read"
        seen = result.get("seen_on_host")
        if seen:
            text += ", seen on the display: " + ", ".join(
                f"{name} {'yes' if value else 'no'}" for name, value in seen.items()
            )
        return text
    if result["mode"] == "old-client":
        return "video streamed, see the screenshot"
    if result["mode"] == "relay":
        return "video streamed through hbbr 1.1.16, encrypted, see the screenshot"
    return f"{result['bytes'] / 2**20:.0f} MiB in {result['seconds']:.1f} s, SHA-256 equal"


def report():
    peers = {
        "bench": "{build} host, {build} client",
        "session": "{build} host, {build} client",
        "old-host": "official 1.2.3 host, patched client",
        "old-client": "patched host, official 1.2.3 application",
        "relay": "patched host, patched application",
    }
    phases = {"linux": PHASES, "windows": PHASES[:4], "macos": PHASES[:2]}[OS]
    image = f"{os.environ.get('ImageOS', '?')} {os.environ.get('ImageVersion', '?')}"
    lines = [f"## {OS}: BytesCodec::encode without and with the patch", ""]
    lines += [f"Runner image {image}, commit {os.environ.get('GITHUB_SHA', '?')}.", ""]
    lines += ["Official nightly package of master 8fb3cfc84, only its library rebuilt; direct TCP.", ""]
    rows, ok = [], True
    for phase in phases:
        path = RESULTS / f"{OS}-{phase}.json"
        if not path.exists():
            rows.append(f"| {phase} | | FAILED: did not run |")
            ok = False
            continue
        data = json.loads(path.read_text())
        ok = ok and data["ok"]
        if phase == "bench":
            lines += [f"CPU time for {PAYLOAD_MIB} MiB, {ROUNDS} rounds, alternating:", ""]
            lines += [*cpu_table(data["runs"]), ""]
            lines += ["Time from the first to the last block:", "", *time_table(data["runs"]), ""]
        for run in data["runs"]:
            name = run["mode"] + (f", round {run['round']}" if "round" in run else "")
            rows.append(f"| {name} | {peers[phase].format(**run)} | {describe(run)} |")
        if data["error"]:
            rows.append(f"| {phase} | | FAILED: {data['error']} |")
    lines += ["| Test | Peers | Result |", "|---|---|---|", *rows, ""]
    lines += ["<details><summary>Build</summary>", "", "```"]
    with contextlib.suppress(OSError):
        lines += (ROOT / "libs/build-info.txt").read_text().splitlines()
    lines += ["```", "", "</details>", ""]
    text = "\n".join(lines)
    (RESULTS / f"{OS}-summary.md").write_text(text, encoding="utf-8")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
        file.write(text)
    log(text)
    return ok


def main():
    if os.environ.get("GITHUB_ACTIONS") != "true":
        sys.exit("refusing to run outside GitHub Actions: this wipes RustDesk's settings")
    if sys.argv[1:] == ["report"]:
        RESULTS.mkdir(exist_ok=True)
        return report()
    if len(sys.argv) != 2 or sys.argv[1] not in PHASES:
        sys.exit(__doc__)
    if OS != "windows":
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    return run_phase(sys.argv[1])


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
