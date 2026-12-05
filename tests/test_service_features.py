# ruff: noqa: E501
"""What people use on the common AWS services, each run through mockkit with stubs: paginators, waiters, S3
transfers, presigned URLs, boto3.resource, streaming bodies, event streams, retries, error classes, async clients
and botocore's own answer handlers. One function per case; docs/services.md points here."""

import io
import json
import os
import tempfile
import time
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ClientError

from mockkit import AwsMock

CASES = []


def case(fn):
    CASES.append(fn)
    return fn


def S(service, operation, response=None, match=None, **kw):
    e = {"service": service, "operation": operation, **kw}
    if response is not None:
        e["response"] = response
    if match is not None:
        e["match"] = match
    return e


def c(name, **kw):
    return boto3.client(name, **kw)


@case
def s3_paginator_two_pages():
    stubs = [
        S(
            "s3",
            "ListObjectsV2",
            {"Contents": [{"Key": "a"}], "IsTruncated": True, "NextContinuationToken": "t"},
            {"Bucket": "b", "ContinuationToken": {"$exists": False}},
        ),
        S(
            "s3",
            "ListObjectsV2",
            {"Contents": [{"Key": "b"}], "IsTruncated": False},
            {"Bucket": "b", "ContinuationToken": "t"},
        ),
    ]
    with AwsMock(stubs) as m:
        keys = [
            o["Key"]
            for p in c("s3").get_paginator("list_objects_v2").paginate(Bucket="b")
            for o in p.get("Contents", [])
        ]
        assert keys == ["a", "b"], keys
        assert m.unused() == []


@case
def dynamodb_paginator_query():
    stubs = [
        S(
            "dynamodb",
            "Query",
            {"Items": [{"pk": "a"}], "LastEvaluatedKey": {"pk": "a"}},
            {"ExclusiveStartKey": {"$exists": False}},
            plain=True,
        ),
        S("dynamodb", "Query", {"Items": [{"pk": "b"}]}, {"ExclusiveStartKey": {"pk": "a"}}, plain=True),
    ]
    with AwsMock(stubs):
        pages = (
            c("dynamodb")
            .get_paginator("query")
            .paginate(TableName="t", KeyConditionExpression="pk = :p", ExpressionAttributeValues={":p": {"S": "a"}})
        )
        assert sum(len(p["Items"]) for p in pages) == 2


@case
def waiter_first_try():
    with AwsMock([S("dynamodb", "DescribeTable", {"Table": {"TableStatus": "ACTIVE"}})]):
        t = time.time()
        c("dynamodb").get_waiter("table_exists").wait(TableName="t")
        assert time.time() - t < 2


@case
def waiter_second_try_is_fast():
    stubs = [
        S("dynamodb", "DescribeTable", {"Table": {"TableStatus": "CREATING"}}, times=1),
        S("dynamodb", "DescribeTable", {"Table": {"TableStatus": "ACTIVE"}}),
    ]
    with AwsMock(stubs):
        t = time.time()
        c("dynamodb").get_waiter("table_exists").wait(TableName="t", WaiterConfig={"MaxAttempts": 3})
        took = time.time() - t
        assert took < 5, f"the waiter slept {took:.0f} s between tries (its real delay)"


@case
def waiter_on_error_code():
    stubs = [
        S("s3", "HeadObject", error={"code": "404", "status": 404}, times=1),
        S("s3", "HeadObject", {"ContentLength": 1}),
    ]
    with AwsMock(stubs):
        t = time.time()
        c("s3").get_waiter("object_exists").wait(Bucket="b", Key="k", WaiterConfig={"Delay": 0})
        assert time.time() - t < 5


@case
def s3_upload_file_small():
    with tempfile.NamedTemporaryFile(suffix=".txt") as f:
        f.write(b"hello")
        f.flush()
        with AwsMock([S("s3", "PutObject", {"ETag": '"e"'}, {"Bucket": "b", "Key": "k"})]) as m:
            c("s3").upload_file(f.name, "b", "k")
            assert m.unused() == []


@case
def s3_upload_fileobj():
    with AwsMock([S("s3", "PutObject", {"ETag": '"e"'})]):
        c("s3").upload_fileobj(io.BytesIO(b"hello"), "b", "k")


