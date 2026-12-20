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
