# Which AWS services work

<!-- Written by `uv run python tests/aws_walk.py --write`. Do not edit by hand: a test compares this page
     with a fresh run. -->

mockkit answers a call before it is sent, using botocore's own description of each service. The main path
needs no code per service. A few things do need their own code, and have it: event streams, waiters,
streaming bodies and DynamoDB's plain values.

We check this instead of claiming it. A script calls every operation of every service that boto3 knows:
first with no stub, which must fail and suggest a stub; then with that stub and a generated answer in it,
which must come back unchanged.

botocore 1.43.117: 434 services, 19,385 operations.

| Result | Operations |
|---|---:|
| The stub round trip passes | 19,335 |
| It passes, and the answer holds an event stream (Bedrock ConverseStream, S3 Select, ...) | 19 |
| Not checked: the script could not build a request that botocore accepts | 26 |
| Not possible: boto3 has no method for a two-way stream | 5 |
| Fails | 0 |
| **Total** | **19,385** |

So 19,354 of 19,385 operations (99.8%) pass.

> [!IMPORTANT]
> This is a round trip of a stub, not a test of AWS. It shows that mockkit takes the call, suggests a stub
> that matches, and hands your answer back in the form boto3 gives. It does not show that real AWS answers
> the way your stub says: mockkit checks an answer's field names and types, not its values.
>
> A stub answers one call and keeps nothing. Nothing is stored between calls, and no condition, permission,
> queue delivery rule or state machine is run. For that, name the service in `moto=[...]` or declare
> `resources` in the mock file ([setting up a test](setup.md)), or record real answers with
> `--mockkit-record` ([recording](recording.md)).

## Common services

The services used most in Python code, by download counts of the per-service type packages and the service
lists of moto and LocalStack (checked December 2026).

| Service | Operations | Pass | Not checked |
|---|---:|---:|---:|
| `s3` | 116 | 116 | 0 |
| `dynamodb` | 58 | 58 | 0 |
| `sts` | 11 | 11 | 0 |
| `lambda` | 88 | 88 | 0 |
| `sqs` | 23 | 23 | 0 |
| `secretsmanager` | 23 | 23 | 0 |
| `bedrock-runtime` | 11 | 10 | 1 |
| `iam` | 180 | 180 | 0 |
| `ssm` | 152 | 152 | 0 |
| `sns` | 42 | 42 | 0 |
| `kms` | 54 | 54 | 0 |
| `events` | 57 | 57 | 0 |
| `stepfunctions` | 37 | 37 | 0 |
| `logs` | 118 | 118 | 0 |
| `kinesis` | 45 | 31 | 14 |
| `ec2` | 807 | 807 | 0 |
| `rds` | 168 | 168 | 0 |
| `cloudformation` | 90 | 90 | 0 |
| `athena` | 70 | 70 | 0 |
| `cognito-idp` | 132 | 132 | 0 |
| `cloudwatch` | 55 | 55 | 0 |
| `ses` | 71 | 71 | 0 |
| `sesv2` | 116 | 116 | 0 |
| `ecs` | 88 | 88 | 0 |
| `ecr` | 58 | 58 | 0 |
| `rds-data` | 6 | 6 | 0 |
| `apigateway` | 124 | 124 | 0 |
| `dynamodbstreams` | 4 | 4 | 0 |
| `route53` | 71 | 71 | 0 |
| `cloudfront` | 167 | 167 | 0 |
| `acm` | 40 | 40 | 0 |
| `firehose` | 12 | 12 | 0 |
| `glue` | 306 | 306 | 0 |
| `batch` | 48 | 48 | 0 |
| `redshift-data` | 12 | 12 | 0 |
| `appconfigdata` | 2 | 2 | 0 |
| `comprehend` | 85 | 85 | 0 |
| `rekognition` | 75 | 75 | 0 |
| `translate` | 19 | 19 | 0 |
| `textract` | 25 | 25 | 0 |
| `opensearch` | 96 | 96 | 0 |

What people use on these services is tested too, in
[tests/test_service_features.py](../tests/test_service_features.py): paginators, waiters (no sleep while a
mock is on), `upload_file` and `download_file` with multipart, presigned URLs, `boto3.resource`, streaming
bodies, event streams, retries, error classes, async clients and botocore's own answer handlers.

## By wire format

| Wire format | Operations |
|---|---:|
| rest-json | 9,897 |
| json | 6,274 |
| query | 1,146 |
| smithy-rpc-v2-cbor | 810 |
| ec2 | 807 |
| rest-xml | 451 |

The wire format does not matter to mockkit, because no request is put on the wire.

## Operations that were not checked

The script builds the smallest request it can. For these operations botocore refused that request before
mockkit was asked (an ARN of the wrong kind, a text that is too short), so they are not counted as passing.

| Service | Operations |
|---|---|
| `bedrock-runtime` | InvokeModelWithBidirectionalStream (no boto3 method) |
| `cloudfront-keyvaluestore` | DeleteKey, DescribeKeyValueStore, GetKey, ListKeys, PutKey, UpdateKeys |
| `connecthealth` | StartMedicalScribeListeningSession (no boto3 method) |
| `kinesis` | DeleteChannel, DeleteResourcePolicy, DescribeChannel, GetResourcePolicy, ListStreamConsumers, ListTagsForResource, PutResourcePolicy, RegisterStreamConsumer, SubscribeToShard, TagResource, UntagResource, UpdateChannel, UpdateStreamMode, UpdateStreamRecordDistributionStrategy |
| `lexv2-runtime` | StartConversation (no boto3 method) |
| `mgn` | CreateNetworkMigrationDefinition, StartImportFileEnrichment |
| `partnercentral-channel` | CreateRelationship, DeleteRelationship, GetRelationship, UpdateRelationship |
| `polly` | StartSpeechSynthesisStream (no boto3 method) |
| `qbusiness` | Chat (no boto3 method) |