@case
def s3_upload_file_multipart_9mb():
    with tempfile.NamedTemporaryFile() as f:
        f.write(b"x" * (9 * 1024 * 1024))
        f.flush()
        stubs = [
            S("s3", "CreateMultipartUpload", {"UploadId": "u"}),
            S("s3", "UploadPart", {"ETag": '"p"'}),
            S("s3", "CompleteMultipartUpload", {"ETag": '"e"'}),
        ]
        with AwsMock(stubs) as m:
            c("s3").upload_file(f.name, "b", "k")
            assert [x["operation"] for x in m.calls].count("UploadPart") == 2


@case
def s3_download_file():
    stubs = [
        S("s3", "HeadObject", {"ContentLength": 5, "ETag": '"e"'}),
        S("s3", "GetObject", {"Body": "hello", "ContentLength": 5, "ETag": '"e"'}),
    ]
    with tempfile.TemporaryDirectory() as d, AwsMock(stubs):
        c("s3").download_file("b", "k", d + "/out")
        assert Path(d, "out").read_text() == "hello"


@case
def s3_download_fileobj():
    stubs = [
        S("s3", "HeadObject", {"ContentLength": 5, "ETag": '"e"'}),
        S("s3", "GetObject", {"Body": "hello", "ContentLength": 5, "ETag": '"e"'}),
    ]
    with AwsMock(stubs):
        b = io.BytesIO()
        c("s3").download_fileobj("b", "k", b)
        assert b.getvalue() == b"hello"


@case
def s3_get_object_body_lines():
    with AwsMock([S("s3", "GetObject", {"Body": "a\nb\n"})]):
        body = c("s3").get_object(Bucket="b", Key="k")["Body"]
        assert list(body.iter_lines()) == [b"a", b"b"]


@case
def s3_presigned_url_offline():
    with AwsMock([]) as m:
        url = c("s3").generate_presigned_url("get_object", Params={"Bucket": "b", "Key": "k"})
        assert "Signature" in url and m.calls == [], url


@case
def s3_resource_objects_all():
    with AwsMock([S("s3", "ListObjects", {"Contents": [{"Key": "a"}]})]):
        assert [o.key for o in boto3.resource("s3").Bucket("b").objects.all()] == ["a"]


@case
def s3_resource_object_get_put():
    with AwsMock([S("s3", "PutObject", {}), S("s3", "GetObject", {"Body": "hi"})]):
        o = boto3.resource("s3").Object("b", "k")
        o.put(Body=b"hi")
        assert o.get()["Body"].read() == b"hi"


@case
def dynamodb_resource_query_condition():
    from boto3.dynamodb.conditions import Key

    with AwsMock([S("dynamodb", "Query", {"Items": [{"pk": "a", "n": 2}]}, plain=True)]):
        items = boto3.resource("dynamodb").Table("t").query(KeyConditionExpression=Key("pk").eq("a"))["Items"]
        assert items[0]["n"] == 2


@case
def dynamodb_batch_writer():
    with AwsMock([S("dynamodb", "BatchWriteItem", {})]) as m:
        with boto3.resource("dynamodb").Table("t").batch_writer() as b:
            b.put_item(Item={"pk": "a"})
            b.put_item(Item={"pk": "b"})
        assert len(m.calls) == 1


@case
def sqs_resource_send_receive():
    stubs = [
        S("sqs", "GetQueueUrl", {"QueueUrl": "https://sqs.us-east-1.amazonaws.com/1/q"}),
        S("sqs", "SendMessage", {"MessageId": "m"}),
        S("sqs", "ReceiveMessage", {"Messages": [{"MessageId": "m", "ReceiptHandle": "r", "Body": "hi"}]}),
    ]
    with AwsMock(stubs):
        q = boto3.resource("sqs").get_queue_by_name(QueueName="q")
        q.send_message(MessageBody="hi")
        assert [x.body for x in q.receive_messages()] == ["hi"]


@case
def sqs_md5_in_answer_not_checked_wrongly():
    with AwsMock([S("sqs", "SendMessage", {"MessageId": "m", "MD5OfMessageBody": "0" * 32})]):
        c("sqs").send_message(QueueUrl="https://sqs.us-east-1.amazonaws.com/1/q", MessageBody="hi")


@case
def lambda_invoke_payload():
    with AwsMock([S("lambda", "Invoke", {"StatusCode": 200, "Payload": {"ok": True}})]):
        assert json.load(c("lambda").invoke(FunctionName="f", Payload=b"{}")["Payload"]) == {"ok": True}


