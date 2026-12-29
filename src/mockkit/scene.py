"""The parts of a mock file that start a test and check it at the end.

`env`        environment variables for the test
`resources`  moto tables (with items), queues, topics, buckets (with objects), and what connects them: subscriptions,
             rules and notifications; made when the test starts
`expect`     what must be true when the test ends: queue contents, table contents, bucket contents, call counts

All three are checked when the file is loaded: a misspelled key is an error, never a check that is skipped."""

from __future__ import annotations

import base64
import json
import re
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import access
from .spec import MockError, check_operators, matches

if TYPE_CHECKING:
    from . import Kit

KEYS = ("env", "resources", "expect")
SERVICES = {
    "tables": "dynamodb",
    "queues": "sqs",
    "topics": "sns",
    "buckets": "s3",
    "subscriptions": "sns",
    "rules": "events",
    "notifications": "s3",
}
RESOURCE_KEYS = {  # the keys of one table, queue, ...; those of the last three and the queue are the helpers' options
    "tables": {"key", "sort", "items", "gsi", "lsi", "stream", "ttl"},
    "queues": {
        *("name", "visibility_timeout", "delay_seconds", "dead_letter", "max_receive_count"),
        "content_based_deduplication",
    },
    "subscriptions": {"topic", "to", "filter_policy", "filter_scope", "raw"},
    "rules": {"pattern", "to", "bus", "enabled"},
    "notifications": {"bucket", "to", "events", "prefix", "suffix"},
}
EXPECT = ("queues", "tables", "buckets", "calls")
PLACE = re.compile(r"\{(queue|topic)\.([^{}\s]+)\}")
OPERATORS = ({"$regex"}, {"$exists"}, {"$json"}, {"$unordered"})
MAX_MESSAGES = 10_000


def _only(value: Any, kind: type | tuple[type, ...], what: str, example: str) -> Any:
    if not isinstance(value, kind) or isinstance(value, bool):
        raise MockError(f"{what} must be {example}; got {value!r}")
    return value


def _keys(given: dict, allowed: Any, what: str, places: bool = False) -> None:
    """`places`: `region` and `account` are allowed too; access.places() has read and removed them by now."""
    bad = sorted(set(given) - set(allowed))
    if bad:
        known = {*allowed, "region", "account"} if places else allowed
        raise MockError(f"{what}: unknown key(s) {bad}; allowed {sorted(known)}")


class JsonBody(bytes):
    """An object's content written as JSON: `{"$json": {...}}`. In `expect` the content is compared as JSON."""

    value: Any


def _body(value: Any, folder: Path, what: str) -> bytes:
    """An object's content: text, {"$json": ...} for JSON, {"$b64": "..."} for bytes, or {"$file": "x.pdf"} (next to the
    mock file; "file" without the $ works too)."""
    if isinstance(value, dict) and set(value) == {"$json"}:
        body = JsonBody(json.dumps(value["$json"], ensure_ascii=False).encode())
        body.value = value["$json"]
        return body
    if isinstance(value, str):
        return value.encode()
    if isinstance(value, dict) and set(value) == {"$b64"} and isinstance(value["$b64"], str):
        try:
            return base64.b64decode(value["$b64"], validate=True)
        except ValueError:
            raise MockError(f"{what}: $b64 is not valid base64") from None
    name = next(iter(value.values())) if isinstance(value, dict) and set(value) in ({"file"}, {"$file"}) else None
    if isinstance(name, str):
        try:
            return (folder / name).read_bytes()
        except OSError as e:
            raise MockError(f"{what}: {e}") from None
    raise MockError(f'{what} must be text, {{"$json": ...}}, {{"$b64": "..."}} or {{"$file": "name"}}; got {value!r}')


