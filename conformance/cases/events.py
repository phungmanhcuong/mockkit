from ..framework import case

DOCS = "https://docs.aws.amazon.com/eventbridge/latest/APIReference/API_PutEvents.html"


@case(rule="events.put-events.max-10", source=DOCS)
def put_events_11(target, observe):
    events = target.client("events")

    def put(n):
        entries = [{"Source": "mockkit.conformance", "DetailType": "t", "Detail": "{}"} for _ in range(n)]
        return lambda: events.put_events(Entries=entries)

    observe.call("put_10", put(10))
    observe.call("put_11", put(11))


@case(rule="events.put-events.malformed-detail", source=DOCS)
def put_events_malformed_detail(target, observe):
    events = target.client("events")
    out = events.put_events(
        Entries=[
            {"Source": "mockkit.conformance", "DetailType": "t", "Detail": "not json"},
            {"Source": "mockkit.conformance", "DetailType": "t", "Detail": "{}"},
        ]
    )
    observe.value("failed_entry_count", out["FailedEntryCount"])
    observe.value("error_codes", [e.get("ErrorCode") for e in out["Entries"]])
    observe.value("ids_present", [bool(e.get("EventId")) for e in out["Entries"]])


def _bodies(sqs, queue, wanted):
    """The bodies in a queue: long polling until `wanted` have come, then one more look for what should not come."""
    import json

    out = []
    for _ in range(6):
        enough = len(out) >= wanted
        got = sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=10, WaitTimeSeconds=3 if enough else 10)
        out += [json.loads(m["Body"]) for m in got.get("Messages", [])]
        if enough or not got.get("Messages"):
            break
    return out


def _put(events, run, label, total=150, kind="order", source="mockkit.conformance"):
    import json

    detail = json.dumps({"label": label, "total": total, "run": run})
    out = events.put_events(Entries=[{"Source": source, "DetailType": kind, "Detail": detail}])
    assert out["FailedEntryCount"] == 0, out


@case(
    rule="events.rule.pattern-selects",
    needs=("rule_queue",),
    source="https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-event-patterns.html",
)
def rule_pattern_selects(target, observe, rule_queue):
    events = target.client("events")
    _put(events, rule_queue.run, "match")
    _put(events, rule_queue.run, "total too low", total=100)
    _put(events, rule_queue.run, "other detail type", kind="refund")
    _put(events, rule_queue.run, "other source", source="mockkit.other")
    got = _bodies(target.client("sqs"), rule_queue.queue, 1)
    observe.value("delivered", sorted(e["detail"]["label"] for e in got))
    observe.value("event_keys", sorted(got[0]) if got else [])


@case(
    rule="events.rule.disabled-does-not-deliver",
    needs=("rule_queue",),
    source="https://docs.aws.amazon.com/eventbridge/latest/APIReference/API_DisableRule.html",
)
def disabled_rule(target, observe, rule_queue):
    events = target.client("events")
    _put(events, rule_queue.run, "before")
    target.propagate(30)  # the event is matched before the rule is off
    events.disable_rule(Name=rule_queue.rule)
    target.propagate(60)  # "Allow a short period of time for changes to take effect."
    _put(events, rule_queue.run, "while disabled")
    target.propagate(30)
    events.enable_rule(Name=rule_queue.rule)
    target.propagate(60)
    _put(events, rule_queue.run, "after")
    got = _bodies(target.client("sqs"), rule_queue.queue, 2)
    observe.value("delivered", sorted(e["detail"]["label"] for e in got))
