"""Design I: `deny` and `policy` answer with the service's own access-denied error, before stubs and moto."""

import json
import re
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ClientError

from mockkit import AwsMock, Kit, MockError
from mockkit.access import needs

R, A = "eu-west-1", "123456789012"
USER = f"User: arn:aws:sts::{A}:assumed-role/mockkit-role/mockkit is not authorized to perform:"
TABLE = "arn:aws:dynamodb:*:*:table/orders"
TABLES = {"resources": {"tables": {"orders": [{"pk": "o-1", "total": 5}]}}}


@pytest.fixture(autouse=True)
def region(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", R)


def str_id(value):
    return value if isinstance(value, str) else ""


def client(service):
    return boto3.client(service)


def kit(**doc):
    k = Kit(settle=0)
    k.load_doc(doc)
    return k


def refused(call, **params):
    with pytest.raises(ClientError) as e:
        call(**params)
    return e.value.response


def allow(*actions, resource="*", effect="Allow", **more):
    return {"Effect": effect, "Action": list(actions), "Resource": resource, **more}


def policy(*statements):
    return {"Version": "2012-10-17", "Statement": list(statements)}


def copy_order(table):
    """The function under test: reads an order, and wrongly writes to the table it may only read."""
    order = table.get_item(Key={"pk": "o-1"})["Item"]
    table.put_item(Item={**order, "seen": True})


def test_a_function_that_writes_to_a_table_it_may_only_read_fails_and_the_error_names_the_action():
    table = boto3.resource("dynamodb").Table("orders")
    with kit(**TABLES, deny=[{"action": "dynamodb:PutItem", "resource": TABLE}]):
        r = refused(lambda: copy_order(table))
        assert "seen" not in table.get_item(Key={"pk": "o-1"})["Item"]
    assert r["Error"] == {
        "Code": "AccessDeniedException",
        "Message": f"{USER} dynamodb:PutItem on resource: arn:aws:dynamodb:{R}:{A}:table/orders "
        "because no identity-based policy allows the dynamodb:PutItem action",
    }
    assert r["ResponseMetadata"]["HTTPStatusCode"] == 400
    assert "inline#deny[0]" in r["ResponseMetadata"]["HTTPHeaders"]["x-mockkit-access"]


def test_the_same_function_with_a_read_only_policy():
    table = boto3.resource("dynamodb").Table("orders")
    with kit(**TABLES, policy=policy(allow("dynamodb:GetItem", "dynamodb:Query", resource=TABLE))):
        r = refused(lambda: copy_order(table))
    assert r["Error"]["Code"] == "AccessDeniedException" and "dynamodb:PutItem" in r["Error"]["Message"]


# service, call, parameters, rule, code, status, what the message says about action and resource
SHAPES = [
    (
        "sqs",
        "send_message",
        {"QueueUrl": f"https://sqs.{R}.amazonaws.com/{A}/jobs", "MessageBody": "x"},
        {"action": "sqs:SendMessage", "resource": "arn:aws:sqs:*:*:jobs"},
        "AccessDenied",
        403,
        f"sqs:sendmessage on resource: arn:aws:sqs:{R}:{A}:jobs because no identity-based policy allows the "
        "sqs:sendmessage action",
    ),
    (
        "sns",
        "publish",
        {"TopicArn": f"arn:aws:sns:{R}:{A}:news", "Message": "x"},
        {"action": "sns:Publish", "resource": "arn:aws:sns:*:*:news"},
        "AuthorizationError",
        403,
        f"SNS:Publish on resource: arn:aws:sns:{R}:{A}:news",
    ),
    (
        "s3",
        "put_object",
        {"Bucket": "b", "Key": "in/a", "Body": b""},
        {"action": "s3:PutObject", "resource": "arn:aws:s3:::b/in/*"},
        "AccessDenied",
        403,
        's3:PutObject on resource: "arn:aws:s3:::b/in/a" because',
    ),
    ("s3", "head_object", {"Bucket": "b", "Key": "a"}, {"action": "s3:GetObject"}, "403", 403, None),
    (
        "s3",
        "list_objects_v2",
        {"Bucket": "b"},
        {"action": "s3:ListBucket", "resource": "arn:aws:s3:::b"},
        "AccessDenied",
        403,
        's3:ListBucket on resource: "arn:aws:s3:::b"',
    ),
    (
        "lambda",
        "invoke",
        {"FunctionName": "f"},
        {"action": "lambda:InvokeFunction", "resource": "arn:aws:lambda:*:*:function:f"},
        "AccessDeniedException",
        403,
        f"lambda:InvokeFunction on resource: arn:aws:lambda:{R}:{A}:function:f",
    ),
    (
        "events",
        "put_events",
        {"Entries": [{"Source": "s", "DetailType": "d", "Detail": "{}"}]},
        {"action": "events:PutEvents", "resource": "arn:aws:events:*:*:event-bus/default"},
        "AccessDeniedException",
        400,
        f"events:PutEvents on resource: arn:aws:events:{R}:{A}:event-bus/default",
    ),
    (
        "secretsmanager",
        "get_secret_value",
        {"SecretId": "db"},
        {"action": "secretsmanager:GetSecretValue", "resource": "arn:aws:secretsmanager:*:*:secret:db-??????"},
        "AccessDeniedException",
        400,
        "secretsmanager:GetSecretValue on resource: db because",
    ),
    (
        "kinesis",
        "put_record",
        {"StreamName": "s", "Data": b"x", "PartitionKey": "k"},
        {"action": "kinesis:Put*", "resource": "arn:aws:kinesis:*:*:stream/s"},
        "AccessDeniedException",
        400,
        f"kinesis:PutRecord on resource: arn:aws:kinesis:{R}:{A}:stream/s",
    ),
    (
        "ssm",
        "get_parameter",
        {"Name": "/prod/db"},
        {"action": "ssm:GetParameter", "resource": "arn:aws:ssm:*:*:parameter/prod/*"},
        "AccessDeniedException",
        400,
        f"ssm:GetParameter on resource: arn:aws:ssm:{R}:{A}:parameter/prod/db",
    ),
    (
        "stepfunctions",
        "start_execution",
        {"stateMachineArn": f"arn:aws:states:{R}:{A}:stateMachine:m"},
        {"action": "states:StartExecution", "resource": f"arn:aws:states:{R}:{A}:stateMachine:m"},
        "AccessDeniedException",
        400,
        f"states:StartExecution on resource: arn:aws:states:{R}:{A}:stateMachine:m",
    ),
    (
        "textract",
        "detect_document_text",
        {"Document": {"Bytes": b"x"}},
        {"action": "textract:DetectDocumentText"},
        "AccessDeniedException",
        400,
        "textract:DetectDocumentText because",
    ),
    ("iam", "list_users", {}, {"action": "iam:ListUsers"}, "AccessDenied", 403, "iam:ListUsers"),
    (
        "ec2",
        "describe_instances",
        {},
        {"action": "ec2:describe*"},
        "UnauthorizedOperation",
        403,
        "ec2:DescribeInstances",
    ),
    (
        "cloudwatch",
        "put_metric_data",
        {"Namespace": "n"},
        {"action": "cloudwatch:PutMetricData"},
        "AccessDenied",
        403,
        "cloudwatch:PutMetricData",
    ),
]


@pytest.mark.parametrize("service,call,params,rule,code,status,text", SHAPES, ids=str_id)
def test_each_service_answers_in_its_own_shape(service, call, params, rule, code, status, text):
    with kit(deny=[rule]) as k:
        r = refused(getattr(client(service), call), **params)
        assert [c.stub for c in k.calls] == ["access"]
    assert (r["Error"]["Code"], r["ResponseMetadata"]["HTTPStatusCode"]) == (code, status)
    assert r["Error"]["Message"] == "Forbidden" if text is None else f"{USER} {text}" in r["Error"]["Message"]


def test_the_modeled_exception_catches_it():
    lam = client("lambda")
    sns = client("sns")
    with kit(deny=[{"action": "sns:publish"}]), pytest.raises(sns.exceptions.AuthorizationErrorException):
        sns.publish(TopicArn=f"arn:aws:sns:{R}:{A}:t", Message="x")
    with kit(deny=[{"action": "lambda:*"}]), pytest.raises(ClientError, match="lambda:InvokeFunction"):
        lam.invoke(FunctionName="f")


def test_a_rule_comes_before_a_stub_and_leaves_other_resources_alone():
    stub = {"service": "dynamodb", "operation": "GetItem", "response": {}}
    with kit(aws=[stub], deny=[{"action": "dynamodb:Get*", "resource": "arn:aws:dynamodb:*:*:table/ord*"}]):
        ddb = client("dynamodb")
        assert "Item" not in ddb.get_item(TableName="stock", Key={"pk": {"S": "1"}})
        refused(ddb.get_item, TableName="orders", Key={"pk": {"S": "1"}})


def test_a_rule_no_call_hit_fails_the_test_like_an_unused_stub():
    rule = {"action": "sqs:DeleteMessage"}
    with pytest.raises(MockError, match=r"unused stub inline#deny\[0\] \(deny sqs:DeleteMessage\)"), kit(deny=[rule]):
        pass
    with kit(deny=[{**rule, "lenient": True}]):
        pass


def test_a_rule_that_could_not_be_compared_says_why_it_is_unused():
    rule = {"action": "kinesis:GetRecords", "resource": "arn:aws:kinesis:*:*:stream/s"}
    stub = {"service": "kinesis", "operation": "GetRecords", "response": {"Records": []}}
    with pytest.raises(MockError, match="kinesis.GetRecords does not say which resource"), kit(aws=[stub], deny=[rule]):
        client("kinesis").get_records(ShardIterator="i")


def test_code_that_swallows_the_refusal_is_named_beside_the_unused_stub():
    stub = {"service": "sqs", "operation": "SendMessage", "response": {}}
    said = r"(?s)unused stub.*sqs.SendMessage got AccessDenied from mockkit: .*sqs:SendMessage on arn:.*:jobs is ref"
    with pytest.raises(MockError, match=said), kit(aws=[stub], deny=[{"action": "sqs:SendMessage"}]):
        refused(client("sqs").send_message, QueueUrl="https://x/123456789012/jobs", MessageBody="x")


def test_kit_deny_and_the_arguments_of_kit():
    with Kit(settle=0, deny=[{"action": "s3:DeleteObject"}]) as k:
        k.deny("sqs:SendMessage", "arn:aws:sqs:*:*:jobs")
        refused(client("s3").delete_object, Bucket="b", Key="k")
        refused(client("sqs").send_message, QueueUrl=f"https://sqs.{R}.amazonaws.com/{A}/jobs", MessageBody="x")
    with pytest.raises(MockError, match="AWS stubs are off"):
        Kit(aws=False, deny=[{"action": "s3:DeleteObject"}])


@pytest.mark.parametrize(
    "rule,says",
    [
        ({"action": "dynamodb:PutItems"}, "did you mean .*dynamodb:PutItem"),
        ({"action": "dynamo:PutItem"}, "no boto3 service has the IAM prefix 'dynamo'; did you mean .*dynamodb"),
        ({"action": "s3:ListObjectsV2"}, "AWS checks ListObjectsV2 for s3:ListBucket"),
        ({"action": "lambda:Invoke"}, "AWS checks Invoke for lambda:InvokeFunction"),
        ({"action": "iam:PassRole"}, "no operation is checked for iam:PassRole"),
        ({"action": "sts:GetCallerIdentity"}, "no operation is checked for sts:GetCallerIdentity"),
        ({"action": "PutItem"}, '`action` is like "dynamodb:PutItem"'),
        ({"action": "dynamodb:PutItem", "resource": "orders"}, '`resource` is "\\*" or an ARN'),
        ({"action": "dynamodb:PutItem", "resource": "arn:aws:dynamodb:*:*:orders"}, "can never match.*table/\\*"),
        ({"action": "s3:ListBucket", "resource": "arn:aws:s3:::b/*"}, "can never match: .* is arn:aws:s3:::\\*"),
        ({"action": "s3:GetObject", "resource": "arn:aws:s3:::b"}, "can never match"),
        ({"action": "secretsmanager:GetSecretValue", "resource": "arn:aws:secretsmanager:*:*:secret:db"}, r"\?{6}"),
        ({"action": "dynamodb:ListTables", "resource": TABLE}, 'without resource types takes only "\\*"'),
        ({"action": "kms:Decrypt", "resource": "arn:aws:kms:*:*:key/k"}, 'only "resource": "\\*" is accepted'),
        ({"action": "dynamodb:PutItem", "resorce": "*"}, "a rule has `action`"),
        ({"action": "dynamodb:PutItem", "lenient": "yes"}, "`lenient` must be true or false"),
        ("dynamodb:PutItem", "a rule has `action`"),
    ],
)
def test_a_rule_that_can_never_match_does_not_load(rule, says):
    with pytest.raises(MockError, match=says):
        Kit(deny=[rule])


def test_deny_must_be_a_list_and_a_broken_file_leaves_nothing_behind(tmp_path):
    k = Kit(settle=0)
    with pytest.raises(MockError, match="`deny` must be a list"):
        k.load_doc({"deny": {"action": "s3:GetObject"}})
    (tmp_path / "x.json").write_text(json.dumps({"deny": [{"action": "s3:GetObject"}], "expect": {"queues": 1}}))
    with pytest.raises(MockError):
        k.load(tmp_path / "x.json")
    assert k.aws.access.deny == []


# -- what a request needs --------------------------------------------------------------------------------------
def t(name):
    return f"arn:aws:dynamodb:{R}:{A}:table/{name}"


NEEDS = [
    ("dynamodb", "Query", {"TableName": "t", "IndexName": "i"}, [("Query", t("t/index/i"))]),
    ("dynamodb", "GetItem", {"TableName": t("t")}, [("GetItem", t("t"))]),
    (
        "dynamodb",
        "BatchWriteItem",
        {"RequestItems": {"a": [], "b": []}},
        [("BatchWriteItem", t("a")), ("BatchWriteItem", t("b"))],
    ),
    (
        "dynamodb",
        "TransactWriteItems",
        {"TransactItems": [{"Put": {"TableName": "a"}}, {"ConditionCheck": {"TableName": "b"}}]},
        [("PutItem", t("a")), ("ConditionCheckItem", t("b"))],
    ),
    ("dynamodb", "TransactGetItems", {"TransactItems": [{"Get": {"TableName": "a"}}]}, [("GetItem", t("a"))]),
    (
        "dynamodb",
        "ExecuteStatement",
        {"Statement": 'select a, "from" from "Mu.sic"."ix" where b=1'},
        [("PartiQLSelect", t("Mu.sic/index/ix"))],
    ),
    (
        "dynamodb",
        "ExecuteStatement",
        {"Statement": "INSERT INTO Music VALUE {'a': 1}"},
        [("PartiQLInsert", t("Music"))],
    ),
    (
        "dynamodb",
        "ExecuteTransaction",
        {"TransactStatements": [{"Statement": 'UPDATE "a" SET x=1'}, {"Statement": 'DELETE FROM "b" WHERE x=1'}]},
        [("PartiQLUpdate", t("a")), ("PartiQLDelete", t("b"))],
    ),
    ("dynamodb", "ListTables", {}, [("ListTables", "*")]),
    ("s3", "GetObject", {"Bucket": "b", "Key": "k", "VersionId": "1"}, [("GetObjectVersion", "arn:aws:s3:::b/k")]),
    (
        "s3",
        "PutObjectTagging",
        {"Bucket": "b", "Key": "k", "VersionId": "1"},
        [("PutObjectVersionTagging", "arn:aws:s3:::b/k")],
    ),
    (
        "s3",
        "CopyObject",
        {"Bucket": "to", "Key": "k", "CopySource": "from/a%20b?versionId=7"},
        [("GetObjectVersion", "arn:aws:s3:::from/a b"), ("PutObject", "arn:aws:s3:::to/k")],
    ),
    (
        "s3",
        "CopyObject",
        {"Bucket": "to", "Key": "k", "CopySource": {"Bucket": "from", "Key": "a"}},
        [("GetObject", "arn:aws:s3:::from/a"), ("PutObject", "arn:aws:s3:::to/k")],
    ),
    ("s3", "UploadPart", {"Bucket": "b", "Key": "k"}, [("PutObject", "arn:aws:s3:::b/k")]),
    ("s3", "ListBuckets", {}, [("ListAllMyBuckets", "*")]),
    (
        "sqs",
        "SendMessageBatch",
        {"QueueUrl": "https://sqs/111122223333/q"},
        [("SendMessage", f"arn:aws:sqs:{R}:111122223333:q")],
    ),
    ("sqs", "GetQueueUrl", {"QueueName": "q"}, [("GetQueueUrl", f"arn:aws:sqs:{R}:{A}:q")]),
    (
        "sns",
        "Unsubscribe",
        {"SubscriptionArn": f"arn:aws:sns:{R}:{A}:t:0-1"},
        [("Unsubscribe", f"arn:aws:sns:{R}:{A}:t")],
    ),
    (
        "lambda",
        "Invoke",
        {"FunctionName": "f", "Qualifier": "PROD"},
        [("InvokeFunction", f"arn:aws:lambda:{R}:{A}:function:f:PROD")],
    ),
    (
        "lambda",
        "Invoke",
        {"FunctionName": "111122223333:function:f"},
        [("InvokeFunction", f"arn:aws:lambda:{R}:111122223333:function:f")],
    ),
    (
        "events",
        "PutTargets",
        {"Rule": "r", "EventBusName": "bus"},
        [("PutTargets", f"arn:aws:events:{R}:{A}:rule/bus/r")],
    ),
    ("events", "PutRule", {"Name": "r"}, [("PutRule", f"arn:aws:events:{R}:{A}:rule/r")]),
    (
        "ssm",
        "GetParameters",
        {"Names": ["a", "/b:3"]},
        [("GetParameters", f"arn:aws:ssm:{R}:{A}:parameter/a"), ("GetParameters", f"arn:aws:ssm:{R}:{A}:parameter/b")],
    ),
    ("ssm", "SendCommand", {"DocumentName": "d"}, [("SendCommand", None)]),
    ("kms", "Decrypt", {}, [("Decrypt", None)]),
    ("s3", "CreateSession", {"Bucket": "b"}, []),
]


@pytest.mark.parametrize("service,op,params,wanted", NEEDS, ids=str_id)
def test_the_permissions_a_request_needs(service, op, params, wanted):
    assert [(n.action.split(":")[1], n.resource) for n in needs(service, op, params, R)] == wanted


def test_china_and_govcloud_have_their_own_partition():
    assert needs("sqs", "ListQueues", {}, "cn-north-1")[0].resource == "*"
    assert needs("dynamodb", "GetItem", {"TableName": "t"}, "cn-north-1")[0].resource.startswith("arn:aws-cn:dynamodb:")


# -- batches whose entries are answered alone ------------------------------------------------------------------
def test_deleting_many_objects_answers_each_key():
    objects = [{"Key": "a"}, {"Key": "b", "VersionId": "1"}]
    with kit(deny=[{"action": "s3:DeleteObject*", "resource": "arn:aws:s3:::b/*"}]) as k:
        r = client("s3").delete_objects(Bucket="b", Delete={"Objects": objects})
        assert k.aws.refused
    assert r["Errors"] == [{**o, "Code": "AccessDenied", "Message": "Access Denied"} for o in objects]
    assert r["ResponseMetadata"]["HTTPStatusCode"] == 200


def test_statements_and_secrets_of_a_batch():
    with kit(deny=[{"action": "dynamodb:PartiQLSelect"}, {"action": "secretsmanager:GetSecretValue"}]):
        r = client("dynamodb").batch_execute_statement(Statements=[{"Statement": 'SELECT * FROM "t" WHERE a=1'}])
        assert r["Responses"][0]["Error"]["Code"] == "AccessDenied"
        s = client("secretsmanager").batch_get_secret_value(SecretIdList=["db"])
        assert s["SecretValues"] == [] and s["Errors"][0]["SecretId"] == "db"
        assert "secretsmanager:GetSecretValue" in s["Errors"][0]["Message"]


def test_a_batch_that_is_refused_in_part_is_not_answered_with_a_guess():
    k = kit(deny=[{"action": "s3:DeleteObject", "resource": "arn:aws:s3:::b/a"}])
    with k, pytest.raises(MockError, match="1 of 2 entries are refused"):
        client("s3").delete_objects(Bucket="b", Delete={"Objects": [{"Key": "a"}, {"Key": "b"}]})


# -- a policy document -----------------------------------------------------------------------------------------
LIST = {"service": "dynamodb", "operation": "ListTables", "response": {"TableNames": []}}
GET = {"service": "s3", "operation": "GetObject", "response": {"Body": "x"}}


def test_what_no_statement_allows_is_refused_and_a_deny_wins():
    doc = policy(allow("s3:*"), allow("s3:GetObject", resource="arn:aws:s3:::b/secret/*", effect="Deny"))
    with kit(aws=[GET], policy=doc):
        s3 = client("s3")
        s3.get_object(Bucket="b", Key="open/a")
        said = refused(s3.get_object, Bucket="b", Key="secret/a")["Error"]["Message"]
        assert said.endswith("with an explicit deny in an identity-based policy")
        said = refused(client("dynamodb").list_tables)["Error"]["Message"]
        assert said.endswith("because no identity-based policy allows the dynamodb:ListTables action")


def test_not_action_and_not_resource():
    doc = policy({"Effect": "Allow", "NotAction": "iam:*", "NotResource": ["arn:aws:s3:::private/*"]})
    with kit(aws=[GET], policy=doc):
        client("s3").get_object(Bucket="b", Key="k")
        refused(client("s3").get_object, Bucket="private", Key="k")
        refused(client("iam").list_users)


def test_a_specific_arn_does_not_allow_an_action_without_resource_types():
    with kit(policy=policy(allow("dynamodb:*", resource="arn:aws:dynamodb:*:*:table/*"))):
        refused(client("dynamodb").list_tables)
    with kit(aws=[LIST], policy=policy(allow("*"))):
        client("dynamodb").list_tables()


def test_get_caller_identity_needs_no_permission():
    stub = {"service": "sts", "operation": "GetCallerIdentity", "response": {"Account": A}}
    with kit(aws=[stub], policy=policy(allow("*", effect="Deny"))):
        assert client("sts").get_caller_identity()["Account"] == A


def test_what_is_not_checked_is_said_in_the_notes():
    decrypt = {"service": "kms", "operation": "Decrypt", "response": {}}
    session = {"service": "s3", "operation": "CreateSession", "response": {}}
    doc = policy(allow("kms:Decrypt", resource="arn:aws:kms:*:*:key/k"), allow("iam:PassRole", "s3:GetObjct"))
    with kit(aws=[decrypt, session], policy=doc) as k:
        client("kms").decrypt(CiphertextBlob=b"x")
        client("s3").create_session(Bucket="b")
        notes = "\n".join(k.notes())
    assert "no call is checked for iam:PassRole, s3:GetObjct" in notes
    assert "kms.Decrypt does not say which resource it uses" in notes
    assert "s3.CreateSession was not checked against the policy" in notes


def test_a_policy_file_is_read_next_to_the_mock_file(tmp_path):
    (tmp_path / "mocks").mkdir()
    (tmp_path / "role.json").write_text(json.dumps(policy(allow("s3:GetObject"))))
    (tmp_path / "mocks/x.json").write_text(json.dumps({"aws": [GET], "policy": "../role.json"}))
    with Kit("mocks/x.json", base=tmp_path, settle=0):
        client("s3").get_object(Bucket="b", Key="k")
        r = refused(client("s3").put_object, Bucket="b", Key="k")
        assert "role.json (no statement allows it)" in r["ResponseMetadata"]["HTTPHeaders"]["x-mockkit-access"]
    with pytest.raises(MockError, match="policy: "):
        Kit(policy="nowhere.json")


@pytest.mark.parametrize(
    "doc,says",
    [
        (policy(allow("s3:*", Condition={"Bool": {"aws:SecureTransport": "true"}})), "`Condition` is not evaluated"),
        (policy({**allow("s3:*"), "Principal": "*"}), "belongs to a resource"),
        (policy(allow("s3:*", resource="arn:aws:s3:::b/${aws:username}/*")), "policy variables"),
        (policy({"Effect": "Allow", "Action": "s3:*"}), "one of `Resource` and `NotResource`"),
        (policy({**allow("s3:*"), "NotAction": "s3:*"}), "one of `Action` and `NotAction`"),
        (policy(allow("s3:*", effect="allow")), "`Effect` is Allow or Deny"),
        (policy(allow("s3")), "`Action` takes"),
        (policy(allow("s3:*", resource="b")), "`Resource` takes"),
        (policy(allow("s3:*", Resorce="b")), "unknown key"),
        ({"Version": "2012-10-17"}, "must be an IAM policy document"),
        ([], "must be an IAM policy document"),
    ],
)
def test_a_policy_mockkit_cannot_evaluate_does_not_load(doc, says):
    with pytest.raises(MockError, match=says):
        Kit(policy=doc)


@pytest.mark.parametrize(
    "pattern,arn,fits",
    [
        ("arn:aws:s3:::b/*/x/*", "arn:aws:s3:::b/1/2/x/3/o.jpg", True),
        ("arn:aws:s3:::b/*/x/*", "arn:aws:s3:::b/x/o.jpg", False),
        ("arn:aws:lambda:*:*:function:f*", f"arn:aws:lambda:{R}:{A}:function:f1:PROD", True),
        ("arn:aws:lambda:*:*:function:f", f"arn:aws:lambda:{R}:{A}:function:f:PROD", False),
        ("arn:aws:lambda:*:*:function:f*x", f"arn:aws:lambda:{R}:{A}:function:f:x", False),
        ("arn:aws:dynamodb:*:*:table/Order?", t("Orders"), True),
        ("arn:aws:dynamodb:*:*:table/orders", t("Orders"), False),
        ("arn:aws:dynamodb:*:*:table/a.b", t("axb"), False),
    ],
)
def test_wildcards_in_an_arn(pattern, arn, fits):
    from mockkit.access import _covers

    assert _covers(pattern, arn) is fits


def test_an_outer_mock_refuses_too_and_recording_asks_nobody():
    with kit(deny=[{"action": "dynamodb:ListTables"}]), AwsMock([{**LIST, "lenient": True}]):
        refused(client("dynamodb").list_tables)


# -- the plugin, async clients, the docs and the schema --------------------------------------------------------
def test_the_marker_takes_both_and_the_closest_wins(pytester):
    pytester.makepyfile("""
        import boto3, pytest
        from botocore.exceptions import ClientError

        pytestmark = pytest.mark.mockkit(deny=[{"action": "s3:GetObject"}])

        @pytest.fixture
        def call(mockkit):
            def go():
                with mockkit.as_role(), pytest.raises(ClientError) as e:
                    boto3.client("sqs", region_name="eu-west-1").list_queues()
                return e.value.response["Error"]["Code"]
            return go

        @pytest.mark.mockkit(deny=[{"action": "sqs:*"}])
        def test_deny(call):
            assert call() == "AccessDenied"

        @pytest.mark.mockkit(deny=[], policy={"Statement": {"Effect": "Allow", "Action": "s3:*", "Resource": "*"}})
        def test_policy(call):
            assert call() == "AccessDenied"

        def test_the_rule_of_the_module_is_unused():
            pass
    """)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=3, errors=1)
    result.stdout.fnmatch_lines(["*unused stub Kit#deny?0? (deny s3:GetObject)*"])


