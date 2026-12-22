"""Weather: the things AWS is allowed to do, and a test on a good day never sees (design G).

A message comes twice or in another order, a read is stale, a batch is done in part, a call is throttled. `rough` does
all of them, a list of names only those. What each effect is, where it applies and the AWS sentence that allows it are
in data/weather.json. Three rules keep correct code passing:

- Each effect strikes once for each target (an operation, a queue, a table) in a test.
- With `rough` the seed and the test's id draw whether that is the first, second or third chance; an effect named by
  itself takes the first. Nothing depends on the time or on other tests, so one test alone meets the same weather.
- Calls that the test file or a conftest.py makes itself, and the Given and Then steps of a story, are left alone: they
  prepare the test and look at the result.

aws.py calls `prepare` when the request is known, `throttle` before an answer is looked for, `debts` before a stub is,
`from_moto` when moto is to answer and `after` with every answer; story.py asks `reorder` and `again`."""

from __future__ import annotations

import copy
import functools
import inspect
import json
import os
import random
import sys
import threading
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from botocore.awsrequest import AWSResponse
from botocore.hooks import first_non_none_response

from .spec import MockError

LAG = 1.0  # clock seconds after which a write is seen by every read. AWS: "after a short time"; the number is ours
_CHANCES = (1, 1, 2, 3)  # what `rough` draws from: every second effect strikes at its first chance


@functools.cache
def _data() -> dict[str, Any]:
    loaded = json.loads((Path(__file__).parent / "data" / "weather.json").read_text(encoding="utf-8"))
    return dict(loaded)


@functools.cache
def _where() -> dict[str, frozenset[str]]:
    """Effect -> what it applies to: a source kind, "service.Operation", or "*"."""
    return {e["name"]: frozenset(e["where"]) for e in _data()["effects"]}


def effects(value: Any, where: str = "weather") -> tuple[str, ...]:
    """The effects a setting names: "calm" (none), "rough" (all), names in a list or with commas between them."""
    names = [n.strip() for n in value.split(",")] if isinstance(value, str) else value
    if names == ["calm"]:
        return ()
    if names == ["rough"]:
        return tuple(_where())
    if not isinstance(names, (list, tuple)) or not names or any(n not in _where() for n in names):
        raise MockError(f"{where}: weather is calm, rough, or a list of {', '.join(_where())}; got {value!r}")
    return tuple(dict.fromkeys(names))


@dataclass
class _Read:
    """The last answer stubs gave to a read; `written`: when its table was written to after that."""

    tables: set[str]
    answer: dict
    written: float | None = None


@dataclass
class _Call:
    """One call of the code under test, from the request to the answer."""

    mock: Any  # the AwsMock it was made under
    service: str
    target: str
    sent: dict  # the request, typed
    region: str
    throttled: bool = False
    held: tuple[str, int] | None = None  # the entry of the batch that is not done
    one_message: bool = False
    paid: list[tuple[tuple[str, int], Any]] = field(default_factory=list)  # entries done now, and their answers
    done: bool = False  # the weather gave the whole answer itself
    old: dict[str, list] = field(default_factory=dict)  # table -> the items a write to moto is about to change