@case
def modeled_exception_class():
    with AwsMock([S("dynamodb", "PutItem", error={"code": "ConditionalCheckFailedException", "message": "no"})]):
        d = c("dynamodb")
        try:
            d.put_item(TableName="t", Item={"pk": {"S": "a"}})
            raise AssertionError("no error")
        except d.exceptions.ConditionalCheckFailedException as e:
            assert e.response["Error"]["Message"] == "no"


@case
def throttle_then_success_retries():
    stubs = [
        S("dynamodb", "GetItem", error={"code": "ThrottlingException", "status": 400}, times=1),
        S("dynamodb", "GetItem", {}),
    ]
    with AwsMock(stubs) as m:
        c("dynamodb").get_item(TableName="t", Key={"pk": {"S": "a"}})
        assert len(m.calls) == 2


@case
def sts_identity_and_assume_role_then_new_client():
    stubs = [
        S("sts", "GetCallerIdentity", {"Account": "123456789012"}),
        S(
            "sts",
            "AssumeRole",
            {
                "Credentials": {
                    "AccessKeyId": "ASIAAAAAAAAAAAAAAAAA",
                    "SecretAccessKey": "S",
                    "SessionToken": "T",
                    "Expiration": "2030-01-01T00:00:00Z",
                }
            },
        ),
        S("s3", "ListBuckets", {"Buckets": []}),
    ]
    with AwsMock(stubs):
        s = c("sts")
        assert s.get_caller_identity()["Account"] == "123456789012"
        cr = s.assume_role(RoleArn="arn:aws:iam::123456789012:role/r", RoleSessionName="xx")["Credentials"]
        s3 = boto3.client(
            "s3",
            aws_access_key_id=cr["AccessKeyId"],
            aws_secret_access_key=cr["SecretAccessKey"],
            aws_session_token=cr["SessionToken"],
        )
        assert s3.list_buckets()["Buckets"] == []


@case
def secrets_ssm_kms():
    stubs = [
        S("secretsmanager", "GetSecretValue", {"SecretString": '{"u": "p"}'}),
        S("ssm", "GetParameter", {"Parameter": {"Value": "v"}}),
        S("ssm", "GetParametersByPath", {"Parameters": [{"Name": "/a/b", "Value": "v"}]}),
        S("kms", "Encrypt", {"CiphertextBlob": "AAE="}),
        S("kms", "Decrypt", {"Plaintext": "aGk="}),
        S("kms", "GenerateDataKey", {"Plaintext": "aGk=", "CiphertextBlob": "AAE="}),
    ]
    with AwsMock(stubs):
        assert json.loads(c("secretsmanager").get_secret_value(SecretId="s")["SecretString"]) == {"u": "p"}
        assert c("ssm").get_parameter(Name="p")["Parameter"]["Value"] == "v"
        assert len(list(c("ssm").get_paginator("get_parameters_by_path").paginate(Path="/a"))) == 1
        k = c("kms")
        assert k.encrypt(KeyId="k", Plaintext=b"hi")["CiphertextBlob"] == b"\x00\x01"
        assert k.decrypt(CiphertextBlob=b"\x00\x01")["Plaintext"] == b"hi"
        assert k.generate_data_key(KeyId="k", KeySpec="AES_256")["Plaintext"] == b"hi"


@case
def messaging_sns_events_sfn_kinesis_firehose_ses():
    stubs = [
        S("sns", "Publish", {"MessageId": "m"}),
        S("events", "PutEvents", {"FailedEntryCount": 0, "Entries": [{"EventId": "e"}]}),
        S("stepfunctions", "StartExecution", {"executionArn": "arn:x", "startDate": "2026-01-01T00:00:00Z"}),
        S(
            "stepfunctions",
            "DescribeExecution",
            {
                "status": "SUCCEEDED",
                "output": "{}",
                "executionArn": "arn:x",
                "stateMachineArn": "arn:m",
                "startDate": "2026-01-01T00:00:00Z",
            },
        ),
        S("kinesis", "PutRecord", {"ShardId": "s", "SequenceNumber": "1"}),
        S("kinesis", "PutRecords", {"FailedRecordCount": 0, "Records": [{"SequenceNumber": "1", "ShardId": "s"}]}),
        S("firehose", "PutRecord", {"RecordId": "r"}),
        S("ses", "SendEmail", {"MessageId": "m"}),
        S("sesv2", "SendEmail", {"MessageId": "m"}),
    ]
    with AwsMock(stubs) as m:
        c("sns").publish(TopicArn="arn:aws:sns:us-east-1:123456789012:t", Message="hi")
        c("events").put_events(Entries=[{"Source": "a", "DetailType": "b", "Detail": "{}"}])
        sf = c("stepfunctions")
        sf.start_execution(stateMachineArn="arn:aws:states:us-east-1:123456789012:stateMachine:m", input="{}")
        assert sf.describe_execution(executionArn="arn:x")["status"] == "SUCCEEDED"
        c("kinesis").put_record(StreamName="s", Data=b"x", PartitionKey="p")
        c("kinesis").put_records(StreamName="s", Records=[{"Data": b"x", "PartitionKey": "p"}])
        c("firehose").put_record(DeliveryStreamName="d", Record={"Data": b"x"})
        c("ses").send_email(
            Source="a@b.c",
            Destination={"ToAddresses": ["d@e.f"]},
            Message={"Subject": {"Data": "s"}, "Body": {"Text": {"Data": "b"}}},
        )
        c("sesv2").send_email(
            FromEmailAddress="a@b.c",
            Destination={"ToAddresses": ["d@e.f"]},
            Content={"Simple": {"Subject": {"Data": "s"}, "Body": {"Text": {"Data": "b"}}}},
        )
        assert m.unused() == []


