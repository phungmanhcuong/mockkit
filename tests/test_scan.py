"""`mockkit scan`: where to test old code. Each case is a small program and what must be said about it."""

import sys

import pytest

from mockkit import MockError
from mockkit.cli import main
from mockkit.scan import places, read, report


@pytest.fixture
def scan(tmp_path):
    def of(**files):
        for name, text in files.items():
            path = tmp_path / (name.replace("__", "/") + ".py")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return [{p.f.name: p for p in group} for group in places(read([tmp_path]))]

    return of


def outside(place):
    return sorted({x.what for x in place.outside})


@pytest.mark.parametrize(
    "body, calls",
    [
        ("boto3.client('dynamodb').get_item(TableName='t')", ["dynamodb.GetItem"]),
        ("c = boto3.client('s3')\n    c.put_object(Bucket='b')", ["s3.PutObject"]),
        ("boto3.client(service_name='sqs').send_message()", ["sqs.SendMessage"]),
        ("boto3.Session().client('sns').publish()", ["sns.Publish"]),
        ("t = boto3.resource('dynamodb').Table('t')\n    t.query()", ["dynamodb.Query"]),
        ("with boto3.resource('dynamodb').Table('t').batch_writer() as b:\n        pass", ["dynamodb.BatchWriteItem"]),
        ("boto3.client('dynamodb').get_paginator('scan').paginate()", ["dynamodb.Scan"]),
        ("e.transact_write_items(TransactItems=[])", ["dynamodb.TransactWriteItems"]),
        ("requests.get('https://a.example.com/x')", ["GET https://a.example.com"]),
        ("requests.post(f'https://a.example.com/{e}')", ["POST https://a.example.com"]),
        ("requests.post(BASE + '/x')", ["POST https://base.example.com"]),
        ("requests.put('http://a.example.com:8080/%s' % e)", ["PUT http://a.example.com:8080"]),
        ("requests.get(os.environ['URL'])", ["GET an address from outside"]),
        ("urllib3.PoolManager().request('DELETE', 'http://a.example.com/')", ["DELETE http://a.example.com"]),
        ("httpx.Client(base_url='https://a.example.com').get('/x')", ["GET https://a.example.com"]),
        ("s = requests.Session()\n    s.get('https://a.example.com')", ["GET https://a.example.com"]),
        ("urllib.request.urlopen('http://a.example.com/x')", ["web request http://a.example.com"]),
        (
            "urllib.request.urlopen(urllib.request.Request('http://a.example.com/x'))",
            ["web request http://a.example.com"],
        ),
        ("pymysql.connect(host='db.internal')", ["MySQL"]),
        ("smtplib.SMTP('mail')", ["smtplib.SMTP"]),
    ],
)
def test_a_call_outside_is_seen(scan, body, calls):
    head = "import os, boto3, httpx, pymysql, requests, smtplib, urllib.request, urllib3\nBASE = 'https://base.example.com'\n"
    start, rules, _ = scan(app=f"{head}\ndef f(e):\n    {body}\n    return 1 if e else 2\n")
    assert outside(start["app.f"]) == calls
    assert rules == {}


CHAIN = {
    "shop__db": "import boto3\nfrom functools import cache\n\n@cache\ndef db():\n    return boto3.client('dynamodb')\n",
    "shop__store": "from .db import db\n\ndef load(pk):\n    return db().get_item(Key=pk)\n",
    "shop__rules": "def fee(days):\n    return 5 if days > 7 else 0\n",
    "shop__app": """
from shop import rules, store
import datetime

def job(event, context):
    item = store.load(event)
    return rules.fee((datetime.datetime.now() - item).days)
""",
}


def test_through_several_files(scan):
    start, rules, _ = scan(**CHAIN)
    assert list(start) == ["shop.app.job"]
    assert outside(start["shop.app.job"]) == ["dynamodb.GetItem"]
    assert {x.kind for x in start["shop.app.job"].finds} == {"aws", "clock", "global"}
    assert list(rules) == ["shop.rules.fee"]


def test_a_class_built_on_another(scan):
    text = """
import pymysql

class Base:
    def __init__(self):
        self.db = pymysql.connect(host="db.internal")

    def ask(self, sql):
        return self.db.cursor()

class Orders(Base):
    one = None

    @classmethod
    def get(cls):
        cls.one = cls.one or cls()
        return cls.one

    def place(self, n):
        return self.ask("SELECT") if n else None

def place_order(n):
    return Orders.get().place(n)
"""
    start, rules, _ = scan(app=text)
    assert list(start) == ["app.place_order"]
    assert outside(start["app.place_order"]) == ["MySQL"]
    assert "mysql://db.internal" in [x.what for x in start["app.place_order"].finds]


