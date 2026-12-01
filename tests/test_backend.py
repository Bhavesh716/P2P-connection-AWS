import importlib.util
import json
import os

import boto3
import pytest
from moto import mock_aws

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.update(AWS_DEFAULT_REGION="ap-south-1", AWS_ACCESS_KEY_ID="x", AWS_SECRET_ACCESS_KEY="x")
T0 = 1_764_600_000_000  # 2025-12-01T14:40Z


def load(name):
    spec = importlib.util.spec_from_file_location(name, f"{ROOT}/backend/{name}/app.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def msg(**kw):
    base = dict(site="site1", printer="MTC-01", ts=T0, seq=1, state="RUNNING", temp=212.4,
                speed_pct=100, parts_total=10, parts_good=10, fault=None, interval_s=10)
    base.update(kw)
    return base


@pytest.fixture
def aws():
    with mock_aws():
        ddb = boto3.resource("dynamodb")
        ddb.create_table(
            TableName="PrinterStatus", BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "printer", "AttributeType": "S"}, {"AttributeName": "ts", "AttributeType": "N"}],
            KeySchema=[{"AttributeName": "printer", "KeyType": "HASH"}, {"AttributeName": "ts", "KeyType": "RANGE"}])
        ddb.create_table(
            TableName="KpiState", BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "printer", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "printer", "KeyType": "HASH"}])
        ddb.create_table(
            TableName="BadData", BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}])
        q = boto3.client("sqs").create_queue(QueueName="bad")["QueueUrl"]
        os.environ["BAD_QUEUE_URL"] = q
        boto3.client("s3").create_bucket(Bucket="arch", CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
        os.environ["ARCHIVE_BUCKET"] = "arch"
        yield q


def test_process_stores_and_computes_kpis(aws):
    p, api = load("process_telemetry"), load("api")
    p.handler(msg(ts=T0, seq=1, interval_s=0))
    p.handler(msg(ts=T0 + 10_000, seq=2))
    p.handler(msg(ts=T0 + 20_000, seq=3, state="FAULT", fault="E102", speed_pct=0))
    p.handler(msg(ts=T0 + 30_000, seq=4, state="FAULT", fault="E102", speed_pct=0))  # same fault -> still 1 event
    p.handler(msg(ts=T0 + 40_000, seq=5, state="IDLE", speed_pct=0, parts_good=9))
    out = api.fleet()["printers"][0]
    k = out["kpi"]
    assert k["faults"] == 1
    assert (k["run_s"], k["downtime_unplanned_s"], k["idle_s"], k["scheduled_s"]) == (10, 20, 10, 40)
    assert k["utilisation"] == 0.25 and k["mttr_s"] == 20 and k["quality"] == 0.9
    assert out["state"] == "IDLE"


def test_duplicate_does_not_double_count(aws):
    p, api = load("process_telemetry"), load("api")
    m = msg()
    assert p.handler(m)["stored"] is True
    assert p.handler(m) == {"stored": False, "reason": "duplicate"}
    assert api.fleet()["printers"][0]["kpi"]["scheduled_s"] == 10


def test_out_of_order_replay_gives_same_kpis(aws):
    p, api = load("process_telemetry"), load("api")
    ms = [msg(ts=T0 + i * 10_000, seq=i + 1) for i in range(5)]
    for m in reversed(ms):  # buffer replay arriving late and reordered
        p.handler(m)
    assert api.fleet()["printers"][0]["kpi"]["run_s"] == 50
    hist = api.history({"printer": "MTC-01"})[1]["points"]
    assert [x["seq"] for x in hist] == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("bad,why", [
    ({"state": "EXPLODING"}, "invalid state"), ({"temp": 9999}, "out of range"),
    ({"temp": "hot"}, "not a number"), ({"ts": 5}, "epoch"), ({"printer": ""}, "bad printer")])
def test_bad_messages_go_to_queue_not_table(aws, bad, why):
    p = load("process_telemetry")
    r = p.handler(msg(**bad))
    assert r["stored"] is False and why in r["reason"]
    assert boto3.resource("dynamodb").Table("PrinterStatus").scan()["Count"] == 0
    got = boto3.client("sqs").receive_message(QueueUrl=aws)["Messages"]
    assert json.loads(got[0]["Body"])["source"] == "process-telemetry"


def test_missing_field_rejected(aws):
    p = load("process_telemetry")
    m = msg()
    del m["seq"]
    assert "missing field 'seq'" in p.handler(m)["reason"]


def test_bad_data_handler_and_api(aws):
    b, api = load("handle_bad_data"), load("api")
    good = json.dumps({"printer": "OPC-02", "raw": "###", "reason": "JSONDecodeError", "source": "edge-gateway"})
    r = b.handler({"Records": [{"messageId": "m1", "body": good}, {"messageId": "m2", "body": "not json at all"}]})
    assert r["batchItemFailures"] == [{"itemIdentifier": "m2"}]  # only the unparseable record is retried
    assert api.bad()["count"] == 1


def test_archive_and_api_archive(aws):
    a, api = load("archive_raw"), load("api")
    a.handler(msg(seq=7))
    k = a.key_for(msg(seq=7))
    assert k.startswith("raw/date=2025-12-01/printer=MTC-01/") and k.endswith("-7.json")
    code, body = api.archive({"printer": "MTC-01", "date": "2025-12-01"})
    assert code == 200 and len(body["files"]) == 1 and body["files"][0]["url"].startswith("https://")


def test_api_routing_and_validation(aws):
    api = load("api")
    assert api.handler({"rawPath": "/history"})["statusCode"] == 400
    assert api.handler({"rawPath": "/nope"})["statusCode"] == 404
    assert api.handler({"rawPath": "/fleet"})["statusCode"] == 200
