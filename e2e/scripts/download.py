#!/usr/bin/env python3
"""Downloads from a Windows host without and with the patch: seconds and TCP segments, with the large
MTU of the loopback interface and with a normal one."""

import json
import subprocess
import sys

import run


def powershell(command):
    done = subprocess.run(["powershell", "-NoProfile", "-Command", command], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return done.stdout.decode(errors="replace").strip()


def counters():
    text = run.output("netstat", "-s", "-p", "tcp")
    names = {"Segments Sent": "sent", "Segments Received": "received", "Segments Retransmitted": "again"}
    found = {}
    for line in text.splitlines():
        name, _, value = line.partition("=")
        if name.strip() in names:
            found[names[name.strip()]] = int(value)
    return found


def main():
    run.WORK.mkdir(exist_ok=True)
    run.RESULTS.mkdir(exist_ok=True)
    payload, digest = run.make_payload(run.PAYLOAD_MIB)
    rows = []
    for mtu in ("large", "normal"):
        if mtu == "normal":
            run.log(run.output("netsh", "int", "ipv4", "set", "global", "loopbacklargemtu=disable").strip())
        run.log(run.output("netsh", "int", "ipv4", "show", "global"))
        for host in ("before", "after"):
            run.start_host(host)
            for number in range(1, run.ROUNDS + 1):
                run.start_manager(host)
                before = counters()
                result = run.transfer("after", "download", payload, digest)
                after = counters()
                row = {"mtu": mtu, "host": host, "ok": result["ok"], "seconds": round(result.get("seconds", 0), 2)}
                row |= {name: after[name] - before[name] for name in after}
                rows.append(row)
                run.log("RESULT " + json.dumps(row))
    run.kill_rustdesk()
    (run.RESULTS / "download.json").write_text(json.dumps(rows, indent=1))
    return all(row["ok"] for row in rows)


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
