"""`mockkit scan PATH`: where to test code that has no tests. It reads the source and never runs it, because old code
may start to work when it is imported.

For each function it finds what it calls outside (AWS, web addresses, MySQL, others), also through other functions, and
what stands in the way of a test. From that follows the place: start at the functions nobody calls, because their
behaviour is what users see; test rules that call nothing directly; cut the mixed ones later, under these tests.

It follows names, not types, so it misses what is called through getattr, a registry or a base class in a library."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any, NamedTuple

from .spec import MockError

SKIP = {"node_modules", "site-packages", "__pycache__", "venv", "build", "dist", "tests", "test"}
VERBS = {"get", "post", "put", "patch", "delete", "head", "options", "request", "urlopen", "stream", "send"}
WEB = {"requests", "httpx", "urllib.request", "urllib3"}
MYSQL = {"pymysql", "MySQLdb", "mysql.connector", "aiomysql"}
OTHERS = {
    "smtplib",
    "ftplib",
    "paramiko",
    "psycopg2",
    "psycopg",
    "redis",
    "pymongo",
    "subprocess",
    "sqlite3",
    "cx_Oracle",
}
OTHERS |= {"oracledb", "pyodbc", "pika", "kafka"}
CLOCK = {"datetime.datetime.now", "datetime.datetime.utcnow", "datetime.datetime.today", "datetime.date.today"}
CLOCK |= {"time.time", "time.localtime", "time.gmtime"}
CHANCE = {"uuid.uuid1", "uuid.uuid4", "random.random", "random.randint", "random.choice", "secrets.token_hex"}
FIX = {
    "clock": "stop the clock: `with mockkit.clock.frozen():`",
    "chance": 'a new value each time: in the mock file use {"$regex": "..."} for it',
    "sleep": 'do not wait: `monkeypatch.setattr("time.sleep", lambda s: None)`',
    "swallows": "catches every error: check what is stored or sent, not only that nothing was raised",
    "global": "remembers between calls: load the module anew for each test (importlib.reload)",
    "import env": "read when the module is loaded: import it inside the test, so that env= of the marker comes first",
    "import call": "happens when the module is loaded: import it inside the test, with the mocks on",
    "exit": "ends the process: `with pytest.raises(SystemExit):`",
    "file": "a fixed path on the disk: use tmp_path with monkeypatch.chdir or setattr",
    "made": "a client whose service or calls the source does not say: look there yourself",
    "address": "written into the code: hosts= leads it to mockkit",
    "other": "not answered by mockkit: replace this one with monkeypatch, or run the real thing",
}


class Find(NamedTuple):
    """Something a function does. `kind` is aws, web, mysql, other (calls outside) or a key of FIX."""

    kind: str
    what: str
    where: str  # file:line


OUTSIDE = ("aws", "web", "mysql", "other")


@dataclass
class Function:
    name: str  # module.function or module.Class.method
    module: str
    file: str
    line: int
    lines: int
    args: list[str]
    branches: int = 0
    returns: bool = False
    called_by_framework: bool = False  # a decorator with arguments or a handler name
    finds: list[Find] = field(default_factory=list)
    calls: set[str] = field(default_factory=set)
    env: dict[str, None] = field(default_factory=dict)


@cache
def _operations(service: str) -> dict[str, str]:
    """get_item -> GetItem, as botocore names the methods of a client."""
    import botocore.exceptions
    import botocore.session
    from botocore import xform_name

    try:
        names = botocore.session.get_session().get_service_model(service).operation_names
    except botocore.exceptions.UnknownServiceError:
        return {}
    return {xform_name(n): n for n in names}


@cache
def _known_calls() -> dict[str, str]:
    """put_object -> s3.PutObject, for a client that is only an argument: names no other common service has."""
    out: dict[str, str] = {}
    for service in (
        "dynamodb",
        "s3",
        "sqs",
        "sns",
        "lambda",
        "events",
        "sesv2",
        "ses",
        "ssm",
        "secretsmanager",
        "kinesis",
    ):
        for method, name in _operations(service).items():
            out[method] = "" if method in out else f"{service}.{name}"
    return {method: name for method, name in out.items() if name and "_" in method}


# methods of everyday objects: a scanned class that has one of these names proves nothing
EVERYDAY = {n for t in (dict, list, str, set, bytes, int) for n in dir(t)} | {"read", "write", "close", "run", "send"}
TABLE = {"get_item", "put_item", "update_item", "delete_item", "query", "scan"}


class _Module:
    """One file: its imports, its functions, and what kind of thing its names hold."""

    def __init__(self, path: Path, name: str, shown: str) -> None:
        try:
            self.tree = ast.parse(path.read_bytes(), filename=str(path))
        except (SyntaxError, ValueError) as e:
            raise MockError(f"{shown}: {e}") from None
        self.name, self.shown = name, shown
        self.imports: dict[str, str] = {}
        self.methods: dict[str, list[str]] = {}  # method -> the classes that have it
        self.kinds: dict[str, Any] = {}  # name, or Class.attribute -> ("client", "dynamodb"), ("table",), ...
        self.texts: dict[str, str] = {}  # constants
        self.holds: dict[str, set[str]] = {}  # name -> what its value names: `TOOLS = {"refund": refund}`
        self.functions: dict[str, Function] = {}
        self.classes: dict[str, list[str]] = {}  # name -> the full names of what it is built on
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    self.imports[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    parts = name.split(".")[: -node.level]
                    base = ".".join([*parts, *filter(None, [base])])
                for a in node.names:
                    self.imports[a.asname or a.name] = f"{base}.{a.name}" if base else a.name

    def dotted(self, node: ast.AST) -> str:
        """`requests.get`, `boto3.client`, `self.db.cursor`: the full name an expression stands for, or ""."""
        if isinstance(node, ast.Name):
            return self.imports.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            left = self.dotted(node.value)
            return f"{left}.{node.attr}" if left else ""
        return ""

    def where(self, node: ast.AST) -> str:
        return f"{self.shown}:{getattr(node, 'lineno', 0)}"


def _text(module: _Module, node: ast.AST | None, names: dict[str, str]) -> str:
    """The beginning of a text as far as the source says it: constants, f-strings, a + b, "..." % x."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else ""
    if isinstance(node, ast.Name):
        return names.get(node.id, module.texts.get(node.id, ""))
    if isinstance(node, ast.JoinedStr):
        out = ""
        for part in node.values:
            more = _text(module, part.value if isinstance(part, ast.FormattedValue) else part, names)
            out += more
            if not more:
                break
        return out
    if isinstance(node, ast.BinOp):
        left = _text(module, node.left, names)
        return left + _text(module, node.right, names) if isinstance(node.op, ast.Add) and left else left
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        return _text(module, node.func.value, names)
    return ""


