"""Roadmap 1.4 (design P): a recording says when, with which botocore and in which Region it was made, and a
replay still matches when the code's request holds the real account id that the recording scrubbed."""

import http.server
import json
import threading
from importlib.metadata import version

import boto3
import botocore
import pytest
from botocore.config import Config

from mockkit import Kit
from mockkit.cli import main

ACCOUNT = "444455556666"


class Fake(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        raw = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/x-amz-json-1.0")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture
def ddb():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield boto3.client(
        "dynamodb",
        region_name="eu-west-1",
        endpoint_url=f"http://127.0.0.1:{srv.server_port}",
        config=Config(retries={"total_max_attempts": 1}),
    )
    srv.shutdown()
    srv.server_close()


def put(ddb):
    ddb.put_item(TableName="t", Item={"pk": {"S": f"arn:aws:iam::{ACCOUNT}:role/x"}})


def record(ddb, path):
    path.write_text("{}")
    with Kit(path, record=True, settle=0):
        put(ddb)
    return json.loads(path.read_text())


def test_a_recording_carries_a_header(ddb, tmp_path):
    doc = record(ddb, tmp_path / "r.json")
    head = doc["recorded"]
    assert head["botocore"] == botocore.__version__
    assert head["mockkit"] == version("mockkit")
    assert head["regions"] == ["eu-west-1"]
    assert len(head["date"]) == 10 and head["date"][4] == "-"  # YYYY-MM-DD


def test_a_recording_replays_when_the_request_holds_the_real_account_id(ddb, tmp_path):
    f = tmp_path / "r.json"
    doc = record(ddb, f)
    assert ACCOUNT not in json.dumps(doc)  # scrubbed in the file
    with Kit(f, settle=0):
        put(ddb)  # the request carries the real id: the same call must still match


def test_a_stub_for_another_account_still_fails(ddb, tmp_path):
    f = tmp_path / "r.json"
    record(ddb, f)
    with pytest.raises(Exception, match="no stub for dynamodb.PutItem"), Kit(f, settle=0):
        ddb.put_item(TableName="t", Item={"pk": {"S": "arn:aws:iam::444455556666:role/other"}})


def test_doctor_lists_recordings_by_age(ddb, tmp_path, capsys):
    f = tmp_path / "r.json"
    record(ddb, f)
    old = json.loads(f.read_text())
    old["recorded"]["date"] = "2026-01-01"
    (tmp_path / "old.json").write_text(json.dumps(old))
    (tmp_path / "plain.json").write_text(
        json.dumps({"aws": [{"service": "sqs", "operation": "ListQueues", "response": {}}]})
    )
    assert main(["doctor", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "old.json" in out and "2026-01-01" in out and "botocore" in out
    assert out.index("old.json") < out.index("r.json")  # oldest first
    assert "plain.json" in out and "no recording header" in out
