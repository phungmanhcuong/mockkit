# Setting up the AWS side of the conformance suite

Needed once, in a sandbox account (not one with production data). Nothing here was created for you.

1. An IAM OIDC identity provider for `token.actions.githubusercontent.com`.
2. A role the workflow assumes, trusting only this repository, branch `main` and the environment
   `conformance-aws` (`token.actions.githubusercontent.com:sub` = `repo:phungmanhcuong/mockkit:environment:conformance-aws`).
3. A policy for that role: create, use and delete SQS queues, DynamoDB tables, SNS topics, EventBridge `PutEvents` on the
   default bus, and `tag:GetResources`, all in `us-east-1`; and what the [table below](#what-the-s3-rule-and-lambda-cases-need)
   lists. Everything the cases make is named `conf-...` and tagged `mockkit-conformance=1`: limit the policy to that
   name, and destructive actions to the tag where the service allows it (`aws:ResourceTag/mockkit-conformance`).
4. For the Lambda cases, the role the test function runs as, for example `mockkit-conformance-function`: trusted by
   `lambda.amazonaws.com`, allowed `sqs:ReceiveMessage`, `sqs:DeleteMessage`, `sqs:GetQueueAttributes` and
   `sqs:SendMessage` on `arn:aws:sqs:us-east-1:<account>:conf-*`, and nothing else. Do not attach
   `AWSLambdaSQSQueueExecutionRole`: it also allows writing logs, and each run would leave a log group behind. You make
   this role once, so the recording role never needs to create one.
5. In the repository: an environment `conformance-aws` (deployment branches: `main` only) and a variable
   `CONFORMANCE_ROLE_ARN` with the role's ARN; `CONFORMANCE_FUNCTION_ROLE_ARN` with the ARN of the role of step 4.
6. A budget alarm on the account. The cases are billed per request and run for seconds, the rule and Lambda cases for
   minutes; measure the first run.

Recording by hand with your own credentials: `python -m conformance.record [rule ...]`, then
`python -m conformance.leftovers` to check nothing is left behind.

## What the S3, rule and Lambda cases need

Written from the calls the cases make; no one has tried this policy on AWS yet. While `CONFORMANCE_FUNCTION_ROLE_ARN` is
not set, the workflow skips the Lambda cases and they stay "waiting for AWS". A case that lacks a permission fails; the
others are still written, but the run is red and opens no pull request.

| Actions | On |
|---|---|
| `s3:CreateBucket`, `s3:DeleteBucket`, `s3:PutBucketTagging`, `s3:PutBucketNotification`, `s3:ListBucket`, `s3:ListBucketMultipartUploads` | `arn:aws:s3:::conf-*` |
| `s3:PutObject`, `s3:GetObject`, `s3:DeleteObject`, `s3:AbortMultipartUpload` | `arn:aws:s3:::conf-*/*` |
| `events:PutRule`, `events:TagResource`, `events:PutTargets`, `events:RemoveTargets`, `events:DisableRule`, `events:EnableRule`, `events:DeleteRule` | `arn:aws:events:us-east-1:<account>:rule/conf-*` |
| `lambda:CreateFunction`, `lambda:GetFunction`, `lambda:DeleteFunction`, `lambda:InvokeFunction`, `lambda:TagResource`, `lambda:ListTags` | `arn:aws:lambda:us-east-1:<account>:function:conf-*` |
| `lambda:TagResource` | `arn:aws:lambda:us-east-1:<account>:event-source-mapping:*` |
| `lambda:CreateEventSourceMapping`, `lambda:GetEventSourceMapping`, `lambda:DeleteEventSourceMapping` | `*`, with the condition `lambda:FunctionArn` like `arn:aws:lambda:us-east-1:<account>:function:conf-*` |
| `iam:PassRole` | the role of step 4, with the condition `iam:PassedToService` = `lambda.amazonaws.com` |

## What shows that a snapshot came from AWS

Each new snapshot holds, in its header, the request id AWS gave to every call (for S3 also `x-amz-id-2`), whether the
workflow or a person recorded it (no name), and the workflow run. The first 36 have none of this, and the parity table
says "no request id" for them; `no-request-ids.json` and `test_provenance.py` pin each by the hash of its file, so a changed or a new
snapshot cannot join that list unless both are changed with it. Those three are frozen files: only your review of such a
change stops it. Recording a rule again takes it off the list.

**A request id proves nothing by itself: anybody can type one.** It gives you, who own the account, something to look up:

| Check | How |
|---|---|
| The call reached your account | CloudTrail, event history, `us-east-1`, the day in the header: open a `set-up` call such as `CreateQueue`, `CreateTable` or `CreateFunction` and compare its [`requestID`](https://docs.aws.amazon.com/awscloudtrail/latest/userguide/cloudtrail-event-reference-record-contents.html) |
| Limits of that | The [event history](https://docs.aws.amazon.com/awscloudtrail/latest/userguide/view-cloudtrail-events.html) keeps 90 days and only management events. Calls such as `SendMessage` or `PutItem` are data events: they appear only if you made a trail that records them |
| The file is what the run wrote | Open the run named in the header; the step "Record the AWS snapshots" printed the sha256 of each file, and a pull request cannot change that log |
| An answer looks odd | Send AWS Support the request id (S3: both ids) |

**The strong step is that only the workflow writes snapshots.** Record by hand to try a case; let the workflow record what
is merged. The check on pull requests should refuse a change under `conformance/snapshots/` unless the pull request comes
from the branch `conformance/snapshots` of this repository and `github-actions[bot]` opened it and made its commits.