class _Reader:
    """Reads one function (or the top level of a module) into a Function."""

    def __init__(self, module: _Module, into: Function, owner: str, every: dict[str, _Module]) -> None:
        self.m, self.f, self.owner, self.every = module, into, owner, every
        self.local: dict[str, Any] = {}
        self.texts: dict[str, str] = {}

    # -- what kind of thing an expression is

    def kind(self, node: ast.AST | None) -> Any:
        if isinstance(node, ast.Name):
            if node.id in self.local:
                return self.local[node.id]
            if node.id in self.m.kinds:
                return self.m.kinds[node.id]
            return self._elsewhere(self.m.imports.get(node.id, ""))
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in ("self", "cls"):
                held = [self._elsewhere(f"{c}.{node.attr}") for c in self._line()]
                return next(filter(None, held), None)
            return self._elsewhere(self.m.dotted(node)) or (("exceptions",) if node.attr == "exceptions" else None)
        if isinstance(node, ast.Await):
            return self.kind(node.value)
        if isinstance(node, ast.Call):
            return self._made(node)
        return None

    def _elsewhere(self, dotted: str) -> Any:
        module, name = self._split(dotted)
        return self.every[module].kinds.get(name) if module else None

    def _split(self, full: str) -> tuple[str, str]:
        """(module, rest) of a full name, ("", "") when the module is not among the files."""
        parts = full.split(".")
        for n in range(len(parts) - 1, 0, -1):
            if ".".join(parts[:n]) in self.every:
                return ".".join(parts[:n]), ".".join(parts[n:])
        return "", ""

    def _line(self, start: str = "") -> list[str]:
        """The class of this method (or `start`) and those it is built on, as far as the files show them."""
        out: list[str] = []
        todo = [start or f"{self.m.name}.{self.owner}"]
        while todo:
            full = todo.pop(0)
            module, name = self._split(full)
            if module and name in self.every[module].classes and full not in out:
                out.append(full)
                todo += self.every[module].classes[name]
        return out

    def _made(self, call: ast.Call) -> Any:
        full = self.m.dotted(call.func)
        first = _text(self.m, call.args[0], self.texts) if call.args else ""
        if full in ("boto3.client", "boto3.resource"):
            return (full.split(".")[1], first or _text(self.m, _keyword(call, "service_name"), self.texts) or "?")
        if full in ("requests.Session", "requests.session", "httpx.Client", "httpx.AsyncClient", "urllib3.PoolManager"):
            return ("web", _text(self.m, _keyword(call, "base_url"), self.texts))
        if full == "boto3.Session" or full == "boto3.session.Session":
            return ("session",)
        if isinstance(call.func, ast.Attribute):
            under, attr = self.kind(call.func.value), call.func.attr
            if under == ("session",) and attr in ("client", "resource"):
                return (attr, first or "?")
            if under and under[0] == "resource" and under[1] == "dynamodb" and attr == "Table":
                return ("table",)
            if under and under[0] == "resource":
                return under if attr[:1].isupper() else None  # s3.Bucket("x").Object("y")
            if under and under[0] == "client" and attr == "get_paginator":
                return ("paginator", under[1], first)
        known = self._returned(call.func)
        if known and known[0] in ("client", "resource") and known[1] == "?" and first:
            return (known[0], first)  # `def aws(service): return boto3.client(service)`, called with a name
        return known

    def _returned(self, func: ast.AST) -> Any:
        """`def db(): return boto3.client("dynamodb")`: what a call of `db` gives."""
        for target in self._targets(func):
            module, name = self._split(target)
            if module and f"{name}()" in self.every[module].kinds:
                return self.every[module].kinds[f"{name}()"]
        return None

    def _targets(self, func: ast.AST) -> list[str]:
        """The full names a call may mean among the scanned functions."""
        if isinstance(func, ast.Name):
            if func.id == "cls":
                return [f"{self.m.name}.{self.owner}"]
            return [f"{self.m.name}.{func.id}", self.m.imports.get(func.id, "")]
        if isinstance(func, ast.Attribute):
            if isinstance(func.value, ast.Name) and func.value.id in ("self", "cls"):
                return [f"{c}.{func.attr}" for c in self._line()]
            made = self.kind(func.value)
            if made and made[0] == "object":
                return [f"{c}.{func.attr}" for c in self._line(made[1])]
            if not made and func.attr not in EVERYDAY and not self.m.dotted(func).startswith("super"):
                owners = [f"{m.name}.{c}" for m in self.every.values() for c in m.methods.get(func.attr, ())]
                if len(owners) == 1:  # an object from somewhere, but only one class has such a method
                    return [f"{owners[0]}.{func.attr}"]
            return [self.m.dotted(func), f"{self.m.name}.{self.m.dotted(func)}"]
        return []

    # -- reading

    def read(self, body: Iterable[ast.AST]) -> None:
        for node in body:
            self._visit(node)

    def _visit(self, node: ast.AST) -> None:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if isinstance(item.optional_vars, ast.Name):
                    self.local[item.optional_vars.id] = self._object(item.context_expr)
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            self._assign(node.targets if isinstance(node, ast.Assign) else [node.target], node.value)
        elif isinstance(node, ast.Return) and node.value is not None:
            self.f.returns = True
        elif isinstance(node, ast.Global):
            self._add("global", f"global {', '.join(node.names)}", node)
        elif isinstance(node, ast.ExceptHandler):
            caught = self.m.dotted(node.type) or "?" if node.type else ""
            again = any(isinstance(n, ast.Raise) for n in ast.walk(node))
            if caught in ("", "Exception", "BaseException") and not again:
                self._add("swallows", f"except {caught}".strip(), node)
        elif isinstance(node, ast.Call):
            self._call(node)
        elif isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
            self._named(node)
        elif isinstance(node, ast.Subscript) and self.m.dotted(node.value) == "os.environ":
            self._variable(node.slice, node)
        if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.IfExp, ast.ExceptHandler)):
            self.f.branches += 1
        elif isinstance(node, ast.BoolOp):
            self.f.branches += len(node.values) - 1
        elif isinstance(node, ast.comprehension):
            self.f.branches += len(node.ifs)
        for child in ast.iter_child_nodes(node):
            self._visit(child)

    def _named(self, node: ast.expr) -> None:
        """A function that is handed on, as in `pool.map(work, groups)`, will be called."""
        targets = self._targets(node)
        self.f.calls.update(targets)
        for t in targets:
            module, name = self._split(t)
            if module and self.f.name != f"{module}.<module>":
                self.f.calls |= self.every[module].holds.get(name, set())

    def _object(self, value: ast.AST) -> Any:
        known = self.kind(value)
        if known or not isinstance(value, ast.Call):
            return known
        for target in self._targets(value.func):
            module, name = self._split(target)
            if module and name in self.every[module].classes:
                return ("object", target)
        return None

    def _assign(self, targets: list[ast.expr], value: ast.AST) -> None:
        kind, text = self._object(value), _text(self.m, value, self.texts)
        for t in targets:
            if isinstance(t, ast.Name):
                if self.f.name.endswith(".<module>"):
                    inside = [n for n in ast.walk(value) if isinstance(n, (ast.Name, ast.Attribute))]
                    self.m.holds[t.id] = {x for n in inside for x in self._targets(n)}
                self.local[t.id] = kind
                self.texts[t.id] = text
            elif isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self" and kind:
                self.m.kinds[f"{self.owner}.{t.attr}"] = kind

    def _add(self, kind: str, what: str, node: ast.AST) -> None:
        self.f.finds.append(Find(kind, what, self.m.where(node)))

    def _variable(self, name: ast.AST | None, node: ast.AST) -> None:
        text = _text(self.m, name, self.texts)
        if text:
            self.f.env[text] = None
            self._add("env", text, node)

    def _call(self, call: ast.Call) -> None:
        full = self.m.dotted(call.func)
        attr = call.func.attr if isinstance(call.func, ast.Attribute) else ""
        under = self.kind(call.func.value) if isinstance(call.func, ast.Attribute) else None
        first = call.args[0] if call.args else None
        root = full.rpartition(".")[0]
        self.f.calls.update(self._targets(call.func))
        for given in (*call.args, *(k.value for k in call.keywords)):
            made = self._object(given)
            if made and made[0] == "object":  # handed on, so whoever gets it will use it
                for full in self._line(made[1]):
                    module, name = self._split(full)
                    self.f.calls |= {
                        f"{full}.{n}" for n, owners in self.every[module].methods.items() if name in owners
                    }
        if full in ("os.environ.get", "os.getenv"):
            self._variable(first, call)
        elif full in CLOCK:
            self._add("clock", f"{full}()", call)
        elif full in CHANCE:
            self._add("chance", f"{full}()", call)
        elif full in ("time.sleep", "sys.exit", "exit", "quit"):
            self._add("sleep" if full == "time.sleep" else "exit", f"{full}()", call)
        elif full == "open" and _text(self.m, first, self.texts):
            self._add("file", f'open("{_text(self.m, first, self.texts)}")', call)
        elif (root in WEB and attr in VERBS) or (full == "urllib.request.urlopen"):
            self._web(attr or "urlopen", call, "")
        elif under and under[0] == "web" and attr in VERBS:
            self._web(attr, call, under[1])
        elif full.rpartition(".")[2] == "connect" and root in MYSQL:
            self._add("mysql", "MySQL", call)
            host = _text(self.m, _keyword(call, "host") or first, self.texts)
            if host and host not in ("localhost", "127.0.0.1"):
                self._add("address", f"mysql://{host}", call)
        elif full.split(".")[0] in OTHERS and root:
            self._add("other", full, call)
        elif full in ("boto3.client", "boto3.resource"):
            made = self.kind(call)
            if made[1] == "?":
                self._add("made", f"{full}(...)", call)
        elif under:
            self._aws(under, attr, call)
        elif attr in _known_calls() and not any(
            t.rpartition(".")[2] in self.m.methods for t in self._targets(call.func)
        ):
            self._add("aws", _known_calls()[attr], call)
        elif isinstance(call.func, ast.Attribute) and "_" in attr and attr not in EVERYDAY:
            if isinstance(call.func.value, ast.Name) and call.func.value.id in self.f.args:
                self._add("made", f"{call.func.value.id}.{attr}()", call)  # perhaps a client, perhaps not

    def _aws(self, under: Any, attr: str, call: ast.Call) -> None:
        if under[0] == "client" and attr in _operations(under[1]):
            self._add("aws", f"{under[1]}.{_operations(under[1])[attr]}", call)
        elif under[0] == "client" and under[1] == "?" and attr not in EVERYDAY:
            self._add("aws", _known_calls().get(attr, f"?.{attr}"), call)
        elif under[0] == "paginator" and attr == "paginate":
            self._add("aws", f"{under[1]}.{_operations(under[1]).get(under[2], under[2])}", call)
        elif under[0] == "table" and attr in TABLE:
            self._add("aws", f"dynamodb.{_operations('dynamodb')[attr]}", call)
        elif under[0] == "table" and attr == "batch_writer":
            self._add("aws", "dynamodb.BatchWriteItem", call)
        elif under[0] == "resource" and attr[:1].islower() and attr != "meta":
            self._add("aws", f"{under[1]}.{_operations(under[1]).get(attr, attr)}", call)

    def _web(self, verb: str, call: ast.Call, base: str) -> None:
        at = 1 if verb in ("request", "stream") else 0
        address = call.args[at] if len(call.args) > at else _keyword(call, "url")
        text = _text(self.m, address, self.texts)
        if isinstance(address, ast.Call) and self.m.dotted(address.func) == "urllib.request.Request" and address.args:
            text = _text(self.m, address.args[0], self.texts)
        if not re.match(r"https?://", text):
            text = base or text
        found = re.match(r"https?://[^/?#{%\s]+", text)
        name = verb.upper() if verb not in ("urlopen", "request", "stream", "send") else "web request"
        if at and call.args:
            name = _text(self.m, call.args[0], self.texts).upper() or name
        self._add("web", f"{name} {found[0] if found else 'an address from outside'}", call)
        if found:
            self._add("address", found[0], call)


