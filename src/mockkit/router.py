"""Who gets a message when moto holds the queue, topic, bus or bucket: the queue's content, the subscriptions, rules and
notifications decide, not the request (roadmap 4.3, design E).

- A consumer of a queue gets what moto put into that queue, whoever sent it: SendMessage, SNS, EventBridge, S3 or a
  redrive.
- A function that is subscribed, a target or in a notification configuration gets an event when moto's own matcher
  accepts it. moto's Lambda, which needs docker, is not called.
- A message that no subscription, rule or notification accepted is kept as a `Refusal`; Story.check_flow reports it.

All this holds while a story has consumers and its kit runs moto; without a story moto is left as it is. A call that a
stub answered never reached moto, so its messages come from the request (events.py).

AWS pages behind the rules here (read 2026-12-22):
- https://docs.aws.amazon.com/sns/latest/dg/sns-subscription-filter-policies.html: when a subscription accepts a message
- https://docs.aws.amazon.com/eventbridge/latest/APIReference/API_PutRule.html: "DISABLED: The rule is disabled.
  EventBridge does not match any events against the rule."; a rule with only a schedule "self-trigger[s]"
- https://docs.aws.amazon.com/eventbridge/latest/APIReference/API_PutTargets.html: Input, InputPath, InputTransformer
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/notification-how-to-event-types-and-destinations.html: which
  call sends which S3 event"""

from __future__ import annotations

import copy
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any
from unittest import mock

from . import sources
from .aws import SETUP
from .events import Message, bus_event, from_queue, iso_seconds, listens, sns_event
from .flow import Consumer
from .spec import MockError

if TYPE_CHECKING:
    from .story import Story


@dataclass
class Route:
    """One subscription, rule target or notification, and what it says to one message."""

    kind: str  # the service of the target: "lambda", "sqs", ...
    name: str  # of the function or queue
    arn: str
    accepts: bool
    rule: str  # what it accepts, for the failure message
    event: Any = None  # what a function gets


@dataclass
class Arrival:
    """A message at a topic, bus or bucket moto holds."""

    message: Message
    routes: list[Route]
    functions: list[str]  # every function the topic, bus or bucket can call
    facts: str = ""  # what the rules looked at
    direct: bool = True  # `message` as it is goes to a consumer without a route of its own


@dataclass(eq=False)
class Refusal:
    """A message some consumers did not get because no route of theirs accepted it."""

    message: Message
    consumers: list[Consumer]
    text: str
    accepted: bool  # by another route
    looked: bool = False  # the test asked for it: Story.dropped

    @property
    def lost(self) -> bool:
        """It fails the test. Writing other keys to a bucket is normal, so S3 counts only while its consumer has had
        nothing; a message published for nobody always does."""
        if self.accepted or self.looked:
            return False
        return not self.message.source.startswith("s3:") or not any(c.delivered for c in self.consumers)


def target(arn: str) -> tuple[str, str]:
    """An ARN -> the service and the name of its function, queue, topic or bus."""
    if ":function:" in arn:
        return "lambda", arn.rpartition(":function:")[2].partition(":")[0]
    parts = arn.split(":")
    return (parts[2], parts[-1]) if len(parts) > 2 else ("", arn)


def base(source: str) -> str:
    """The topic, bus or bucket of a source: "s3:invoices/in/a.pdf" -> "s3:invoices"."""
    return source.partition("/")[0]


def tie(consumers: list[Consumer], functions: list[str], source: str) -> dict[Consumer, str]:
    """Which function each consumer of a topic, bus or bucket is. The name says it (`function_name=`, or the handler's
    own name); when one function and one handler are left, they belong together. A guess between several would hide a
    wrong filter, and a handler too many would hide a missing subscription: AWS never calls it."""
    tied = {c: c.function_name for c in consumers if c.function_name in functions}
    left = [f for f in functions if f not in tied.values()]
    others = [c for c in consumers if c not in tied]
    handlers = {id(c.handler) for c in others}
    for c in others:
        if functions and (c.named or len(left) != 1 or len(handlers) > 1):
            known = c.named or not left
            what = f"{c.function_name!r} is none of them." if known else f"which one is {c.text!r}?"
            raise MockError(
                f"{source!r} calls the functions {', '.join(functions)}: {what} Subscribe it, or say which one it is "
                f"with story.on({c.source!r}, ..., function_name=...)"
            )
    return tied | {c: left[0] for c in others if left}