def _number(v: Any) -> Any:
    """Numbers as DynamoDB keeps them, so 19.99 in a file equals Decimal("19.99") in a table."""
    if isinstance(v, bool):
        return v
    if isinstance(v, float):
        v = Decimal(str(v))
    if isinstance(v, Decimal):
        return int(v) if v.is_finite() and v == v.to_integral_value() else v
    return v


def plain(v: Any) -> Any:
    """What a table item or a message looks like in a mock file: sets as sorted lists, bytes as {"$b64": ...}."""
    if isinstance(v, dict):
        return {k: plain(x) for k, x in v.items()}
    if isinstance(v, (set, frozenset)):
        return AnyOrder(plain(x) for x in v)
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    if isinstance(v, (bytes, bytearray)) or hasattr(v, "value") and isinstance(getattr(v, "value", None), bytes):
        raw = bytes(v) if isinstance(v, (bytes, bytearray)) else v.value
        return {"$b64": base64.b64encode(raw).decode()}
    return _number(v)


class AnyOrder(list):
    """A DynamoDB set: it has no order, so the file's list may give its values in any order."""


def same(expected: Any, actual: Any) -> bool:
    """Exact comparison: the same keys, the same length, the same values. Where the file uses a match operator
    ($regex, $exists, $json, $unordered) that operator decides, for ids and times that change on every run."""
    if isinstance(expected, dict) and set(expected) == {"$unordered"} and isinstance(expected["$unordered"], list):
        return isinstance(actual, list) and same_items(expected["$unordered"], list(actual))
    if isinstance(expected, dict) and set(expected) == {"$json"}:
        if not isinstance(actual, str):  # a queue message that holds JSON was read as JSON already
            return same(expected["$json"], actual)
        try:
            return isinstance(actual, str) and same(expected["$json"], json.loads(actual, parse_constant=_no_constant))
        except ValueError:
            return False
    if isinstance(expected, dict) and set(expected) in OPERATORS:
        return matches(expected, actual)
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        absent = {k for k, v in expected.items() if v == {"$exists": False}}
        if set(expected) - absent != set(actual):
            return False
        return all(v == {"$exists": True} or same(v, actual[k]) for k, v in expected.items() if k not in absent)
    if isinstance(expected, list) and isinstance(actual, AnyOrder):
        return same_items(expected, list(actual))
    if isinstance(expected, list):
        return isinstance(actual, list) and len(expected) == len(actual) and all(map(same, expected, actual))
    if isinstance(expected, bool) or isinstance(actual, bool):
        return expected is actual
    return bool(_number(expected) == _number(actual))


def same_items(expected: list, actual: list) -> bool:
    """The same things in any order: every expected item paired with its own actual item."""
    if len(expected) != len(actual):
        return False
    fits = [[j for j, item in enumerate(actual) if same(want, item)] for want in expected]
    owner: dict[int, int] = {}  # actual item -> the expected item it is paired with

    def place(i: int, seen: set[int]) -> bool:
        """Give expected item i an actual item, moving an earlier pair aside when that frees one (so the time
        stays small even when many items are equal)."""
        for j in fits[i]:
            if j not in seen:
                seen.add(j)
                if j not in owner or place(owner[j], seen):
                    owner[j] = i
                    return True
        return False

    return all(place(i, set()) for i in range(len(expected)))


