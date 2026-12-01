#!/usr/bin/env python3
"""Test 1 helper: prove no data was lost after a network outage.

Reads the PrinterStatus table (through the AWS CLI, no extra packages) and reports,
per printer, any missing sequence numbers between the first and last message seen.

    python3 tools/check_gaps.py                # whole table
    python3 tools/check_gaps.py --last 600     # only the newest 600 messages per printer
"""
import argparse
import json
import subprocess
import sys


def aws(*args):
    out = subprocess.run(["aws", *args, "--output", "json"], capture_output=True, text=True)
    if out.returncode:
        sys.exit(out.stderr.strip())
    return json.loads(out.stdout)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stack", default="fleet-mvp")
    ap.add_argument("--last", type=int, default=0, help="only look at the newest N seqs per printer")
    a = ap.parse_args()

    table = aws("cloudformation", "describe-stack-resource", "--stack-name", a.stack,
                "--logical-resource-id", "PrinterStatusTable")["StackResourceDetail"]["PhysicalResourceId"]
    seqs, token = {}, None
    while True:
        cmd = ["dynamodb", "scan", "--table-name", table, "--projection-expression", "printer, seq, ts"]
        if token:
            cmd += ["--starting-token", token]
        res = aws(*cmd)
        for it in res.get("Items", []):
            seqs.setdefault(it["printer"]["S"], []).append((int(it["ts"]["N"]), int(it["seq"]["N"])))
        token = res.get("NextToken")
        if not token:
            break

    if not seqs:
        sys.exit("table is empty - is the gateway running?")
    bad = False
    for printer, rows in sorted(seqs.items()):
        rows.sort()
        s = [q for _, q in rows]
        if a.last:
            s = s[-a.last:]
        missing = sorted(set(range(min(s), max(s) + 1)) - set(s))
        in_order = [q for _, q in rows][-len(s):] == sorted(s)
        verdict = "OK, no gaps" if not missing else f"MISSING {len(missing)} (e.g. {missing[:8]})"
        print(f"{printer}: seq {min(s)}..{max(s)}  messages={len(s)}  {verdict}  time-order==seq-order: {in_order}")
        bad = bad or bool(missing)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
