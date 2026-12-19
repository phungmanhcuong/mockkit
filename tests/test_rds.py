"""MySQL on AWS: RDS and Aurora (control plane), the Data API, Secrets Manager credentials, IAM tokens, Aurora's own
variables, and one mock file that serves a driver and the Data API alike."""

import boto3
import pymysql
import pytest

from mockkit import AwsMock, Kit, MockError, rds
from mockkit.mysql import MysqlMock

REGION = "ap-southeast-1"
CLUSTER_ARN = f"arn:aws:rds:{REGION}:123456789012:cluster:orders"
SECRET_ARN = f"arn:aws:secretsmanager:{REGION}:123456789012:secret:orders-AbCdEf"


def client(name: str):
    return boto3.client(name, region_name=REGION)


# --- control plane ----------------


def test_describe_instance_and_cluster_and_errors():
    inst = rds.db_instance("orders-1", cluster="orders", instance_class="db.r6g.large", multi_az=True)
    cluster = rds.db_cluster("orders", members=["orders-1", "orders-2"], serverless_v2=(0.5, 4), data_api=True)
    stubs = [
        rds.describe_instances_stub(inst, DBInstanceIdentifier="orders-1"),
        rds.describe_clusters_stub(cluster),
        rds.stub("rds", "DescribeDBInstances", err=rds.not_found("nope"), DBInstanceIdentifier="nope"),
    ]
    with AwsMock(stubs):
        c = client("rds")
        got = c.describe_db_instances(DBInstanceIdentifier="orders-1")["DBInstances"][0]
        assert got["Endpoint"]["Address"].endswith(".rds.amazonaws.com") and got["MultiAZ"] is True
        cl = c.describe_db_clusters()["DBClusters"][0]
        assert cl["HttpEndpointEnabled"] and cl["ServerlessV2ScalingConfiguration"]["MaxCapacity"] == 4
        assert [m["IsClusterWriter"] for m in cl["DBClusterMembers"]] == [True, False]
        assert cl["Endpoint"].startswith("orders.cluster-") and ".cluster-ro-" in cl["ReaderEndpoint"]
        with pytest.raises(c.exceptions.DBInstanceNotFoundFault):
            c.describe_db_instances(DBInstanceIdentifier="nope")


def test_waiter_sees_creating_then_available_without_sleeping():
    inst = rds.db_instance("new-db", status="available")
    with AwsMock(rds.creating_then_available(inst)) as m:
        client("rds").get_waiter("db_instance_available").wait(DBInstanceIdentifier="new-db")
        assert m.unused() == []


def test_a_wrong_key_in_a_builder_stub_is_refused_by_botocore_models():
    bad = rds.describe_instances_stub({"DBInstanceIdentifier": "x", "Typo": 1})
    with pytest.raises(MockError):
        with AwsMock([bad]):
            client("rds").describe_db_instances()


def test_snapshot_and_instance_without_endpoint_while_creating():
    creating = rds.db_instance("c", status="creating")
    assert "Endpoint" not in creating
    with AwsMock([rds.stub("rds", "DescribeDBSnapshots", {"DBSnapshots": [rds.db_snapshot("s1", "orders-1")]})]):
        assert client("rds").describe_db_snapshots()["DBSnapshots"][0]["Status"] == "available"


# --- Secrets Manager + a driver ----------------


def test_code_reads_the_secret_then_connects_with_a_driver():
    import json

    with MysqlMock(
        [{"sql": "SELECT 1 AS one", "columns": ["one"], "rows": [[1]]}], users={"app": {"password": "pw"}}
    ) as m:
        secret = rds.secret("app", "pw", m.host, m.port, "orders")
        with AwsMock([rds.secret_stub("prod/orders", secret)]):
            value = json.loads(client("secretsmanager").get_secret_value(SecretId="prod/orders")["SecretString"])
        conn = pymysql.connect(
            host=value["host"], port=value["port"], user=value["username"], password=value["password"]
        )
        cur = conn.cursor()
        cur.execute("SELECT 1 AS one")
        assert cur.fetchone() == (1,)


# --- IAM authentication and TLS, as on RDS ----------------


def test_iam_token_logs_in_over_tls_and_a_plain_password_does_not():
    with MysqlMock([], tls=True, require_tls=True, users={"iam_user": rds.iam_user()}) as m:
        with AwsMock([]):
            token = client("rds").generate_db_auth_token(m.host, m.port, "iam_user")
        pymysql.connect(host=m.host, port=m.port, user="iam_user", password=token, ssl_ca=m.ca_cert).close()
        with pytest.raises(pymysql.err.OperationalError, match="Access denied"):
            pymysql.connect(host=m.host, port=m.port, user="iam_user", password="plain", ssl_ca=m.ca_cert)
        with pytest.raises(pymysql.err.OperationalError):  # RDS IAM auth needs SSL
            pymysql.connect(host=m.host, port=m.port, user="iam_user", password=token, ssl_disabled=True)


