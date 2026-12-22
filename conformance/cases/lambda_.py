import json
import uuid

from ..framework import case

INVOKE = "https://docs.aws.amazon.com/lambda/latest/api/API_Invoke.html"
SQS = "https://docs.aws.amazon.com/lambda/latest/dg/"


def _payload(size):
    """A JSON object of exactly `size` bytes."""
    empty = b'{"pad": ""}'
    return empty[:-2] + b"x" * (size - len(empty)) + empty[-2:]


def _sizes(observe, lam, function, kind, sizes):
    for name, size in sizes:
        observe.call(
            name,
            lambda size=size: lam.invoke(FunctionName=function.name, InvocationType=kind, Payload=_payload(size)),
        )


@case(
    rule="lambda.invoke.sync-max-6mb",
    needs=("function",),
    source="https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html",
)
def sync_payload_limit(target, observe, function):
    # AWS writes "6 MB": the three sizes show whether that is 6,000,000 or 6 x 1024 x 1024 bytes
    sizes = (("six_million", 6_000_000), ("six_mib", 6_291_456), ("six_mib_and_one", 6_291_457))
    _sizes(observe, target.client("lambda"), function, "RequestResponse", sizes)


@case(rule="lambda.invoke.async-max-1mb", needs=("function",), source=INVOKE)
def async_payload_limit(target, observe, function):
    sizes = (("one_million", 1_000_000), ("one_mib", 1_048_576), ("one_mib_and_one", 1_048_577))
    _sizes(observe, target.client("lambda"), function, "Event", sizes)


@case(rule="lambda.invoke.function-error-is-200", needs=("function",), source=INVOKE)
def function_error(target, observe, function):
    out = target.client("lambda").invoke(FunctionName=function.name, Payload=b'{"do": "raise"}')
    observe.value("status", out["StatusCode"])
    observe.value("function_error", out.get("FunctionError"))
    error = json.loads(out["Payload"].read())
    observe.value("error_type", error.get("errorType"))
    observe.value("error_message", error.get("errorMessage"))
    observe.value("error_keys", sorted(error))


@case(rule="lambda.invoke.event-is-202", needs=("function",), source=INVOKE)
def invoke_event(target, observe, function):
    out = target.client("lambda").invoke(FunctionName=function.name, InvocationType="Event", Payload=b"{}")
    observe.value("status", out["StatusCode"])
    observe.value("payload_bytes", len(out["Payload"].read()))
    observe.value("function_error", out.get("FunctionError"))


@case(rule="lambda.invoke.dry-run-is-204", needs=("function",), source=INVOKE)
def invoke_dry_run(target, observe, function):
    out = target.client("lambda").invoke(FunctionName=function.name, InvocationType="DryRun", Payload=b"{}")
    observe.value("status", out["StatusCode"])
    observe.value("payload_bytes", len(out["Payload"].read()))


def _send(sqs, poller, ids, first="ok"):
    """Ten messages at most, in one call; the first one carries the job `first`."""
    entries = [
        {"Id": str(i), "MessageBody": json.dumps({"id": x, "do": "ok" if i else first, "results": poller.results})}
        for i, x in enumerate(ids)
    ]
    out = sqs.send_message_batch(QueueUrl=poller.source, Entries=entries)
    assert not out.get("Failed"), out


def _reports(sqs, poller, done, looks=12):
    """What the function reported, until `done(reports)` or `looks` long polls of 10 s found nothing."""
    reports = []
    while looks and not done(reports):
        got = sqs.receive_message(QueueUrl=poller.results, MaxNumberOfMessages=10, WaitTimeSeconds=10)
        for m in got.get("Messages", []):
            reports.append(json.loads(m["Body"]))
            sqs.delete_message(QueueUrl=poller.results, ReceiptHandle=m["ReceiptHandle"])
        looks -= not got.get("Messages")
    return reports


