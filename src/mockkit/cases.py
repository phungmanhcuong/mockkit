"""Tests written in JSON: `*.cases.json` files (roadmap request "input and expected output in JSON files").

A cases file names a function (or a Lambda handler) and lists cases. A case has an input, an expected output (or an
expected error) and, if the code calls AWS or a web API, a mock file with the stubs. pytest collects each case as a
test; the mock file's `env`, `resources` and `expect` work as in any mock file.

    {
      "call": "orders:ship",
      "cases": [
        {"name": "a paid order ships", "input": ["o-1"], "mocks": "mocks/paid.json", "output": "queued"},
        {"name": "a missing order", "input": ["o-9"], "mocks": "mocks/missing.json",
         "raises": {"type": "KeyError", "match": "o-9"}}
      ]
    }

Everything is checked when the file is loaded: a misspelled key, a missing file, a case with no expected result, or two
cases with one name is an error, never a case that passes without checking."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import inspect
import json
import os
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .jsonnet import is_jsonnet
from .memory import jsonable
from .spec import MockError, check_operators, matches, pairing, read_file
from .weak import Seen, judge

FILE_KEYS = {"$schema", "description", "call", "lambda", "path", "cases"}
CASE_KEYS = {
    "name",
    "description",
    "call",
    "lambda",
    "input",
    "input_file",
    "event",
    "event_file",
    "context",
    "output",
    "output_file",
    "raises",
    "partial",
    "mocks",
}
TARGET = re.compile(r"^[A-Za-z_][\w.]*:[A-Za-z_][\w.]*$")
OPERATOR_ONLY = ({"$regex"}, {"$json"}, {"$unordered"})
ANY_ERROR = ("Exception", "BaseException", "object")


@dataclass
class Case:
    name: str
    file: Path
    target: str  # "module:function"
    lambda_handler: bool
    args: list[Any] = field(default_factory=list)
    kwargs: dict[str, Any] = field(default_factory=dict)
    event: Any = None
    context: dict[str, Any] = field(default_factory=dict)
    has_output: bool = False
    output: Any = None
    raises: dict[str, str] | None = None
    partial: bool = False
    mocks: Path | None = None
    paths: list[Path] = field(default_factory=list)

    @property
    def shown_input(self) -> Any:
        return self.event if self.lambda_handler else {"args": self.args, "kwargs": self.kwargs}


def _read(path: Path, what: str) -> Any:
    try:
        return read_file(path)
    except OSError as e:
        raise MockError(f"{what}: {e}") from None
    except ValueError as e:
        why = f"{path}: {e}" if is_jsonnet(path) else f"{path} is not valid JSON ({e})"
        raise MockError(f"{what}: {why}") from None


def _unknown(given: dict, allowed: set[str], where: str) -> None:
    bad = sorted(set(given) - allowed)
    if bad:
        raise MockError(f"{where}: unknown key(s) {bad}; allowed {sorted(allowed)}")


def _arguments(value: Any, where: str) -> tuple[list[Any], dict[str, Any]]:
    """`input`: a list is the positional arguments, an object with only `args` / `kwargs` is both, any other object
    is the keyword arguments."""
    if isinstance(value, list):
        return value, {}
    if isinstance(value, dict):
        if value and set(value) <= {"args", "kwargs"}:
            args, kwargs = value.get("args", []), value.get("kwargs", {})
            if not isinstance(args, list) or not isinstance(kwargs, dict):
                raise MockError(f"{where}: `args` must be a list and `kwargs` an object")
            return args, kwargs
        return [], value
    raise MockError(f"{where}: input must be a list (arguments), or an object (keyword arguments); got {value!r}")


def load(path: str | Path) -> list[Case]:
    """The cases of one `*.cases.json` file, checked."""
    path = Path(path)
    doc = _read(path, f"cases file {path.name}")
    where = path.name
    if not isinstance(doc, dict):
        raise MockError(f"{where}: a cases file is a JSON object with a `cases` list")
    _unknown(doc, FILE_KEYS, where)
    cases = doc.get("cases")
    if not isinstance(cases, list) or not cases:
        raise MockError(f"{where}: `cases` must be a non-empty list")
    paths_raw = doc.get("path", [])
    if not isinstance(paths_raw, list) or not all(isinstance(p, str) for p in paths_raw):
        raise MockError(f"{where}: `path` must be a list of folders (relative to this file)")
    paths = [(path.parent / p).resolve() for p in paths_raw]
    out: list[Case] = []
    seen: set[str] = set()
    for i, raw in enumerate(cases):
        if not isinstance(raw, dict):
            raise MockError(f"{where}: case {i + 1} must be an object")
        name = raw.get("name")
        if not isinstance(name, str) or not name.strip():
            raise MockError(f"{where}: case {i + 1} needs a `name` (a non-empty string)")
        here = f"{where}: case {name!r}"
        if name in seen:
            raise MockError(f"{here}: two cases have this name")
        seen.add(name)
        _unknown(raw, CASE_KEYS, here)
        out.append(_case(raw, doc, path, name, here, paths))
    return out


def _case(raw: dict, doc: dict, path: Path, name: str, here: str, paths: list[Path]) -> Case:
    own = {k: raw[k] for k in ("call", "lambda") if k in raw}  # a case's own target replaces the file's
    given = own or {k: doc[k] for k in ("call", "lambda") if k in doc}
    if len(given) != 1:
        raise MockError(
            f"{here}: name exactly one of `call` and `lambda` (in the case or in the file); got {sorted(given)}"
        )
    kind, target = next(iter(given.items()))
    if not isinstance(target, str) or not TARGET.match(target):
        raise MockError(f"{here}: `{kind}` must look like 'module:function', got {target!r}")
    handler = kind == "lambda"
    c = Case(
        name=name,
        file=path,
        target=target,
        lambda_handler=handler,
        partial=bool(raw.get("partial", False)),
        paths=paths,
    )
    if "partial" in raw and not isinstance(raw["partial"], bool):
        raise MockError(f"{here}: `partial` must be true or false")
    # input
    if handler:
        if "input" in raw or "input_file" in raw:
            raise MockError(f"{here}: a Lambda case takes `event` / `event_file`, not `input`")
        if "event" in raw and "event_file" in raw:
            raise MockError(f"{here}: use `event` or `event_file`, not both")
        if "event_file" in raw:
            c.event = _read(path.parent / str(raw["event_file"]), f"{here}: event_file")
        else:
            c.event = raw.get("event", {})
        ctx = raw.get("context", {})
        if not isinstance(ctx, dict):
            raise MockError(f"{here}: `context` must be an object of context fields")
        c.context = ctx
    else:
        for k in ("event", "event_file", "context"):
            if k in raw:
                raise MockError(f"{here}: `{k}` is for a Lambda case; a `call` case takes `input` / `input_file`")
        if "input" in raw and "input_file" in raw:
            raise MockError(f"{here}: use `input` or `input_file`, not both")
        if "input_file" in raw:
            value: Any = _read(path.parent / str(raw["input_file"]), f"{here}: input_file")
            c.args, c.kwargs = _arguments(value, f"{here}: input_file")
        elif "input" in raw:
            c.args, c.kwargs = _arguments(raw["input"], f"{here}: input")
    # expected result
    wanted = [k for k in ("output", "output_file", "raises") if k in raw]
    if len(wanted) != 1:
        raise MockError(
            f"{here}: say what must happen with exactly one of `output`, `output_file`, `raises`; got {wanted}"
        )
    if "output" in raw:
        c.has_output, c.output = True, raw["output"]
    elif "output_file" in raw:
        c.has_output, c.output = True, _read(path.parent / str(raw["output_file"]), f"{here}: output_file")
    else:
        r = raw["raises"]
        if not isinstance(r, dict) or not isinstance(r.get("type"), str) or set(r) - {"type", "match"}:
            raise MockError(f'{here}: `raises` is {{"type": "KeyError", "match": "optional regex"}}')
        if "match" in r:
            try:
                re.compile(r["match"])
            except (re.error, TypeError):
                raise MockError(f"{here}: raises.match is not a regular expression: {r['match']!r}") from None
            if not r["match"]:
                raise MockError(f"{here}: an empty `match` in `raises` fits any message; say what it must hold")
        if r["type"].removeprefix("builtins.") in ANY_ERROR and re.search(r.get("match", ""), "") is not None:
            raise MockError(
                f"{here}: `raises` with the type {r['type']} passes for any error, also a bug in the function; name "
                f"the error's own type, or add a `match` its message must hold"
            )
        c.raises = r
    if c.has_output:
        check_operators(c.output, f"{here}: output")
        if c.partial and c.output == {}:
            raise MockError(
                f'{here}: with "partial": true an empty output checks nothing: any object passes; name a key '
                f'(`"id": {{"$exists": true}}`), or drop `partial` to expect an empty object'
            )
    if "mocks" in raw:
        if not isinstance(raw["mocks"], str):
            raise MockError(f"{here}: `mocks` is the path of a mock file, relative to this file")
        c.mocks = path.parent / raw["mocks"]
        if not c.mocks.is_file():
            raise MockError(f"{here}: mock file {raw['mocks']!r} does not exist (looked in {path.parent})")
    return c


# -- comparing ---------------------------------------------------------------------------------------------------


def _operator_only(expected: Any) -> bool:
    return isinstance(expected, dict) and set(expected) in OPERATOR_ONLY


def diff(expected: Any, actual: Any, path: str = "output", partial: bool = False) -> str | None:
    """The first place where `actual` is not what `expected` says, or None. Exact by default: no extra keys, same list
    length. `partial`: extra keys in objects are fine. Operators of the mock-file match language work anywhere:
    {"$regex": ...}, {"$json": ...}, {"$unordered": [...]} for a value, {"$exists": false} for an absent key. Unlike in
    a stub's `match`, what stands inside `$json` and `$unordered` is exact too, unless `partial`."""
    if _operator_only(expected):
        return _diff_operator(expected, actual, path, partial)
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return f"{path}: expected an object, got {_short(actual)}"
        for k, v in expected.items():
            if isinstance(v, dict) and set(v) == {"$exists"}:
                if (k in actual) != bool(v["$exists"]):
                    return f"{path}.{k}: {'missing' if v['$exists'] else 'present'}, expected the opposite ($exists)"
            elif k not in actual:
                return f"{path}.{k}: missing; got keys {sorted(actual)}"
            else:
                inner = diff(v, actual[k], f"{path}.{k}", partial)
                if inner:
                    return inner
        if not partial:
            extra = sorted(k for k in actual if k not in expected)
            if extra:
                return f'{path}: unexpected key(s) {extra} (use "partial": true to ignore extra keys)'
        return None
    if isinstance(expected, list):
        if not isinstance(actual, list):
            return f"{path}: expected a list, got {_short(actual)}"
        if len(expected) != len(actual):
            return f"{path}: expected {len(expected)} item(s), got {len(actual)}: {_short(actual)}"
        for i, (e, a) in enumerate(zip(expected, actual, strict=True)):
            inner = diff(e, a, f"{path}[{i}]", partial)
            if inner:
                return inner
        return None
    if isinstance(expected, bool) != isinstance(actual, bool) or expected != actual:
        return f"{path}: expected {_short(expected)}, got {_short(actual)}"
    return None