# --- Aurora behaviour ----------------


def test_aurora_writer_and_reader_answer_the_questions_a_driver_asks():
    ask = "SELECT @@aurora_server_id, @@innodb_read_only, @@version"
    with (
        MysqlMock([], flavor="aurora", instance_id="orders-1") as w,
        MysqlMock([], flavor="aurora", instance_id="orders-2", role="reader") as r,
    ):
        rows = []
        for server in (w, r):
            cur = pymysql.connect(host=server.host, port=server.port, user="a").cursor()
            cur.execute(ask)
            rows.append(cur.fetchone())
            cur.execute("SELECT AURORA_VERSION()")
            assert cur.fetchone() == ("3.05.2",)
        assert rows == [("orders-1", 0, "8.0.mysql_aurora.3.05.2"), ("orders-2", 1, "8.0.mysql_aurora.3.05.2")]
    with MysqlMock([]) as plain:
        cur = pymysql.connect(host=plain.host, port=plain.port, user="a").cursor()
        cur.execute("SELECT @@version_comment, @@innodb_read_only")
        assert cur.fetchone() == ("Source distribution", 0)


# --- the Data API ----------------


def execute(sql: str, **kw):
    return client("rds-data").execute_statement(resourceArn=CLUSTER_ARN, secretArn=SECRET_ARN, sql=sql, **kw)


def test_data_api_select_insert_json_and_errors():
    cols = [("id", "BIGINT"), ("name", "VARCHAR"), ("price", "DECIMAL")]
    stubs = [
        rds.execute_statement_stub(
            "SELECT id, name, price FROM items WHERE id = :id",
            rds.execute_statement(cols, [[1, "kettle", "9.50"], [2, None, "1.00"]]),
            parameters=[rds.parameter("id", 1)],
        ),
        rds.execute_statement_stub(
            "INSERT INTO items (name) VALUES (:n)", rds.execute_statement(updated=1, generated=[7])
        ),
        rds.execute_statement_stub(
            "SELECT id FROM items", rds.execute_statement(["id"], [[1], [2]], as_json=True), formatRecordsAs="JSON"
        ),
        rds.execute_statement_stub(
            "SELECT * FROM dup", err=rds.data_api_error("BadRequestException", "Duplicate entry '1'")
        ),
        rds.stub("rds-data", "BeginTransaction", rds.begin_transaction("tx-9")),
        rds.stub("rds-data", "CommitTransaction", {"transactionStatus": "Transaction Committed"}, transactionId="tx-9"),
        rds.stub("rds-data", "BatchExecuteStatement", rds.batch_execute([10], [11])),
    ]
    with AwsMock(stubs):
        r = execute(
            "SELECT id, name, price FROM items WHERE id = :id", parameters=[{"name": "id", "value": {"longValue": 1}}]
        )
        assert r["records"][0] == [{"longValue": 1}, {"stringValue": "kettle"}, {"stringValue": "9.50"}]
        assert r["records"][1][1] == {"isNull": True}
        assert [c["typeName"] for c in r["columnMetadata"]] == ["BIGINT", "VARCHAR", "DECIMAL"]
        w = execute("INSERT INTO items (name) VALUES (:n)", parameters=[{"name": "n", "value": {"stringValue": "x"}}])
        assert w["numberOfRecordsUpdated"] == 1 and w["generatedFields"] == [{"longValue": 7}]
        assert execute("SELECT id FROM items", formatRecordsAs="JSON")["formattedRecords"] == '[{"id": 1}, {"id": 2}]'
        d = client("rds-data")
        with pytest.raises(d.exceptions.BadRequestException, match="Duplicate entry"):
            execute("SELECT * FROM dup")
        tx = d.begin_transaction(resourceArn=CLUSTER_ARN, secretArn=SECRET_ARN)["transactionId"]
        assert (
            d.commit_transaction(resourceArn=CLUSTER_ARN, secretArn=SECRET_ARN, transactionId=tx)["transactionStatus"]
            == "Transaction Committed"
        )
        b = d.batch_execute_statement(
            resourceArn=CLUSTER_ARN, secretArn=SECRET_ARN, sql="INSERT INTO t VALUES (:a)", parameterSets=[[], []]
        )
        assert [u["generatedFields"][0]["longValue"] for u in b["updateResults"]] == [10, 11]


def test_data_api_request_with_other_parameters_gets_no_stub():
    stub = rds.execute_statement_stub(
        "SELECT :id", rds.execute_statement(["x"], [[1]]), parameters=[rds.parameter("id", 1)]
    )
    with AwsMock([stub]):
        with pytest.raises(Exception, match="no stub|ParamValidation|did not match|No stub"):
            execute("SELECT :id", parameters=[{"name": "id", "value": {"longValue": 2}}])