@case
def observability_cloudwatch_logs():
    stubs = [
        S("cloudwatch", "PutMetricData"),
        S(
            "cloudwatch",
            "GetMetricData",
            {"MetricDataResults": [{"Id": "a", "Values": [1.0], "Timestamps": ["2026-01-01T00:00:00Z"]}]},
        ),
        S("logs", "PutLogEvents", {"nextSequenceToken": "t"}),
        S("logs", "FilterLogEvents", {"events": [{"message": "hi"}]}),
        S("logs", "StartQuery", {"queryId": "q"}),
        S("logs", "GetQueryResults", {"status": "Complete", "results": [[{"field": "@message", "value": "hi"}]]}),
    ]
    with AwsMock(stubs) as m:
        cw = c("cloudwatch")
        cw.put_metric_data(Namespace="n", MetricData=[{"MetricName": "m", "Value": 1.0}])
        from datetime import datetime

        cw.get_metric_data(
            MetricDataQueries=[{"Id": "a", "Expression": "x"}],
            StartTime=datetime(2026, 1, 1),
            EndTime=datetime(2026, 1, 2),
        )
        lg = c("logs")
        lg.put_log_events(logGroupName="g", logStreamName="s", logEvents=[{"timestamp": 1, "message": "hi"}])
        assert [
            e["message"] for p in lg.get_paginator("filter_log_events").paginate(logGroupName="g") for e in p["events"]
        ] == ["hi"]
        q = lg.start_query(logGroupName="g", startTime=1, endTime=2, queryString="fields @message")["queryId"]
        assert lg.get_query_results(queryId=q)["status"] == "Complete"
        assert m.unused() == []


@case
def data_athena_glue_rdsdata_redshiftdata():
    stubs = [
        S("athena", "StartQueryExecution", {"QueryExecutionId": "q"}),
        S("athena", "GetQueryExecution", {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}),
        S("athena", "GetQueryResults", {"ResultSet": {"Rows": [{"Data": [{"VarCharValue": "1"}]}]}}),
        S("glue", "GetTable", {"Table": {"Name": "t"}}),
        S("glue", "StartJobRun", {"JobRunId": "j"}),
        S("rds-data", "ExecuteStatement", {"records": [[{"stringValue": "a"}, {"longValue": 1}, {"isNull": True}]]}),
        S("redshift-data", "ExecuteStatement", {"Id": "i"}),
        S("redshift-data", "GetStatementResult", {"Records": [[{"stringValue": "a"}]], "TotalNumRows": 1}),
    ]
    with AwsMock(stubs) as m:
        a = c("athena")
        q = a.start_query_execution(QueryString="select 1")["QueryExecutionId"]
        assert a.get_query_execution(QueryExecutionId=q)["QueryExecution"]["Status"]["State"] == "SUCCEEDED"
        assert (
            len(
                [
                    r
                    for p in a.get_paginator("get_query_results").paginate(QueryExecutionId=q)
                    for r in p["ResultSet"]["Rows"]
                ]
            )
            == 1
        )
        g = c("glue")
        g.get_table(DatabaseName="d", Name="t")
        g.start_job_run(JobName="j")
        r = c("rds-data").execute_statement(
            resourceArn="arn:aws:rds:us-east-1:123456789012:cluster:c",
            secretArn="arn:aws:secretsmanager:us-east-1:123456789012:secret:s",
            sql="select 1",
        )
        assert r["records"][0][1]["longValue"] == 1
        rd = c("redshift-data")
        rd.execute_statement(Sql="select 1", WorkgroupName="wkg", Database="d")
        rd.get_statement_result(Id="i")
        assert m.unused() == []


