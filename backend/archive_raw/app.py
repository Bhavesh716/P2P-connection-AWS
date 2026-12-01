"""Archive every raw (normalised) message to S3, partitioned by date and printer."""
import json
import os
import time

import boto3

BUCKET = os.environ.get("ARCHIVE_BUCKET", "")
_s3 = boto3.client("s3")


def key_for(m):
    ts = m.get("ts") if isinstance(m.get("ts"), (int, float)) else int(time.time() * 1000)
    day = time.strftime("%Y-%m-%d", time.gmtime(ts / 1000))
    printer = str(m.get("printer", "unknown")).replace("/", "_")
    return f"raw/date={day}/printer={printer}/{int(ts)}-{m.get('seq', 0)}.json"


def handler(event, context=None):
    key = key_for(event)
    _s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(event).encode(), ContentType="application/json")
    return {"key": key}