def _diff_operator(expected: dict, actual: Any, path: str, partial: bool) -> str | None:
    ((op, want),) = expected.items()
    if op == "$json":
        if not isinstance(actual, str):
            return f"{path}: `$json` compares text that holds JSON, got {_short(actual)}"
        try:
            value = json.loads(actual, parse_constant=_no_constant)
        except ValueError:
            return f"{path}: `$json` got text that is not valid JSON: {_short(actual)}"
        return diff(want, value, f"{path} (as JSON)", partial)
    if op == "$unordered":
        if not isinstance(actual, list):
            return f"{path}: expected a list, got {_short(actual)}"
        if len(want) != len(actual):
            return f"{path}: expected {len(want)} item(s), got {len(actual)}: {_short(actual)}"
        lone, left = pairing(want, actual, lambda e, a: diff(e, a, partial=partial) is None)
        if not lone:
            return None
        why = diff(want[lone[0]], actual[left[0]], f"{path}[{left[0]}]", partial)
        return f"{path}: no item is {_short(want[lone[0]])}; the item left over: {why}"
    return None if matches(expected, actual) else f"{path}: {_short(actual)} does not satisfy {_short(expected)}"


def _no_constant(name: str) -> Any:
    raise ValueError(name)  # NaN, Infinity: not JSON