@case
def compute_ec2_ecs_ecr_batch_iam_cfn_route53():
    stubs = [
        S(
            "ec2",
            "DescribeInstances",
            {"Reservations": [{"Instances": [{"InstanceId": "i-1", "State": {"Name": "running"}}]}]},
        ),
        S("ecs", "RunTask", {"tasks": [{"taskArn": "arn:t"}], "failures": []}),
        S("ecs", "DescribeTasks", {"tasks": [{"lastStatus": "STOPPED", "containers": [{"exitCode": 0}]}]}),
        S("ecr", "GetAuthorizationToken", {"authorizationData": [{"authorizationToken": "dTpw"}]}),
        S("batch", "SubmitJob", {"jobName": "j", "jobId": "1"}),
        S(
            "iam",
            "GetRole",
            {
                "Role": {
                    "Path": "/",
                    "RoleName": "r",
                    "RoleId": "AROAAAAAAAAAAAAAAAAA",
                    "Arn": "arn:aws:iam::123456789012:role/r",
                    "CreateDate": "2026-01-01T00:00:00Z",
                }
            },
        ),
        S(
            "cloudformation",
            "DescribeStacks",
            {
                "Stacks": [
                    {
                        "StackName": "s",
                        "CreationTime": "2026-01-01T00:00:00Z",
                        "StackStatus": "CREATE_COMPLETE",
                        "Outputs": [{"OutputKey": "k", "OutputValue": "v"}],
                    }
                ]
            },
        ),
        S(
            "route53",
            "ChangeResourceRecordSets",
            {"ChangeInfo": {"Id": "c", "Status": "PENDING", "SubmittedAt": "2026-01-01T00:00:00Z"}},
        ),
    ]
    with AwsMock(stubs) as m:
        e = c("ec2")
        ids = [
            i["InstanceId"]
            for p in e.get_paginator("describe_instances").paginate()
            for r in p["Reservations"]
            for i in r["Instances"]
        ]
        assert ids == ["i-1"]
        e.get_waiter("instance_running").wait(InstanceIds=["i-1"])
        ecs = c("ecs")
        ecs.run_task(cluster="c", taskDefinition="t")
        ecs.get_waiter("tasks_stopped").wait(cluster="c", tasks=["arn:t"])
        c("ecr").get_authorization_token()
        c("batch").submit_job(jobName="j", jobQueue="q", jobDefinition="d")
        c("iam").get_role(RoleName="r")
        cf = c("cloudformation")
        cf.get_waiter("stack_create_complete").wait(StackName="s")
        c("route53").change_resource_record_sets(
            HostedZoneId="Z",
            ChangeBatch={
                "Changes": [
                    {
                        "Action": "UPSERT",
                        "ResourceRecordSet": {
                            "Name": "a.b.",
                            "Type": "A",
                            "TTL": 60,
                            "ResourceRecords": [{"Value": "1.2.3.4"}],
                        },
                    }
                ]
            },
        )
        assert m.unused() == []


@case
def identity_cognito_apigw_appconfig():
    stubs = [
        S("cognito-idp", "AdminGetUser", {"Username": "u", "UserAttributes": [{"Name": "email", "Value": "a@b.c"}]}),
        S("cognito-idp", "InitiateAuth", {"AuthenticationResult": {"AccessToken": "a", "IdToken": "i"}}),
        S("apigatewaymanagementapi", "PostToConnection"),
        S("appconfigdata", "StartConfigurationSession", {"InitialConfigurationToken": "t"}),
        S(
            "appconfigdata",
            "GetLatestConfiguration",
            {"Configuration": {"flag": True}, "NextPollConfigurationToken": "n"},
        ),
    ]
    with AwsMock(stubs) as m:
        ci = c("cognito-idp")
        ci.admin_get_user(UserPoolId="us-east-1_abc", Username="u")
        ci.initiate_auth(AuthFlow="USER_PASSWORD_AUTH", ClientId="c", AuthParameters={"USERNAME": "u", "PASSWORD": "p"})
        c(
            "apigatewaymanagementapi", endpoint_url="https://abc.execute-api.us-east-1.amazonaws.com/prod"
        ).post_to_connection(ConnectionId="c", Data=b"hi")
        ad = c("appconfigdata")
        t = ad.start_configuration_session(
            ApplicationIdentifier="a", EnvironmentIdentifier="e", ConfigurationProfileIdentifier="p"
        )["InitialConfigurationToken"]
        assert json.load(ad.get_latest_configuration(ConfigurationToken=t)["Configuration"]) == {"flag": True}
        assert m.unused() == []


