"""Tests that pass whatever the code does: a test that checks nothing, and a request that no test of the whole run looks
at. What cannot be told for sure is not reported: a good test must not fail here."""

from __future__ import annotations

import ast
import functools
import inspect
import json
import re
import sysconfig
import textwrap
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from . import paste
from .calllog import Call, sent
from .spec import MockError

if TYPE_CHECKING:
    from . import Kit

MODES = ("fail", "note", "off")

# HTTP routes that take a POST and change nothing: searches, model calls, logins
READ_ROUTE = re.compile(
    r"(^|[/_:.-])(m?search|query|queries|find|lookup|filter|count|sql|ppl|graphql|validate|verify|check|preview|estimate|"
    r"calculate|quotes?|rates?|tokens?|login|auth|oauth2?|introspect|completions?|embeddings?|responses|rerank|classify|"
    r"translate|detect|analyze|predict|generate|generatecontent|invoke|infer(ence)?|explain|mget|scroll|pit)(/|$|[_:.-])"
    r"|/v1/messages$",
    re.IGNORECASE,
)
# a call with such a name checks something: assert_ok(x), pytest.raises(E), story.then("..."), m.assert_called_with(1)
CHECKS = re.compile(
    r"_*(assert|check|expect|verif|raises|warns|fail|should|compare|match|ensure|require|then|in_order|approx|snapshot|"
    r"validate|must|diff|equal)",
    re.IGNORECASE,
)


def mode(value: Any, where: str) -> str:
    if value not in MODES:
        raise MockError(f"{where}: {value!r} is not one of {', '.join(MODES)}")
    return str(value)


class Seen(NamedTuple):
    """What one test says about the calls its mocks answered. Plain values: pytest-xdist workers send them."""

    unlooked: list[tuple[str, str, str]]  # the call, its stub, the `match` it would have fitted
    looked: list[str]  # calls whose request something in this test compares or reads


def judge(kit: Kit, function: Callable[..., Any] | None, fixtures: Fixtures | None = None) -> tuple[str, Seen]:
    """For a test that passed: why it checks nothing ("" when it does, or when that cannot be told), and what it says
    about the requests. `function` is the test and `fixtures` are the functions behind its fixtures; a case in JSON has
    none and always checks a result."""
    calls = [c for c in kit.log.calls if c.kind in ("aws", "http") and c.stub is not None]
    stubs = {_name(e): e for e in kit.aws.entries + kit.http.entries}
    unlooked: dict[str, tuple[str, str, str]] = {}
    looked: dict[str, None] = {}
    for c in calls:
        e = stubs.get(c.stub or "")
        if e is None or kit.looked_at_all or c.seq in kit.looked_at or _looks(e):
            if e is None or e.get("match") != {}:  # `{}` says "any" on purpose: it looks at nothing
                looked[c.target] = None  # e is None: moto or a simulator took it, and kept what it did
        elif _asks(e, c) and not _refuses(e):
            unlooked.setdefault(c.target, (c.target, e["_src"], ""))
    source = _Source(function, fixtures or Fixtures()) if function is not None else None  # read only when needed
    if unlooked and source is not None and source.reads_calls():
        looked.update(dict.fromkeys(unlooked))
        unlooked = {}
    first = {c.target: c for c in reversed(calls)}
    seen = Seen([(target, src, _suggested(first[target])) for target, src, _ in unlooked.values()], list(looked))
    if source is None or looked or kit.counted or kit.scene.has_expect or not calls:
        return "", seen
    if any(e["_used"] for e in kit.mysql.entries):  # a MySQL stub names the statement it answers
        return "", seen
    if any(_refuses(stubs[c.stub]) for c in calls if c.stub in stubs) or source.checks():
        return "", seen  # an error the code has to live with: that it does not raise is the check
    what = ", ".join(dict.fromkeys(c.target for c in calls))
    return f"this test checks nothing: stubs answered {what}, and no assert, verify or match looks at anything", seen


# AWS calls that do their work a second time when they are sent a second time. Heartbeats are made to be repeated.
SENDS = re.compile(
    r"(?!.*Heartbeat)(Send|Publish|Submit|Run|Create|PutEvents$|PutRecord(s|Batch)?$|StartExecution$|StartJobRun$)"
)
# a key that lets the receiver see that two requests are one
ONCE = re.compile(r"idempoten|deduplication|client-?_?(request-?_?)?token", re.IGNORECASE)