def _keyword(call: ast.Call, name: str) -> ast.AST | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _files(paths: list[Path]) -> Iterator[tuple[Path, str, str]]:
    """(file, module name, name to show). A file named as a test or in a test folder is left out."""
    for top in paths:
        if not top.exists():
            raise MockError(f"{top}: no such file or folder")
        for f in [top] if top.is_file() else sorted(top.rglob("*.py")):
            rel = Path(f.name) if top.is_file() else f.relative_to(top)
            if top.is_dir() and (SKIP & set(rel.parts[:-1]) or any(p.startswith(".") for p in rel.parts)):
                continue
            if re.fullmatch(r"test_.*|.*_test\.py|conftest\.py", f.name) and top.is_dir():
                continue
            parts = list(rel.with_suffix("").parts)
            if parts[-1] == "__init__":
                parts = parts[:-1] or [top.resolve().name]
            package = top.resolve() if top.is_dir() else top.resolve().parent
            while (package / "__init__.py").exists():  # the name the code itself is imported by
                parts.insert(0, package.name)
                package = package.parent
            yield f, ".".join(parts), f.as_posix()


DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _is_main(node: ast.AST) -> bool:
    return isinstance(node, ast.If) and "__name__" in ast.dump(node.test)


def read(paths: list[Path]) -> dict[str, Function]:
    """Every function of the files, and one `module.<module>` for the lines that run when a file is imported."""
    modules: dict[str, _Module] = {}
    for f, name, shown in _files(paths):
        modules[name] = _Module(f, name, shown)
    if not modules:
        raise MockError(f"no Python files in {', '.join(map(str, paths))}")
    out: dict[str, Function] = {}
    for m in modules.values():
        for node in m.tree.body:
            if isinstance(node, ast.ClassDef):
                bases = [m.dotted(b) for b in node.bases]
                m.classes[node.name] = [b if "." in b else f"{m.name}.{b}" for b in bases if b]
                for n in node.body:
                    if isinstance(n, DEFS):
                        m.methods.setdefault(n.name, []).append(node.name)
    for _ in range(3):  # what a name holds can come from another file, and that from a third one
        out = {}
        for m in modules.values():
            _read_module(m, modules, out)
    return out