class Weather:
    """The weather of one test. `applied` says what it did."""

    def __init__(
        self,
        value: Any = None,
        seed: int | None = None,
        *,
        default: Any = "calm",
        node: str = "",
        test_file: str | Path | None = None,
    ) -> None:
        if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
            raise MockError(f"seed must be a whole number, got {seed!r}")
        self.seed = random.randrange(1_000_000) if seed is None else seed
        self.node = node
        self.applied: list[str] = []
        # Set by the story: a Given or a Then. One flag for all threads on purpose: a Then may look through the thread
        # pool of the code under test, and that has to be calm. A thread that outlives its When meets no weather
        # meanwhile, which fails nobody.
        self.resting = False
        self._value, self._default = None, default
        self._test_file = None if test_file is None else str(test_file)
        self._effects = effects(default)
        self._chances: Counter[tuple[str, str]] = Counter()
        self._lock = threading.RLock()
        self._late: dict[str, list[tuple[str, Any, Any]]] = {}  # operation -> (place, entry, answer) of a held entry
        self._kept: dict[str, dict] = {}  # request -> the answer of a stub that is given the next time
        self._reads: dict[str, _Read] = {}
        self._before: dict[tuple[str, str], tuple[float, list]] = {}  # Region and table -> time of the write, old items
        self._pages: dict[str, tuple[Any, Any]] = {}  # made-up LastEvaluatedKey -> the key it stands for, a stub's page
        if value is not None:
            self.choose(value)

    # -- settings ------------------------------------------------------------------------------------------------
    def choose(self, value: Any, where: str = "weather") -> None:
        """The first setting wins: the marker or `Kit(weather=)`, then a mock file, then the default of the run."""
        found = effects(value, where)
        if self._value is None:
            self._value, self._effects = value, found

    @property
    def effects(self) -> tuple[str, ...]:
        return self._effects

    @property
    def name(self) -> str:
        """As `--mockkit-weather` takes it."""
        value = self._default if self._value is None else self._value
        return value if isinstance(value, str) else ",".join(value)

    def report(self) -> str:
        """For a failed test: the seed, what was done, and how to get the same weather again."""
        done = "".join(f"\n  {line}" for line in self.applied) or " nothing, so the weather is not the reason"
        text = f"weather {self.name}, seed {self.seed}; applied:{done}"
        if self.node:
            node = self.node.replace('"', '\\"')
            text += f'\nagain: pytest "{node}" --mockkit-weather={self.name} --mockkit-seed={self.seed}'
        return text

    # -- chances -------------------------------------------------------------------------------------------------
    def _applies(self, effect: str, target: str) -> bool:
        return effect in self._effects and not _where()[effect].isdisjoint({target, "*"})

    def _strikes(self, effect: str, on: str) -> bool:
        """A chance for this effect on this target: is it the one drawn?"""
        with self._lock:
            self._chances[effect, on] += 1
            return self._chances[effect, on] == self._drawn(effect, on)

    def _drawn(self, effect: str, on: str) -> int:
        named = self._effects != tuple(_where())
        return 1 if named else self._random(effect, on).choice(_CHANCES)

    def _over(self, effect: str, on: str) -> bool:
        """It has struck: nothing to prepare for any more."""
        return self._chances[effect, on] >= self._drawn(effect, on)

    def _random(self, *words: str) -> random.Random:
        return random.Random("|".join((str(self.seed), self.node, *words)))  # text: the same in every process

    def _did(self, effect: str, text: str) -> None:
        with self._lock:
            self.applied.append(f"{effect}: {text}")

    def _is_the_tests_own(self) -> bool:
        """The call comes from the test file or a conftest.py, not from the code under test."""
        if self.resting:
            return True
        if self._test_file is None:
            return False
        caller = _caller()
        return caller == self._test_file or os.path.basename(caller) == "conftest.py"

    # -- one AWS call --------------------------------------------------------------------------------------------
    def _prepare(self, mock: Any, params: dict, context: dict, model: Any) -> None:
        service, target = model.service_model.service_name, f"{model.service_model.service_name}.{model.name}"
        sent, region = context["mockkit_params"], context.get("client_region") or "us-east-1"
        call = _Call(mock, service, target, sent, region)
        on_moto, own = service in mock.moto, self._is_the_tests_own()
        if on_moto and "ExclusiveStartKey" in params:
            self._next_page(params, call)
        if on_moto and service == "dynamodb" and "stale_read" in self._effects:
            self._remember(call, own)
        if own:
            return
        context["mockkit_weather"] = call
        call.throttled = self._applies("throttle", target) and self._strikes("throttle", target)
        if self._applies("partial_batch", target):
            places = _may_be_held(target, sent)
            if places and self._strikes("partial_batch", target):
                call.held = self._random("entry", target).choice(places)
                if on_moto:  # it really does not happen
                    params.update({k: v for k, v in _without(target, params, [call.held]).items() if k in _BATCH_KEYS})
        if self._applies("fewer_messages", target) and sent.get("MaxNumberOfMessages", 1) > 1:
            call.one_message = self._strikes("fewer_messages", sent.get("QueueUrl", ""))
            if call.one_message and on_moto:
                params["MaxNumberOfMessages"] = 1

    def _throttle(self, call: _Call, model: Any, params: dict, client: Any, again: Callable[[], Any]) -> Any:
        """The service's own error; the common one for a client that retries, but does not know this code. That happens:
        in botocore 1.43 a client for Organizations changes the retry table of its session, and Lambda clients made
        after it no longer try a 429 again in legacy mode. One that retries neither has its retries off."""
        from .aws import ask_retry

        call.throttled = False
        rows = _throttled(model)
        answers = [call.mock._build(_refusal(call, row), model, {}) for row in rows]
        asked = [functools.partial(ask_retry, client, model, answer, 1, params) for answer in answers]

        def survives(n: int, answer: Any) -> bool:
            retry = first_non_none_response(answer)
            ok = retry is not None and retry is not False
            if ok or n == len(rows) - 1:
                what = "the SDK tried again" if ok else "this client does not try again, the code got the error"
                self._did("throttle", f"{call.target} got {rows[n if ok else 0]['code']}; {what}")
            return ok

        first = asked[0]()
        if not inspect.isawaitable(first):
            survived = survives(0, first) or any(survives(n, ask()) for n, ask in enumerate(asked) if n)
            return None if survived else answers[0]

        async def later() -> Any:
            for n, ask in enumerate(asked):
                if survives(n, await (ask() if n else first)):
                    answer = again()
                    return await answer if inspect.isawaitable(answer) else answer
            return answers[0]

        return later()

    def _debts(self, call: _Call, model: Any, request: dict) -> tuple[dict, Any]:
        """What an earlier answer of a stub left out is given now, so the stub is not asked a second time: a whole
        answer, or entries of a batch. Returns the request without those entries, and the answer if none is left."""
        page = self._pages.get(_page_name(call.sent, call.sent.get("ExclusiveStartKey")), (None, None))[1]
        if page is not None:
            return request, _ready(page)
        with self._lock:
            kept = self._kept.pop(_key(call.target, request), None)
            if kept is not None:
                if call.target == "sqs.ReceiveMessage":
                    kept = self._part_of_messages(call, request, kept, request.get("MaxNumberOfMessages", 1))
                return request, _ready(kept)
            late = self._late.get(call.target, [])
            for place in _places(call.target, request) if late else []:
                entry = _bare(_entry(call.target, request, place))
                found = next((x for x in late if x[:2] == (place[0], entry)), None)
                if found is not None:
                    late.remove(found)
                    call.paid.append((place, found[2]))
        if not call.paid:
            return request, None
        rest = _without(call.target, request, [place for place, _ in call.paid])
        if _places(call.target, rest):
            return rest, None
        return rest, _ready(copy.deepcopy(_EMPTY[call.target]))

    def _after(self, call: _Call, model: Any, parsed: dict, stubbed: bool) -> None:
        if call.paid and stubbed:
            for (group, n), answer in call.paid:
                _pay(call.target, parsed, group, n, _entry(call.target, call.sent, (group, n)), answer)
        if not stubbed:  # a write that failed changed nothing: the one before it can still be seen late
            now = call.mock.clock.timestamp()
            with self._lock:
                self._before.update({(call.region, table): (now, old) for table, old in call.old.items()})
        if call.held is not None:
            self._hold(call, model, parsed, stubbed)
        if call.one_message:
            self._one_message(call, parsed, stubbed)
        if stubbed and call.service == "dynamodb":
            self._after_stub(call, model, parsed)

    # -- part of a batch -----------------------------------------------------------------------------------------
    def _hold(self, call: _Call, model: Any, parsed: dict, stubbed: bool) -> None:
        from .aws import to_json

        assert call.held is not None
        (group, n), entry = call.held, _entry(call.target, call.sent, call.held)
        done = _fail(call, parsed, entry, stubbed)
        if done is None:  # the stub says itself that this one failed
            return
        if stubbed:
            as_json = _entry(call.target, to_json(model.input_shape, call.sent), call.held)
            with self._lock:
                self._late.setdefault(call.target, []).append((group, _bare(as_json), done[0]))
        self._did("partial_batch", f"{call.target} did not do entry {n + 1} of {group}: {_short(entry)}")

    # -- fewer messages ------------------------------------------------------------------------------------------
    def _one_message(self, call: _Call, parsed: dict, stubbed: bool) -> None:
        got = parsed.get("Messages") or []
        queue = call.sent.get("QueueUrl", "")
        if len(got) < (2 if stubbed else 1):  # an empty queue is not the chance
            with self._lock:
                self._chances["fewer_messages", queue] -= 1
            return
        if stubbed:
            parsed["Messages"] = got[:1]
            with self._lock:
                self._kept[_key(call.target, call.sent)] = {"Messages": got[1:]}
        name, asked = queue.rpartition("/")[2], call.sent["MaxNumberOfMessages"]
        self._did("fewer_messages", f"{call.target} on {name} gave 1 message, {asked} were asked for")

    def _part_of_messages(self, call: _Call, request: dict, kept: dict, most: int) -> dict:
        got = kept["Messages"]
        if len(got) > most:
            self._kept[_key(call.target, request)] = {"Messages": got[most:]}
        return {"Messages": got[:most]}

    # -- an empty page -------------------------------------------------------------------------------------------
    def _page_strikes(self, call: _Call) -> bool:
        filtered = any(k in call.sent for k in ("FilterExpression", "QueryFilter", "ScanFilter"))
        if not filtered or not self._applies("empty_page", call.target):
            return False
        return self._strikes("empty_page", f"{call.target} {_table_of(call.sent)}")

    def _empty_page(self, call: _Call, key: dict, answer: dict | None = None) -> dict:
        """The answer; every request with this key gets the page this one asked for: from moto, or `answer`."""
        page: dict = {"Count": 0, "ScannedCount": 1, "LastEvaluatedKey": copy.deepcopy(key)}
        if call.sent.get("Select") != "COUNT":
            page["Items"] = []
        with self._lock:
            self._pages[_page_name(call.sent, key)] = (call.sent.get("ExclusiveStartKey"), copy.deepcopy(answer))
        self._did("empty_page", f"{call.target} on {_table_of(call.sent)}: no items, and a LastEvaluatedKey")
        return page

    def _next_page(self, params: dict, call: _Call) -> None:
        """moto does not know the made-up key: it gets the one the empty page was asked with."""
        page = self._pages.get(_page_name(call.sent, call.sent.get("ExclusiveStartKey")))
        if page is not None:
            del params["ExclusiveStartKey"]
            params.update({} if page[0] is None else {"ExclusiveStartKey": page[0]})

    # -- stale reads and pages, answered by stubs ----------------------------------------------------------------
    def _after_stub(self, call: _Call, model: Any, parsed: dict) -> None:
        from .aws import to_json

        body = {k: v for k, v in parsed.items() if k != "ResponseMetadata"}
        if call.target in ("dynamodb.Query", "dynamodb.Scan") and self._page_strikes(call):
            page = self._empty_page(call, _made_up_key(body, len(self._pages)), body)
            _replace(parsed, body, page)
        elif self._applies("stale_read", call.target) and not _consistent(call.sent):
            name = _key(call.target, to_json(model.input_shape, call.sent))
            old = self._old_answer(call, name, body)
            if old is not None:
                with self._lock:
                    self._kept[name] = body
                _replace(parsed, body, old)
        elif call.target.rpartition(".")[2] in _WRITES:
            with self._lock:
                for name, read in list(self._reads.items()):
                    if read.tables & set(_tables(call.sent)):
                        read.written = call.mock.clock.timestamp()
                        self._kept.pop(name, None)  # the next stub answers with what is there now

    def _old_answer(self, call: _Call, name: str, body: dict) -> dict | None:
        """What the same read got before the last write, when this is the read to answer so."""
        tables = set(_tables(call.sent))
        with self._lock:
            read = self._reads.get(name)
            self._reads[name] = _Read(tables, copy.deepcopy(body))
        if read is None or read.written is None or read.answer == body:
            return None
        on = ", ".join(sorted(tables))
        if call.mock.clock.timestamp() - read.written >= LAG or not self._strikes("stale_read", on):
            return None
        self._did("stale_read", f"{call.target} on {on} answered as before the last write")
        return read.answer

    # -- stale reads and pages, answered by moto -----------------------------------------------------------------
    def _from_moto(self, call: _Call, model: Any) -> Any:
        """The answer moto would give a moment earlier, or an empty page; None: moto answers as always."""
        from . import moto_stale

        if call.target in ("dynamodb.Query", "dynamodb.Scan"):
            key = moto_stale.some_key(call.region, _table_of(call.sent), call.sent.get("IndexName"))
            if key is not None and self._page_strikes(call):
                call.done = True
                return _ready(self._empty_page(call, key))
        if call.held or not self._applies("stale_read", call.target) or _consistent(call.sent):
            return None
        for table in _tables(call.sent):
            written, old = self._before.get((call.region, table), (0.0, None))
            if old is None or call.mock.clock.timestamp() - written >= LAG:
                continue
            stale = moto_stale.read(model.name, call.sent, call.region, table, old)
            if stale is None:  # it does not see what was written
                continue
            with self._lock:
                self._before.pop((call.region, table), None)  # the first read of it, stale or not
            if self._strikes("stale_read", table):
                call.done = True
                self._did("stale_read", f"{call.target} on {table} answered as before the last write")
                return _ready(stale)
        return None

    def _remember(self, call: _Call, own: bool) -> None:
        """Before a write reaches moto: the items as they are now. What the test itself writes was always there."""
        from . import moto_stale

        operation = call.target.rpartition(".")[2]
        if operation not in _WRITES:
            return
        for table, attributes in _written(operation, call.sent).items():
            place = (call.region, table)
            if own or self._over("stale_read", table):
                self._before.pop(place, None)
                continue
            call.old[table] = moto_stale.items(call.region, table, attributes)

    # -- messages on their way to a consumer ---------------------------------------------------------------------
    def reorder(self, waiting: Any, item: tuple[Any, Any]) -> tuple[Any, Any]:
        """The message to hand over now: `item`, or the one behind it, which then goes first."""
        message, consumer = item
        behind = next((x for x in waiting.visible if x[1] is consumer and x[0] is not message), None)
        if behind is None or not self._loose("reorder", consumer) or not self._strikes("reorder", consumer.source):
            return item
        a, b = (next(i for i, x in enumerate(waiting.visible) if x is y) for y in (item, behind))
        waiting.visible[a], waiting.visible[b] = behind, item
        self._did("reorder", f"{consumer.source}: {_told(behind[0].preview)} before {_told(message.preview)}")
        return behind

    def again(self, delivery: str, consumer: Any, handled: list[Any]) -> list[Any]:
        """The handled messages to hand over once more. With "twice" and "manual" the test decides that itself."""
        if delivery in ("twice", "manual") or not handled or not self._loose("duplicate", consumer):
            return []
        if not self._strikes("duplicate", consumer.source):
            return []
        message = self._random("message", consumer.source).choice(handled)
        self._did("duplicate", f"{consumer.source}: {_told(message.preview)}")
        return [message]

    def _loose(self, effect: str, consumer: Any) -> bool:
        kind = consumer.source.partition(":")[0]
        return self._applies(effect, kind) and not consumer.source.endswith(".fifo")


