"""Roadmap 5.4 (design M): the RDS Data API answers as asked (JSON, metadata, 1 MiB), statuses from the model, a
paused database, transaction ids that are remembered, and a secret read by its version stage."""

import json

import boto3
import pytest
from botocore.config import Config

from mockkit import AwsMock, Kit, MockError, rds

ARNS = {
    "resourceArn": "arn:aws:rds:us-east-1:123456789012:cluster:shop",
    "secretArn": "arn:aws:secretsmanager:us-east-1:123456789012:secret:shop-AbCdEf",
}
ITEMS = {
    "sql": "SELECT id, name FROM items",
    "columns": [{"name": "id", "type": "BIGINT"}, "name"],
    "rows": [[1, "kettle"], [2, None]],
    "data_api": True,
}


@pytest.fixture
def data():
    return boto3.client("rds-data", region_name="us-east-1", config=Config(retries={"mode": "standard"}))


def kit_with(*stubs, aws=()) -> Kit:
    kit = Kit()
    kit.load_doc({"mysql": list(stubs), "aws": list(aws)})
    return kit


# --- the twin of a mysql stub ----------------


def test_the_twin_answers_json_when_asked(data):
    with kit_with(ITEMS):
        r = data.execute_statement(sql=ITEMS["sql"], formatRecordsAs="JSON", includeResultMetadata=True, **ARNS)
        assert json.loads(r["formattedRecords"]) == [{"id": 1, "name": "kettle"}, {"id": 2, "name": None}]
        assert "records" not in r and "columnMetadata" not in r
        r = data.execute_statement(sql=ITEMS["sql"], formatRecordsAs="NONE", **ARNS)
        assert r["records"][0] == [{"longValue": 1}, {"stringValue": "kettle"}] and "formattedRecords" not in r


def test_the_twin_follows_include_result_metadata(data):
    with kit_with(ITEMS):
        on = data.execute_statement(sql=ITEMS["sql"], includeResultMetadata=True, **ARNS)
        off = data.execute_statement(sql=ITEMS["sql"], includeResultMetadata=False, **ARNS)
        assert data.execute_statement(sql=ITEMS["sql"], **ARNS) == {**off, "ResponseMetadata": off["ResponseMetadata"]}
    assert [c["name"] for c in on["columnMetadata"]] == ["id", "name"]
    assert "columnMetadata" not in off and off["records"] == on["records"]


def test_a_write_ignores_the_format(data):
    with kit_with({"sql": "DELETE FROM t", "affected_rows": 2, "data_api": True}):
        r = data.execute_statement(sql="DELETE FROM t", formatRecordsAs="JSON", **ARNS)
        assert r["numberOfRecordsUpdated"] == 2 and "formattedRecords" not in r


def test_the_twin_refuses_a_result_over_1_mib(data):
    def stub(size):
        return {**ITEMS, "rows": [[1, "x" * size]]}

    with kit_with(stub(1000 * 1024)):
        assert data.execute_statement(sql=ITEMS["sql"], **ARNS)["records"]
    with kit_with(stub(1024 * 1024 + 1)):
        for extra in ({}, {"formatRecordsAs": "JSON"}):
            with pytest.raises(data.exceptions.UnsupportedResultException, match="1 MiB"):
                data.execute_statement(sql=ITEMS["sql"], **extra, **ARNS)


def test_a_blob_and_an_unsigned_number_through_the_twin(data):
    cols = [{"name": "pic", "type": "BLOB"}, {"name": "n", "type": "BIGINT UNSIGNED"}]
    with kit_with({"sql": "SELECT pic, n FROM f", "columns": cols, "rows": [["/wA=", 5]], "data_api": True}):
        r = data.execute_statement(sql="SELECT pic, n FROM f", includeResultMetadata=True, **ARNS)
        assert r["records"] == [[{"blobValue": b"\xff\x00"}, {"longValue": 5}]]
        assert [c["isSigned"] for c in r["columnMetadata"]] == [False, False]


