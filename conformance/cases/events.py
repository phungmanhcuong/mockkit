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