@case
def ai_bedrock_invoke_and_converse_comprehend_rekognition_translate_textract():
    stubs = [
        S("bedrock-runtime", "InvokeModel", {"body": {"completion": "hi"}, "contentType": "application/json"}),
        S(
            "bedrock-runtime",
            "Converse",
            {
                "output": {"message": {"role": "assistant", "content": [{"text": "hi"}]}},
                "stopReason": "end_turn",
                "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
                "metrics": {"latencyMs": 1},
            },
        ),
        S("comprehend", "DetectSentiment", {"Sentiment": "POSITIVE"}),
        S("rekognition", "DetectLabels", {"Labels": [{"Name": "Cat", "Confidence": 99.0}]}),
        S(
            "translate",
            "TranslateText",
            {"TranslatedText": "xin chao", "SourceLanguageCode": "en", "TargetLanguageCode": "vi"},
        ),
    ]
    with AwsMock(stubs) as m:
        b = c("bedrock-runtime")
        assert json.load(b.invoke_model(modelId="m", body=b"{}")["body"]) == {"completion": "hi"}
        assert (
            b.converse(modelId="m", messages=[{"role": "user", "content": [{"text": "hi"}]}])["output"]["message"][
                "content"
            ][0]["text"]
            == "hi"
        )
        c("comprehend").detect_sentiment(Text="x", LanguageCode="en")
        c("rekognition").detect_labels(Image={"Bytes": b"x"})
        c("translate").translate_text(Text="hello", SourceLanguageCode="en", TargetLanguageCode="vi")
        assert m.unused() == []


@case
def bedrock_converse_stream_event_stream():
    events = [
        {"contentBlockDelta": {"delta": {"text": "hi"}, "contentBlockIndex": 0}},
        {"messageStop": {"stopReason": "end_turn"}},
    ]
    with AwsMock([S("bedrock-runtime", "ConverseStream", {"stream": events})]):
        out = [
            e
            for e in c("bedrock-runtime").converse_stream(
                modelId="m", messages=[{"role": "user", "content": [{"text": "hi"}]}]
            )["stream"]
        ]
        assert out[0]["contentBlockDelta"]["delta"]["text"] == "hi"


@case
def bedrock_invoke_model_with_response_stream():
    with AwsMock([S("bedrock-runtime", "InvokeModelWithResponseStream", {"body": [{"chunk": {"bytes": {"a": 1}}}]})]):
        out = list(c("bedrock-runtime").invoke_model_with_response_stream(modelId="m", body=b"{}")["body"])
        assert json.loads(out[0]["chunk"]["bytes"]) == {"a": 1}


@case
def s3_select_and_kinesis_subscribe_event_streams():
    with AwsMock([S("s3", "SelectObjectContent", {"Payload": [{"Records": {"Payload": "YQ=="}}, {"End": {}}]})]):
        r = c("s3").select_object_content(
            Bucket="b",
            Key="k",
            Expression="select 1",
            ExpressionType="SQL",
            InputSerialization={"CSV": {}},
            OutputSerialization={"CSV": {}},
        )
        assert [e for e in r["Payload"]][0]["Records"]["Payload"] == b"a"


@case
def client_with_endpoint_url_is_still_mocked():
    with AwsMock([S("sqs", "ListQueues", {"QueueUrls": ["u"]})]):
        assert c("sqs", endpoint_url="http://localhost:4566").list_queues()["QueueUrls"] == ["u"]


@case
def client_made_before_the_mock_and_in_a_thread():
    import threading

    cl = c("sqs")
    out = []
    with AwsMock([S("sqs", "ListQueues", {"QueueUrls": ["u"]})]):
        t = threading.Thread(target=lambda: out.append(cl.list_queues()["QueueUrls"]))
        t.start()
        t.join()
    assert out == [["u"]], out


