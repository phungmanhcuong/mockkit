# Service simulators instead of moto

`simulators=[...]` lets a simulator hold the state of a service. Its answers were recorded on real AWS and its own tests
replay them ([SNS](#sns) is younger). Everything else stays: stubs come first, then the simulator; permissions, limits, weather, races and the call
list work as with moto.

```python
@pytest.mark.mockkit(simulators=["dynamodb", "sqs", "sns", "s3"])
def test_place_order(mockkit):
    mockkit.table("orders", {"pk": "o-1", "stock": 1})
    ...
    assert mockkit.items("orders") == [{"pk": "o-1", "stock": 0}]
```

For the whole suite, in `pyproject.toml`:

```toml
[tool.pytest.ini_options]
mockkit_simulators = ["dynamodb", "s3"]
```

Install them with `uv add --dev "mockkit[simulators] @ git+https://github.com/phungmanhcuong/mockkit"`. Resources of a mock file are made in the simulator too.

## Leave one service to another tool

A tool that installs its own hook, such as the pytest plugin of a simulator, answers by itself. Name its service, and
mockkit does not touch its calls; stubs go on answering all others:

```toml
[tool.pytest.ini_options]
mockkit_offline = true
mockkit_leave = ["textract"]
```

or for one test `@pytest.mark.mockkit(leave=["textract"])`. mockkit does not see these calls: limits, permissions and
weather do not apply, and a stub or a `verify` for the service is refused. With `mockkit_offline` a call that the other
tool does not answer is still kept from AWS. To leave all of AWS, use [`mockkit_aws = false`](writing-stories.md#stories-with-a-service-simulator).

## Which one

| You test | Use | Why |
|---|---|---|
| One function and its table, queue, topic or bucket | `simulators` | [the same as AWS in all 34 rules that both can show](conformance.md), error texts included |
| A topic that delivers to a queue, with filter policies | `simulators=["sns", "sqs"]` | both hold their part |
| A flow (`story.on("sqs:...")`), EventBridge, S3 events to a queue | `moto` | a consumer takes its messages from moto; the S3 simulator sends no events |
| Another service (EventBridge, Kinesis, ...) | `moto` or stubs | there is no simulator for it here |
| aioboto3 code | either | mockkit hands the call to both; the simulators alone do not see async clients |

One test may use both, for different services: `moto=["events"], simulators=["dynamodb"]`.

## What differs from moto

| | moto | simulators |
|---|---|---|
| Where the answers come from | written by hand for each service, some of it checked on AWS | recordings of AWS, replayed in the simulator's tests |
| A call it does not know | sometimes an answer that AWS would not give | the test fails and names the call; write a stub |
| Stream records of a table (`story.on("dynamodb:...")`) | yes | no |
| Bucket names, tokens, conditional requests | partly checked | checked as recorded: a bucket named `b` is refused |
| Time | your computer's; `mockkit.clock` moves flows | `mockkit.clock` |
| Items past their time to live | stay | go when the test says so: `mockkit.aws.simulators["dynamodb"].expire_items()` |

What each simulator leaves out is on its own page:
[DynamoDB](https://github.com/phungmanhcuong/aws-dynamodb-simulator/blob/main/docs/limits.md),
[SQS](https://github.com/phungmanhcuong/aws-sqs-simulator/blob/main/docs/limits.md),
[SNS](https://github.com/phungmanhcuong/aws-sns-simulator/blob/main/docs/limits.md),
[S3](https://github.com/phungmanhcuong/aws-s3-simulator/blob/main/docs/limits.md).

## SNS

aws-sns-simulator was written from AWS's documentation and says so. mockkit's six SNS rules, recorded on AWS on
2026-12-20, are the first recordings it was compared with: all six are the same. What these rules do not touch (FIFO
topics, most filter operators, confirmations) is still only documented.

## How equal they are to AWS

The mode `simulators` in [conformance](conformance.md) runs mockkit's own cases against them and compares with mockkit's own
AWS snapshots, on every change. Those were recorded apart from the simulators' own recordings.

> [!NOTE]
> The simulators are installed from GitHub at a fixed commit, not from PyPI. A new commit is a change of
> `pyproject.toml` and `uv.lock`, and the comparison decides whether it is accepted.