def sent_twice(kit: Kit, function: Callable[..., Any] | None, fixtures: Fixtures | None = None) -> list[str]:
    """For a test that passed: requests that went out twice, word for word, although the first one was answered well: a
    customer paid twice, a message sent twice. A stub without `times` answers both and the test sees nothing. Only a
    note: some code repeats a request on purpose."""
    if kit.looked_at_all or kit.weather.effects:
        return []
    stubs = {_name(e): e for e in kit.aws.entries + kit.http.entries}
    found: dict[str, tuple[Call, list[int]]] = {}
    out: dict[str, tuple[Call, list[int]]] = {}
    for c in kit.log.calls:
        e = stubs.get(c.stub or "") if c.kind in ("aws", "http") else None
        if e is None or not _repeats_harm(e, c):
            continue
        key = f"{c.stub} {c.target} {json.dumps(_whole(c), sort_keys=True, default=repr)}"
        found.setdefault(key, (c, []))[1].append(c.seq)
        if len(found[key][1]) > 1 and not kit.looked_at & {*found[key][1]}:
            out[key] = found[key]
    if out and function is not None and _Source(function, fixtures or Fixtures()).reads_calls():
        return []
    total = Counter(c.target for c in kit.log.calls)  # what a `verify` of the target counts
    return [
        f"sent {'twice' if len(seqs) == 2 else f'{len(seqs)} times'}: {c.target} {sent(c)} "
        f"({', '.join(f'#{n}' for n in seqs)}). If this is right, say so: "
        f'mockkit.verify("{c.target}", times={total[c.target]})'
        for c, seqs in out.values()
    ]


def _repeats_harm(e: dict, c: Call) -> bool:
    """Would the service do the work twice? After an error the code is right to try again, and `times` in the stub
    says that somebody counted."""
    if _refuses(e) or any(k in e for k in ("times", "_answer", "_choose", "idempotent")):
        return False
    if c.kind == "http":
        once = any(ONCE.search(k) for k in c.request["headers"])
        return c.target.startswith("POST ") and READ_ROUTE.search(e["path"]) is None and not once
    return SENDS.match(c.target.split(".")[1]) is not None and not any(ONCE.search(k) for k in c.request)


def _whole(c: Call) -> Any:
    return c.request if c.kind == "aws" else [c.request["query"], c.request["body"]]


def unseen(tests: dict[str, Seen]) -> list[str]:
    """After a whole run: the calls that some test makes and none looks at. One test may leave a request alone, when
    another one compares it; when none does, a wrong request passes them all."""
    routes = {_route(target) for seen in tests.values() for target in seen.looked}
    out: dict[str, tuple[str, list[str]]] = {}  # route -> the call as it was first made, and where
    for test, seen in tests.items():
        for target, src, match in seen.unlooked:
            if _route(target) not in routes:
                out.setdefault(_route(target), (target, []))[1].append(f"  {test}: {src}\n    {match}")
    lines = []
    for target, places in out.values():
        lines += [target, places[0]]  # one place is enough to start from
        lines += [f"  and {len(places) - 1} more"] if len(places) > 1 else []
    return lines


def _route(target: str) -> str:
    """`POST /refunds/r-1`, `POST /refunds/r-2` and `POST /refunds/{id}` are one route: a part with a digit is an id."""
    return re.sub(r"(?<=/)[^/]*[\d{][^/]*", "{}", target)


def _name(e: dict) -> str:
    return str(e.get("name", e["_src"]))


def _refuses(e: dict) -> bool:
    """An error stub, a failed Lambda function too: what the code does with the error is the point of the test."""
    failed = isinstance(e.get("response"), dict) and "FunctionError" in e["response"]
    return failed or "error" in e or "fault" in e or int(e.get("status", 200)) >= 400


def _looks(e: dict) -> bool:
    """Does the stub look at the request: a `match`, a name it remembers, an answer made from it, a contract?"""
    if "match" in e or "remember" in e or e.get("template") or e.get("_spec") is not None:
        return True
    return any(k in e for k in ("_answer", "_choose", "bulk_errors"))


def _asks(e: dict, c: Call) -> bool:
    """Is there something in the request to look at? The path of an HTTP call is compared by the stub already."""
    if c.kind == "aws":
        return bool(c.request)
    body = c.request.get("body") or c.request.get("query")
    return bool(body) and (c.target.split(" ")[0] == "GET" or READ_ROUTE.search(e["path"]) is None)


def _suggested(c: Call) -> str:
    """The `match` this call would have fitted, ready to paste."""
    if c.kind == "aws":
        from .aws import service_model

        service, op = c.target.split(".")
        shape = service_model(service).operation_model(op).input_shape
        match: Any = paste.aws_stub(service, op, c.request, shape, False)["match"]
    else:
        method, path = c.target.split(" ", 1)
        match = paste.http_stub(method, path, c.request["query"], c.request["json"]).get("match")
        if match is None:  # not JSON
            match = {"body_contains": "..."}
    text = json.dumps(match, ensure_ascii=False)
    return f'"match": {text if len(text) <= 600 else "{...}"}'


HINT = (
    "Add the `match` to one of these stubs (check it, it may hold the bug), or look at the call in a test: "
    'mockkit.verify("...", match=...). When any request is fine, say so: "match": {}. '
    "Setting: ini mockkit_weak = fail, note or off (docs/which-mock.md)"
)