def test_field_types():
    assert rds.field(None) == {"isNull": True}
    assert rds.field(True) == {"booleanValue": True}
    assert rds.field(3) == {"longValue": 3} and rds.field(1.5) == {"doubleValue": 1.5}
    assert rds.field(b"ab") == {"blobValue": b"ab"} and rds.field("x") == {"stringValue": "x"}
    assert rds.field(["a", 1]) == {"arrayValue": {"stringValues": ["a", "1"]}}
    assert rds.field({"k": 1}) == {"stringValue": '{"k": 1}'}
    from decimal import Decimal

    assert rds.field(Decimal("1.50")) == {"stringValue": "1.50"}
    assert rds.parameter("p", 1, "DECIMAL")["typeHint"] == "DECIMAL"
    assert rds.blob(b"hi") == "aGk="
    assert rds.batch_execute([1], [], count=3) == {"updateResults": [{"generatedFields": [{"longValue": 1}]}, {}, {}]}
    meta = rds.execute_statement(["a", "b", "c", "d"], [[1, 1.5, True, "x"]])["columnMetadata"]
    assert [m["typeName"] for m in meta] == ["BIGINT", "DOUBLE", "TINYINT", "VARCHAR"]
    assert rds.data_api_error("ForbiddenException", "no")["status"] == 403


# --- one mock file for the driver and the Data API ----------------


def test_one_stub_answers_the_driver_and_the_data_api_and_the_endpoint_shows_the_server():
    doc = {
        "mysql_server": {"flavor": "aurora", "users": {"app": {"password": "pw"}}},
        "mysql": [
            {
                "sql": "SELECT id, name FROM items WHERE id = :id",
                "match": {"params": {"id": 1}},
                "columns": [{"name": "id", "type": "BIGINT"}, "name"],
                "rows": [[1, "kettle"]],
                "data_api": True,
                "name": "item",
            },
            {"sql": "SELECT id, name FROM items WHERE id = 1", "columns": ["id", "name"], "rows": [[1, "kettle"]]},
        ],
        "aws": [
            {
                "service": "rds",
                "operation": "DescribeDBInstances",
                "response": {"DBInstances": [rds.db_instance("orders-1", host="{mysql_host}", port="{mysql_port}")]},
            }
        ],
    }
    kit = Kit()
    kit.load_doc(doc)
    with kit:
        inst = client("rds").describe_db_instances()["DBInstances"][0]
        assert inst["Endpoint"] == {"Address": "127.0.0.1", "Port": kit.mysql.port, "HostedZoneId": "Z2MOCKKITZONE"}
        conn = pymysql.connect(
            host=inst["Endpoint"]["Address"], port=inst["Endpoint"]["Port"], user="app", password="pw"
        )
        cur = conn.cursor()
        cur.execute("SELECT id, name FROM items WHERE id = 1")
        assert cur.fetchone() == (1, "kettle")
        r = execute("SELECT id, name FROM items WHERE id = :id", parameters=[{"name": "id", "value": {"longValue": 1}}])
        assert r["records"] == [[{"longValue": 1}, {"stringValue": "kettle"}]]


def test_a_data_api_stub_nobody_used_is_reported_once_and_data_api_needs_aws():
    kit = Kit()
    kit.load_doc({"mysql": [{"sql": "SELECT 5", "columns": ["x"], "rows": [[5]], "data_api": True}]})
    with pytest.raises(MockError, match="unused stub inline#mysql\\[0\\]"):
        with kit:
            pass
    with pytest.raises(MockError, match="AWS stubs are off"):
        Kit(aws=False).load_doc({"mysql": [{"sql": "SELECT 5", "rows": [[5]], "columns": ["x"], "data_api": True}]})
    with pytest.raises(MockError, match="data_api"):
        MysqlMock([{"sql": "x", "data_api": "yes"}])
    with pytest.raises(MockError, match="flavor"):
        MysqlMock(flavor="oracle")


def test_data_api_error_stub_and_regex_stub():
    doc = {
        "mysql": [
            {"sql_regex": "^DELETE FROM t", "affected_rows": 3, "data_api": True, "times": 1},
            {
                "sql": "SELECT boom",
                "error": {"code": 1062, "state": "23000", "message": "Duplicate entry 'a'"},
                "data_api": True,
            },
        ]
    }
    kit = Kit()
    kit.load_doc(doc)
    with kit:
        assert execute("DELETE FROM t WHERE 1")["numberOfRecordsUpdated"] == 3
        with pytest.raises(client("rds-data").exceptions.BadRequestException, match="Duplicate entry"):
            execute("SELECT boom")