# -- called by aws.py --------------------------------------------------------------------------------------------------
def prepare(params: dict, context: dict, model: Any) -> None:
    """The request is typed and not sent yet: what will happen to it is decided here, and moto's part of it cut."""
    from . import aws

    with aws._STATE["lock"]:
        active = list(aws._ACTIVE)
    mock = next((m for m in reversed(active) if m.weather.effects), None)
    if mock is None or getattr(aws.SETUP, "on", False) or context.get("is_presign_request"):
        return
    if not any(m.record for m in active):
        mock.weather._prepare(mock, params, context, model)


def _of(context: dict) -> tuple[Weather, _Call] | None:
    call = context.get("mockkit_weather")
    return None if call is None else (call.mock.weather, call)


def throttle(model: Any, params: dict, context: dict, client: Any, again: Callable[[], Any]) -> Any:
    """The error of a throttled call whose client does not retry; None: go on. For an async client a coroutine, which
    ends with `again()`. The refused try is not in `kit.calls`: nothing was done, and the retry is the same call."""
    found = _of(context)
    if found is None or not found[1].throttled or client is None:
        return None
    return found[0]._throttle(found[1], model, params, client, again)


def debts(model: Any, request: dict, context: dict) -> tuple[dict, Any]:
    found = _of(context)
    return (request, None) if found is None else found[0]._debts(found[1], model, request)


