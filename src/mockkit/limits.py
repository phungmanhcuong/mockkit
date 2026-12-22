"""The limits layer (roadmap 3.1, design A): AWS refuses requests over documented sizes and counts, so mockkit does
too, before a stub is chosen and before a call goes to moto.

`data/limits.json` holds one row per rule: what AWS allows in words (`says`), the AWS error, the page it comes from,
the date it was read and, where there is one, the conformance snapshot that shows AWS doing it. `docs/limits.md` is
made from it. `message_source` is where the error text was seen when no snapshot has it; `message_verified: false`
means nobody saw it, so the text is general.

What a row counts (`rule`), always against `max`:

  count        the length of each list or map at the path
  sum_count    the length of all of them together (one batch over several tables)
  bytes        the size of each value at the path (UTF-8 for text, raw bytes for binary)
  sum_bytes    the size of all values at the `paths` together; `fixed` gives a value a size of its own
  range        a number, which must also be at least `min`
  copies       how often one value (an entry's Id, a DynamoDB item) is in the request
  empty        how many lists at the path have nothing in them (`unit: item`: how many sets of a DynamoDB item)
  json         a text that must hold a JSON object (only for entries, see `effect`)

Path: dotted names; `*` is every value of a map, `[]` every item of a list, `@names` the names of a map. `unit: item`
sizes and compares DynamoDB items, `unit: update` is the part of an updated item that UpdateItem itself names. `when`
limits a row to requests with one of these values in a field (null: the field is absent, "*.fifo": the end of it).
`raised_by` names the fields that can hold the ARN of a resource whose own setting replaces `max` when moto holds it.

`effect` is what goes wrong: by default the call is refused; `entry` fails that batch entry only and the call
succeeds; `cap` lowers the number without an error."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .spec import MockError

if TYPE_CHECKING:
    from .aws import AwsMock

SWITCH = 'switch off with "limits": false in the mock file, Kit(limits=False) or ini mockkit_limits'


def mode(value: Any, where: str) -> bool | str:
    """The switch: True refuses, "warn" only warns, False does nothing."""
    if isinstance(value, bool) or value == "warn":
        return value
    raise MockError(f'{where}: `limits` is true, false or "warn", got {value!r}')


def in_force(mocks: Sequence[AwsMock]) -> bool | str:
    """The switch for a call: the innermost mock that has one decides; when none has, the limits are on."""
    return next((m.limits for m in reversed(mocks) if m.limits is not None), True)


@cache
def table() -> list[dict]:
    """Every row of data/limits.json."""
    out: list[dict] = json.loads((Path(__file__).parent / "data" / "limits.json").read_text(encoding="utf-8"))
    return out


@cache
def rows(effect: str = "refuse") -> dict[tuple[str, str], list[dict]]:
    out: dict[tuple[str, str], list[dict]] = {}
    for r in table():
        if r.get("effect", "refuse") == effect:
            out.setdefault((r["service"], r["operation"]), []).append(r)
    return out


def _nodes(value: Any, path: list[str], key: str = "") -> Iterator[tuple[str, Any]]:
    if not path:
        yield key, value
        return
    head, rest = path[0], path[1:]
    if head == "*":
        if isinstance(value, dict):
            for k, v in value.items():
                yield from _nodes(v, rest, str(k))
    elif head == "[]":
        if isinstance(value, list):
            for v in value:
                yield from _nodes(v, rest, key)
    elif head == "@names":
        if isinstance(value, dict):
            for k in value:
                yield key, k
    elif isinstance(value, dict) and head in value:
        yield from _nodes(value[head], rest, key)


def _size(value: Any) -> int | None:
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, (bytes, bytearray)):
        return len(value)
    return None


def _number_size(text: str) -> int:
    """One byte for two significant digits and one more; zeros at both ends do not count."""
    digits = re.sub(r"\D", "", re.split("[eE]", text)[0]).strip("0")
    return (len(digits) + 1) // 2 + 1


def _value_size(value: dict) -> int:
    """A DynamoDB value, as the page on item sizes counts it:
    https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CapacityUnitCalculations.html"""
    total = 0
    for kind, v in value.items():  # one kind; code that sends none or two hears of it from the service, not from here
        if kind in ("BOOL", "NULL"):
            total += 1
        elif kind == "M":
            total += 3 + len(v) + item_size(v)
        elif kind == "L":
            total += 3 + len(v) + sum(map(_value_size, v))
        else:
            parts = v if kind in ("SS", "NS", "BS") else [v]
            total += sum(_number_size(p) if kind in ("N", "NS") else _size(p) or 0 for p in parts)
    return total


_SETS = {"SS": "string", "NS": "number", "BS": "binary"}


def _empty_sets(value: dict) -> Iterator[str]:
    """The kind of each empty set in a DynamoDB value, at any depth."""
    for kind, v in value.items():
        if kind in _SETS and not v:
            yield _SETS[kind]
        for inner in v.values() if kind == "M" else v if kind == "L" else ():
            yield from _empty_sets(inner)


def item_size(item: dict) -> int:
    """The names and values of a DynamoDB item."""
    return sum(len(name.encode("utf-8")) + _value_size(v) for name, v in item.items())


# `path = :value` in the SET part, where the whole value is stored as it is
_ASSIGNED = re.compile(r"([^\s,=]+)\s*=\s*(:\w+)\s*(?=,|$|(?:SET|REMOVE|ADD|DELETE)\s)", re.IGNORECASE)


def _update_size(request: dict) -> int:
    """The least size of the item UpdateItem leaves behind: its key and the values the expression assigns. What the
    item held before is not known here."""
    names, values = request.get("ExpressionAttributeNames", {}), request.get("ExpressionAttributeValues", {})
    total = item_size(request.get("Key", {}))
    for path, ref in _ASSIGNED.findall(request.get("UpdateExpression", "")):
        if ref in values:
            whole = not re.search(r"[.\[]", path)  # a nested path stores its value inside another attribute
            total += _value_size(values[ref]) + (len(names.get(path, path).encode("utf-8")) if whole else 0)
    return total


def _targets(request: dict) -> Iterator[tuple[str, str, dict]]:
    """(table, "Key" or "Item", attributes) of each item a DynamoDB batch or transaction works on."""
    for table_name, node in _nodes(request, ["RequestItems", "*"]):
        writes = [w for _, w in _nodes(node, ["[]", "*"])]
        for part in writes + [{"Key": k} for _, k in _nodes(node, ["Keys", "[]"])]:
            for kind in ("Key", "Item"):
                for _, attrs in _nodes(part, [kind]):
                    yield table_name, kind, attrs
    for _, action in _nodes(request, ["TransactItems", "[]", "*"]):
        for kind in ("Key", "Item"):
            for _, attrs in _nodes(action, [kind]):
                yield action["TableName"], kind, attrs


def _same_items(request: dict) -> list[str]:
    """One text per item the request works on, equal for the same item. A put names no key: its key is known when
    another action on that table gives one, else two puts are the same item only when they are equal."""
    found = [t for t in _targets(request) if t[2]]
    keys = {name: set(attrs) for name, kind, attrs in found if kind == "Key"}
    out = []
    for name, _, attrs in found:
        seen = {k: v for k, v in attrs.items() if k in keys.get(name, attrs)}
        out.append(f"{name} {json.dumps(seen, sort_keys=True, default=repr)}")
    return out


def _measured(row: dict, request: dict) -> Iterator[tuple[str, Any]]:
    """(name for the message, what the rule counts) for each place in the request the row looks at."""
    rule, unit = row["rule"], row.get("unit")
    paths = row.get("paths") or [row["path"]]
    found = [node for p in paths for node in _nodes(request, p.split("."))]
    size = item_size if unit == "item" else _size
    if rule == "count":
        for key, node in found:
            yield key, len(node) if isinstance(node, (list, dict)) else None
    elif rule == "sum_count":
        yield "", sum(len(node) for _, node in found if isinstance(node, (list, dict)))
    elif rule == "bytes":
        if unit == "update":
            yield "", _update_size(request)
        else:
            for key, node in found:
                yield key, size(node)
    elif rule == "sum_bytes":
        fixed = sum(n for p, n in row.get("fixed", {}).items() for _ in _nodes(request, p.split(".")))
        yield "", fixed + sum(size(node) or 0 for _, node in found)
    elif rule == "copies":
        same = _same_items(request) if unit == "item" else [str(node) for _, node in found]
        yield from Counter(same).most_common(1)
    elif rule == "empty":
        if unit == "item":
            empty = [kind for _, node in found for value in node.values() for kind in _empty_sets(value)]
            yield empty[0] if empty else "", len(empty)
        else:
            yield "", sum(node == [] for _, node in found)
    else:  # range
        for key, node in found:
            yield key, node if isinstance(node, (int, float)) and not isinstance(node, bool) else None


def check(
    service: str, operation: str, request: dict, raised: Callable[[str], int | None] | None = None
) -> dict | None:
    """The error AWS would answer for this request, or None: `code`, `status`, `message` (AWS's own text), `hint`
    (what mockkit has to say about it) and `rule`. `raised(arn)` gives a resource's own limit, if it has one."""
    for row in rows().get((service, operation), []):
        if not all(_one_of(request.get(field), allowed) for field, allowed in row.get("when", {}).items()):
            continue
        if raised is not None and "raised_by" in row:
            arn = next((request[field] for field in row["raised_by"] if field in request), "")
            row = {**row, "max": raised(arn) or row["max"]}
        for key, got in _measured(row, request):
            if row["rule"] != "range":
                over = got is not None and got > row["max"]
            elif got is not None:
                over = _outside(row, got)
            else:
                continue
            if over:
                err, says = row["error"], row.get("says", row["path"]).replace("{max}", str(row["max"]))
                return {
                    "code": err["code"],
                    "status": err["status"],
                    "message": _text(err["message"], key, got),
                    "hint": f"mockkit limit: {says}; this request has {got} ({row['source']}); {SWITCH}",
                    "rule": row,
                }
    return None


def _one_of(value: Any, allowed: list) -> bool:
    ends = tuple(a[1:] for a in allowed if isinstance(a, str) and a.startswith("*"))
    return value in allowed or bool(ends) and str(value).endswith(ends)


def _outside(row: dict, got: float) -> bool:
    return not row.get("min", float("-inf")) <= got <= row["max"]


def _text(text: str, key: str, got: Any) -> str:
    return text.replace("{key}", key).replace("{n}", str(got)).replace("{value}", str(got))


def _is_json_object(text: Any) -> bool:
    try:
        return isinstance(json.loads(text), dict)
    except (TypeError, ValueError):
        return False


def _refuses(row: dict, entry: dict) -> bool:
    got = entry.get(row["field"])
    if row["rule"] == "json":
        return isinstance(got, str) and not _is_json_object(got)
    return isinstance(got, int) and _outside(row, got)


def failed_entries(service: str, operation: str, request: dict) -> list[dict]:
    """The entries of a batch AWS refuses one by one while the call itself succeeds: `n` (which one), `Id`, `Code`,
    `Message`."""
    out = []
    for row in rows("entry").get((service, operation), []):
        for n, (_, entry) in enumerate(_nodes(request, row["path"].split("."))):
            if _refuses(row, entry):
                code, text = row["error"]["code"], row["error"]["message"].replace("{value}", str(entry[row["field"]]))
                out.append({"n": n, "Id": entry.get("Id", str(n)), "Code": code, "Message": text})
    return out


def for_moto(service: str, operation: str, request: dict) -> None:
    """moto takes, and delivers, some entries AWS refuses (a `Detail` of `[1]`, a delay of -1). It gets each of them
    with a value it refuses as well, so that it answers in the entry's place and nothing is delivered. The entries of
    the caller are not changed."""
    for row in rows("entry").get((service, operation), []):
        name = row["path"].split(".")[0]
        wrong = "not JSON" if row["rule"] == "json" else row["max"] + 1
        if isinstance(request.get(name), list):  # not validated yet
            request[name] = [
                {**e, row["field"]: wrong} if isinstance(e, dict) and _refuses(row, e) else e for e in request[name]
            ]


def reword(answer: dict, failed: list[dict]) -> None:
    """moto's `Failed` list says the value `for_moto` gave it: say the one the code sent."""
    said = {f["Id"]: f["Message"] for f in failed}
    for entry in answer.get("Failed", []):
        entry["Message"] = said.get(entry["Id"], entry["Message"])


def fail_entries(service: str, answer: dict, failed: list[dict]) -> None:
    """Put them into a stub's answer that says success: EventBridge answers by position, SQS by Id."""
    if service == "events":
        entries = answer.setdefault("Entries", [])
        for f in failed:
            entries += [{} for _ in range(f["n"] + 1 - len(entries))]
            entries[f["n"]] = {"ErrorCode": f["Code"], "ErrorMessage": f["Message"]}
        answer["FailedEntryCount"] = sum("ErrorCode" in e for e in entries)
        return
    ids = {f["Id"] for f in failed}
    for part in ("Successful", "Failed"):
        if part in answer:
            answer[part] = [x for x in answer[part] if x.get("Id") not in ids]
    answer["Failed"] = [
        *answer.get("Failed", []),
        *({"Id": f["Id"], "SenderFault": True, "Code": f["Code"], "Message": f["Message"]} for f in failed),
    ]


def caps(service: str, operation: str) -> dict[str, int]:
    """Numbers AWS lowers without an error: request field -> the most it uses."""
    return {r["path"]: r["max"] for r in rows("cap").get((service, operation), [])}