class Router:
    """Hands a story the messages moto delivered."""

    def __init__(self, story: Story) -> None:
        self.story = story
        self._local = threading.local()  # .found: the arrivals of the call this thread makes; .putting, .s3_event
        self._lock = threading.Lock()  # two threads must not both take a message from a queue
        self._patchers: list[Any] = []

    # -- in and out of moto --------------------------------------------------------------------------------------
    def start(self) -> None:
        for service in ("sns", "events", "s3"):
            if service in self.story.kit.moto:
                try:
                    getattr(self, f"_patch_{service}")()
                except (ImportError, AttributeError) as e:
                    self.stop()
                    raise MockError(f"flows cannot follow {service} in this moto (tested with 5.2): {e}") from e

    def stop(self) -> None:
        while self._patchers:
            self._patchers.pop().stop()

    def _patch(self, owner: Any, name: str, make: Callable[[Any], Any]) -> None:
        """Replace `owner.name` by `make(the original)`."""
        p = mock.patch.object(owner, name, make(getattr(owner, name)))
        p.start()
        self._patchers.append(p)

    def _arrived(self, arrival: Arrival) -> None:
        if not getattr(SETUP, "on", False):
            self._local.__dict__.setdefault("found", []).append(arrival)

    # -- after a successful call ---------------------------------------------------------------------------------
    def collect(self) -> None:
        """What the call put on its way enters the flow."""
        for arrival in self._local.__dict__.pop("found", []):
            self._hand_over(arrival)
        for message in self._from_queues():
            self.story._sent(message)

    def _hand_over(self, a: Arrival) -> None:
        story, source = self.story, a.message.source
        near = [c for c in story._consumers if base(c.source) == base(source)]
        tied = tie(near, a.functions, base(source))
        a.message.group = next(story._groups)

        def consumers(r: Route) -> list[Consumer]:
            if r.kind == "sqs":
                return [c for c in story._consumers if _reads(c, r.arn)]
            mine = [c for c in tied if r.kind == "lambda" and tied[c] == r.name]
            return [c for c in mine if listens(c.source, source)] or mine  # one function under several sources

        served = [c for r in a.routes if r.accepts for c in consumers(r)]
        missed = list(dict.fromkeys(c for r in a.routes for c in consumers(r) if c not in served))
        free = [c for c in near if a.direct and c not in tied and c.wants(a.message)]
        if missed:
            rules = [r.rule for r in a.routes if not r.accepts and any(c in missed for c in consumers(r))]
            text = "\n".join([a.facts, *(f"    {rule}" for rule in rules)])
            accepted = bool(free) or any(r.accepts for r in a.routes)
            story._refused(Refusal(a.message, missed, text, accepted))
        elif a.direct and not free and not any(r.accepts for r in a.routes):  # nobody at all
            kind, wants = source.partition(":")[0], {"sns": "subscription", "events": "rule with a target"}
            if kind in wants and not self._waits_behind(kind):
                story._unheard.append(source)  # named if a consumer got nothing
            elif kind in wants:
                text = a.facts if a.routes else f"{a.facts}\n    {base(source)} has no {wants[kind]}"
                story._refused(Refusal(a.message, [], text, accepted=False))
        for r in a.routes:
            if r.accepts and r.kind == "lambda":
                story._send(replace(a.message, event=r.event), consumers(r))
        story._send(a.message, free)

    def _waits_behind(self, kind: str) -> bool:
        """Does a consumer of the test get its messages through any subscription ("sns") or rule ("events")?"""
        ends: list[tuple[str, str]] = []  # where the route starts, the ARN of its target
        if kind == "sns":
            from moto.sns.models import sns_backends

            for topics in [backend for account in list(sns_backends.values()) for backend in list(account.values())]:
                ends += [(f"sns:{s.topic.name}", s.endpoint) for s in topics.subscriptions.values()]
        else:
            from moto.events.models import events_backends

            for events in [backend for account in list(events_backends.values()) for backend in list(account.values())]:
                for bus in events.event_buses.values():
                    ends += [(f"events:{bus.name}", t["Arn"]) for r in bus.rules.values() for t in r.targets]
        return any(
            base(c.source) == start if target(arn)[0] == "lambda" else _reads(c, arn)
            for start, arn in ends
            for c in self.story._consumers
        )

    def _from_queues(self) -> list[Message]:
        """What is new in the queues that have a consumer. What somebody else took out is not waiting any more."""
        story = self.story
        wanted = [(c.source[4:], c.queue_arn) for c in story._consumers if c.source.startswith("sqs:")]
        if "sqs" not in story.kit.moto or not wanted:
            return []
        from . import moto_queue

        with self._lock:
            for m, c in story._waiting.visible + story._waiting.hidden:
                if m.queued and not moto_queue.holds(m):
                    story._waiting.remove(m, c)
            return [from_queue(queue, held, story.kit.clock) for queue, held in moto_queue.new(wanted)]

    # -- SNS -----------------------------------------------------------------------------------------------------
    def _patch_sns(self) -> None:
        from moto.sns import models

        clock = self.story.kit.clock

        def publish(original: Any) -> Any:
            def wrapper(topic: Any, message: str, *args: Any, **kwargs: Any) -> Any:
                message_id = original(topic, message, *args, **kwargs)
                self._published(topic, message, message_id, **kwargs)
                return message_id

            return wrapper

        def deliver(original: Any) -> Any:
            def wrapper(sub: Any, *args: Any, **kwargs: Any) -> None:
                if sub.protocol == "sqs":  # moto looks for the queue in the topic's account
                    sub = copy.copy(sub)
                    sub.account_id = sub.endpoint.split(":")[4]
                if sub.protocol != "lambda":
                    original(sub, *args, **kwargs)

            return wrapper

        self._patch(models.Topic, "publish", publish)
        self._patch(models.Subscription, "publish", deliver)
        self._patch(models, "iso_8601_datetime_with_milliseconds", lambda _: lambda *a: clock.iso())  # the envelope's

    def _published(
        self,
        topic: Any,
        message: str,
        message_id: str,
        subject: str | None = None,
        message_attributes: dict[str, Any] | None = None,
        message_structure: str | None = None,
        **_: Any,
    ) -> None:
        clock, attributes, routes = self.story.kit.clock, message_attributes or {}, []

        def event(text: str, subscription: str) -> dict:
            return sns_event(topic.arn, text, subject, attributes, message_id, subscription, clock)

        for sub in [s for s in topic.sns_backend.subscriptions.values() if s.topic.arn == topic.arn]:
            matcher = sub._filter_policy_matcher
            accepts = matcher is None or matcher.matches(attributes, message)
            kind, name = target(sub.endpoint) if sub.protocol in ("lambda", "sqs") else (sub.protocol, sub.endpoint)
            text = sub._parse_message_structure(message, sub.protocol) if message_structure == "json" else message
            scope = matcher.filter_policy_scope if matcher else ""
            rule = f"filter policy of {kind}:{name} ({scope}): {json.dumps(sub._filter_policy)}"
            what = event(text, sub.arn) if kind == "lambda" else None
            routes.append(Route(kind, name, sub.endpoint, accepts, rule, what))
        text = message
        if message_structure == "json":
            per = json.loads(message)
            text = per.get("lambda", per.get("default", ""))
        facts = f"    its attributes: {json.dumps({k: a['Value'] for k, a in attributes.items()})}"
        one = Message(f"sns:{topic.name}", event(text, f"{topic.arn}:mockkit"), text)
        self._arrived(Arrival(one, routes, _functions(routes), facts))

    # -- EventBridge ---------------------------------------------------------------------------------------------
    def _patch_events(self) -> None:
        from moto.events import models, utils

        clock = self.story.kit.clock

        def put_events(original: Any) -> Any:
            def wrapper(backend: Any, entries: list[dict[str, Any]]) -> Any:
                entries = [{"Time": clock.timestamp(), **e} for e in entries]
                outer, self._local.putting = getattr(self._local, "putting", False), True
                try:
                    results = original(backend, entries)
                finally:
                    self._local.putting = outer  # a bus can be the target of another bus's rule
                for entry, result in zip(entries, results, strict=True):
                    if "EventId" in result:
                        self._put(backend, entry, result["EventId"])
                return results

            return wrapper

        def send_to_targets(original: Any) -> Any:
            def wrapper(rule: Any, event: dict[str, Any], *args: Any, **kwargs: Any) -> None:
                if not _active(rule):
                    return
                if not getattr(self._local, "putting", False):
                    if event["source"] == "aws.s3":
                        event = {**event, "time": clock.timestamp()}
                    if rule.event_pattern.matches_event(event):
                        self._matched(rule, event)
                others = copy.copy(rule)
                others.targets = [t for t in rule.targets if target(t["Arn"])[0] != "lambda"]
                original(others, event, *args, **kwargs)

            return wrapper

        def template(original: str) -> str:  # moto leaves out the account
            return original.replace('"source":', '"account": "<account>", "source":')

        self._patch(models.EventsBackend, "put_events", put_events)
        self._patch(models.Rule, "send_to_targets", send_to_targets)
        self._patch(utils.EventTemplateParser, "DEFAULT_EVENT_INPUT_TEMPLATE", template)

    def _put(self, backend: Any, entry: dict[str, Any], event_id: str) -> None:
        """An entry of PutEvents that EventBridge took: every rule of its bus looks at it."""
        event = bus_event(entry, event_id, backend.region_name, self.story.kit.clock)
        bus = str(entry.get("EventBusName") or "default").rsplit("/", 1)[-1]
        routes = []
        for rule in backend.event_buses[bus].rules.values():
            accepts = _active(rule) and rule.event_pattern.matches_event(event)
            pattern = json.dumps(rule.event_pattern.get_pattern()) + ("" if _active(rule) else " (disabled)")
            for t in rule.targets:
                kind, name = target(t["Arn"])
                what = _target_event(t, event) if kind == "lambda" and accepts else None
                said = f"rule {rule.name!r} to {kind}:{name}: {pattern}"
                routes.append(Route(kind, name, t["Arn"], accepts, said, what))
        facts = f"    the event: source {event['source']!r}, detail-type {event['detail-type']!r}, bus {bus!r}"
        message = Message(f"events:{bus}/{event['detail-type']}", event, entry["Detail"])
        self._arrived(Arrival(message, routes, _functions(routes), facts))

    def _matched(self, rule: Any, event: dict[str, Any]) -> None:
        """An event that did not come with PutEvents (S3, a replay) matched a rule."""
        from moto.events.models import events_backends

        whole = {k: v for k, v in event.items() if k != "ingestion-time"}
        whole["time"] = iso_seconds(event["time"])
        mine = [t for t in rule.targets if target(t["Arn"])[0] == "lambda"]
        routes = [Route("lambda", target(t["Arn"])[1], t["Arn"], True, "", _target_event(t, whole)) for t in mine]
        if routes:
            rules = events_backends[rule.account_id][rule.region_name].event_buses[rule.event_bus_name].rules.values()
            names = [target(t["Arn"]) for r in rules for t in r.targets]
            source = f"events:{rule.event_bus_name}/{event['detail-type']}"
            message = Message(source, whole, json.dumps(whole["detail"]))
            functions = list(dict.fromkeys(name for kind, name in names if kind == "lambda"))
            self._arrived(Arrival(message, routes, functions, direct=False))

    # -- S3 ------------------------------------------------------------------------------------------------------
    def _patch_s3(self) -> None:
        from moto.s3 import models, notifications

        names = notifications.S3NotificationEvent

        def send_event(original: Any) -> Any:
            def wrapper(account_id: str, event_name: Any, bucket: Any, key: Any) -> None:
                if event_name == names.OBJECT_CREATED_PUT_EVENT and key.multipart is not None:
                    return  # moto stores the parts with its own PutObject; S3 sends CompleteMultipartUpload only
                if getattr(self._local, "no_tags", False):
                    return  # moto "tags" every new object, also with nothing
                self._local.s3_event = self._s3_event(event_name, bucket, key)
                original(account_id, event_name, bucket, key)  # to queues and topics
                self._stored(event_name, bucket, key)

            return wrapper

        def event_body(original: Any) -> Any:
            def wrapper(event_name: Any, bucket: Any, key: Any, notification_id: str) -> Any:
                event = copy.deepcopy(self._local.s3_event) or original(event_name, bucket, key, notification_id)
                event["Records"][0]["s3"]["configurationId"] = notification_id
                return event

            return wrapper

        def put_object_tagging(original: Any) -> Any:
            def wrapper(backend: Any, key: Any, tags: Any) -> Any:
                self._local.no_tags = not tags
                try:
                    return original(backend, key, tags)
                finally:
                    self._local.no_tags = False

            return wrapper

        def marker(original: Any) -> Any:
            def wrapper(backend: Any, bucket_name: str, key_name: str) -> Any:
                made = original(backend, bucket_name, key_name)
                bucket = backend.get_bucket(bucket_name)
                notifications.send_event(
                    backend.account_id, names.OBJECT_REMOVED_DELETE_MARKER_CREATED_EVENT, bucket, made
                )
                return made

            return wrapper

        def delete_object(original: Any) -> Any:
            def wrapper(backend: Any, bucket_name: str, key_name: str, version_id: Any = None, **kwargs: Any) -> Any:
                bucket = backend.get_bucket(bucket_name)
                held = bucket.keys.getlist(key_name, []) if bucket.is_versioned and version_id else []
                gone = [k for k in held if str(k.version_id) == str(version_id)]
                done = original(backend, bucket_name, key_name, version_id=version_id, **kwargs)
                if gone and len(held) > 1:  # moto tells only of the last version
                    notifications.send_event(backend.account_id, names.OBJECT_REMOVED_DELETE_EVENT, bucket, gone[0])
                return done

            return wrapper

        self._patch(notifications, "send_event", send_event)
        self._patch(notifications, "_get_s3_event", event_body)
        self._patch(notifications, "_invoke_awslambda", lambda original: lambda *args, **kwargs: None)
        self._patch(models.S3Backend, "put_object_tagging", put_object_tagging)
        self._patch(models.S3Backend, "_set_delete_marker", marker)
        self._patch(models.S3Backend, "delete_object", delete_object)

    def _s3_event(self, event_name: Any, bucket: Any, key: Any) -> dict[str, Any] | None:
        """The event as S3 sends it; None for the kinds only moto builds (tags, ACLs, restores)."""
        name = str(event_name.value).removeprefix("s3:")
        if name not in sources.S3_EVENTS:
            return None
        created = {"size": key.size, "etag": key.etag} if name.startswith("ObjectCreated:") else {}
        upload = {"upload_id": key.multipart.id} if name.endswith("CompleteMultipartUpload") else {}
        return sources.s3(
            name,
            bucket.name,
            key.name,
            version_id=key.version_id if bucket.is_versioned else None,
            region=bucket.region_name,
            clock=self.story.kit.clock,
            **created,
            **upload,
        )

    def _stored(self, event_name: Any, bucket: Any, key: Any) -> None:
        """Something happened to an object: every notification of the bucket looks at it."""
        from moto.s3 import notifications

        routes, config = [], bucket.notification_configuration
        for n in [*config.cloud_function, *config.queue, *config.topic] if config is not None else []:
            kind, name = target(n.arn)
            filters = [f"{f['Name']} {f['Value']!r}" for f in n.filters.get("S3Key", {}).get("FilterRule", [])]
            rule = f"notification to {kind}:{name}: {', '.join([*n.events, *filters])}"
            accepts = n.matches(event_name, key.name)
            event = notifications._get_s3_event(event_name, bucket, key, n.id) if accepts else None
            routes.append(Route(kind, name, n.arn, accepts, rule, event))
        if config is not None and config.event_bridge is not None:
            routes.append(Route("events", "default", "", True, "", None))
        whole = self._local.s3_event
        if whole is None and not any(r.accepts for r in routes):
            return
        place = f"{bucket.name}/{key.name}"
        event = whole or next(r.event for r in routes if r.accepts)
        facts = f"    the event: {event_name.value}, key {key.name!r}"
        functions = _functions(routes)
        if whole is None:  # a tag or an ACL: only for a function whose notification asks for it
            routes = [r for r in routes if r.accepts]
        self._arrived(Arrival(Message(f"s3:{place}", event, place), routes, functions, facts, direct=whole is not None))


def _reads(c: Consumer, queue_arn: str) -> bool:
    return c.source == f"sqs:{target(queue_arn)[1]}" and c.queue_arn in (None, queue_arn)


def _functions(routes: list[Route]) -> list[str]:
    return list(dict.fromkeys(r.name for r in routes if r.kind == "lambda"))


def _active(rule: Any) -> bool:
    """A rule that looks at events: not disabled, and not one with a schedule only (moto lets that one match all)."""
    return rule.state != "DISABLED" and bool(rule.event_pattern.get_pattern())


def _target_event(t: dict[str, Any], event: dict[str, Any]) -> Any:
    """What a rule's target gets."""
    if "Input" in t:
        return json.loads(t["Input"])
    if "InputPath" in t:
        value: Any = event
        for part in t["InputPath"].split(".")[1:]:
            value = value.get(part) if isinstance(value, dict) else None
        return value
    if "InputTransformer" in t:
        from moto.events.utils import EventTemplateParser

        how = t["InputTransformer"]
        given: Any = {**event, "ingestion-time": event["time"]}
        return EventTemplateParser.parse(how["InputTemplate"], how.get("InputPathsMap", {}), given)
    return event