def from_moto(model: Any, context: dict) -> Any:
    found = _of(context)
    return None if found is None or found[1].service != "dynamodb" else found[0]._from_moto(found[1], model)


def after(http_response: Any, parsed: dict, model: Any, context: dict) -> None:
    found = _of(context)
    if found is not None and http_response.status_code < 300 and not found[1].done:  # a stub's answer has no `raw`
        found[0]._after(found[1], model, parsed, http_response.raw is None)


# -- requests and answers ----------------------------------------------------------------------------------------------
_WRITES = ("PutItem", "UpdateItem", "DeleteItem", "BatchWriteItem", "TransactWriteItems")
_BATCH_KEYS = ("RequestItems", "Entries", "PublishBatchRequestEntries")
_EMPTY: dict[str, dict] = {
    "dynamodb.BatchWriteItem": {"UnprocessedItems": {}},
    "dynamodb.BatchGetItem": {"Responses": {}, "UnprocessedKeys": {}},
    "sqs.SendMessageBatch": {"Successful": []},
    "sns.PublishBatch": {"Successful": []},
    "events.PutEvents": {"FailedEntryCount": 0, "Entries": []},
}


def _caller() -> str:
    """The file whose code called the SDK."""
    frame: Any = sys._getframe(1)
    while frame is not None and frame.f_code.co_filename.startswith(_sdk_folders()):
        frame = frame.f_back
    return "" if frame is None else str(frame.f_code.co_filename)


