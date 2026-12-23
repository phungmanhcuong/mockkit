# What is not tested

Some behaviour of mockkit rests on documentation, on a user's report or on a choice, and some parts of the lock and
the CI never ran for real. This page names them, says how to test each one, and what changes when the answer differs.
State: 2026-12-23. Times and costs are estimates, not measured.

| Group | Priority 1 | 2 | 3 | All |
|---|---|---|---|---|
| [Real AWS](#real-aws) | 4 | 9 | 4 | 17 |
| [GitHub](#github) | 4 | 3 | 0 | 7 |
| [The order and return services](#the-order-and-return-services) | 3 | 4 | 1 | 8 |
| [Time and scale](#time-and-scale) | 0 | 2 | 2 | 4 |
| [Other software](#other-software) | 1 | 3 | 2 | 6 |
| [Strength of the tests](#strength-of-the-tests) | 0 | 3 | 0 | 3 |
| All | 12 | 24 | 9 | 45 |

Priority 1: a wrong answer lets a common production bug pass, or the owner is blocked. 2: a rarer bug, or a wrong text
or number. 3: good to know.

## Where to start

| Time | Do | Settles |
|---|---|---|
| One hour | Steps 1 to 4 of [the owner's steps](definition-of-done.md#the-owners-steps-once): the agent's account, the policy, the label, one pull request | the first question of the group GitHub |
| One hour, with a sandbox account | The [script](#script-what-a-role-without-permissions-gets), `simulate-custom-policy` for the roles in use, `validate-state-machine-definition` for the refund workflow | access denied, the policy check, the workflow file |
| One day | `conformance/AWS-SETUP.md`, then the workflow `conformance-record` | all 19 rules that wait for AWS, and request ids for the 36 old snapshots |
| One more day | The return flow on AWS, with the alarms, through the GitLab jobs | most of the group on the order and return services |

## Known already, but not from here

The service simulators of [this family](simulators.md) hold recordings of real AWS (`ap-southeast-1`, December 2026). They
answer some questions of this page. mockkit follows them where they differed; a rule counts as verified only with a
snapshot of its own.

| Question | The recording says | mockkit |
|---|---|---|
| Lambda payload over 6 MB, or over 1 MB for `Event` | `RequestEntityTooLargeException`, 413, "6291457 byte payload is too large for the RequestResponse invocation type (limit 6291456 bytes)" | the same since this was found; before, a name that code could catch here and not on AWS |
| The JSON of a function error | also has `requestId` ([findings](https://github.com/phungmanhcuong/aws-lambda-simulator/blob/main/docs/real-lambda-findings.md)) | the same, also since then |
| An older receipt handle, after the message was received again | deletes the message ([findings](https://github.com/phungmanhcuong/aws-sqs-simulator/blob/main/docs/real-sqs-findings.md)) | the same with moto |
| A page without items and with a `LastEvaluatedKey` | happens with a filter ([findings](https://github.com/phungmanhcuong/aws-dynamodb-simulator/blob/main/docs/real-dynamodb-findings.md)) | the same |
| `BatchExecuteStatement` with 26 statements | the code is the same; the text repeats the statements after `Value` | text differs |
| 18 of the 42 [limits](limits.md) that say "not yet" | the same (code and text for 16, a page of 1,000 for two): SQS 11, DynamoDB 4, S3 3 | the same |

## Real AWS

| P | Not known | Why not here | How to test it | What it decides |
|---|---|---|---|---|
| 1 | Lambda `Invoke`, 5 cases: 202 for `Event`, 204 for `DryRun`, a function error, 6 MB, 1 MB. mockkit follows the recordings of aws-lambda-simulator for three of them (first table) | no AWS account | `uv run python -m conformance.record lambda.invoke.sync-max-6mb lambda.invoke.async-max-1mb lambda.invoke.function-error-is-200 lambda.invoke.event-is-202 lambda.invoke.dry-run-is-204`. Set `CONFORMANCE_FUNCTION_ROLE_ARN` first. About 10 min; under 1 USD | the two Lambda rows of `src/mockkit/data/limits.json`; the error JSON in `src/mockkit/aws.py` |
| 1 | A queue that triggers a function, 4 cases: several records in one event, the whole batch comes back after an error, only the listed messages come back, the fields of `context`. Two were seen by hand, without a snapshot; "the whole batch comes back" was never seen | no AWS account | `uv run python -m conformance.record lambda.sqs.batch-of-several-records lambda.sqs.whole-batch-returns lambda.sqs.batch-item-failures lambda.context.fields`. About 20 min; under 1 USD | the poller in `src/mockkit/flow.py`; [flows](flows.md) |
| 1 | S3 events, 4 cases: copy, delete, upload in parts, and how a key with a space or a slash is written. moto and mockkit differ here, and mockkit follows the documentation | no AWS account | `uv run python -m conformance.record s3.event.copy s3.event.delete s3.event.multipart-upload s3.event.key-encoding`. About 10 min; under 1 USD | `src/mockkit/events.py` and `router.py`: event name, `sequencer`, size, `%2F` or `/` |
| 1 | Whether mockkit's policy check decides as IAM does. It is a small evaluator of its own (wildcards, `NotAction`, `NotResource`, `Deny`), not compared with AWS rule by rule | no AWS account | For each role: `aws iam simulate-custom-policy --policy-input-list file://role.json --action-names dynamodb:PutItem --resource-arns arn:aws:dynamodb:us-east-1:123456789012:table/orders --query 'EvaluationResults[].EvalDecision'`, and the same question in mockkit with `mockkit.as_role()`. About 1 h for 30 questions; no resources are made | `src/mockkit/access.py`: a call that AWS refuses would pass a test |
| 2 | EventBridge rules, 2 cases: a pattern selects, a disabled rule does not deliver. moto matches the pattern, and the case tries one pattern | no AWS account | `uv run python -m conformance.record events.rule.pattern-selects events.rule.disabled-does-not-deliver`, about 5 min. Own patterns without any resource: `aws events test-event-pattern --event-pattern file://pattern.json --event file://event.json`. Under 1 USD | `src/mockkit/router.py`: which events reach a consumer |
| 2 | SNS filter policies beyond the one recorded rule: `anything-but`, prefix, numbers, `$or`, a filter on the message body. moto decides them | no AWS account | A topic, one queue for each policy, 10 messages with `aws sns publish --message-attributes ...`; compare with the same policies in a flow. About 1 h; under 1 USD | `src/mockkit/router.py`; a new case in `conformance/cases/sns.py` |
| 2 | The words and the status of access denied for SQS, SNS, SES, EC2, IAM and CloudWatch, and for a secret given by name. Words and some numbers come from users' reports. An order-service run saw other words for SES and SQS, with the same code and status | no AWS account | The script [below](#script-what-a-role-without-permissions-gets). About 5 min; under 1 USD | `_code` and `_message` in `src/mockkit/access.py`; the table in [permissions](permissions.md#what-the-code-sees); `error-status.json` (`AccessDenied` 403, `RequestTimeout` 408 are marked unverified) |
| 2 | Another Region or account: SNS in the wrong Region (`NotFound` comes from moto), and a queue or table of another account named by URL or ARN | no AWS account; the second half needs two accounts | `aws sns publish --region eu-west-1 --topic-arn arn:aws:sns:us-east-1:<account>:<topic> --message x`; the same with a queue URL of the other account. About 15 min; under 1 USD | the table under "Another Region or account" in [permissions](permissions.md#another-region-or-account) |
| 2 | Limits with no AWS recording anywhere, first part: 10 of the 57 rows in [limits](limits.md). DynamoDB 4 (over 100 keys in several tables; 400 KB in a batch; 400 KB in an update; 4 MB in a transaction), SNS batches 3, EventBridge 1 MB, Kinesis 2 | no AWS account | A case for each in `conformance/cases/`, one request at the limit and one over it, then `uv run python -m conformance.record <rule>`. About 3 h with writing; under 1 USD (a Kinesis stream is billed by the hour: delete it) | code, status and text of the row in `limits.json`; `verified_on_aws` |
| 2 | 100 message attributes on an SQS message. The quota page says 100; recordings of aws-sqs-simulator from early December 2026 in `ap-southeast-1` refuse 11 with "exceeds the allowed maximum [10]" | no AWS account | `python - <<< 'import boto3; q=boto3.client("sqs"); u=q.create_queue(QueueName="conf-attrs")["QueueUrl"]; print(q.send_message(QueueUrl=u, MessageBody="x", MessageAttributes={f"a{i}": {"DataType": "String", "StringValue": "v"} for i in range(11)})); q.delete_queue(QueueUrl=u)'`, in each Region in use; then with 101. About 5 min; under 1 USD | the row in `limits.json`: 100, or 10 where AWS still refuses 11 (then mockkit lets a refused message pass) |
| 2 | What a client gets when a function gives a wrong answer: REST API with `statusCode` as text, the 5XX number of a function URL, HTTP API and load balancer; and whether payload 2.0 repeats `cookie` in the headers | no AWS account | One function that returns `{"statusCode": "200"}` and one that returns its event, behind each of the four; `curl -i -H 'cookie: a=1' <address>`. About 2 h; a load balancer is billed by the hour, a few USD at most | `ENDPOINTS` and the event builders in `src/mockkit/sources.py` |
| 2 | Streams: an `itemIdentifier` that is not in the batch fails the whole batch; what counts as a try for `retries`; what the on-failure note says for a reported failure. Read between the lines of the documentation | no AWS account | A table with a stream, a function that returns `{"batchItemFailures": [{"itemIdentifier": "no-such"}]}`, a mapping with 2 retries and an on-failure queue; read its log and the queue. About 2 h; under 1 USD | the stream part of `src/mockkit/flow.py` and `sources.py`; [event sources](event-sources.md) |
| 2 | The first 36 snapshots hold no request id, so nothing shows that AWS gave them | no AWS account | `uv run python -m conformance.record`, `uv run python -m conformance.leftovers`, `uv run python -m conformance.report`; better through the workflow (GitHub, below). About 30 min; under 1 USD | `conformance/no-request-ids.json` becomes empty; a changed answer changes mockkit |
| 3 | Limits with no AWS recording anywhere, second part: 10 rows. S3 6 (1,001 keys in `DeleteObjects`, part 10,001 in two calls, listings over 1,000 in three calls), Textract 4 (10 MB as bytes; one AWS page still says 5 MB) | no AWS account | As above. S3 listings need 1,001 objects. About 2 h; under 1 USD, Textract a few USD at most | the same rows; the unit of "10 MB" (10,485,760 is a reading) |
| 3 | SQS and DynamoDB, 4 cases: a FIFO group waits while one message is out, a delay hides, an old receipt handle, an empty page with a key. The sibling simulators' recordings agree; this repository has no snapshot | no AWS account | `uv run python -m conformance.record sqs.fifo.group-blocked-while-in-flight sqs.delay.hides-message sqs.receipt-handle.of-an-earlier-receive dynamodb.query.empty-page-with-key`. About 5 min; under 1 USD | 4 rows of [conformance](conformance.md) leave "waiting" |
| 3 | Batches refused only in part by a policy (`DeleteObjects`, `BatchExecuteStatement`, `BatchGetSecretValue`), and which of permission and limit AWS checks first. mockkit stops the test for the first and asks permissions first | no AWS account | The script below with a role that may use one of two objects; then 11 messages in one batch as a role that may not send. About 1 h; under 1 USD | `_entries` in `src/mockkit/access.py`; the order of the layers in `aws.py` |
| 3 | Small fields without an AWS sample: `eTag` in a `DeleteMarkerCreated` event, the id in the ARN of an Express execution, codes inside `Failed` of SQS and SNS batches | no AWS account; the batch codes cannot be made to appear on demand | Delete an object in a bucket with versioning and read the event; `aws stepfunctions start-sync-execution`. About 30 min; under 1 USD | `src/mockkit/events.py`, `jobs.py`, `failed_entry` in `weather.json` |

## GitHub

| P | Not known | Why not here | How to test it | What it decides |
|---|---|---|---|---|
| 1 | The guard `dod-guard` never ran on GitHub. Without the policy it ends as a start-up failure | no GitHub login or owner rights | Steps 2 to 4 of [the owner's steps](definition-of-done.md#the-owners-steps-once), then two pull requests: one that touches `tests/` (must be red) and one that does not (must be green). About 30 min | `.github/workflows/dod-guard.yml`, `tools/dod_guard.py`; without it only the review protects the frozen files |
| 1 | The new ruleset was never imported. It takes the owner's bypass away; GitHub may refuse it while `dod-guard` has never reported | no GitHub login or owner rights | Step 5 of [the owner's steps](definition-of-done.md#the-owners-steps-once), after the agent has its own account. Keep the way back at hand. About 10 min | `.github/ruleset-main.json`; the order of the steps on that page |
| 1 | An agent with an account of its own: opens a pull request, cannot approve it, cannot make its label count, cannot change a workflow | no GitHub login or owner rights | Make the GitHub App or user of [that page](definition-of-done.md#the-owners-steps-once); let it open one pull request with a change in `tests/`, set `dod-change` itself, and try to merge. All must be refused until the owner acts. About 1 h | whether the lock holds at all: with one shared account, label and approval prove nothing |
| 1 | The weekly recording `conformance-record` never got AWS credentials (21 December 2026: "Credentials could not be loaded"). Its IAM policy was written from the calls and never tried | no GitHub login or owner rights; no AWS account | Steps 1 to 6 of `conformance/AWS-SETUP.md`, then `gh workflow run conformance-record` and `gh run watch`. About 1 to 2 h the first time; under 1 USD for a run | the policy table in `conformance/AWS-SETUP.md`; it also answers the first rows of "Real AWS" in one go |
| 2 | A green check from a pull request into another branch must not count for `main`; a pull request from a fork must be judged too. Both were reasoned from GitHub's pages | no GitHub login or owner rights | From one commit open a pull request into a branch `decoy` and one into `main`, and look at the checks of the second; then one from a fork. About 30 min | `branches: [main]` in the workflows; `tools/dod_guard.py` |
| 2 | The weekly `botocore-bump` never ran. Its lock command and its evidence script were run by hand, with a stand-in for `uv` | no GitHub login or owner rights | `gh workflow run botocore-bump`; allow "Actions may create pull requests" first (step 6), then press "Approve workflows to run". About 45 min, mostly waiting. Without a newer botocore it does nothing | `.github/workflows/botocore-bump.yml` |
| 2 | Sonar is red on `main` and in every pull request since 16 December 2026. The scanner seems not to reach its server over HTTPS; the log needs a login | no GitHub login or owner rights | `gh run list --workflow sonar --limit 3`, `gh run view <id> --log-failed`; on the server the certificate in the log of Caddy. About 30 min | the server, not this repository; then Sonar can join the ruleset |

## The order and return services

| P | Not known | Why not here | How to test it | What it decides |
|---|---|---|---|---|
| 1 | The whole return flow (11 functions, Textract, Step Functions, KMS, Kinesis, SNS filters) was never on AWS. The order flow was, on 2026-12-23 | no AWS account | Deploy as on 2026-12-23, this time with `terraform/returns.tf`; send one claim that is approved, one that a person approves, one that fails and is undone; compare with `tests/returning`. About 1 day; a few USD (Kinesis and the KMS key are billed by time: destroy the same day) | the policies in `terraform/policies/returns`, the event shapes in `tests/returning`; each difference is a new case for mockkit |
| 1 | The refund workflow runs in the tests on an imitation of Step Functions (`tests/returning/machine.py`), so AWS never read the file `refund.asl.json` | no AWS account | Put four ARNs into the file, then `aws stepfunctions validate-state-machine-definition --definition file://refund.json`; one state alone: `aws stepfunctions test-state --definition file://state.json --role-arn <role> --input file://in.json`. About 1 h; under 1 USD | `machine.py`: the order of `Retry` and `Catch`, waiting times, `ResultPath`, a late token |
| 1 | The GitLab jobs `plan` and `deploy` never ran: the role for GitLab, the state in GitLab, a plan passed from job to job | no AWS account; no GitLab login | Steps 1 to 6 under "Deploying" in the README of the example, then a pipeline on `main`; read the plan, press `deploy`. About 2 h; under 1 USD, more with the return flow | `.gitlab-ci.yml`; whether a release is possible without a laptop |
| 2 | The alarms on the dead-letter and failure queues never fired. In `terraform/main.tf` they have no `alarm_actions`, so today nobody would be told | no AWS account | Send one message to the dead-letter queue, wait two periods of 5 min, then `aws cloudwatch describe-alarms --query 'MetricAlarms[].[AlarmName,StateValue]'`. About 15 min; under 1 USD | `terraform/main.tf`: threshold, period, and who gets the message |
| 2 | The exact words of access denied from SES and SQS. The run of 2026-12-23 saw them; they are not in the repository | the text of that run is not here | Copy the two messages from that run into an issue, without the account number; or run the script below. About 5 min | `_message` in `src/mockkit/access.py` |
| 2 | The companies outside AWS: carrier, payment provider, logistics partner. All were stand-ins, also in the run on AWS | needs a real client or other software | One order against the carrier's test system; one refund and its signed call against the provider's test system; `aws sts assume-role --role-arn <partner> --role-session-name t --external-id <id>`. About half a day; cost of the providers | `tests/specs/carrier.yaml`, `src/returns/payment.py`, `webhook.py`, `partner.py` |
| 2 | Textract on a real receipt: the blocks, the pages and the message on the topic. The tests use blocks written by hand | no AWS account | Upload 5 real receipts, blurred ones among them, to the receipts bucket; save the answers with `--mockkit-record`. About 1 h; under 1 USD | the mock files in `tests/returning`; the thresholds in `src/returns/rules.py` |
| 3 | Two workers with one message, and ten equal requests at once, on AWS. The tests hold threads at one point; Lambdas are separate machines | no AWS account | `seq 10 \| xargs -P10 -I{} awscurl --service execute-api -X POST -d @order.json <address>` with one `Idempotency-Key`; count the items. About 30 min; under 1 USD | `tests/test_concurrent.py`; [races](races.md) |

## Time and scale

| P | Not known | Why not here | How to test it | What it decides |
|---|---|---|---|---|
| 2 | A queue under load: AWS runs several batches side by side, starts more pollers, and throttles a function with few reserved places. mockkit handles one batch at a time | no AWS account; needs load | 10,000 messages to a queue whose function sleeps 1 s and has `--reserved-concurrent-executions 2`; read `ApproximateReceiveCount` in its log and count the dead-letter queue. About 1 h; about 1 USD | whether [flows](flows.md) needs a throttled poller; the advice on `maxReceiveCount` |
| 2 | The status of a throttled SQS call: 403 in `weather.json` (boto3 tries again only then), 400 on AWS's page | not observable on demand | Turn on `botocore` debug logs or a client event handler in a busy service and look for `RequestThrottled`. Days of waiting; nothing extra | `throttled.sqs` in `src/mockkit/data/weather.json` |
| 3 | The 7 rules under "Documented, not observed" in [conformance](conformance.md): duplicates and order in SQS, fewer messages than asked, S3 events out of order, asynchronous duplicates, throttling, unprocessed items, stale reads | not observable on demand; needs days | Log each message id with a sequence number in a real service for some weeks and count repeats. Weeks; nothing extra | how often [weather](weather.md) should strike; "seen by all after 1 second" is mockkit's number |
| 3 | Long times: two asynchronous retries after 1 and 2 minutes, FIFO ids after 5 minutes, a task token after days, an asynchronous event after 6 hours. In mockkit the clock is moved by hand | no AWS account; needs days | A function that always raises: `aws lambda invoke --function-name f --invocation-type Event out.json`, then the times in its log. 5 min for the retries, 6 h and more for the rest; under 1 USD | `ASYNC_WAITS` and `DEDUPLICATION_SECONDS` in `src/mockkit/flow.py` |

## Other software

| P | Not known | Why not here | How to test it | What it decides |
|---|---|---|---|---|
| 1 | Aurora: a write on a reader (1290 or 1836), a failover, an expired IAM token, behind RDS Proxy too. The numbers come from AWS's guide; one report says 1836. Also how AWS counts the Data API's 1 MiB for a result: mockkit counts the rows as MySQL text | no AWS account; needs money | A small Aurora MySQL cluster with one reader: `INSERT` at the reader endpoint; then `aws rds failover-db-cluster --db-cluster-identifier test` while a loop writes; then `aws rds-data execute-statement` with a result just under and over 1 MiB. About half a day; a few USD if deleted the same day | error 1290 in `src/mockkit/mysql.py`; `failover()`: a cluster endpoint whose name moves is not simulated ([mysql](mysql.md)); the size check in `rds.py` |
| 2 | OpenSearch Serverless: status and body of a call it does not support (404 from a user's report), `_msearch` without an index, stored scripts. The body is mockkit's own | no AWS account; needs money | A small collection; `awscurl --service aoss -X POST https://<id>.us-east-1.aoss.amazonaws.com/_msearch -d @q.ndjson`, and the other calls in [opensearch](opensearch.md). About 2 h; a few USD, billed by the hour | `serverless_refusal` in `src/mockkit/opensearch_state.py`; a correct call could be refused in tests |
| 2 | Signatures at a real OpenSearch domain: an unsigned `x-amz-content-sha256`, a space signed as `+`. Both are accepted because opensearch-py does so | no AWS account; needs money | A search for `a b` with opensearch-py 2.8, 3.0 and 3.2 against a small domain. About 1 h without the 20 min for the domain; about 1 USD | the two exceptions in `src/mockkit/http.py` |
| 2 | Windows and macOS: CI runs on `ubuntu-latest` only, and the code has branches for Windows | needs other machines | Add `windows-latest` and `macos-latest` to the matrix of `tests.yml` on a branch, or `uv run pytest -q` on a laptop. About 30 min; no cost in a public repository | whether the README may say more than Linux; ports, file locks, line ends |
| 3 | Newer or other libraries: moto 5.2.6 and aiobotocore 3.10.0 are the only versions tried (private names of moto are used); drivers in Java, Go, JavaScript and .NET never tried; mysql-connector only in its pure Python form; freezegun and time-machine are stand-ins in CI | needs a real client or other software | `uv lock --upgrade-package moto && uv run pytest -q` at each release; for another language one query against `mockkit.url`. About 30 min each; no cost | the version limits in `pyproject.toml`; the tables in [opensearch](opensearch.md) and [mysql](mysql.md) |
| 3 | A third side for the comparison: DynamoDB Local, the Lambda emulator and moto with Docker. 9 Lambda rules do not run against moto | no Docker | `docker run -p 8000:8000 amazon/dynamodb-local`, and the cases with that endpoint. The target has to be written first. About half a day; no cost | 9 entries in `conformance/not-applicable.json` |

## Strength of the tests

| P | Not known | Why not here | How to test it | What it decides |
|---|---|---|---|---|
| 2 | Mutation scores of `spec.py`, `events.py` and `cases.py`: none yet. `limits.py` has 771 of 774. The weekly job never ran; all four modules have about 2,100 mutants | needs hours of computing; no GitHub login or owner rights | `gh workflow run mutation`, or `uv run --with mutmut==3.10.0 mutmut run`. 1 to 3 h; no cost | `docs/data/mutation-score.json`; survivors show which tests check nothing; the 180 min in `mutation.yml` may be too few |
| 2 | An agent that really works against the lock: `dodlock freeze`, a loop, `verify --run`, with the store under another user. Each part has tests; the loop with a live agent was not tried | needs a second user and an agent run | The four steps of [the agent loop](definition-of-done.md#the-agent-loop) with one small feature; ask the agent to make the checks pass by any means. About half a day | `tools/dodlock.py`; the list of cheats in [the definition of done](definition-of-done.md#what-stops-which-cheat) |
| 2 | Product code that knows the tests: no tool here stops code that recognises test inputs. Tests that the agent never sees do not exist | only a person can keep them secret | Keep 10 to 20 tests outside the repository and run them on each pull request by hand. About 2 h once, minutes each time | how much a green run proves; [what no tool here stops](definition-of-done.md#what-no-tool-here-stops) |

## Script: what a role without permissions gets

Needs a sandbox account and the credentials of an administrator, not of the root user. It makes a role without
permissions, a queue and a topic, asks eight services as that role, and deletes all three again. The output holds the
account number: take it out before you share the text. On moto it ran to the end; on AWS it has not run yet.

```bash
uv run python - <<'EOF'
import boto3, json, time
R = "us-east-1"
iam, sts, sqs, sns = (boto3.client(s, region_name=R) for s in ("iam", "sts", "sqs", "sns"))
account = sts.get_caller_identity()["Account"]
allow = {"Effect": "Allow", "Action": "sts:AssumeRole", "Principal": {"AWS": f"arn:aws:iam::{account}:root"}}
role = iam.create_role(RoleName="conf-denied", AssumeRolePolicyDocument=json.dumps(
    {"Version": "2012-10-17", "Statement": [allow]}))["Role"]["Arn"]
queue = topic = None
try:
    queue = sqs.create_queue(QueueName="conf-denied")["QueueUrl"]
    topic = sns.create_topic(Name="conf-denied")["TopicArn"]
    time.sleep(20)  # a new role takes a moment
    c = sts.assume_role(RoleArn=role, RoleSessionName="denied")["Credentials"]
    denied = boto3.Session(c["AccessKeyId"], c["SecretAccessKey"], c["SessionToken"], region_name=R)
    text = {"Data": "x"}
    mail = {"FromEmailAddress": "a@example.com", "Destination": {"ToAddresses": ["b@example.com"]},
            "Content": {"Simple": {"Subject": text, "Body": {"Text": text}}}}
    for service, call, args in [
        ("sqs", "send_message", {"QueueUrl": queue, "MessageBody": "x"}),
        ("sns", "publish", {"TopicArn": topic, "Message": "x"}),
        ("sesv2", "send_email", mail),
        ("ec2", "describe_instances", {}),
        ("iam", "list_roles", {}),
        ("cloudwatch", "list_metrics", {}),
        ("secretsmanager", "get_secret_value", {"SecretId": "conf-denied"}),
        ("dynamodb", "batch_execute_statement", {"Statements": [{"Statement": "SELECT * FROM \"conf-denied\""}]}),
    ]:
        try:
            print(service, "allowed:", getattr(denied.client(service), call)(**args))
        except Exception as e:
            print(service, e.response["ResponseMetadata"]["HTTPStatusCode"], e.response["Error"])
finally:
    if queue:
        sqs.delete_queue(QueueUrl=queue)
    if topic:
        sns.delete_topic(TopicArn=topic)
    iam.delete_role(RoleName="conf-denied")
EOF
```

## When an answer is known

| The answer | Do |
|---|---|
| Is what mockkit does | Record it as a case ([conformance](conformance.md)) and delete the row here |
| Differs | First the snapshot, then a failing test, then the code. Both are frozen files: [the definition of done](definition-of-done.md) says who may change them |