@case
def opensearch_domain_api_and_dynamodb_streams():
    stubs = [
        S(
            "opensearch",
            "DescribeDomain",
            {
                "DomainStatus": {
                    "DomainId": "d",
                    "DomainName": "nnn",
                    "ARN": "arn:aws:es:us-east-1:123456789012:domain/n",
                    "ClusterConfig": {},
                }
            },
        ),
        S(
            "dynamodbstreams",
            "GetRecords",
            {"Records": [{"eventName": "INSERT", "dynamodb": {"NewImage": {"pk": {"S": "a"}}}}]},
        ),
    ]
    with AwsMock(stubs):
        c("opensearch").describe_domain(DomainName="nnn")
        assert c("dynamodbstreams").get_records(ShardIterator="i")["Records"][0]["eventName"] == "INSERT"


@case
def after_call_handlers_iam_policy_and_s3_url_keys():
    stubs = [
        S("iam", "GetPolicyVersion", {"PolicyVersion": {"Document": "%7B%22Version%22%3A%20%222012-10-17%22%7D"}}),
        S("s3", "ListObjectsV2", {"Contents": [{"Key": "a%20b"}], "EncodingType": "url"}),
    ]
    with AwsMock(stubs):
        doc = c("iam").get_policy_version(PolicyArn="arn:aws:iam::123456789012:policy/pol", VersionId="v1")[
            "PolicyVersion"
        ]["Document"]
        assert doc == {"Version": "2012-10-17"}, doc
        assert c("s3").list_objects_v2(Bucket="b")["Contents"][0]["Key"] == "a b"


@case
def retry_config_max_attempts_1_does_not_retry():
    from botocore.config import Config

    stubs = [S("dynamodb", "GetItem", error={"code": "ThrottlingException"}, times=1), S("dynamodb", "GetItem", {})]
    with AwsMock(stubs) as m:
        cl = c("dynamodb", config=Config(retries={"total_max_attempts": 1, "mode": "standard"}))
        try:
            cl.get_item(TableName="t", Key={"pk": {"S": "a"}})
            raise AssertionError(f"retried although total_max_attempts=1: {len(m.calls)} calls")
        except ClientError as e:
            assert e.response["Error"]["Code"] == "ThrottlingException"


@case
def retry_attempts_in_metadata():
    stubs = [S("dynamodb", "GetItem", error={"code": "ThrottlingException"}, times=1), S("dynamodb", "GetItem", {})]
    with AwsMock(stubs):
        r = c("dynamodb").get_item(TableName="t", Key={"pk": {"S": "a"}})
        assert r["ResponseMetadata"]["RetryAttempts"] == 1, r["ResponseMetadata"]


@case
def streaming_body_full_api_and_s3_copy():
    stubs = [
        S("s3", "GetObject", {"Body": "abcdefgh\nij"}),
        S("s3", "HeadObject", {"ContentLength": 5}),
        S("s3", "CopyObject", {"CopyObjectResult": {"ETag": '"e"'}}),
    ]
    with AwsMock(stubs) as m:
        s3 = c("s3")
        body = s3.get_object(Bucket="b", Key="k")["Body"]
        with body:
            assert list(body.iter_chunks(4)) == [b"abcd", b"efgh", b"\nij"]
        assert s3.get_object(Bucket="b", Key="k")["Body"].readline() == b"abcdefgh\n"
        s3.copy({"Bucket": "a", "Key": "k"}, "b", "k2")
        assert m.unused() == []


@case
def dynamodb_resource_types_decimal_binary_set():
    from decimal import Decimal

    typed = {"Item": {"pk": {"S": "a"}, "price": {"N": "1.5"}, "tags": {"SS": ["x", "y"]}, "raw": {"B": "AAE="}}}
    with AwsMock(
        [
            S("dynamodb", "GetItem", typed, times=1),
            S("dynamodb", "GetItem", {"Item": {"pk": "a", "price": 1.5, "n": 2}}, plain=True),
        ]
    ):
        t = boto3.resource("dynamodb").Table("t")
        i = t.get_item(Key={"pk": "a"})["Item"]
        assert isinstance(i["price"], Decimal) and i["tags"] == {"x", "y"} and bytes(i["raw"]) == b"\x00\x01", i
        i = t.get_item(Key={"pk": "a"})["Item"]
        assert isinstance(i["price"], Decimal) and isinstance(i["n"], Decimal), i