def _receives(reports, ident):
    """The receive counts a message was handed over with."""
    return sorted(n for r in reports for x, n in zip(r["ids"], r["receives"], strict=True) if x == ident)


def _failing_batch(sqs, poller, job):
    """Send ten messages whose first one fails, until it shared a batch with others (AWS polls in parallel, so it may
    come alone); returns the ids of that batch, the failing one first, and the reports so far."""
    for _ in range(5):
        ids = [uuid.uuid4().hex for _ in range(10)]
        _send(sqs, poller, ids, first=job)
        reports = _reports(sqs, poller, lambda rs, ids=ids: all(_receives(rs, i) for i in ids))
        batch = next((r["ids"] for r in reports if ids[0] in r["ids"]), [])
        if len(batch) > 1:
            return sorted(batch, key=lambda i: i != ids[0]), reports
    raise RuntimeError("the failing message never shared a batch with another one")


@case(rule="lambda.sqs.batch-of-several-records", needs=("poller",), source=SQS + "with-sqs.html")
def batch_of_several_records(target, observe, poller):
    sqs = target.client("sqs")
    ids = [uuid.uuid4().hex for _ in range(10)]
    _send(sqs, poller, ids)
    reports = _reports(sqs, poller, lambda rs: all(_receives(rs, i) for i in ids))
    sizes = [len(r["ids"]) for r in reports]
    observe.value("several_records_in_one_event", max(sizes, default=0) > 1)
    observe.value("never_over_the_batch_size", max(sizes, default=0) <= 10)
    observe.value("every_message_handled", {x for r in reports for x in r["ids"]} == set(ids))


@case(rule="lambda.sqs.whole-batch-returns", needs=("poller",), source=SQS + "services-sqs-configure.html")
def whole_batch_returns(target, observe, poller):
    sqs = target.client("sqs")
    batch, reports = _failing_batch(sqs, poller, "fail-first")
    reports += _reports(sqs, poller, lambda rs: all(2 in _receives(rs, i) for i in batch))
    observe.value("receives_of_the_failing_message", _receives(reports, batch[0]))
    observe.value("receives_of_the_others_in_its_batch", sorted({tuple(_receives(reports, i)) for i in batch[1:]}))


@case(
    rule="lambda.sqs.batch-item-failures",
    needs=("partial_poller",),
    source=SQS + "services-sqs-errorhandling.html",
)
def batch_item_failures(target, observe, partial_poller):
    sqs = target.client("sqs")
    batch, reports = _failing_batch(sqs, partial_poller, "report-first")
    reports += _reports(sqs, partial_poller, lambda rs: 2 in _receives(rs, batch[0]))
    reports += _reports(sqs, partial_poller, lambda rs: False, looks=2)  # 20 s: the others would be back by now
    observe.value("receives_of_the_listed_message", _receives(reports, batch[0]))
    observe.value("receives_of_the_others_in_its_batch", sorted({tuple(_receives(reports, i)) for i in batch[1:]}))


@case(rule="lambda.context.fields", needs=("poller",), source=SQS + "python-context.html")
def context_fields(target, observe, poller):
    sqs, function = target.client("sqs"), poller.function
    _send(sqs, poller, ["one"])
    report = _reports(sqs, poller, bool)[0]
    context = report["context"]
    observe.value("fields", sorted(context))
    observe.value("function_name", context["function_name"] == function.name == report["env_function_name"])
    observe.value("function_version", context["function_version"])
    observe.value("arn_ends_with_the_name", context["invoked_function_arn"].endswith(f":function:{function.name}"))
    observe.value("memory_limit_in_mb", context["memory_limit_in_mb"])
    observe.value("log_group_name", context["log_group_name"] == f"/aws/lambda/{function.name}")
    observe.value("request_id_length", len(context["aws_request_id"]))
    observe.value("remaining_within_the_timeout", 0 < report["remaining_ms"] <= function.timeout * 1000)