# --- statuses ----------------


@pytest.mark.parametrize(
    "kind,status",
    [("DatabaseUnavailableException", 504), ("AccessDeniedException", 403), ("DatabaseNotFoundException", 404),
     ("TransactionNotFoundException", 404), ("ForbiddenException", 403), ("ServiceUnavailableError", 503),
     ("InternalServerErrorException", 500), ("BadRequestException", 400), ("DatabaseResumingException", 400)],
)  # fmt: skip
def test_the_status_of_a_data_api_error_is_the_models(kind, status):
    assert rds.data_api_error(kind, "x")["status"] == status


@pytest.mark.parametrize("mode", ["standard", "legacy"])
def test_botocore_retries_a_504(mode):
    client = boto3.client("rds-data", region_name="us-east-1", config=Config(retries={"mode": mode}))
    down = rds.execute_statement_stub("SELECT 1", err=rds.data_api_error("DatabaseUnavailableException", "no writer"))
    up = rds.execute_statement_stub("SELECT 1", rds.execute_statement(["1"], [[1]]))
    with AwsMock([{**down, "times": 1}, up]):
        r = client.execute_statement(sql="SELECT 1", **ARNS)
        assert r["ResponseMetadata"]["RetryAttempts"] == 1


# --- a paused database ----------------


@pytest.mark.parametrize("pauses", [1, 2])
def test_a_paused_database_answers_resuming_then_the_result(data, pauses):
    def read():
        return data.execute_statement(sql="SELECT 1", **ARNS)

    def read_with_retry():
        for _ in range(3):
            try:
                return read()
            except data.exceptions.DatabaseResumingException:
                pass  # a real client waits a few seconds here
        raise RuntimeError("still paused")

    then = rds.execute_statement_stub("SELECT 1", rds.execute_statement(["1"], [[1]]))
    with AwsMock(rds.paused_then_available(then, pauses=pauses)) as mock:
        with pytest.raises(data.exceptions.DatabaseResumingException):
            read()
        assert read_with_retry()["records"] == [[{"longValue": 1}]]
        assert len(mock.calls) == pauses + 1 and mock.unused() == []


# --- transaction ids ----------------

INSERT = "INSERT INTO t VALUES (1)"


def tx_stubs():
    return [
        rds.stub("rds-data", "BeginTransaction", rds.begin_transaction("tx-9")),
        {**rds.stub("rds-data", "CommitTransaction", {"transactionStatus": "Transaction Committed"}), "lenient": True},
        {**rds.stub("rds-data", "RollbackTransaction", {"transactionStatus": "Rollback Complete"}), "lenient": True},
        {**rds.execute_statement_stub(INSERT, rds.execute_statement(updated=1)), "lenient": True},
        {**rds.stub("rds-data", "BatchExecuteStatement", rds.batch_execute([1])), "lenient": True},
    ]


@pytest.mark.parametrize("end", ["commit_transaction", "rollback_transaction"])
def test_a_finished_or_unknown_transaction_id_is_not_found(data, end):
    with AwsMock(tx_stubs()):
        calls = [
            lambda tx: data.commit_transaction(transactionId=tx, **ARNS),
            lambda tx: data.rollback_transaction(transactionId=tx, **ARNS),
            lambda tx: data.execute_statement(sql=INSERT, transactionId=tx, **ARNS),
            lambda tx: data.batch_execute_statement(sql=INSERT, transactionId=tx, **ARNS),
        ]
        for call in calls:  # never begun
            with pytest.raises(data.exceptions.TransactionNotFoundException, match="tx-0"):
                call("tx-0")
        tx = data.begin_transaction(**ARNS)["transactionId"]
        calls[2](tx), calls[3](tx)
        getattr(data, end)(transactionId=tx, **ARNS)
        for call in calls:  # finished
            with pytest.raises(data.exceptions.TransactionNotFoundException, match="tx-9") as e:
                call(tx)
            assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == 404
        tx = data.begin_transaction(**ARNS)["transactionId"]  # the stub gives the same id again: a new transaction
        getattr(data, end)(transactionId=tx, **ARNS)
        data.execute_statement(sql=INSERT, **ARNS)  # no transaction