class Scene:
    def __init__(self) -> None:
        self.env: dict[str, str] = {}
        self.tables: dict[str, dict] = {}
        self.queues: dict[str, dict] = {}  # name -> its options
        self.topics: list[str] = []
        self.buckets: dict[str, dict[str, bytes]] = {}
        self.subscriptions: list[dict] = []
        self.rules: dict[str, dict] = {}
        self.notifications: list[dict] = []
        self.expect: dict[str, dict] = {k: {} for k in EXPECT}
        self.names: dict[str, str] = {}  # "queue.ship" -> its URL, "topic.x" -> its ARN, once created
        self.checked = False  # the end checks ran (once, also when the plugin ran them before the mocks stop)
        self._read: dict[str, list] = {}  # only when moto cannot be looked into: messages taken out so far
        self._region: str | None = None  # where the resources were made; the end checks look there
        self.places: access.Places = {}  # those that name a Region or an account of their own

    def reset(self) -> None:
        """Before each start: nothing is left of an earlier run of the same Kit."""
        self.names, self.checked, self._read, self._region = {}, False, {}, None

    # -- loading -------------------------------------------------------------------------------------------
    def add(self, doc: dict, name: str, folder: Path) -> None:
        """Check a mock document's env / resources / expect and merge them. A value an earlier file gave wins for
        `env` (the closest marker's file is loaded first); a resource or a check named twice is an error."""
        env = _only(doc.get("env", {}), dict, f"{name}: `env`", 'an object of names to text, e.g. {"TABLE": "orders"}')
        for k, v in env.items():
            ok = isinstance(v, str) and k and "=" not in k and "\x00" not in k and "\x00" not in v
            if not ok:
                raise MockError(f"{name}: env.{k} must be text (and a name has no '=' or null character); got {v!r}")
        res = _only(doc.get("resources", {}), dict, f"{name}: `resources`", "an object")
        _keys(res, SERVICES, f"{name}: resources")
        res, own_places = access.places(res, name)
        exp = _only(doc.get("expect", {}), dict, f"{name}: `expect`", "an object")
        _keys(exp, EXPECT, f"{name}: expect")
        for what, part in [("expect", doc.get("expect")), *((f"expect.{k}", v) for k, v in exp.items())]:
            if part == {}:
                raise MockError(f"{name}: `{what}` is empty, so it checks nothing; say what must be true, or delete it")
        tables = {
            n: self._table(n, t, name)
            for n, t in _only(
                res.get("tables", {}), dict, f"{name}: resources.tables", "an object of table names"
            ).items()
        }
        queue_list = _only(res.get("queues", []), list, f"{name}: resources.queues", 'a list of names, e.g. ["jobs"]')
        queue_options = [self._queue(q, f"{name}: resources.queues") for q in queue_list]
        queues = [q["name"] for q in queue_options]
        topics = _only(res.get("topics", []), list, f"{name}: resources.topics", 'a list of names, e.g. ["news"]')
        for n in [*queues, *topics]:
            _only(n, str, f"{name}: a queue or topic name", "text")
        connections = {
            part: [
                self._connection(c, needed, part, f"{name}: resources.{part}[{i}]")
                for i, c in enumerate(_only(res.get(part, []), list, f"{name}: resources.{part}", "a list of objects"))
            ]
            for part, needed in (("subscriptions", "topic"), ("notifications", "bucket"))
        }
        rules = {
            n: self._connection(r, "pattern", "rules", f"{name}: resources.rules.{n}")
            for n, r in _only(res.get("rules", {}), dict, f"{name}: resources.rules", "an object of rule names").items()
        }
        buckets: dict[str, dict[str, bytes]] = {}
        for b, objects in _only(
            res.get("buckets", {}), dict, f"{name}: resources.buckets", "an object of bucket names"
        ).items():
            _only(objects, dict, f"{name}: resources.buckets.{b}", 'an object of keys to content, e.g. {"a.txt": "hi"}')
            buckets[b] = {k: _body(v, folder, f"{name}: resources.buckets.{b}.{k}") for k, v in objects.items()}
        checks: dict[str, dict] = {k: _only(exp.get(k, {}), dict, f"{name}: expect.{k}", "an object") for k in EXPECT}
        for q, want in checks["queues"].items():
            _only(want, list, f"{name}: expect.queues.{q}", "the list of messages the queue must hold")
            check_operators(want, f"{name}: expect.queues.{q}")
        for t, want in checks["tables"].items():
            _only(want, list, f"{name}: expect.tables.{t}", "the list of items the table must hold")
            for item in want:
                _only(item, dict, f"{name}: expect.tables.{t}: an item", "an object")
            check_operators(want, f"{name}: expect.tables.{t}")
        held: dict[str, dict[str, bytes]] = {}
        for b, want in checks["buckets"].items():
            _only(want, dict, f"{name}: expect.buckets.{b}", "an object of keys to content")
            held[b] = {k: _body(v, folder, f"{name}: expect.buckets.{b}.{k}") for k, v in want.items()}
            for k, body in held[b].items():
                if isinstance(body, JsonBody):
                    check_operators(body.value, f"{name}: expect.buckets.{b}.{k}")
        checks["buckets"] = held  # a new object: the document itself is not changed
        for target, n in checks["calls"].items():
            if isinstance(n, bool) or not isinstance(n, int) or n < 0:
                raise MockError(f"{name}: expect.calls.{target} must be a count (0 = never); got {n!r}")
            from .calllog import parse_target

            parse_target(target)  # a misspelled service or operation: an error now, not a 0 that always holds
        twice = (
            [f"table {n}" for n in tables if n in self.tables]
            + [f"queue {n}" for n in queues if n in self.queues or queues.count(n) > 1]
            + [f"topic {n}" for n in topics if n in self.topics or topics.count(n) > 1]
            + [f"bucket {n}" for n in buckets if n in self.buckets]
            + [f"rule {n}" for n in rules if n in self.rules]
            + [f"expect.{k}.{n}" for k in EXPECT for n in checks[k] if n in self.expect[k]]
        )
        if twice:
            raise MockError(f"{name}: {twice[0]} is declared twice (in this file or in another file of this test)")
        for k, v in env.items():
            self.env.setdefault(k, v)
        self.tables.update(tables)
        self.queues.update({q.pop("name"): q for q in queue_options})
        self.subscriptions += connections["subscriptions"]
        self.notifications += connections["notifications"]
        self.rules.update(rules)
        self.topics += topics
        self.buckets.update(buckets)
        self.places.update(own_places)
        for k in EXPECT:
            self.expect[k].update(checks[k])

    @staticmethod
    def _queue(q: Any, what: str) -> dict:
        """A name, or an object with the name and the options of `mockkit.queue`."""
        if isinstance(q, str):
            return {"name": q}
        _only(q, (str, dict), f"{what}: a queue", 'a name or an object like {"name": "jobs", "delay_seconds": 5}')
        _keys(q, RESOURCE_KEYS["queues"], what, places=True)
        if not isinstance(q.get("name"), str):
            raise MockError(f"{what}: a queue needs a name; got {q!r}")
        return dict(q)

    @staticmethod
    def _connection(c: Any, needed: str, part: str, what: str) -> dict:
        """A subscription, rule or notification: what it is for, and where it sends."""
        _only(c, dict, what, f"an object with {needed!r} and 'to'")
        _keys(c, RESOURCE_KEYS[part], what)
        for k in (needed, "to"):
            if k not in c:
                raise MockError(f"{what} needs {k!r}")
        return dict(c)

    @staticmethod
    def _table(n: str, t: Any, name: str) -> dict:
        what = f"{name}: resources.tables.{n}"
        if isinstance(t, list):
            t = {"items": t}
        _only(t, dict, what, 'a list of items, or {"key": "pk", "sort": "sk", "items": [...]}')
        _keys(t, RESOURCE_KEYS["tables"], what, places=True)
        out = {**t, "key": t.get("key", "pk"), "sort": t.get("sort"), "items": t.get("items", [])}
        _only(out["key"], str, f"{what}.key", "the name of the partition key")
        if out["sort"] is not None:
            _only(out["sort"], str, f"{what}.sort", "the name of the sort key")
        _only(out["items"], list, f"{what}.items", "a list of items")
        for item in out["items"]:
            _only(item, dict, f"{what}: an item", "an object")
            missing = [k for k in (out["key"], out["sort"]) if k is not None and k not in item]
            if missing:
                raise MockError(f"{what}: the item {item!r} has no {missing[0]!r} (the table's key)")
        return out

    @property
    def has_any(self) -> bool:
        return bool(self.env or self.services() or any(self.expect.values()))

    @property
    def has_expect(self) -> bool:
        return any(self.expect.values())

    def services(self) -> tuple[str, ...]:
        """The moto services the declared resources need."""
        return tuple(sorted({service for part, service in SERVICES.items() if getattr(self, part)}))

    # -- start ---------------------------------------------------------------------------------------------
    def create(self, kit: Kit) -> None:
        """Make the resources in moto. These calls are not part of the test: they are not logged or counted."""
        from . import moto_backend

        for part, declared in (("queues", self.queues), ("tables", self.tables), ("buckets", self.buckets)):
            for n in self.expect[part]:
                if n not in declared:
                    raise MockError(
                        f"expect.{part}.{n}: no such name in resources.{part} (it holds {sorted(declared)})"
                    )
        if self.services():
            import boto3

            self._region = boto3.session.Session().region_name  # the test's code may switch region later
        for n, t in self.tables.items():
            with access.at(self.places, f"tables.{n}") as region:
                kit.table(n, *t["items"], region=region, **{k: v for k, v in t.items() if k != "items"})
        policy = ("dead_letter", "max_receive_count")
        for n, options in self.queues.items():
            whole = any(k in options for k in policy) and not all(k in options for k in policy)
            own = options if whole else {k: v for k, v in options.items() if k not in policy}
            with access.at(self.places, f"queues.{n}") as region:
                self.names[f"queue.{n}"] = kit.queue(n, region, **own)
        for n, options in self.queues.items():  # when every queue is there, in whatever order the file has them
            if "dead_letter" in options:
                with access.at(self.places, f"queues.{n}") as region:
                    moto_backend.redrive(n, options["dead_letter"], options["max_receive_count"], region)
        for n in self.topics:
            with access.at(self.places, f"topics.{n}") as region:
                self.names[f"topic.{n}"] = kit.topic(n, region)
        kit.aws.access.homes = access.homes(self.places, self._region)
        if self.buckets:
            import boto3

            for b, objects in self.buckets.items():
                kit.bucket(b, self._home(b))
                with moto_backend.setup():
                    s3 = boto3.client("s3")
                    for key, body in objects.items():
                        s3.put_object(Bucket=b, Key=key, Body=body)
        for s in self.subscriptions:  # in the Region and account of the topic
            topic = s["topic"]
            with access.at(self.places, f"topics.{topic}") as region:
                named = self.names.get(f"topic.{topic}", topic)
                kit.subscription(**{**s, "topic": named, "to": self._arn(s["to"])}, region=region)
        for n, r in self.rules.items():  # in those of its queues
            to = [self._arn(t) for t in ([r["to"]] if isinstance(r["to"], str) else r["to"])]
            with access.at(self.places, self._shared(f"rule {n!r}", r["to"])) as region:
                kit.rule(n, **{**r, "to": to}, region=region)
        for one in self.notifications:  # after the first objects: they were there before the test
            kit.notification(**{**one, "to": self._arn(one["to"])}, region=self._home(one["bucket"]))

    def _arn(self, to: str) -> str:
        """The target of a connection: the ARN of a declared queue or topic, else as it was written."""
        from . import moto_backend

        kind, _, name = to.rpartition(":")
        if kind == "sns":
            return self.names.get(f"topic.{name}", to)
        if kind in ("", "sqs") and name in self.queues:
            with access.at(self.places, f"queues.{name}") as region:
                return moto_backend.queue_arn(name, region)
        return to

    def _shared(self, what: str, to: str | list[str]) -> str:
        """Which declared target has the place of all of them, as a key of `places`. moto delivers the events of a rule
        and the notifications of a bucket only there."""
        found = {}
        for t in [to] if isinstance(to, str) else to:
            kind, _, name = t.rpartition(":")
            part = {"": "queues", "sqs": "queues", "sns": "topics"}.get(kind)
            if part and name in getattr(self, part):
                region, account = self.places.get(f"{part}.{name}", (None, None))
                found[region or self._region, account] = f"{part}.{name}"
        if len(found) > 1:
            raise MockError(f"{what}: its targets {', '.join(found.values())} are not in one Region and account")
        return next(iter(found.values()), "")

    def _home(self, bucket: str) -> str | None:
        """The Region of a bucket: the one its notifications go to. "The Amazon SQS queue must be in the same AWS Region
        as your Amazon S3 bucket"
        (https://docs.aws.amazon.com/AmazonS3/latest/userguide/notification-how-to-event-types-and-destinations.html)."""
        to = [n["to"] for n in self.notifications if n["bucket"] == bucket]
        region, account = self.places.get(self._shared(f"notifications of the bucket {bucket!r}", to), (None, None))
        if account:
            raise MockError(
                f"notifications of the bucket {bucket!r}: moto delivers them inside the default account only"
            )
        return region

    def expand(self, name: str, text: str) -> str:
        """`{queue.NAME}` -> the queue's URL, `{topic.NAME}` -> the topic's ARN. Other braces are left alone."""

        def one(m: re.Match[str]) -> str:
            key = f"{m.group(1)}.{m.group(2)}"
            if key not in self.names:
                have = sorted(k for k in self.names if k.startswith(m.group(1)))
                raise MockError(f"env {name}: {m.group(0)} names no {m.group(1)} in `resources` (it holds {have})")
            return self.names[key]

        return PLACE.sub(one, text)

    # -- end -----------------------------------------------------------------------------------------------
    def problems(self, kit: Kit) -> list[str]:
        """Run the `expect` checks with the mocks still on. Reads go to moto and are not counted as calls."""
        self.checked = True
        out: list[str] = []
        if self.expect["queues"] or self.expect["tables"] or self.expect["buckets"]:
            import boto3

            from . import moto_backend

            r = self._region
            with moto_backend.setup():
                for q, want in self.expect["queues"].items():
                    with access.at(self.places, f"queues.{q}") as own:
                        got = self._messages(boto3.client("sqs", region_name=own or r), q, self.names[f"queue.{q}"])
                    ok = same(want, got) if q.endswith(".fifo") else same_items(want, got)
                    if not ok:
                        order = "in this order" if q.endswith(".fifo") else "in any order"
                        out.append(
                            f"expect.queues.{q}: the queue holds {_show(got)}\n  the file says ({order}) {_show(want)}"
                        )
                for t, want in self.expect["tables"].items():
                    with access.at(self.places, f"tables.{t}") as own:
                        got = self._items(boto3.resource("dynamodb", region_name=own or r).Table(t))
                    if not same_items(want, got):
                        out.append(f"expect.tables.{t}: the table holds {_show(got)}\n  the file says {_show(want)}")
                for b, want_objects in self.expect["buckets"].items():
                    got_objects = self._objects(boto3.client("s3", region_name=r), b)
                    if not _same_objects(want_objects, got_objects):
                        out.append(
                            f"expect.buckets.{b}: the bucket holds {_show_objects(got_objects)}\n"
                            f"  the file says {_show_objects(want_objects)}"
                        )
        for target, n in self.expect["calls"].items():
            try:
                kit.verify(target, times=n)
            except AssertionError as e:
                out.append(f"expect.calls: {str(e).strip()}")
        return out

    def table_items(self, table: str) -> list:
        import boto3

        from . import moto_backend

        with moto_backend.setup(), access.at(self.places, f"tables.{table}") as own:
            return self._items(boto3.resource("dynamodb", region_name=own or self._region).Table(table))

    def bucket_objects(self, bucket: str) -> dict[str, Any]:
        import boto3

        from . import moto_backend

        with moto_backend.setup():
            found = self._objects(boto3.client("s3", region_name=self._region), bucket)
        return {k: body if (text := _text(body)) is None else _message(text) for k, body in found.items()}

    def queue_messages(self, queue: str) -> list:
        import boto3

        from . import moto_backend

        with moto_backend.setup(), access.at(self.places, f"queues.{queue}") as own:
            sqs = boto3.client("sqs", region_name=own or self._region)
            url = self.names.get(f"queue.{queue}") or sqs.get_queue_url(QueueName=queue)["QueueUrl"]
            return self._messages(sqs, queue, url)

    def _messages(self, sqs: Any, name: str, url: str) -> list:
        """Every message the queue holds, oldest first: also one that was received and not deleted, and one that
        is delayed. They are read from moto's own list, so nothing is taken out of the queue and a worker thread
        that still reads it is not disturbed."""
        from .aws import _ACTIVE

        for mock in _ACTIVE:
            if "sqs" in mock.simulators:
                found = mock.simulators["sqs"].engine.find(name, sqs.meta.region_name)
                return [_message(m.body) for m in found.messages] if found else []  # `inspect` groups them
        try:
            from moto.core.models import DEFAULT_ACCOUNT_ID
            from moto.sqs.models import sqs_backends

            account = url.split("/")[-2] or DEFAULT_ACCOUNT_ID
            held = sqs_backends[account][sqs.meta.region_name].queues[name]._messages
            return [_message(m.body) for m in list(held)]
        except (ImportError, KeyError, AttributeError):  # another moto: read the queue as a client would
            got = self._read.setdefault(name, [])
            while len(got) < MAX_MESSAGES:
                batch = sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10).get("Messages", [])
                if not batch:
                    break
                for m in batch:
                    got.append(_message(m["Body"]))
                    sqs.delete_message(QueueUrl=url, ReceiptHandle=m["ReceiptHandle"])
            return got

    @staticmethod
    def _items(table: Any) -> list:
        out: list = []
        kw: dict[str, Any] = {}
        while True:
            page = table.scan(ConsistentRead=True, **kw)
            out += [plain(i) for i in page.get("Items", [])]
            if "LastEvaluatedKey" not in page:
                return out
            kw = {"ExclusiveStartKey": page["LastEvaluatedKey"]}

    @staticmethod
    def _objects(s3: Any, bucket: str) -> dict[str, bytes]:
        out = {}
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
            for o in page.get("Contents", []):
                out[o["Key"]] = s3.get_object(Bucket=bucket, Key=o["Key"])["Body"].read()
        return out


