"""Consume the bad-data queue: keep the evidence, emit a CloudWatch metric.

Bad messages come from two places:
  * the gateway (couldn't parse a machine reply) via an IoT Rule -> SQS
  * process-telemetry (failed schema checks) -> SQS
Either way they never reach the dashboard tables.
"""
import json
import os
import time

import boto3

BAD_TABLE = os.environ.get("BAD_TABLE", "BadData")
TTL_DAYS = 14
_table = boto3.resource("dynamodb").Table(BAD_TABLE)


def _emf(count):
    # CloudWatch Embedded Metric Format: a log line that becomes a metric.
    print(json.dumps({
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [{
                "Namespace": "FleetMonitor",
                "Dimensions": [[]],
                "Metrics": [{"Name": "BadMessages", "Unit": "Count"}],
            }],
        },
        "BadMessages": count,
    }))


def handler(event, context=None):
    failures = []
    ok = 0
    for rec in event.get("Records", []):
        try:
            body = json.loads(rec["body"])
            if not isinstance(body, dict):
                body = {"payload": body}
            payload = body.get("payload", body)
            now = int(time.time())
            _table.put_item(Item={
                "id": rec["messageId"],
                "received": now,
                "source": body.get("source", "gateway"),
                "reason": str(body.get("reason", "unparseable at edge"))[:300],
                "payload": json.dumps(payload)[:2000],
                "expires": now + TTL_DAYS * 86400,
            })
            ok += 1
        except Exception as exc:  # noqa: BLE001 - report just this record for retry
            print("failed record", rec.get("messageId"), exc)
            failures.append({"itemIdentifier": rec["messageId"]})
    if ok:
        _emf(ok)
    return {"batchItemFailures": failures}