def _sdk_folders() -> tuple[str, ...]:
    names = ("mockkit", "boto3", "botocore", "s3transfer", "aiobotocore", "aioboto3")
    found = [getattr(sys.modules.get(n), "__file__", None) for n in names]
    return tuple(str(Path(f).parent) + os.sep for f in found if f)


def _groups(request: dict) -> dict[str, Any]:
    """The lists of a batch request: one per DynamoDB table, else the entries."""
    if "RequestItems" in request:
        return dict(request["RequestItems"])
    return {k: request[k] for k in _BATCH_KEYS if k in request}


def _list(part: Any) -> list:
    return list(part.get("Keys", []) if isinstance(part, dict) else part)


def _places(target: str, request: dict) -> list[tuple[str, int]]:
    """Where the entries of a batch are: (table or list, number)."""
    if target not in _EMPTY:
        return []
    return [(group, i) for group, part in _groups(request).items() for i in range(len(_list(part)))]


def _may_be_held(target: str, request: dict) -> list[tuple[str, int]]:
    """One entry alone is no part of a batch, and of each table a BatchGetItem reads something. A FIFO batch stays
    whole: code that sends the rest again could not keep the order."""
    if str(request.get("QueueUrl") or request.get("TopicArn")).endswith(".fifo"):
        return []
    places = _places(target, request)
    if target == "dynamodb.BatchGetItem":
        size = Counter(group for group, _ in places)
        places = [(group, i) for group, i in places if size[group] > 1]
    return places if len(places) > 1 else []