def _read_module(m: _Module, every: dict[str, _Module], out: dict[str, Function]) -> None:
    top = Function(f"{m.name}.<module>", m.name, m.shown, 1, 0, [])
    reader = _Reader(m, top, "", every)
    loose = [n for n in m.tree.body if not isinstance(n, (*DEFS, ast.ClassDef)) and not _is_main(n)]
    reader.read(loose)
    top.lines = sum((n.end_lineno or n.lineno) - n.lineno + 1 for n in loose)
    m.kinds.update({k: v for k, v in reader.local.items() if v})
    m.texts.update({k: v for k, v in reader.texts.items() if v})
    out[top.name] = top
    for name, bases in m.classes.items():  # making an object runs `__init__`, its own or an inherited one
        line = next(n.lineno for n in m.tree.body if isinstance(n, ast.ClassDef) and n.name == name)
        out[f"{m.name}.{name}"] = Function(f"{m.name}.{name}", m.name, m.shown, line, 0, [], calls=set(bases))
    defs: list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]] = []
    for node in m.tree.body:
        if isinstance(node, DEFS):
            defs.append(("", node))
        elif isinstance(node, ast.ClassDef):
            methods = [n for n in node.body if isinstance(n, DEFS)]
            defs += [(node.name, n) for n in sorted(methods, key=lambda n: n.name != "__init__")]
    for owner, node in defs:
        name = f"{owner}.{node.name}" if owner else node.name
        a = node.args
        args = [x.arg for x in (*a.posonlyargs, *a.args, *a.kwonlyargs) if x.arg not in ("self", "cls")]
        f = Function(f"{m.name}.{name}", m.name, m.shown, node.lineno, (node.end_lineno or 0) - node.lineno + 1, args)
        f.called_by_framework = args[:2] == ["event", "context"] or any(
            isinstance(d, ast.Call) and m.dotted(d.func).split(".")[0] not in ("functools", "contextlib")
            for d in node.decorator_list
        )
        if any(m.dotted(d.func if isinstance(d, ast.Call) else d) in REMEMBER for d in node.decorator_list):
            f.finds.append(Find("global", f"@cache on {node.name}", m.where(node)))
        reader = _Reader(m, f, owner, every)
        reader.read(node.body)
        made = [reader.kind(n.value) for n in ast.walk(node) if isinstance(n, ast.Return) and n.value]
        if made and made[0]:
            m.kinds[f"{name}()"] = made[0]
        if owner and node.name == "__init__":
            f.name = f"{m.name}.{owner}"
            f.calls |= out[f.name].calls
            out[f.name] = f
        else:
            out[f.name] = f