def test_an_async_client_is_refused_too():
    import asyncio

    from aiobotocore.session import get_session

    async def go():
        async with get_session().create_client("sqs", region_name=R) as sqs:
            with pytest.raises(ClientError) as e:
                await sqs.list_queues()
            return e.value.response["Error"]["Code"]

    with kit(deny=[{"action": "sqs:ListQueues"}]):
        assert asyncio.run(go()) == "AccessDenied"


ROOT = Path(__file__).resolve().parent.parent


def test_the_page_shows_the_real_files_and_functions():
    from test_docs import gen_docs

    page = (ROOT / "docs/permissions.md").read_text()
    shown = re.findall(r"<!-- (file|function): ([^ ]+) -->\n```\w*\n(.*?)\n```", page, re.S)
    assert len(shown) == 3
    for kind, ref, code in shown:
        file, _, name = ref.partition("::")
        real = (ROOT / file).read_text().rstrip() if kind == "file" else gen_docs.functions(ROOT / file)[name]
        assert code == real, ref


def test_the_schema_knows_the_keys():
    schema = json.loads((ROOT / "src/mockkit/schema/mock-file.schema.json").read_text())["properties"]
    assert set(schema["deny"]["items"]["properties"]) == {"action", "resource", "lenient"} and "policy" in schema
    tables = schema["resources"]["properties"]["tables"]["additionalProperties"]["anyOf"][1]["properties"]
    assert {"key", "sort", "items", "region", "account"} <= set(tables)
    for kind in ("queues", "topics"):
        spec = schema["resources"]["properties"][kind]["items"]["anyOf"][1]
        assert {"name", "region", "account"} <= set(spec["properties"])