def _entry(target: str, request: dict, place: tuple[str, int]) -> Any:
    return _list(_groups(request)[place[0]])[place[1]]


def _bare(entry: Any) -> Any:
    """Without the `Id` of a batch entry, which code may choose anew when it sends the rest again."""
    return {k: v for k, v in entry.items() if k != "Id"} if isinstance(entry, dict) else entry


def _without(target: str, request: dict, places: list[tuple[str, int]]) -> dict:
    left: dict[str, Any] = {}
    for group, part in _groups(request).items():
        rest = [x for i, x in enumerate(_list(part)) if (group, i) not in places]
        left[group] = {**part, "Keys": rest} if isinstance(part, dict) else rest
    if "RequestItems" in request:
        left = {"RequestItems": {k: v for k, v in left.items() if _list(v)}}
    return {**request, **left}


def _key(target: str, request: dict) -> str:
    """One text for the same request. A receive is told by its queue; ConsistentRead is no part of what is asked."""
    if target == "sqs.ReceiveMessage":
        return f"{target} {request.get('QueueUrl')}"
    kept = {k: v for k, v in request.items() if k != "ConsistentRead"}
    return f"{target} {json.dumps(kept, sort_keys=True, default=repr)}"


def _page_name(request: dict, key: Any) -> str:
    """A made-up key is one page for every request on its table or index, whatever Limit comes with it."""
    return json.dumps([_table_of(request), request.get("IndexName"), key], sort_keys=True, default=repr)