# -- does a test check anything? Read from its source, and from that of its helpers and fixtures ----------------------


class Fixtures(dict[str, tuple[Callable[..., Any], bool]]):
    """Name -> the fixture's function, and whether the test asks for it (else it is autouse)."""


class _Source:
    def __init__(self, function: Callable[..., Any], fixtures: Fixtures) -> None:
        self.start, self.fixtures = function, fixtures

    @functools.cached_property
    def trees(self) -> list[tuple[ast.AST, bool]] | None:
        """The test, its fixtures and what they use of the project, each with "is this test code?". None when some of
        it cannot be read."""
        out: list[tuple[ast.AST, bool]] = []
        seen: set[Any] = set()
        me = {"self": self.start.__self__} if inspect.ismethod(self.start) else {}
        todo: list[tuple[Any, bool]] = [(self.start, True)]
        todo += [(f, asked) for f, asked in self.fixtures.values()]
        while todo:
            thing, whole = todo.pop()
            thing = thing.func if isinstance(thing, functools.partial) else thing
            thing = getattr(thing, "__func__", thing)
            thing = inspect.unwrap(thing) if inspect.isfunction(thing) else thing
            if not (inspect.isfunction(thing) or inspect.isclass(thing)) or thing in seen:
                continue
            seen.add(thing)
            path = _file_of(thing)
            if path is None or _installed(path):
                continue
            tree = _tree(cast(Any, thing))
            if tree is None or len(seen) > 300:
                return None
            tree = tree if whole else _after_yield(tree)  # an autouse fixture's preparation says nothing of this test
            out.append((tree, _TEST_FILE.search(path) is not None))
            names = getattr(thing, "__globals__", None) or vars(inspect.getmodule(thing))
            todo += [(x, True) for x in _used(tree, {**names, **_closure(thing), **me})]
        return out

    def checks(self) -> bool:
        """True also when it cannot be told."""
        return self.trees is None or any(_is_check(n, tests) for t, tests in self.trees for n in ast.walk(t))

    def reads_calls(self) -> bool:
        """Is `.calls` (of the kit, of its AWS or HTTP part) read somewhere?"""
        return any(isinstance(n, ast.Attribute) and n.attr == "calls" for t, _ in self.trees or [] for n in ast.walk(t))


_TEST_FILE = re.compile(r"(^|[/\\])(tests?[/\\]|test_[^/\\]*$|conftest\.py$|[^/\\]*_test\.py$)")


def _is_check(node: ast.AST, tests: bool) -> bool:
    """In a test file a call counts by its name; in other files only an assert does: `validate_order()` of the code
    under test is no check of the test."""
    if isinstance(node, ast.Assert):
        return True
    if isinstance(node, ast.Raise):
        return tests or (node.exc is not None and "Assert" in ast.unparse(node.exc))
    if not isinstance(node, ast.Call):
        return False
    name = str(getattr(node.func, "attr", None) or getattr(node.func, "id", ""))
    return (CHECKS.match(name) if tests else re.match("_*assert", name, re.IGNORECASE)) is not None


def _after_yield(tree: ast.AST) -> ast.AST:
    body = next((n.body for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))), [])
    at = next((i for i, n in enumerate(body) if any(isinstance(x, ast.Yield) for x in ast.walk(n))), len(body))
    return ast.Module(body[at:], [])


def _used(tree: ast.AST, known: dict[str, Any]) -> Iterator[Any]:
    """The functions and classes that a piece of code names: `helper()`, `module.helper()`, `Page`, `self.helper()`."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in known:
            yield known[node.id]
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in known:
            owner = known[node.value.id]
            held = owner if inspect.ismodule(owner) or inspect.isclass(owner) else type(owner)
            yield inspect.getattr_static(held, node.attr, None)


@functools.lru_cache(maxsize=4096)
def _tree(thing: Any) -> ast.AST | None:
    try:
        return ast.parse(textwrap.dedent(inspect.getsource(thing)))
    except (OSError, TypeError, SyntaxError, ValueError):
        return None


def _closure(thing: Any) -> dict[str, Any]:
    out = {}
    names = getattr(getattr(thing, "__code__", None), "co_freevars", ())
    for name, cell in zip(names, getattr(thing, "__closure__", None) or (), strict=False):
        try:
            out[name] = cell.cell_contents
        except ValueError:  # not set yet
            continue
    return out


def _file_of(thing: Any) -> str | None:
    try:
        return inspect.getsourcefile(thing)
    except (TypeError, OSError):  # built in, or made by a call
        return None


_LIBRARIES = tuple({str(Path(sysconfig.get_path(k)).resolve()) for k in ("stdlib", "platstdlib", "purelib", "platlib")})
_OWN = str(Path(__file__).resolve().parent)


def _installed(path: str) -> bool:
    """A library's code, mockkit's own too: what it asserts says nothing about the test."""
    return str(Path(path).resolve()).startswith((*_LIBRARIES, _OWN))