REMEMBER = ("functools.cache", "functools.lru_cache")


def _reach(name: str, functions: dict[str, Function], seen: dict[str, None]) -> dict[str, None]:
    """The function and all it calls, itself first."""
    if name in functions and name not in seen:
        seen[name] = None
        for other in sorted(functions[name].calls):
            _reach(other, functions, seen)
        owner = name.rpartition(".")[0]
        if owner in functions and owner not in seen:  # a method needs its object
            _reach(owner, functions, seen)
    return seen


@dataclass
class Place:
    """A function and what a test there needs: its own finds and those of all it calls."""

    f: Function
    finds: list[Find]
    env: list[str]
    at_import: list[Find]  # what the files it is in do when they are loaded
    branches: int  # its own and those of all it calls

    @property
    def outside(self) -> list[Find]:
        return [x for x in self.finds if x.kind in OUTSIDE]


def places(functions: dict[str, Function]) -> tuple[list[Place], list[Place], list[Place]]:
    """(start here, rules without calls, mixed: rules between calls). Each list has the most rewarding one first."""
    all_places = {}
    for name in functions:
        seen = _reach(name, functions, {})
        finds = list(dict.fromkeys(x for n in seen for x in functions[n].finds))
        env = list(dict.fromkeys(e for n in seen for e in functions[n].env))
        tops = [f"{m}.<module>" for m in dict.fromkeys(functions[n].module for n in seen)]
        loaded = [] if name in tops else [x for t in tops for x in functions[t].finds]
        env += [x.what for x in loaded if x.kind == "env" and x.what not in env]
        all_places[name] = Place(functions[name], finds, env, loaded, sum(functions[n].branches for n in seen))
    called = {c for n, f in functions.items() for c in f.calls if c != n}
    objects = {n.rpartition(".")[0] for n in functions} - {f.module for f in functions.values()}
    start, rules, mixed = [], [], []
    for name, p in all_places.items():
        top = name.endswith(".<module>")
        entry = p.f.called_by_framework or name not in called
        if top and not (p.f.branches or any(x.kind in ("web", "mysql", "other", "aws") for x in p.f.finds)):
            continue
        if name in objects or not p.f.lines:
            continue
        if entry and p.outside:
            start.append(p)
        unsure = any(x.kind == "made" for x in p.finds)
        if not p.outside and not unsure and not top and p.f.branches and p.f.returns:
            rules.append(p)
        elif p.outside and p.f.branches >= 4 and not top:
            mixed.append(p)
    start.sort(key=lambda p: (-p.branches - len(p.outside), p.f.name))
    for group in (rules, mixed):
        group.sort(key=lambda p: (-p.f.branches, p.f.name))
    return start, rules, mixed