def _replace(parsed: dict, body: dict, new: dict) -> None:
    for name in body:
        del parsed[name]
    parsed.update(copy.deepcopy(new))


def _table_of(request: dict) -> str:
    return str(request.get("TableName", "")).rpartition("/")[2]  # a name, or an ARN that ends in it


def _tables(request: dict) -> list[str]:
    names = [request.get("TableName"), *request.get("RequestItems", {})]
    names += [a.get("TableName") for part in request.get("TransactItems", []) for a in part.values()]
    return list(dict.fromkeys(str(n).rpartition("/")[2] for n in names if n))


def _written(operation: str, request: dict) -> dict[str, list[dict]]:
    """Table -> the attributes (a whole item, or its key) of what a write changes."""
    if operation == "BatchWriteItem":
        return {
            name.rpartition("/")[2]: [r.get("Item") or r.get("Key", {}) for w in writes for r in w.values()]
            for name, writes in request["RequestItems"].items()
        }
    actions = [a for part in request.get("TransactItems", []) for a in part.values()] or [request]
    out: dict[str, list[dict]] = {}
    for a in actions:
        out.setdefault(_table_of(a), []).append(a.get("Item") or a.get("Key", {}))
    return out


def _consistent(request: dict) -> bool:
    parts = [p for p in request.get("RequestItems", {}).values() if isinstance(p, dict)]
    return any(p.get("ConsistentRead") for p in (request, *parts))


def _made_up_key(answer: dict, number: int) -> dict:
    """A LastEvaluatedKey for a stub's table, whose key is not known: as in the stub's own, else some name."""
    text = f"mockkit-weather-{number}"
    texts = {"S": text, "N": f"-{number}.0001", "B": text.encode()}
    own = answer.get("LastEvaluatedKey") or {"pk": {"S": ""}}
    return {name: {kind: texts.get(kind, "") for kind in value} for name, value in own.items()}


def _throttled(model: Any) -> list[dict]:
    """The service's own error for too many requests, where the operation declares it, and the common one."""
    from .aws import _codes, _error_shape

    rows, sm = _data()["throttled"], model.service_model
    row = rows.get(sm.service_name)
    unknown = row and _error_shape(sm, row["code"]) is not None and row["code"] not in _codes(model.error_shapes)
    return [rows["*"]] if row is None or unknown else [row, rows["*"]]


