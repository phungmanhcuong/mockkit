"""Mock files: load, check keys, resolve `response_file` + `merge`, partial matching."""

from __future__ import annotations

import base64
import copy
import difflib
import json
import os
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

from . import jsonnet


class MockError(AssertionError):
    """A stub is wrong, missing or unused. Subclasses AssertionError so pytest shows it as a test failure."""


AWS_KEYS = {
    "service",
    "operation",
    "match",
    "response",
    "error",
    "times",
    "plain",
    "response_file",
    "merge",
    "from_document",
    "features",
    "remember",
    "description",
    "lenient",
    "name",
    "open_enums",
    "region",
    "complete",
    "partial",
    "strict_pages",
    "idempotent",
    "paged",
}
FAULTS = {"connection_reset", "empty_response"}
HTTP_KEYS = {
    "fault",
    "template",
    "method",
    "path",
    "match",
    "status",
    "json",
    "text",
    "body_b64",
    "body_file",
    "headers",
    "delay",
    "times",
    "response_file",
    "merge",
    "remember",
    "description",
    "lenient",
    "name",
    "bulk_errors",
}
TOP_KEYS = {
    "include",
    "aws",
    "http",
    "mysql",
    "mysql_server",
    "openapi",
    "description",
    "$schema",
    "env",
    "resources",
    "expect",
    "recorded",
    "limits",
    "deny",
    "policy",
    "weather",
    "require_sigv4",
    "sigv4_credentials",
    "opensearch",
}


OPERATORS = ("$regex", "$exists", "$json", "$unordered", "$b64", "$file")


class FileContent(dict):
    """`{"$file": "a.pdf"}` after loading: the file's bytes in the form of `{"$b64": ...}`, shown as it was written."""

    def __init__(self, name: str, data: bytes) -> None:
        super().__init__({"$b64": base64.b64encode(data).decode()})
        self.name = name

    def __deepcopy__(self, memo: dict) -> FileContent:
        return self  # never changed; a large file is not copied for each call

    def __repr__(self) -> str:
        return repr({"$file": self.name})


class CheckError(MockError):
    """A function in a `match` is wrong itself: it raised, or did not say True or False."""


class Check:
    """A function as a value of `match` (Mockito's argThat): it gets the value of the request and says True or False.
    An AssertionError means no, with a reason. Any other error is a bug in the function, not a "no": a `times=0`
    would pass on it."""

    def __init__(self, fn: Callable[[Any], Any], read: Callable[[Any], Any] | None = None) -> None:
        self.fn, self.read = fn, read

    def __deepcopy__(self, memo: dict) -> Check:
        return self

    def __repr__(self) -> str:
        code = getattr(self.fn, "__code__", None)
        name = str(getattr(self.fn, "__name__", type(self.fn).__name__)).strip("<>")
        return f"{name} ({Path(code.co_filename).name}:{code.co_firstlineno})" if code is not None else name

    def reading(self, read: Callable[[Any], Any]) -> Check:
        """The same function, for a value that comes in another form: `{"S": "a"}` for the text `a`."""
        return Check(self.fn, read)

    def refusal(self, value: Any) -> str | None:
        """Why the function does not take the value; None when it does."""
        if value is NOT_JSON:
            return "not JSON"
        given = copy.deepcopy(value) if self.read is None else self.read(value)
        try:
            said = self.fn(given)
        except AssertionError as e:
            return (str(e).strip().splitlines() or ["its assert failed"])[0]
        except Exception as e:
            raise CheckError(f"match function {self!r} raised {type(e).__name__}: {e}; it got {given!r}") from e
        if not isinstance(said, bool):
            raise CheckError(f"match function {self!r} must return True or False, not {said!r}; it got {given!r}")
        return None if said else f"says no to {given!r}"


def with_checks(match: Any, src: str, http: bool) -> Any:
    """A `match` written in Python: each function in it becomes a Check."""

    def walk(v: Any) -> Any:
        if type(v) is dict:
            return {k: walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, type):
            raise MockError(f"{src}: {v.__name__} is a type; write lambda v: isinstance(v, {v.__name__})")
        return Check(v) if callable(v) and not isinstance(v, Check) else v

    if callable(match):
        key = "json" if http else "Key"
        raise MockError(f'{src}: a function checks one value of the request; put it under its key: {{"{key}": f}}')
    if http and isinstance(match, dict):
        for part in set(match) - {"query", "headers", "json", "ndjson"}:
            if _has_function(match[part]):
                raise MockError(f"{src}: `{part}` takes no function; use one in json, ndjson, query or headers")
    return walk(match)


