"""Read API behind API Gateway (Cognito protected). Computes KPIs on read.

KPI definitions (all derived from additive counters kept by process-telemetry):
  utilisation   = running time / scheduled (observed) time
  availability  = running time / (scheduled time - planned stops)
  performance   = time-weighted average speed of RUNNING samples / 100
  quality       = good parts / total parts
  OEE           = availability x performance x quality
  downtime      = planned (STOPPED) + unplanned (FAULT) seconds, MTTR = fault time / faults
  faults/100h   = faults / running hours x 100, MTBF = running time / faults
"""
import json
import os
import time
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key

STATUS_TABLE = os.environ.get("STATUS_TABLE", "PrinterStatus")
KPI_TABLE = os.environ.get("KPI_TABLE", "KpiState")
BAD_TABLE = os.environ.get("BAD_TABLE", "BadData")
ARCHIVE_BUCKET = os.environ.get("ARCHIVE_BUCKET", "")

_ddb = boto3.resource("dynamodb")
_s3 = boto3.client("s3")


def _f(x):
    return float(x) if x is not None else 0.0


def _ratio(a, b):
    return round(a / b, 4) if b > 0 else None


def compute_kpis(k):
    sched, run, idle = _f(k.get("scheduled_s")), _f(k.get("run_s")), _f(k.get("idle_s"))
    stopped, fault_s, faults = _f(k.get("stopped_s")), _f(k.get("fault_s")), _f(k.get("faults"))
    pt, pg = _f(k.get("parts_total")), _f(k.get("parts_good"))
    availability = _ratio(run, sched - stopped)
    performance = _ratio(_f(k.get("speed_weighted")), run * 100)
    performance = min(performance, 1.0) if performance is not None else None
    quality = _ratio(pg, pt)
    parts = [availability, performance, quality]
    oee = round(availability * performance * quality, 4) if all(p is not None for p in parts) else None
    return {
        "utilisation": _ratio(run, sched),
        "availability": availability,
        "performance": performance,
        "quality": quality,
        "oee": oee,
        "run_s": round(run), "idle_s": round(idle), "scheduled_s": round(sched),
        "downtime_planned_s": round(stopped), "downtime_unplanned_s": round(fault_s),
        "faults": int(faults),
        "faults_per_100h": round(faults / (run / 3600) * 100, 2) if run > 0 else None,
        "mtbf_s": round(run / faults) if faults else None,
        "mttr_s": round(fault_s / faults) if faults else None,
    }


def fleet():
    kpi_table, status = _ddb.Table(KPI_TABLE), _ddb.Table(STATUS_TABLE)
    out = []
    for k in kpi_table.scan().get("Items", []):
        last = status.query(
            KeyConditionExpression=Key("printer").eq(k["printer"]), ScanIndexForward=False, Limit=1
        ).get("Items", [])
        latest = last[0] if last else {}
        out.append({
            "printer": k["printer"],
            "site": k.get("site"),
            "state": latest.get("state"),
            "temp": latest.get("temp"),
            "speed_pct": latest.get("speed_pct"),
            "fault": latest.get("fault"),
            "last_ts": latest.get("ts"),
            "kpi": compute_kpis(k),
        })
    out.sort(key=lambda r: r["printer"])
    return {"now": int(time.time() * 1000), "printers": out}


def history(params):
    printer = params.get("printer")
    if not printer:
        return 400, {"error": "printer query parameter required"}
    limit = min(int(params.get("limit", 60)), 500)
    items = _ddb.Table(STATUS_TABLE).query(
        KeyConditionExpression=Key("printer").eq(printer), ScanIndexForward=False, Limit=limit
    ).get("Items", [])
    items.reverse()
    return 200, {"printer": printer, "points": [
        {"ts": i["ts"], "seq": i.get("seq"), "state": i["state"], "temp": i["temp"],
         "speed_pct": i.get("speed_pct")} for i in items]}


def bad():
    items = _ddb.Table(BAD_TABLE).scan(Limit=200).get("Items", [])
    items.sort(key=lambda i: i.get("received", 0), reverse=True)
    return {"count": len(items), "recent": items[:15]}


def archive(params):
    printer = params.get("printer")
    if not printer:
        return 400, {"error": "printer query parameter required"}
    day = params.get("date") or time.strftime("%Y-%m-%d", time.gmtime())
    prefix = f"raw/date={day}/printer={printer}/"
    objs = _s3.list_objects_v2(Bucket=ARCHIVE_BUCKET, Prefix=prefix, MaxKeys=1000).get("Contents", [])
    latest = objs[-10:]
    return 200, {"prefix": prefix, "files": [
        {"key": o["Key"], "size": o["Size"],
         "url": _s3.generate_presigned_url("get_object", Params={"Bucket": ARCHIVE_BUCKET, "Key": o["Key"]}, ExpiresIn=300)}
        for o in reversed(latest)]}


def _resp(code, body):
    return {"statusCode": code, "headers": {"Content-Type": "application/json"},
            "body": json.dumps(body, default=lambda o: float(o) if isinstance(o, Decimal) else str(o))}


def handler(event, context=None):
    path = event.get("rawPath", "")
    params = event.get("queryStringParameters") or {}
    try:
        if path.endswith("/fleet"):
            return _resp(200, fleet())
        if path.endswith("/history"):
            return _resp(*history(params))
        if path.endswith("/bad"):
            return _resp(200, bad())
        if path.endswith("/archive"):
            return _resp(*archive(params))
        return _resp(404, {"error": "not found"})
    except ValueError:
        return _resp(400, {"error": "bad parameter"})