def _short(v: Any, limit: int = 200) -> str:
    text = json.dumps(v, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + " ..."


def _plain(v: Any) -> Any:
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, Path):
        return str(v)
    raise TypeError(f"{type(v).__name__} is not JSON")


def to_json(value: Any) -> Any:
    """What a function returned, as plain JSON (Decimal, sets, bytes, dates become what JSON can hold)."""
    return json.loads(json.dumps(jsonable(value), default=_plain))


# -- running -----------------------------------------------------------------------------------------------------


class CaseFailed(AssertionError):
    """A case did not do what its file says."""


@contextlib.contextmanager
def _on_path(folders: list[Path]) -> Iterator[None]:
    added = [str(f) for f in folders if str(f) not in sys.path]
    sys.path[:0] = added
    before = set(sys.modules)
    try:
        yield
    finally:
        for f in added:
            with contextlib.suppress(ValueError):
                sys.path.remove(f)
        for name in set(sys.modules) - before:  # modules imported for this file: the next file imports its own
            top = sys.modules[name]
            origin = str(getattr(top, "__file__", "") or "")
            if any(origin.startswith(str(f)) for f in folders):
                del sys.modules[name]


@contextlib.contextmanager
def _fake_aws_env() -> Iterator[None]:
    """A Region and fake credentials when the environment has none, so boto3 can build a client the mocks answer. The
    mock file's `env` and the real environment win."""
    fake = {"AWS_DEFAULT_REGION": "us-east-1", "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing"}
    if os.environ.get("AWS_REGION"):
        del fake["AWS_DEFAULT_REGION"]
    added = [k for k in fake if k not in os.environ]
    for k in added:
        os.environ[k] = fake[k]
    try:
        yield
    finally:
        for k in added:
            os.environ.pop(k, None)


