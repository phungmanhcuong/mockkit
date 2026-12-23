# Permissions

A mock answers whatever your code asks, also what its role may not do. With `deny` or `policy`, a call that is not
permitted gets the service's own access-denied error, before any stub or moto.

| You want to test | Write | Refused |
|---|---|---|
| One missing permission | [`deny`](#deny): a list of actions | What the list names |
| The role's own policy | [`policy`](#policy): an IAM policy document, or the path of one | What no statement allows, and what a `Deny` names |

> [!IMPORTANT]
> Neither replaces a deployed test. This is not IAM, and [some things are not checked](#what-is-not-checked). To see
> what AWS itself answers, use the [conformance suite](conformance.md).

| Where | `deny` | `policy` |
|---|---|---|
| Mock file, top level | `"deny": [{"action": ...}]` | `"policy": {...}` or `"policy": "../role.json"` (next to the mock file) |
| Marker (the closest one that has it wins) | `@pytest.mark.mockkit(deny=[...])` | `@pytest.mark.mockkit(policy="role.json")` |
| Python | `Kit(deny=[...])`, `mockkit.deny("s3:PutObject", "arn:aws:s3:::reports/*")` | `Kit(policy=...)` |
| [One function](#one-role-for-each-function) | | `story.on(..., policy=...)`, `mockkit.invoke(..., policy=...)` |

The rules of all files, the marker and `mockkit.deny` count together. `--mockkit-record` asks AWS, so nothing is refused
here.

## `deny`

<!-- file: examples/permissions/mocks/no_reports.json -->
```json
{
  "env": {"AWS_DEFAULT_REGION": "us-east-1"},
  "deny": [{"action": "s3:PutObject", "resource": "arn:aws:s3:::reports/*"}],
  "resources": {"tables": {"orders": []}, "buckets": {"reports": {}}}
}
```

| Key | Meaning |
|---|---|
| `action` | An IAM action. `*` and `?` work as in IAM, and case does not count |
| `resource` | An ARN with `*` and `?`, or `"*"` (the default). For [some services](#which-resource-a-call-uses) only `"*"` |
| `lenient` | `true`: no call has to hit the rule |

- **It is the IAM action, not the operation.** `list_objects_v2` needs `s3:ListBucket`, `invoke` needs
  `lambda:InvokeFunction`. The file does not load with a wrong name, and the message says the right one.
- **A rule that can never match does not load**, such as `arn:aws:dynamodb:*:*:orders` without `table/`.
- **A rule that no call hit fails the test**, like an unused stub.

## `policy`

Give the test the policy of the role. All statements are read as IAM reads them: nothing is allowed unless a statement
allows it, and a `Deny` wins.

<!-- file: examples/permissions/role.json -->
```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": ["dynamodb:GetItem", "dynamodb:Scan"], "Resource": "arn:aws:dynamodb:*:*:table/orders"},
    {"Effect": "Allow", "Action": "s3:PutObject", "Resource": "arn:aws:s3:::reports/*"}
  ]
}
```

<!-- function: examples/permissions/test_report.py::test_the_role_does_not_let_the_job_delete_orders -->
```python
@pytest.mark.mockkit("mocks/orders.json")
def test_the_role_does_not_let_the_job_delete_orders():
    with pytest.raises(ClientError, match="not authorized to perform: dynamodb:DeleteItem"):
        close_order("o-1")
```

A policy with `Condition`, `Principal` or a variable such as `${aws:username}` does not load: mockkit cannot evaluate
them, and a guess would let a call through that AWS refuses. Give the test a copy without that part.

### A Terraform template

Most roles live in a template with `${...}` in it. Name the file and what the names stand for, as `templatefile()` does; a
name that is missing, or that the file does not have, is an error:

```python
INVOICE = {"file": "../terraform/policies/invoice.json", "values": {"prices_arn": "arn:aws:dynamodb:*:*:table/prices"}}
```

It goes wherever a policy goes, also in a mock file. The path counts from the mock file, else from the test file.

## One role for each function

In a chain, one `policy` for the whole test lets each function borrow the permissions of the others: a permission the last
one lacks is not missed when the first one has it. Give each its own:

```python
def test_the_chain(story, mockkit):
    story.on("ship", "the worker ships", worker.handler, function_name="worker", policy=WORKER)
    story.on("events:orders", "the invoice is written", invoice.handler, function_name="invoice", policy=INVOICE)
    story.when("Ann orders", mockkit.invoke, api.handler, order(), policy=API)
```

- **It holds while that function runs**, instead of the `policy` of the test, also when a consumer runs inside its sender
  (`story.delivery = "at_once"`). A thread the function starts has its role too. `deny` counts for all of them.
- **The message names the function**, as on AWS: `...:assumed-role/mockkit-role/invoice is not authorized to perform ...`.
- **To ask one question as a role**, without a function: `with mockkit.as_role(INVOICE, "invoice"):`.

### Permissions nobody needs

After the whole work of a function, `mockkit.unused_permissions()` lists what its policy allows and no call needed:

```python
def test_the_role_has_nothing_to_spare(mockkit):
    mockkit.invoke(invoice.handler, EVENT, policy=INVOICE, function_name="invoice")
    assert mockkit.unused_permissions() == []
```

It knows the calls of this test only, so let the test do all of the work. It looks at each action as the policy writes it:
`s3:*` is needed when one S3 call was, a second table in `Resource` that no call used is not noticed, and `NotAction` is not
listed. What Lambda itself needs of the role
(`logs:PutLogEvents`, `sqs:ReceiveMessage` of a poller, the queue of an on-failure destination) is no call of your code and
is always listed.

## Whose calls are checked

The role is that of the code under test. In a pytest test, calls the test makes itself may do everything, as with the
[weather](weather.md#why-correct-code-passes):

| The call is made | Checked |
|---|---|
| by code in any other file | yes |
| in a `When`, in a handler of a [story](writing-stories.md) or of `mockkit.invoke`, also when it is written in the test file | yes |
| in the test file or a `conftest.py` otherwise | no |
| in a `Given` or `Then` | no, whoever makes it |
| inside `with mockkit.as_role():` | yes |

So a test can read back what the code wrote, though the role may only write. To ask whether the role may do something,
call it as the role:

```python
with mockkit.as_role(), pytest.raises(ClientError, match="dynamodb:GetItem"):
    boto3.client("dynamodb").get_item(TableName="orders", Key={"pk": {"S": "o-1"}})
```

Code under test that is written in the test file and called directly is taken for the test. Put it in a file of its own,
or call it in `as_role()`. A `deny` rule that only the test's own call met is reported as unused, and says so. A `Kit(...)`
made in Python does not know the test file: outside a `Given` or `Then` it checks every call.

## What the code sees

| Service | `Error.Code` | Status |
|---|---|---|
| DynamoDB, EventBridge, Kinesis, Secrets Manager, SSM, Step Functions, Textract and others that speak AWS JSON | `AccessDeniedException` | 400 |
| Lambda and other REST services with JSON | `AccessDeniedException` | 403 |
| S3, IAM and other services with XML, CloudWatch | `AccessDenied` | 403 |
| S3 `HeadObject`, `HeadBucket` (an answer without a body) | `403` | 403 |
| SQS | `AccessDenied` | 403 |
| SNS | `AuthorizationError` | 403 |
| EC2 | `UnauthorizedOperation` | 403 |

`Error.Message` has [the form AWS documents](https://docs.aws.amazon.com/IAM/latest/UserGuide/troubleshoot_access-denied.html):

```text
User: arn:aws:sts::123456789012:assumed-role/mockkit-role/mockkit is not authorized to perform: dynamodb:PutItem
on resource: arn:aws:dynamodb:eu-west-1:123456789012:table/orders because no identity-based policy allows the
dynamodb:PutItem action
```

Which rule it was is in `e.response["ResponseMetadata"]["HTTPHeaders"]["x-mockkit-access"]`, under the traceback of a
failed test, and after `unused stub ...` when your code caught the error and went on.

Three batches answer each entry alone, so the call succeeds and the errors are in the answer: S3 `DeleteObjects`,
DynamoDB `BatchExecuteStatement`, Secrets Manager `BatchGetSecretValue`. mockkit does this when all entries are refused.
When only some are, the test fails with a message, because the answer to the others is not known.

The status 403 of SQS and EC2, the code `AccessDenied` of services with XML other than S3, and the spelling of the action
in the messages of SQS (`sqs:sendmessage`) and SNS (`SNS:Publish`) come from users' reports, not from an AWS page.

## Which resource a call uses

| Service | Read from the request |
|---|---|
| DynamoDB | Table and index, each table of a batch or transaction, the table of a PartiQL statement; `PartiQLSelect` and the other three actions |
| S3 | Bucket or object. A copy also needs `s3:GetObject` on its source; with a version id the action is `s3:GetObjectVersion` |
| SQS, SNS, Kinesis | Queue, topic, stream, consumer |
| Lambda | Function, with its version or alias when the call names one: `function:name:PROD` is not `function:name` |
| EventBridge | Bus of each entry, rule |
| Secrets Manager | Secret. A name fits `secret:name-??????`, as AWS adds six characters to it |
| SSM | Parameters, and the path of `GetParametersByPath` |
| Step Functions | State machine, execution, activity |
| Every other service, and other resources of these | Not read: a `deny` rule takes `"*"` only; in a `policy`, a statement that names a resource counts for its action, with a note at the end of the run |

Which action an operation needs comes from AWS's
[service reference](https://docs.aws.amazon.com/service-authorization/latest/reference/service-reference.html), kept in
`src/mockkit/data/iam-actions.json` and made by `tools/iam_actions.py`.

## What is not checked

| Not checked | Example |
|---|---|
| What a call needs in addition | `iam:PassRole` for a role in the request, `s3:PutObjectAcl` for an ACL, `kms:Decrypt` behind an encrypted object |
| Policies of a resource, boundaries, organisation policies | A queue policy that lets another account send |
| Conditions | `dynamodb:LeadingKeys`, `aws:SourceIp` |
| The role of a thread that a function started, while several functions run at once | It may do what any of them may |
| An operation for which AWS's reference names no single action | `s3.CreateSession`, `kms.ReEncrypt` |
| That a new permission takes a moment to work | |

What a `policy` says and mockkit did not check is listed under "mockkit notes" at the end of the run.

## Another Region or account

A table, queue or topic in [`resources`](auto.md#resources) may name where it lives:

```json
{"resources": {
  "tables": {"orders": {"items": [{"pk": "o-1"}], "region": "eu-west-1"}},
  "queues": ["near", {"name": "jobs", "region": "eu-west-1", "account": "111122223333"}],
  "topics": [{"name": "news", "account": "111122223333"}]
}}
```

| The client | Gets |
|---|---|
| in another Region | The service's not-found error: `ResourceNotFoundException`, `AWS.SimpleQueueService.NonExistentQueue`, `NotFound` |
| in another account, by name | The same not-found error |
| in another account, by ARN or queue URL | Access denied, "because no resource-based policy allows ...": the owner has to permit it, and mockkit does not read such a policy |

- Without these keys nothing changes: the resource is in the test's own Region and account.
- A client is in the account of its keys. That is `123456789012`, unless moto's `sts.assume_role` gave it keys for a role
  of another account (`moto=["sts"]`).
- A bucket has no `region` here: boto3 follows S3 to the right Region, so the call works.
- For a stub, `region` is [a key of the stub](reference.md#aws-stubs-aws-).