def test_every_action_of_the_data_file_is_reached_by_an_operation_that_exists():
    from botocore.session import get_session

    from mockkit.access import _reference

    data = _reference()
    for service, ops in data["action"].items():
        assert set(ops) <= set(get_session().get_service_model(service).operation_names), service
    assert all(page.startswith("https://docs.aws.amazon.com/") for page in data["always"].values())


# -- whose call it is (finding 9): the role is that of the code under test ----------------------------------------
SAVE_ONLY = {"Statement": {"Effect": "Allow", "Action": "dynamodb:PutItem", "Resource": "*"}}
APP = """
    import boto3

    def orders():
        return boto3.resource("dynamodb", region_name="eu-west-1").Table("orders")

    def save(pk):
        orders().put_item(Item={"pk": pk})

    def save_and_look(pk):
        save(pk)
        return orders().get_item(Key={"pk": pk})
"""


def run_with_app(pytester, body, marker=f"policy={SAVE_ONLY!r}"):
    pytester.makepyfile(app=APP)
    pytester.makepyfile(f"""
import boto3, pytest
from app import save, save_and_look
from botocore.exceptions import ClientError

pytestmark = pytest.mark.mockkit(moto=["dynamodb"], {marker})

def table():
    return boto3.resource("dynamodb", region_name="eu-west-1").Table("orders")

def read(pk="a"):
    return table().get_item(Key={{"pk": pk}}).get("Item")

@pytest.fixture(autouse=True)
def orders(mockkit):
    mockkit.table("orders", region="eu-west-1")
{body}""")
    return pytester.runpytest_subprocess("-p", "no:cacheprovider")