def _refusal(call: _Call, row: dict) -> dict:
    operation = call.target.rpartition(".")[2]
    return {
        "service": call.service,
        "operation": operation,
        "error": {k: row[k] for k in ("code", "status", "message")},
    }


def _ready(body: dict) -> tuple:
    from .aws import _meta

    return AWSResponse(None, 200, {}, None), {**copy.deepcopy(body), "ResponseMetadata": _meta(200)}


def _fail(call: _Call, parsed: dict, entry: Any, stubbed: bool) -> tuple[Any] | None:
    """Say in the answer that this entry was not done. Returns the answer it had, for the next time; None when a stub
    says already that it failed. moto never saw the entry, so its answer lacks it."""
    assert call.held is not None
    group, n = call.held
    if call.target == "dynamodb.BatchWriteItem":
        left = parsed.setdefault("UnprocessedItems", {}).setdefault(group, [])
        if entry in left:
            return None
        left.append(entry)
        return (None,)
    if call.target == "dynamodb.BatchGetItem":
        rest = {**_groups(call.sent)[group], "Keys": []}
        keys = parsed.setdefault("UnprocessedKeys", {}).setdefault(group, rest)["Keys"]
        if entry in keys:
            return None
        keys.append(entry)
        got = parsed.get("Responses", {}).get(group, [])
        at = next((i for i, x in enumerate(got) if all(x.get(k) == v for k, v in entry.items())), None)
        return (None if at is None else got.pop(at),)
    row = _data()["failed_entry"][call.service]
    if call.target == "events.PutEvents":
        results = parsed.setdefault("Entries", [])
        if not stubbed:
            results.insert(n, {})
        results += [{} for _ in range(n + 1 - len(results))]
        if "ErrorCode" in results[n]:
            return None
        result, results[n] = results[n], {"ErrorCode": row["code"], "ErrorMessage": row["message"]}
        parsed["FailedEntryCount"] = parsed.get("FailedEntryCount", 0) + 1
        return (result or {"EventId": "mockkit-weather"},)
    if any(f["Id"] == entry["Id"] for f in parsed.get("Failed", [])):
        return None
    fine = parsed.get("Successful", [])
    at = next((i for i, x in enumerate(fine) if x.get("Id") == entry["Id"]), None)
    failure = {"Id": entry["Id"], "SenderFault": False, "Code": row["code"], "Message": row["message"]}
    parsed["Failed"] = [*parsed.get("Failed", []), failure]
    return ({"MessageId": "mockkit-weather"} if at is None else fine.pop(at),)


def _pay(target: str, parsed: dict, group: str, n: int, entry: Any, answer: Any) -> None:
    """Put the answer of an entry that was held back into the answer of the call that sent it again."""
    if target == "dynamodb.BatchGetItem":
        parsed.setdefault("Responses", {}).setdefault(group, []).extend([] if answer is None else [answer])
    elif target == "events.PutEvents":
        parsed.setdefault("Entries", []).insert(n, answer)
    elif target in ("sqs.SendMessageBatch", "sns.PublishBatch"):
        parsed.setdefault("Successful", []).append({**answer, "Id": entry["Id"]})


def _told(text: str) -> str:
    """What tells one message from another. A message that SNS, EventBridge or S3 put into a queue has the same first
    lines as every other: the part the sender wrote is shown."""
    try:
        found = json.loads(text)
    except ValueError:
        found = None
    if isinstance(found, dict):
        records = found["Records"] if isinstance(found.get("Records"), list) else []
        if found.get("Type") == "Notification" and isinstance(found.get("Message"), str):
            return _told(found["Message"])
        if "detail-type" in found:
            return _short(f"{found['detail-type']} {json.dumps(found.get('detail'))}")
        if records and all(isinstance(r, dict) and "s3" in r for r in records):
            names = (f"{r.get('eventName')} {r['s3']['bucket']['name']}/{r['s3']['object']['key']}" for r in records)
            return _short(", ".join(names))
    return _short(text)


def _short(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=repr)
    return text if len(text) <= 120 else text[:120] + "..."