def _starter(p: Place, about: list[Find]) -> list[str]:
    """A first test. It says nothing about right or wrong: it holds on to what the code does today."""
    short = p.f.name.removeprefix(p.f.module + ".")
    name = re.sub(r"\W+", "_", short.replace("<module>", p.f.module)).strip("_").lower()
    marker = [f'"mocks/{name}.json"']
    hosts = list(dict.fromkeys(x.what for x in about if x.kind == "address"))
    if hosts:
        marker.append(f"hosts={hosts!r}".replace("'", '"'))
    if p.env:
        marker.append("env={" + ", ".join(f'"{e}": "..."' for e in p.env) + "}")
    lines = [f"@pytest.mark.mockkit({', '.join(marker)})", f"def test_{name}_as_it_is():"]
    if short == "<module>":
        return ["import runpy", "import pytest", *lines, f'    runpy.run_path("{p.f.file}", run_name="__main__")']
    owner, _, method = short.rpartition(".")
    call = f"{owner}(...).{method}" if owner else method
    args = ", ".join("..." if a != "context" else "None" for a in p.f.args)
    first = f"    from {p.f.module} import {owner or method}"
    return ["import pytest", *lines, first, f'    assert {call}({args}) == "what it answers today"']


def report(paths: list[Path], most: int = 5) -> str:
    functions = read(paths)
    start, rules, mixed = places(functions)
    out: list[str] = []

    def heading(p: Place) -> str:
        n, b = p.f.lines, p.f.branches
        inside = f", {p.branches} with what it calls" if p.branches > b else ""
        return f"\n  {p.f.name}  ({p.f.file}:{p.f.line}, {n} line{'s' * (n != 1)}, {b} branch{'es' * (b != 1)}{inside})"

    def near(p: Place, where: str) -> str:
        file, _, line = where.rpartition(":")
        return f"line {line}" if file == p.f.file else f"{file}:{line}"

    out.append("1. START HERE: nobody in these files calls them, so what they do is what users see")
    for p in start[:most]:
        out.append(heading(p))
        for kind, label in (("aws", "mock"), ("web", "mock"), ("mysql", "mock"), ("other", "replace")):
            found: dict[str, list[str]] = {}
            for x in p.finds:
                if x.kind == kind:
                    found.setdefault(x.what, []).append(near(p, x.where))
            out += [f"    {label:8}{what}  ({', '.join(where)})" for what, where in found.items()]
        for kind, why in FIX.items():
            seen = list(dict.fromkeys(f"{x.what} ({near(p, x.where)})" for x in p.finds if x.kind == kind))
            if kind.startswith("import"):
                wanted = ("env",) if kind == "import env" else OUTSIDE
                seen = [f"{x.what} ({near(p, x.where)})" for x in p.at_import if x.kind in wanted]
            if seen and not (kind == "made" and any(x.kind == "aws" for x in p.finds)):
                more = f" and {len(seen) - 3} more" if len(seen) > 3 else ""
                out += [f"    in the way: {'; '.join(seen[:3])}{more}", f"        {why}"]
        if p is start[0]:
            out += ["    a first test, then `pytest --mockkit-fill` writes the stubs:"]
            out += [f"        {line}" for line in _starter(p, p.finds)]
    if not start:
        out.append("\n  nothing here calls AWS, a web address or a database")
    if rules:
        out.append("\n2. NO MOCKS NEEDED: rules that call nothing. Test every branch here, it is cheap")
        for p in rules[:most]:
            way = sorted({x.what for x in p.finds if x.kind in ("clock", "chance", "global", "file")})
            out.append(heading(p) + (f"  uses {', '.join(way)}" if way else ""))
    if mixed:
        out.append(
            "\n3. CUT LATER: rules between calls. First the tests of 1, then move the rules out, then test them as in 2"
        )
        for p in mixed[:most]:
            out.append(f"{heading(p)}  {len(p.outside)} call{'s' * (len(p.outside) != 1)}")
    left = [max(0, len(g) - most) for g in (start, rules, mixed)]
    if any(left):
        out.append(f"\n{sum(left)} more not shown: --all")
    out.append("\nThis is read from the source, not run: calls through getattr, a registry or a library are not seen.")
    return "\n".join(out)