def test_an_id_that_comes_from_the_test_is_accepted_until_it_is_finished(data):
    with AwsMock(tx_stubs()[1:]):  # no BeginTransaction stub: the id was begun elsewhere
        data.commit_transaction(transactionId="from-the-event", **ARNS)
        with pytest.raises(data.exceptions.TransactionNotFoundException):
            data.commit_transaction(transactionId="from-the-event", **ARNS)


def test_limits_false_switches_the_id_check_off(data):
    with AwsMock(tx_stubs(), limits=False):
        data.commit_transaction(transactionId="tx-0", **ARNS)
        data.begin_transaction(**ARNS)


# --- Secrets Manager ----------------


def secret(user):
    return rds.secret(user, f"pw-{user}", "db.example.com")


def test_a_secret_is_answered_by_stage_and_version_id():
    sm = boto3.client("secretsmanager", region_name="us-east-1")
    stub = rds.secret_stub("prod/orders", secret("now"), pending=secret("next"), previous=secret("old"))

    def read(**kw):
        r = sm.get_secret_value(SecretId="prod/orders", **kw)
        return json.loads(r["SecretString"])["username"], r["VersionStages"], r["VersionId"]

    with AwsMock([stub]):
        user, stages, current = read()
        assert (user, stages) == ("now", ["AWSCURRENT"]) and read(VersionStage="AWSCURRENT")[0] == "now"
        user, stages, pending = read(VersionStage="AWSPENDING")
        assert (user, stages) == ("next", ["AWSPENDING"]) and read(VersionStage="AWSPREVIOUS")[0] == "old"
        assert read(VersionId=pending)[0] == "next" and read(VersionId=current, VersionStage="AWSCURRENT")[0] == "now"
        for bad in (
            {"VersionStage": "OTHER"},
            {"VersionId": "0" * 32},
            {"VersionId": pending, "VersionStage": "AWSCURRENT"},
        ):
            with pytest.raises(sm.exceptions.ClientError):
                read(**bad)


def test_a_secret_with_no_pending_version_has_none_to_give():
    sm = boto3.client("secretsmanager", region_name="us-east-1")
    with AwsMock([rds.secret_stub("prod/orders", secret("now"), previous=secret("old"))]):
        for stage in ("AWSPENDING", "OTHER"):
            with pytest.raises(sm.exceptions.ResourceNotFoundException, match=stage):
                sm.get_secret_value(SecretId="prod/orders", VersionStage=stage)


def test_a_secret_can_hold_the_address_of_the_mock_server():
    sm = boto3.client("secretsmanager", region_name="us-east-1")
    here = rds.secret("app", "pw", "{mysql_host}", "{mysql_port}")
    there = rds.secret("app", "pw", "{mysql_reader_host}", "{mysql_reader_port}")
    with kit_with(aws=[rds.secret_stub("prod/orders", here, pending=there)]) as kit:
        now = json.loads(sm.get_secret_value(SecretId="prod/orders")["SecretString"])
        new = json.loads(sm.get_secret_value(SecretId="prod/orders", VersionStage="AWSPENDING")["SecretString"])
        assert (now["host"], now["port"]) == ("127.0.0.1", kit.mysql.port)
        assert (new["host"], new["port"]) == ("127.0.0.1", kit.mysql.reader.port)


def test_a_mock_file_cannot_hold_a_choose_key():
    with pytest.raises(MockError, match="unknown key"):
        Kit().load_doc({"aws": [{"service": "rds-data", "operation": "BeginTransaction", "_choose": "x"}]})
