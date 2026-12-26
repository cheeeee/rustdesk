#!/usr/bin/env python3
"""Downloads from a Windows host: every pair of host and client build, with the usual delay of TCP
acknowledgements and with 10 ms. Prints seconds for E2E_PAYLOAD_MIB."""

import json
import statistics
import subprocess
import sys
import threading
import time

import run


def powershell(command):
    done = subprocess.run(["powershell", "-NoProfile", "-Command", command], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return done.stdout.decode(errors="replace").strip()


def set_delay(ms):
    for template in ("internet", "internetcustom", "datacenter", "datacentercustom", "compat"):
        run.output("netsh", "int", "tcp", "set", "supplemental", f"template={template}", f"delayedacktimeout={ms}")


def connection_setting(found):
    time.sleep(0.7)
    found.append(powershell(
        f"Get-NetTCPConnection -LocalPort {run.PORT} -State Established | Select -First 1 -Expand AppliedSetting"
    ))


def main():
    run.WORK.mkdir(exist_ok=True)
    run.RESULTS.mkdir(exist_ok=True)
    run.log(powershell("Get-NetTCPSetting | Format-Table SettingName,DelayedAckTimeoutMs,DelayedAckFrequency,CongestionProvider,AutoTuningLevelLocal -AutoSize | Out-String"))
    payload, digest = run.make_payload(run.PAYLOAD_MIB)
    rows, found = [], []
    for delay in (None, 10):
        if delay:
            set_delay(delay)
            run.log(powershell("Get-NetTCPSetting | Format-Table SettingName,DelayedAckTimeoutMs -AutoSize | Out-String"))
        for host in ("before", "after"):
            run.start_host(host)
            for number in range(1, run.ROUNDS + 1):
                for client in ("before", "after"):
                    run.start_manager(host)
                    if not found:
                        threading.Thread(target=connection_setting, args=(found,)).start()
                    result = run.transfer(client, "download", payload, digest)
                    row = {"delay": delay or "usual", "host": host, "client": client, "ok": result["ok"], "seconds": round(result.get("seconds", 0), 2)}
                    rows.append(row)
                    run.log(json.dumps(row))
                    time.sleep(1)
    run.kill_rustdesk()
    run.log(f"TCP setting of the connection: {found}")
    for delay in ("usual", 10):
        for host in ("before", "after"):
            for client in ("before", "after"):
                times = [r["seconds"] for r in rows if (r["delay"], r["host"], r["client"]) == (delay, host, client)]
                run.log(f"RESULT ack delay {delay}, host {host:6}, client {client:6}: {times} median {statistics.median(times)}")
    (run.RESULTS / "download.json").write_text(json.dumps(rows, indent=1))
    return all(row["ok"] for row in rows)


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