@case
def local_signers_and_queue_message_delete():
    stubs = [
        S("sqs", "ReceiveMessage", {"Messages": [{"MessageId": "m", "ReceiptHandle": "rh-1", "Body": "hi"}]}),
        S("sqs", "DeleteMessage", match={"ReceiptHandle": "rh-1"}),
    ]
    with AwsMock(stubs) as m:
        post = c("s3").generate_presigned_post("b", "k")
        assert "fields" in post
        tok = c("rds").generate_db_auth_token(DBHostname="h", Port=5432, DBUsername="u")
        assert "X-Amz-Signature" in tok
        q = boto3.resource("sqs").Queue("https://sqs.us-east-1.amazonaws.com/1/q")
        for msg in q.receive_messages():
            msg.delete()
        assert m.unused() == [] and len(m.calls) == 2


@case
def endpoint_discovery_and_account_id_mode():
    from botocore.config import Config

    with AwsMock([S("timestream-query", "Query", {"QueryId": "q", "Rows": [], "ColumnInfo": []})]) as m:
        c("timestream-query").query(QueryString="select 1")
        assert [x["operation"] for x in m.calls] == ["Query"], [x["operation"] for x in m.calls]
    with AwsMock([S("dynamodb", "GetItem", {})]):
        os.environ["AWS_ACCOUNT_ID"] = "123456789012"  # mockkit_offline sets this for you
        try:
            cl = boto3.Session().client("dynamodb", config=Config(account_id_endpoint_mode="required"))
            cl.get_item(TableName="t", Key={"pk": {"S": "a"}})
        finally:
            del os.environ["AWS_ACCOUNT_ID"]


@case
def s3_checksums_request_and_response():
    stubs = [
        S("s3", "PutObject", {"ChecksumCRC32": "AAAAAA=="}),
        S("s3", "GetObject", {"Body": "hello", "ChecksumCRC32": "AAAAAA=="}),
    ]
    with AwsMock(stubs):
        s3 = c("s3")
        s3.put_object(Bucket="b", Key="k", Body=b"hello", ChecksumAlgorithm="CRC32")
        assert s3.get_object(Bucket="b", Key="k", ChecksumMode="ENABLED")["Body"].read() == b"hello"


@case
def partial_batch_failure_sqs():
    with AwsMock(
        [S("sqs", "SendMessageBatch", {"Successful": [], "Failed": [{"Id": "1", "SenderFault": True, "Code": "X"}]})]
    ):
        r = c("sqs").send_message_batch(
            QueueUrl="https://sqs.us-east-1.amazonaws.com/1/q", Entries=[{"Id": "1", "MessageBody": "a"}]
        )
        assert r["Failed"][0]["Id"] == "1"


@case
def aioboto_event_stream_and_waiter():
    import asyncio

    from aiobotocore.session import get_session

    async def go():
        async with get_session().create_client("dynamodb") as d:
            t = time.time()
            await d.get_waiter("table_exists").wait(TableName="t", WaiterConfig={"MaxAttempts": 3})
            assert time.time() - t < 5, "async waiter slept"
        async with get_session().create_client("bedrock-runtime") as b:
            r = await b.converse_stream(modelId="m", messages=[{"role": "user", "content": [{"text": "hi"}]}])
            return [e async for e in r["stream"]]

    stubs = [
        S("dynamodb", "DescribeTable", {"Table": {"TableStatus": "CREATING"}}, times=1),
        S("dynamodb", "DescribeTable", {"Table": {"TableStatus": "ACTIVE"}}),
        S("bedrock-runtime", "ConverseStream", {"stream": [{"messageStop": {"stopReason": "end_turn"}}]}),
    ]
    with AwsMock(stubs):
        assert asyncio.run(go())[0]["messageStop"]["stopReason"] == "end_turn"


@case
def event_stream_error_inside():
    from botocore.exceptions import EventStreamError

    ev = [
        {"contentBlockDelta": {"delta": {"text": "hi"}, "contentBlockIndex": 0}},
        {"throttlingException": {"message": "slow"}},
    ]
    with AwsMock([S("bedrock-runtime", "ConverseStream", {"stream": ev})]):
        got = []
        try:
            for e in c("bedrock-runtime").converse_stream(
                modelId="m", messages=[{"role": "user", "content": [{"text": "hi"}]}]
            )["stream"]:
                got.append(e)
            raise AssertionError("no error in the stream")
        except EventStreamError as e:
            assert len(got) == 1 and e.response["Error"]["Code"] == "throttlingException"


@pytest.mark.parametrize("fn", CASES, ids=lambda fn: fn.__name__)
def test_feature(fn, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    fn()