def _message(body: str) -> Any:
    """A body that holds a JSON object or list is compared as JSON; any other body as the text it is ("42")."""
    if body.lstrip()[:1] in ("{", "["):
        try:
            return json.loads(body, parse_constant=_no_constant)
        except ValueError:
            pass
    return body


def _no_constant(name: str) -> Any:
    raise ValueError(name)  # NaN, Infinity: not JSON


def _show(v: Any) -> str:
    def other(o: Any) -> Any:
        return float(o) if isinstance(o, Decimal) else str(o)  # a number stays a number in the message

    return json.dumps(v, default=other, ensure_ascii=False, sort_keys=True)


def _same_objects(want: dict[str, bytes], got: dict[str, bytes]) -> bool:
    if want.keys() != got.keys():
        return False
    return all(
        same({"$json": w.value}, _text(got[k])) if isinstance(w, JsonBody) else w == got[k] for k, w in want.items()
    )


def _text(body: bytes) -> str | None:
    try:
        return body.decode()
    except UnicodeDecodeError:
        return None


def _show_objects(objects: dict[str, bytes]) -> str:
    def text(b: bytes) -> Any:
        try:
            return b.decode()
        except UnicodeDecodeError:
            return {"$b64": base64.b64encode(b).decode()}

    return _show({k: text(v) for k, v in objects.items()})