# each of these was listed under "no mocks needed" by an earlier version of the scan
@pytest.mark.parametrize(
    "text",
    [
        "def aws(name):\n    return boto3.client(name)\n\ndef f(e):\n    return aws('sqs').send_message() if e else 0",
        "def one(e):\n    boto3.client('sqs').send_message()\n\ndef f(e):\n    return list(map(one, e)) if e else 0",
        "def one(e):\n    boto3.client('sqs').send_message()\n\nDO = {'one': one}\n\n"
        "def f(e):\n    return DO[e](e) if e else 0",
        "def f(client):\n    return client.start_query_execution() if client else 0",
        "class Q:\n    def put(self):\n        boto3.client('sqs').send_message()\n\n"
        "def use(q):\n    return q.put()\n\ndef f(e):\n    return use(Q()) if e else 0",
    ],
)
def test_no_rule_that_calls_outside_in_a_hidden_way(scan, text):
    _, rules, _ = scan(app=f"import boto3\n\n{text}\n")
    assert "app.f" not in rules


def test_rules_between_calls_are_named(scan):
    body = "\n".join(f"    if n == {i}:\n        n += {i}" for i in range(4))
    _, _, mixed = scan(app=f"import boto3\n\ndef f(n):\n{body}\n    boto3.client('sqs').send_message()\n")
    assert list(mixed) == ["app.f"]


MESSY = """
import boto3, os, requests, sys, time, uuid

TABLE = os.environ["TABLE"]
last = None
ddb = boto3.client("dynamodb")

def handler(event, context):
    global last
    try:
        requests.post("https://pay.example.com/charges", json={"ref": str(uuid.uuid4()), "at": time.time()})
        open("/var/log/x")
    except Exception:
        time.sleep(2)
        sys.exit(1)
    ddb.put_item(TableName=TABLE)
"""


def test_the_report_says_what_to_do(tmp_path):
    (tmp_path / "job.py").write_text(MESSY)
    text = report([tmp_path / "job.py"])
    for wanted in (
        "job.handler",
        "mock    dynamodb.PutItem  (line 16)",
        "mock    POST https://pay.example.com  (line 11)",
        "mockkit.clock.frozen()",
        "$regex",
        "time.sleep",
        "catches every error",
        "global last",
        "TABLE (line 4)",
        "pytest.raises(SystemExit)",
        'open("/var/log/x")',
        '@pytest.mark.mockkit("mocks/handler.json", hosts=["https://pay.example.com"], env={"TABLE": "..."})',
        "from job import handler",
        "assert handler(..., None) ==",
    ):
        assert wanted in text, wanted


def test_the_code_is_never_run(tmp_path):
    (tmp_path / "bad.py").write_text(f"open({str(tmp_path / 'made')!r}, 'w')\nraise SystemExit\n")
    report([tmp_path])
    assert not (tmp_path / "made").exists() and "bad" not in sys.modules


def test_a_script_without_functions(tmp_path):
    (tmp_path / "export.py").write_text("import boto3\nif 1:\n    boto3.client('s3').list_buckets()\n")
    text = report([tmp_path])
    assert "export.<module>" in text and "runpy.run_path(" in text


def test_tests_and_hidden_folders_are_left_out(tmp_path):
    call = "import boto3\ndef f():\n    boto3.client('s3').list_buckets()\n"
    for name in ("test_a.py", "a_test.py", "conftest.py", "tests/b.py", ".venv/c.py", "node_modules/d.py", "app.py"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(call)
    assert set(read([tmp_path])) == {"app.<module>", "app.f"}


def test_the_command(tmp_path, capsys):
    calls = "".join(f"def f{i}():\n    boto3.client('s3').list_buckets()\n" for i in range(7))
    (tmp_path / "app.py").write_text("import boto3\n" + calls)
    assert main(["scan", str(tmp_path)]) == 0
    assert "2 more not shown: --all" in capsys.readouterr().out
    assert main(["scan", str(tmp_path), "--all"]) == 0
    assert "not shown" not in capsys.readouterr().out
    (tmp_path / "app.py").write_text("def f(:\n")
    assert main(["scan", str(tmp_path)]) == 2
    assert "app.py" in capsys.readouterr().err
    assert main(["scan", str(tmp_path / "gone")]) == 2
    (tmp_path / "empty").mkdir()
    with pytest.raises(MockError, match="no Python files"):
        report([tmp_path / "empty"])


def test_code_that_calls_nothing(tmp_path):
    (tmp_path / "app.py").write_text("def f(n):\n    return 1 if n else 2\n")
    text = report([tmp_path])
    assert "nothing here calls AWS" in text and "NO MOCKS NEEDED" in text
