#!/usr/bin/env python3
"""Linux: the real client's code uploads over a slow link and gets cancelled. Prints the time of a whole
upload, and for a cancelled one how long the file kept growing on the host and by how much."""

import json
import os
import statistics
import subprocess
import sys

import run

CLIENTS = os.environ["E2E_CLIENTS"].split()


def link(*args):
    subprocess.run(["sudo", "tc", "qdisc", *args], check=True)


def upload(client, payload, target, cancel_ms=None):
    for path in (target, target.with_name(target.name + ".download")):
        path.unlink(missing_ok=True)
    run.start_manager("before")
    out = run.WORK / "seconds.txt"
    out.unlink(missing_ok=True)
    env = dict(os.environ)
    if cancel_ms:
        env["E2E_CANCEL_AFTER_MS"] = str(cancel_ms)
    program = run.ROOT / "clients" / client / "e2e_upload"
    process = run.Process([program, run.ADDRESS, payload, target, "default", out], env)
    process.popen.wait(400)
    return out.read_text().split() if out.exists() else None


def main():
    run.WORK.mkdir(exist_ok=True)
    run.RESULTS.mkdir(exist_ok=True)
    payload, digest = run.make_payload(48)
    target = run.WORK / "received.zip"
    rows = []
    link("add", "dev", "lo", "root", "netem", "delay", "10ms", "rate", "50mbit", "limit", "20000")
    try:
        run.start_host("before")
        for number in range(3):
            for client in CLIENTS:
                whole = upload(client, payload, target)
                ok = whole is not None and target.exists() and run.sha256(target) == digest
                stopped = upload(client, payload, target, 2500)
                row = {"client": client, "ok": ok and stopped is not None, "seconds": whole and float(whole[0])}
                if stopped:
                    row |= {"grew_for": float(stopped[0]), "grew_by_kib": int(stopped[1]) // 1024, "finished": stopped[2]}
                rows.append(row)
                run.log(json.dumps(row))
    finally:
        link("del", "dev", "lo", "root")
    run.kill_rustdesk()
    for client in CLIENTS:
        mine = [row for row in rows if row["client"] == client and row["ok"]]
        if mine:
            middle = {key: statistics.median(row[key] for row in mine) for key in ("seconds", "grew_for", "grew_by_kib")}
            run.log(f"RESULT {client:13} {len(mine)}/3 ok, median {middle}")
    (run.RESULTS / "slow-link.json").write_text(json.dumps(rows, indent=1))
    return all(row["ok"] for row in rows)


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