def _resolve(target: str) -> Any:
    module, _, attr = target.partition(":")
    try:
        obj: Any = importlib.import_module(module)
    except ImportError as e:
        raise MockError(f"cannot import {module!r} for {target!r}: {e} (add its folder to `path`)") from None
    for part in attr.split("."):
        try:
            obj = getattr(obj, part)
        except AttributeError:
            raise MockError(f"{module!r} has no {attr!r}") from None
    if not callable(obj):
        raise MockError(f"{target!r} is not a function")
    return obj


def _context(c: Case, fn: Any) -> Any:
    from .clock import Clock
    from .story import Consumer, LambdaContext

    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"
    name = str(c.context.get("function_name") or getattr(fn, "__name__", "function"))
    consumer = Consumer("", "", fn, function_name=name, timeout=float(c.context.get("timeout", 3.0)))
    clock = Clock()
    ctx = LambdaContext(consumer, region, 1, clock, clock.now())
    for k, v in c.context.items():
        if k != "timeout":
            setattr(ctx, k, v)
    return ctx


def _is_type(k: type, want: str) -> bool:
    """`KeyError` is a class name; `botocore.exceptions.ClientError` names the module too: where the class is defined,
    or a module that also offers it (`requests.HTTPError`)."""
    if "." not in want:
        return k.__name__ == want
    module, _, name = want.rpartition(".")
    return want in (f"{k.__module__}.{k.__qualname__}", k.__qualname__) or (
        getattr(sys.modules.get(module), name, None) is k
    )