def _has_function(v: Any) -> bool:
    if isinstance(v, (dict, list)):
        return any(map(_has_function, v.values() if isinstance(v, dict) else v))
    return callable(v)


def env_flag(name: str) -> bool:
    """1/true/yes/on (any case) is on; anything else, including "0" and "false", is off."""
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def merge_patch(target: Any, patch: Any) -> Any:
    """RFC 7386 JSON merge patch: dicts merge, null deletes, anything else replaces."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    out = dict(target) if isinstance(target, dict) else {}
    for k, v in patch.items():
        if v is None:
            out.pop(k, None)
        else:
            out[k] = merge_patch(out.get(k), v)
    return out


def read_file(path: Path, values: dict[str, Any] | None = None) -> Any:
    """The JSON in a file somebody wrote, or the JSON its Jsonnet makes (with `values` for its arguments)."""
    if jsonnet.is_jsonnet(path):
        return read_text(jsonnet.to_json(path, values), jsonnet.whole)
    if values:
        raise ValueError(f"{path.name} takes no values {sorted(values)}: {jsonnet.HOW}")
    return read_text(path.read_text(encoding="utf-8"))


def peek(path: Path, values: dict[str, Any] | None = None) -> dict:
    """A mock file before any check, to look something up in it: {} when it cannot be read or is no object."""
    try:
        doc = read_file(path, values) if jsonnet.is_jsonnet(path) else json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def read_text(text: str, parse_int: Callable[[str], int] | None = None) -> Any:
    """The JSON somebody wrote. A key given twice in one object is a ValueError that says where: Python keeps
    the last one, so a whole `cases` list or a `times` would vanish without a word."""
    twice: list[tuple[dict, str]] = []

    def pairs(items: list[tuple[str, Any]]) -> dict:
        out = dict(items)
        if len(out) != len(items):
            names = [k for k, _ in items]
            twice.append((out, next(k for i, k in enumerate(names) if k in names[:i])))
        return out

    doc = json.loads(text, object_pairs_hook=pairs, parse_int=parse_int)
    for where, obj in _objects(doc) if twice else ():
        for bad, key in twice:
            if obj is bad:
                raise ValueError(f'the key "{key}" is given twice {f"in {where}" if where else "at the top level"}')
    return doc


def _objects(v: Any, where: str = "") -> Iterator[tuple[str, dict]]:
    """Every object in a JSON value with its path (`cases[0].output`), outer ones first."""
    if isinstance(v, dict):
        yield where, v
        for k, x in v.items():
            yield from _objects(x, f"{where}.{k}" if where else k)
    elif isinstance(v, list):
        for i, x in enumerate(v):
            yield from _objects(x, f"{where}[{i}]")


def either(path: Path) -> Path:
    """A mock file found by its name, `x.json`: that file, or the `x.jsonnet` next to it."""
    other = path.with_suffix(".jsonnet")
    if not other.exists():
        return path
    if path.exists():
        raise MockError(f"{path.parent}: {path.name} and {other.name} have the same name; keep one")
    return other


class Reading(NamedTuple):
    """How a mock file is read: the files a test has already, those whose `include` led here, and whether an unfinished
    stub (`$todo`) is left out, as --mockkit-fill wants it."""

    done: set[Path]
    inside: tuple[Path, ...] = ()
    skip_todo: bool = False


def included(doc: dict, name: str, base: Path, how: Reading) -> dict:
    """The document with the files of its `include` put under it. What the document says itself wins: for each variable
    of `env`, each table, queue, ... of `resources`, each check of `expect` and each other key. Its stubs come first."""
    names = doc.get("include", [])
    names = [names] if isinstance(names, str) else names
    if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
        raise MockError(f'{name}: `include` is a file or a list of files, e.g. "../world.json"; got {doc["include"]!r}')
    out = {k: v for k, v in doc.items() if k != "include"}
    for path in (base / n for n in names):
        if path.resolve() in how.inside:
            raise MockError(f"{name}: `include` goes round in a circle: {' -> '.join(p.name for p in how.inside)}")
        if path.resolve() in how.done:  # two files may build on the same one
            continue
        how.done.add(path.resolve())
        under = load(path, how)
        _absolute(under, path.parent)
        under.pop("description", None)
        if "recorded" in under or under.get("aws"):
            out.setdefault("_recordings", []).append((path, under.pop("recorded", None)))
        contract = under.pop("openapi", None)
        for e in under.get("http", []):
            e.setdefault("_openapi", contract)  # checked against the contract of their own file
        out["_recordings"] = [*out.get("_recordings", []), *under.pop("_recordings", [])]
        for section in ("aws", "http", "mysql"):
            if section in under:
                out[section] = [*out.get(section, []), *under.pop(section)]
        for section in ("env", "resources", "expect"):
            if section in under and isinstance(out.get(section, {}), dict):
                out[section] = _under(out.get(section, {}), under.pop(section), section != "env")
        out = {**under, **out}
    return out


def _under(own: dict, theirs: dict, deeper: bool) -> dict:
    """`own` over `theirs`; `deeper`: also inside each part (`resources.tables`, the names of `resources.queues`)."""
    out = {**theirs, **own}
    for part in own.keys() & theirs.keys() if deeper else ():
        a, b = own[part], theirs[part]
        if isinstance(a, dict) and isinstance(b, dict):
            out[part] = {**b, **a}
        elif isinstance(a, list) and isinstance(b, list):
            said = {_named(x) for x in a} - {None}
            out[part] = [*a, *(x for x in b if _named(x) not in said and x not in a)]
    return out


def _named(x: Any) -> Any:
    name = x.get("name") if isinstance(x, dict) else x
    return name if isinstance(name, str) else None


def _absolute(doc: dict, folder: Path) -> None:
    """Paths in an included file count from that file: contract, policy and bucket content are read later."""
    if isinstance(doc.get("openapi"), str):
        doc["openapi"] = str((folder / doc["openapi"]).resolve())
    policy = doc.get("policy")
    if isinstance(policy, str):
        doc["policy"] = str((folder / policy).resolve())
    elif isinstance(policy, dict) and isinstance(policy.get("file"), str):
        policy["file"] = str((folder / policy["file"]).resolve())
    for section in ("resources", "expect"):
        part = doc.get(section)
        buckets = part.get("buckets") if isinstance(part, dict) else None
        for objects in buckets.values() if isinstance(buckets, dict) else ():
            for body in objects.values() if isinstance(objects, dict) else ():
                for key in ("file", "$file"):
                    if isinstance(body, dict) and isinstance(body.get(key), str):
                        body[key] = str((folder / body[key]).resolve())


def load(path: str | Path, how: Reading | None = None, values: dict[str, Any] | None = None) -> dict:
    """Read one mock file. Every entry gets `_src` (file#section[i]) and `_dir` (for relative paths)."""
    p, how = Path(path), how or Reading(done=set())
    try:
        doc = read_file(p, values)
    except (OSError, ValueError) as e:
        raise MockError(f"mock file {p}: {e}") from None
    if how.skip_todo and isinstance(doc, dict):
        for section in ("aws", "http"):
            if isinstance(doc.get(section), list):
                doc[section] = [e for e in doc[section] if not (isinstance(e, dict) and unfinished(e))]
    return prepare_doc(doc, p.name, p.parent, how._replace(inside=(*how.inside, p.resolve())))


def prepare_doc(doc: Any, name: str, base: Path, how: Reading | None = None) -> dict:
    """Check a mock document (from a file or built in Python) and prepare its entries."""
    if not isinstance(doc, dict):
        raise MockError(f"{name}: the top level must be an object with `aws` and/or `http` lists")
    bad = set(doc) - TOP_KEYS
    if bad:
        raise MockError(f"{name}: unknown top-level key(s) {sorted(bad)}; allowed {sorted(TOP_KEYS)}")
    for section in ("aws", "http", "mysql"):
        if not isinstance(doc.get(section, []), list) or not all(isinstance(x, dict) for x in doc.get(section, [])):
            raise MockError(f"{name}: `{section}` must be a list of objects")
    if "include" in doc:
        doc = included(doc, name, base, how or Reading(done=set()))
    for section in ("aws", "http", "mysql"):
        for i, entry in enumerate(doc.get(section, [])):
            if section == "mysql":
                from .mysql import prepare_stub

                prepare_stub(entry, f"{name}#mysql[{i}]")
            else:
                prepare(entry, section, f"{name}#{section}[{i}]", base)
    if "limits" in doc:
        from .limits import mode

        mode(doc["limits"], name)
    if doc.keys() & {"deny", "policy"}:
        from .access import rules

        rules(doc, name, base)
    if "weather" in doc:
        from .weather import effects

        effects(doc["weather"], name)
    if "mysql_server" in doc:
        from .mysql import check_server

        check_server(doc["mysql_server"], name)
    if doc.keys() & {"require_sigv4", "sigv4_credentials", "opensearch"}:
        from .http import check_settings

        check_settings(doc, name)
    return doc


def prepare(e: dict, section: str, src: str, base: Path = Path(".")) -> dict:
    """Check an entry's keys and resolve `response_file` (+ `merge`). Idempotent."""
    if "_src" in e:
        return e
    allowed = AWS_KEYS if section == "aws" else HTTP_KEYS
    if "$todo" in e:  # --mockkit-fill marks a call with no answer this way: say that, not "unknown key"
        raise MockError(f"{src}: a `$todo` is left; check the request, then delete the `$todo` line")
    bad = set(e) - allowed
    if callable(e.get("_choose")):  # a stub from mockkit.rds that picks its answer from the request
        bad -= {"_choose", "_versions"}
    if bad:
        raise MockError(f"{src}: unknown key(s) {sorted(bad)}; allowed {sorted(allowed)}")
    if section == "http" and "fault" in e and e["fault"] not in FAULTS:
        raise MockError(f"{src}: unknown fault {e['fault']!r}; use one of {sorted(FAULTS)}")
    need = ("service", "operation") if section == "aws" else ("path",)
    if any(k not in e for k in need):
        raise MockError(f"{src}: needs {need}")
    inline = [k for k in ("response", "json", "text", "body_b64", "body_file", "response_file") if k in e]
    if len(inline) > 1:
        raise MockError(f"{src}: {inline} all give the response; keep one")
    if "merge" in e and not isinstance(e["merge"], dict):
        raise MockError(f"{src}: `merge` must be an object")
    rem = e.get("remember", {})
    if not isinstance(rem, dict) or not all(isinstance(v, str) and v for v in rem.values()):
        raise MockError(f'{src}: `remember` maps names to paths in the request, e.g. {{"order": "Item"}}')
    times = e.get("times")
    if times is not None and (isinstance(times, bool) or not isinstance(times, int) or times < 1):
        raise MockError(f"{src}: `times` must be a positive integer (an upper bound), got {times!r}")
    if "response_file" in e and not isinstance(e["response_file"], str):
        raise MockError(f"{src}: `response_file` must be a path, got {e['response_file']!r}")
    if "response_file" in e:
        rf = "response" if section == "aws" else "json"
        try:
            loaded = read_file(base / e["response_file"])
        except (OSError, ValueError) as err:
            raise MockError(f"{src}: response_file: {err}") from None
        e[rf] = merge_patch(loaded, e["merge"]) if "merge" in e else loaded
    elif "merge" in e:
        raise MockError(f"{src}: `merge` needs `response_file`")
    if "body_file" in e:
        if not isinstance(e["body_file"], str) or not e["body_file"]:
            raise MockError(f"{src}: `body_file` must be a path, got {e['body_file']!r}")
        e["body_b64"] = _file(e["body_file"], base, f"{src}: body_file")["$b64"]
    if unfinished(e):  # also in what a response_file holds
        raise MockError(f"{src}: a `$todo` is left; fill in what the service answers")
    if "bulk_errors" in e:
        from .opensearch_state import check_bulk_errors

        check_bulk_errors(e, src)
    if "region" in e and not (isinstance(e["region"], str) and re.fullmatch(r"[a-z]{2}(-[a-z]+)+-[0-9]", e["region"])):
        raise MockError(f"{src}: `region` must be a Region name like 'us-east-1', got {e['region']!r}")
    for key in ("open_enums", "lenient", "complete", "partial", "strict_pages"):
        if key in e and not isinstance(e[key], bool):
            raise MockError(f"{src}: `{key}` must be true or false, got {e[key]!r}")
    if "complete" in e and "partial" in e:
        raise MockError(f"{src}: `complete` and `partial` say the opposite of each other; keep one")
    if "name" in e:
        if not isinstance(e["name"], str) or not e["name"].strip():
            raise MockError(f"{src}: `name` must be a non-empty string, got {e['name']!r}")
        src = f"{src} ({e['name']})"
    for part in ("match", "response", "json"):
        if part in e:
            e[part] = _with_files(e[part], base, src, section)
    if "match" in e:
        e["match"] = with_checks(e["match"], src, section == "http")
    check_operators(e.get("match"), src)
    e["_src"], e["_dir"], e["_used"] = src, base, 0
    return e


def _file(name: Any, base: Path, what: str) -> FileContent:
    if not isinstance(name, str) or not name:
        raise MockError(f"{what}: `$file` takes a path, counted from the mock file; got {name!r}")
    try:
        return FileContent(name, (base / name).read_bytes())
    except OSError as e:
        raise MockError(f"{what}: {e}") from None


def _with_files(v: Any, base: Path, src: str, section: str) -> Any:
    """`{"$file": "a.pdf"}` -> the file's content, and no `$` key that is a spelling mistake."""
    if isinstance(v, FileContent):  # a stub of an included file: read already, from its own folder
        return v
    if isinstance(v, dict):
        check_spelling(v, src)
        if set(v) == {"$file"}:
            if section == "http":
                raise MockError(
                    f"{src}: `$file` stands for bytes, and JSON has none; use `body_file` for the whole body"
                )
            return _file(v["$file"], base, f"{src}: $file")
        return {k: _with_files(x, base, src, section) for k, x in v.items()}
    return [_with_files(x, base, src, section) for x in v] if isinstance(v, list) else v


def check_spelling(v: dict, src: str) -> None:
    """`{"$regx": ...}` would be compared, or answered, as it stands. Only a key close to an operator is refused:
    others, such as `$ref` and `$set`, are data of the services themselves."""
    key = next(iter(v)) if len(v) == 1 else None
    if not isinstance(key, str) or not key.startswith("$") or key in OPERATORS:
        return
    close = ["$b64"] if key.lower() == "$base64" else difflib.get_close_matches(key.lower(), OPERATORS, 1, 0.8)
    if close:
        raise MockError(f"{src}: `{key}`: did you mean `{close[0]}`?")


def check_operators(v: Any, src: str, unordered: bool = False) -> None:
    """Operators that can be checked before any call: `$exists` takes true or false, `$regex` a pattern that is not
    empty, `$unordered` a list; and a `$regex` inside `$unordered` cannot remember named groups (which item pairs with
    which is not fixed, so the value would be a guess)."""
    if isinstance(v, dict):
        check_spelling(v, src)
        if "$either" in v:
            raise MockError(f"{src}: `$either` is not a match operator (mockkit uses it inside); use `$unordered`")
        ops = [k for k in v if k in ("$regex", "$json", "$exists", "$unordered")]
        if ops and len(v) > 1:
            raise MockError(f"{src}: `{ops[0]}` stands alone in its object; got {v!r}")
        if "$unordered" in v:
            if set(v) != {"$unordered"} or not isinstance(v["$unordered"], list):
                raise MockError(f'{src}: `$unordered` takes a list, e.g. {{"$unordered": ["a", "b"]}}; got {v!r}')
            check_operators(v["$unordered"], src, True)
            return
        if set(v) == {"$exists"}:
            raise MockError(f'{src}: `$exists` checks a key; put it under one, e.g. {{"Item": {{"$exists": true}}}}')
        if set(v) == {"$json"}:
            check_operators(v["$json"], src, unordered)
            return
        if set(v) == {"$regex"}:
            if not isinstance(v["$regex"], str):
                raise MockError(f"{src}: `$regex` takes text, got {v['$regex']!r}")
            if not v["$regex"]:
                raise MockError(f'{src}: an empty `$regex` fits any text; use {{"$exists": true}} for "it is there"')
            try:
                pattern = re.compile(v["$regex"])
            except (re.error, TypeError) as err:
                raise MockError(f"{src}: {v['$regex']!r} is not a valid regular expression ({err})") from None
            if unordered and pattern.groupindex:
                raise MockError(
                    f"{src}: a named group in a `$regex` inside `$unordered` is not remembered; drop the name"
                )
            return
        for x in v.values():
            if isinstance(x, dict) and set(x) == {"$exists"}:
                if not isinstance(x["$exists"], bool):
                    raise MockError(f"{src}: `$exists` takes true or false, got {x['$exists']!r}")
                continue
            check_operators(x, src, unordered)
    elif isinstance(v, list):
        for x in v:
            if isinstance(x, dict) and set(x) == {"$exists"}:
                raise MockError(f"{src}: `$exists` checks a key, but a list item has no key")
            check_operators(x, src, unordered)


def pairing(expected: list, actual: Any, fits: Callable[[Any, Any], bool] | None = None) -> tuple[list[int], list[int]]:
    """`$unordered`: pair stub items with request items one to one (bipartite matching, so a matcher item does not
    take a value a literal item needs). `fits` compares two items (default: a stub's partial `matches`). Returns the
    stub items and request items left without a partner."""
    fits = fits or matches
    if not isinstance(actual, list):
        return list(range(len(expected))), []
    owner: dict[int, int] = {}  # request item -> stub item

    def place(i: int, seen: set[int]) -> bool:
        for j, a in enumerate(actual):
            if j not in seen and fits(expected[i], a):
                seen.add(j)
                if j not in owner or place(owner[j], seen):
                    owner[j] = i
                    return True
        return False

    lone = [i for i in range(len(expected)) if not place(i, set())]
    return lone, [j for j in range(len(actual)) if j not in owner]


def unfinished(v: Any) -> bool:
    if isinstance(v, dict):
        return "$todo" in v or any(map(unfinished, v.values()))
    return isinstance(v, list) and any(map(unfinished, v))


NOT_JSON = object()


def read_json(text: Any) -> Any:
    """Text that holds JSON -> its value; text that does not -> NOT_JSON, which matches nothing."""
    try:
        return json.loads(text) if isinstance(text, (str, bytes)) else text
    except ValueError:
        return NOT_JSON


def matches(expected: Any, actual: Any) -> bool:
    """Partial match: every key in `expected` must be in `actual` with a matching value; lists match item by item.
    Operators: {"$regex": "..."} (re.search on a string), {"$exists": true|false} (key present or absent),
    {"$json": ...} (a string that holds JSON, matched as JSON), {"$unordered": [...]} (same items, any order).
    A function of the test (Check) looks at the value itself."""
    if isinstance(expected, Check):
        return expected.refusal(actual) is None
    if isinstance(expected, dict) and set(expected) == {"$json"}:
        return matches(expected["$json"], read_json(actual))
    if isinstance(expected, dict) and set(expected) == {"$unordered"}:
        return isinstance(actual, list) and pairing(expected["$unordered"], actual) == ([], [])
    if isinstance(expected, dict) and set(expected) == {"$either"}:  # internal: plain $unordered, set or list
        return any(matches(option, actual) for option in expected["$either"])
    if isinstance(expected, dict) and set(expected) == {"$regex"}:
        return isinstance(actual, str) and re.search(expected["$regex"], actual) is not None
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        for k, v in expected.items():
            if isinstance(v, dict) and set(v) == {"$exists"}:
                if (k in actual) != bool(v["$exists"]):
                    return False
            elif k not in actual or not matches(v, actual[k]):
                return False
        return True
    if isinstance(expected, list):
        return isinstance(actual, list) and len(expected) == len(actual) and all(map(matches, expected, actual))
    if isinstance(expected, bool) != isinstance(actual, bool):  # True == 1 in Python; not in JSON
        return False
    return bool(expected == actual)


def available(entry: dict) -> bool:
    return entry.get("times") is None or entry["_used"] < entry["times"]


def never_used(e: dict) -> bool:
    """Should the stub have been used? Not when it is `lenient`, nor when a stub made in the test answered for it. One
    with `times` is a step of a sequence (two throttles, then the answer): without it the test shows less."""
    return e["_used"] == 0 and not e.get("lenient") and ("_replaced" not in e or e.get("times") is not None)


def unused(entries: list[dict]) -> list[str]:
    return [
        e["_src"] + (f" ({e['_replaced']} answered in its place)" if "_replaced" in e else "")
        for e in entries
        if never_used(e)
    ]


def put_first(entries: list[dict]) -> None:
    """The entry added last is a `mockkit.stub` of the test: it goes to the front, behind the test's earlier ones."""
    e = entries.pop()
    e["_own"] = True
    entries.insert(sum("_own" in x for x in entries), e)


def replaced(entries: list[dict], hit: dict, would: Callable[[dict], bool]) -> None:
    """A stub of the test answered: note which stub of a file would have done so without it."""
    if "_own" in hit:
        other = next((e for e in entries if "_own" not in e and available(e) and would(e)), None)
        if other is not None:
            other["_replaced"] = hit["_src"]
