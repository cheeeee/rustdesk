#!/usr/bin/env python3
"""Uploads with the real client's code, without and with the patch, to the same unpatched host.

Needs apps/ from assemble.sh and clients/<before|after>/e2e_upload.exe."""

import json
import os
import statistics
import sys

import run


# "old" is the official 1.2.3. It starts its connection manager by itself.
HOST = os.environ.get("E2E_HOST", "before")
CLIENTS = os.environ.get("E2E_CLIENTS", "before after").split()
TIMERS = os.environ.get("E2E_TIMERS", "1ms default").split()


def save_logs(name):
    text = "== host\n" + "\n".join(run.host_log().splitlines()[-80:])
    for path in run.log_dir().rglob("*.log"):
        if path.parent.name != "server":
            tail = path.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
            text += f"\n== {path.parent.name}\n" + "\n".join(tail)
    (run.RESULTS / f"log-{name}.txt").write_text(run.redacted(text), encoding="utf-8")


def main():
    run.WORK.mkdir(exist_ok=True)
    run.RESULTS.mkdir(exist_ok=True)
    payload, digest = run.make_payload(run.PAYLOAD_MIB)
    target = run.WORK / "received.zip"
    results = []
    for number in range(1, run.ROUNDS + 1):
        for timer in TIMERS:
            for build in CLIENTS:
                target.unlink(missing_ok=True)
                host = run.start_host(HOST)
                if HOST != "old":
                    run.start_manager(HOST)
                out = run.WORK / "seconds.txt"
                out.unlink(missing_ok=True)
                program = run.ROOT / "clients" / build / f"e2e_upload{run.EXE}"
                result = {"round": number, "timer": timer, "client": build, "ok": False}
                before = host.cpu_ms()
                client = run.Process([program, run.ADDRESS, payload, target, timer, out])
                result["exit"] = client.popen.wait(400)
                if out.exists():
                    result["seconds"] = float(out.read_text())
                    result["client_cpu_ms"] = round(client.cpu_ms())
                    result["host_cpu_ms"] = round(host.cpu_ms() - before)
                    result["ok"] = run.sha256(target) == digest
                run.log(json.dumps(result))
                results.append(result)
                if not result["ok"]:
                    save_logs(f"{number}-{timer}-{build}")
    run.kill_rustdesk()
    lines = [f"Upload of {run.PAYLOAD_MIB} MiB by the real client's code, {run.ROUNDS} rounds, seconds:", ""]
    lines += ["| Timer | " + " | ".join(CLIENTS) + " |", "|---" * (len(CLIENTS) + 1) + "|"]
    for timer in TIMERS:
        cells = []
        for build in CLIENTS:
            times = [r["seconds"] for r in results if r["timer"] == timer and r["client"] == build and r["ok"]]
            cells.append(f"{', '.join(f'{t:.1f}' for t in times)} (**{statistics.median(times):.1f}**)" if times else "failed")
        lines.append(f"| {timer} | {' | '.join(cells)} |")
    text = "\n".join(lines) + "\n"
    run.log(text)
    (run.RESULTS / "upload.md").write_text(text)
    (run.RESULTS / "upload.json").write_text(json.dumps(results, indent=2) + "\n")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
        file.write(text)
    return all(result["ok"] for result in results)


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