def _error_matches(e: BaseException, want: dict[str, str]) -> str | None:
    if not any(_is_type(k, want["type"]) for k in type(e).__mro__):
        name = f"{type(e).__module__}.{type(e).__qualname__}".removeprefix("builtins.")
        return f"raised {name}: {e}; expected {want['type']}"
    if "match" in want and re.search(want["match"], str(e)) is None:
        return f"raised {type(e).__name__} with the message {str(e)!r}, which does not match {want['match']!r}"
    return None


def _not_called(c: Case, fn: Any, args: tuple, kwargs: dict[str, Any], e: TypeError) -> str | None:
    """A TypeError because the case's input does not fit the function's parameters (a misspelled key): the function
    never ran, so this is a mistake in the case and never the error it expects."""
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):  # some built-in functions do not tell
        return None
    try:
        signature.bind(*args, **kwargs)
        return None
    except TypeError:
        pass
    code, tb = getattr(inspect.unwrap(fn), "__code__", None), e.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code is code:  # it did run: a decorator gives it an argument the case does not
            return None
        tb = tb.tb_next
    note = " (a Lambda handler is called with (event, context))" if c.lambda_handler else ""
    return f"the input does not fit {c.target}{signature}: {e}{note}"


def run(
    c: Case,
    settle: float = 0.0,
    limits: bool | str = True,
    complete_answers: bool = False,
    strict_age: bool | int = False,
    weather: Any = None,
    leave: list[str] | tuple[str, ...] = (),
    sleep: str = "real",
    seen: dict[str, Seen] | None = None,
) -> list[str]:
    """Run one case: mocks on, call, compare. Raises CaseFailed (or MockError for a mock problem) when it fails;
    returns the notes about its mock file."""
    from . import Kit

    files = [c.mocks] if c.mocks else []
    kit = Kit(
        *files,
        base=c.file.parent,
        settle=settle,
        limits=limits,
        complete_answers=complete_answers,
        strict_age=strict_age,
        weather=weather,
        leave=leave,
        sleep=sleep,
    )
    kit.where, kit.expects_error = f"{c.file.name}: case {c.name!r}", c.raises is not None
    problem: str | None = None
    with _fake_aws_env(), _on_path(c.paths), kit:
        fn = _resolve(c.target)
        raised: BaseException | None = None
        result: Any = None
        args, kwargs = ((c.event, _context(c, fn)), {}) if c.lambda_handler else (tuple(c.args), c.kwargs)
        try:
            result = fn(*args, **kwargs)
            if inspect.iscoroutine(result) and not c.lambda_handler:  # an `async def`: its result is the output
                result = asyncio.run(result)
        except MockError:
            raise  # a stub problem is the test's, not the function's outcome
        except Exception as e:
            raised = e
        problem = _not_called(c, fn, args, kwargs, raised) if isinstance(raised, TypeError) else None
        problem = problem or _judge(c, result, raised)
    if problem:
        raise CaseFailed(f"{c.file.name}: case {c.name!r}\n  input: {_short(c.shown_input)}\n  {problem}")
    if seen is not None:  # what its mocks were asked, for the check at the end of the run (weak.py)
        seen[kit.where] = judge(kit, None)[1]
    return kit.notes()


def _judge(c: Case, result: Any, raised: BaseException | None) -> str | None:
    if c.raises is not None:
        if raised is None:
            return f"expected {c.raises['type']}, but the function returned {_short(to_json(result))}"
        why = _error_matches(raised, c.raises)
        return why
    if raised is not None:
        return f"the function raised {type(raised).__name__}: {raised}; expected output {_short(c.output)}"
    try:
        actual = to_json(result)
    except TypeError as e:
        return f"the function returned something that is not JSON ({e}): {result!r}"
    found = diff(c.output, actual, partial=c.partial)
    return f"{found}\n  expected: {_short(c.output)}\n  actual:   {_short(actual)}" if found else None


__all__ = ["Case", "CaseFailed", "load", "run", "diff", "to_json"]