def test_the_tests_own_reads_are_not_the_roles(pytester):
    pytester.makeconftest("""
        import boto3, pytest

        @pytest.fixture
        def seeded(mockkit, orders):
            table = boto3.resource("dynamodb", region_name="eu-west-1").Table("orders")
            assert table.scan()["Items"] == []
    """)
    result = run_with_app(
        pytester,
        """
def test_in_the_test_file(seeded):
    save("a")
    assert read()

def test_in_given_and_then(story):
    story.given("no order yet", run=lambda: save_and_look("b"))
    story.when("an order is saved", save, "a")
    with story.then("it is there"):
        assert read() and save_and_look("c")["Item"]
""",
    )
    result.assert_outcomes(passed=2)


def test_the_code_under_test_stays_under_the_role_wherever_it_is_written(pytester):
    result = run_with_app(
        pytester,
        """
def handler(event, context):
    return read(event["pk"])

def test_code_of_another_file():
    with pytest.raises(ClientError, match="dynamodb:GetItem"):
        save_and_look("a")

def test_what_a_when_calls(story, mockkit):
    looked = story.when("somebody looks", read)
    with story.then("it is refused"):
        assert "dynamodb:GetItem" in str(looked.error)
    with story.when("somebody looks again") as again:
        read()
    with story.then("it is refused too"):
        assert "dynamodb:GetItem" in str(again.error)

def test_a_handler_in_the_test_file(mockkit):
    with pytest.raises(ClientError, match="dynamodb:GetItem"):
        mockkit.invoke(handler, {"pk": "a"})

def test_a_direct_call_on_purpose(mockkit):
    with mockkit.as_role(), pytest.raises(ClientError, match="dynamodb:GetItem"):
        read()
    assert read() is None  # after the block it is the test again

def test_as_role_in_a_then(story, mockkit):
    story.when("an order is saved", save, "a")
    with story.then("the role may not read it"), mockkit.as_role():
        with pytest.raises(ClientError, match="dynamodb:GetItem"):
            read()
""",
    )
    result.assert_outcomes(passed=5)


def test_a_rule_that_only_the_tests_own_call_meets_says_so(pytester):
    result = run_with_app(pytester, "\ndef test_a():\n    read()\n", 'deny=[{"action": "dynamodb:GetItem"}]')
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*unused stub Kit#deny?0?*dynamodb.GetItem*the test itself*mockkit.as_role()*"])


def test_a_kit_made_in_python_does_not_know_the_test_file_and_refuses_every_call():
    with Kit(settle=0, deny=[{"action": "sqs:ListQueues"}]):
        refused(client("sqs").list_queues)
