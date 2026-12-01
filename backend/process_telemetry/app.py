"""Validate, de-duplicate, store live status and update per-printer KPI counters.

Triggered by the IoT Rule on printers/+/data. The event IS the normalised JSON
message published by the edge gateway.

KPI counters are plain additive sums (seconds per state), so late messages
replayed from the gateway's offline buffer still give correct KPIs.
"""
import json
import os
import time
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError

STATUS_TABLE = os.environ.get("STATUS_TABLE", "PrinterStatus")
KPI_TABLE = os.environ.get("KPI_TABLE", "KpiState")
BAD_QUEUE_URL = os.environ.get("BAD_QUEUE_URL", "")
TTL_DAYS = 30

VALID_STATES = {"RUNNING", "IDLE", "STOPPED", "FAULT"}
REQUIRED = ("site", "printer", "ts", "seq", "state", "temp")

_ddb = boto3.resource("dynamodb")
_sqs = boto3.client("sqs")


def validate(m):
    """Return an error string, or None if the message is good."""
    if not isinstance(m, dict):
        return "payload is not an object"
    for k in REQUIRED:
        if k not in m or m[k] is None:
            return f"missing field '{k}'"
    if m["state"] not in VALID_STATES:
        return f"invalid state '{m['state']}'"
    for k in ("ts", "seq", "temp"):
        if isinstance(m[k], bool) or not isinstance(m[k], (int, float)):
            return f"field '{k}' is not a number"
    if not -50 <= m["temp"] <= 400:
        return f"temp {m['temp']} out of range"
    if m["ts"] < 1_500_000_000_000:
        return "ts is not epoch milliseconds"
    if not isinstance(m["printer"], str) or not m["printer"]:
        return "bad printer id"
    return None


def send_bad(reason, payload):
    if not BAD_QUEUE_URL:
        return
    _sqs.send_message(
        QueueUrl=BAD_QUEUE_URL,
        MessageBody=json.dumps({"reason": reason, "payload": payload, "source": "process-telemetry"}),
    )


def _num(m, key, default=0):
    v = m.get(key)
    return default if v is None or isinstance(v, bool) or not isinstance(v, (int, float)) else v


def handler(event, context=None):
    err = validate(event)
    if err:
        send_bad(err, event)
        return {"stored": False, "reason": err}

    item = json.loads(json.dumps(event), parse_float=Decimal)
    item["expires"] = int(event["ts"] / 1000) + TTL_DAYS * 86400

    status = _ddb.Table(STATUS_TABLE)
    try:
        # Idempotent: a QoS1 re-delivery or buffer replay must not double count.
        status.put_item(Item=item, ConditionExpression="attribute_not_exists(ts)")
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return {"stored": False, "reason": "duplicate"}
        raise

    interval = min(max(_num(event, "interval_s", 0), 0), 60)  # cap, never trust blindly
    state = event["state"]
    speed = _num(event, "speed_pct", 0)
    in_fault = state == "FAULT"

    kpi = _ddb.Table(KPI_TABLE)
    old = kpi.update_item(
        Key={"printer": event["printer"]},
        UpdateExpression=(
            "ADD scheduled_s :i, run_s :r, idle_s :id, stopped_s :st, fault_s :f, speed_weighted :sw "
            "SET site = :site, last_ts = :ts, last_state = :state, last_fault = :lf, "
            "parts_total = :pt, parts_good = :pg"
        ),
        ExpressionAttributeValues={
            ":i": Decimal(str(interval)),
            ":r": Decimal(str(interval)) if state == "RUNNING" else Decimal(0),
            ":id": Decimal(str(interval)) if state == "IDLE" else Decimal(0),
            ":st": Decimal(str(interval)) if state == "STOPPED" else Decimal(0),
            ":f": Decimal(str(interval)) if in_fault else Decimal(0),
            ":sw": Decimal(str(interval * speed)) if state == "RUNNING" else Decimal(0),
            ":site": event["site"],
            ":ts": Decimal(str(event["ts"])),
            ":state": state,
            ":lf": in_fault,
            ":pt": Decimal(str(_num(event, "parts_total", 0))),
            ":pg": Decimal(str(_num(event, "parts_good", 0))),
        },
        # ALL_OLD (not UPDATED_OLD): UPDATED_OLD can omit an attribute whose value did not
        # change, which would hide "was already faulted" and double-count faults.
        ReturnValues="ALL_OLD",
    ).get("Attributes", {})

    # A fault "event" is the transition into FAULT, not every sample while faulted.
    if in_fault and not old.get("last_fault", False):
        kpi.update_item(
            Key={"printer": event["printer"]},
            UpdateExpression="ADD faults :one",
            ExpressionAttributeValues={":one": Decimal(1)},
        )
    return {"stored": True}
