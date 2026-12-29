"""mockkit: JSON files in, AWS and HTTP responses out."""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import waits
from .access import rules
from .age import doubts
from .aws import AwsMock, service_model, typed_value, write_recording
from .calllog import Call, CallLog, parse_target
from .hosts import Redirect
from .hosts import check as check_hosts
from .http import HttpMock, SigV4Credentials
from .jsonnet import HOW, is_jsonnet, takes_values
from .mysql import MysqlMock
from .races import Meeting, together
from .replace import Replacement
from .scene import KEYS as SCENE_KEYS
from .scene import Scene
from .spec import MockError, Reading, check_operators, load, never_used, peek, prepare_doc, put_first, with_checks
from .tlsutil import TlsMaterial
from .weather import Weather

__all__ = ["Kit", "AwsMock", "HttpMock", "MockError", "Call", "load"]


class Kit:
    """AWS stubs + HTTP server from one or more mock files. On exit: unused stubs and unmatched calls fail."""

    def __init__(
        self,
        *files: str | Path,
        base: str | Path = ".",
        record: bool = False,
        strict: bool = True,
        moto: tuple[str, ...] | list[str] = (),
        simulators: tuple[str, ...] | list[str] = (),
        settle: float = 1.0,
        fill: bool = False,
        env: dict[str, str] | None = None,
        apply_env: bool = True,
        aws: bool = True,
        tls: bool = False,
        limits: bool | str | None = None,
        require_sigv4: str | None = None,
        sigv4_credentials: SigV4Credentials | None = None,
        opensearch: dict | None = None,
        complete_answers: bool = False,
        strict_age: bool | int = False,
        deny: list[dict] | None = None,
        policy: dict | str | Path | None = None,
        weather: str | list[str] | Weather | None = None,
        seed: int | None = None,
        values: dict[str, Any] | None = None,
        hosts: list[str] | tuple[str, ...] = (),
        leave: list[str] | tuple[str, ...] = (),
        sleep: str = "real",
    ):
        if not aws and (record or moto):
            raise MockError("aws=False leaves AWS calls to another tool; it cannot record or start moto")
        if record and moto:
            raise MockError("record mode writes real answers; do not combine it with moto")
        if isinstance(moto, str):
            raise MockError(f"moto takes a list of services, e.g. moto=[{moto!r}]")
        self.base, self.record, self.strict = Path(base), record, strict
        self.aws_on = aws  # False: AWS calls are left to another tool (a simulator, moto, LocalStack)
        self.fill = fill  # --mockkit-fill: a missing mock file is fine, write_suggestions() creates it
        self.strict_age = strict_age  # an old recording is an error; a number is the limit in days
        self._age_notes: list[str] = []
        self._commit_notes: list[str] = []
        self.where = ""  # the test, for the notes that are about it and not about a file
        self.expects_error = False  # a case with `raises`: a write given up by closing the connection is no doubt
        self.settle = float(settle)  # seconds the end check waits for late calls while a stub is unused
        self._thread = 0  # id of the thread that entered the Kit (the test's thread)
        self._busy_left = 0  # AWS calls still being answered when the mocks stopped
        self._gave_up = False  # a drain already timed out
        self.moto, self._moto = tuple(moto), None
        if isinstance(simulators, str) or {*simulators} & {*moto}:
            raise MockError(
                f"simulators={simulators!r} takes a list of services, none of them in moto={list(moto)}: "
                "one of the two holds a service's state"
            )
        if simulators and (record or not aws):
            raise MockError("simulators answer AWS calls here; they do not go with record mode or aws=False")
        self.simulators = tuple(simulators)
        if isinstance(leave, str):
            raise MockError(f"leave takes a list of services, e.g. leave=[{leave!r}]")
        for service in leave:
            service_model(service)  # a misspelled name would leave nothing, without a word
        self.leave = frozenset(leave)
        self._not_left(*self.moto, *self.simulators)
        self._hosts = check_hosts(hosts)  # addresses in the code that lead to the HTTP server
        self._redirect: Redirect | None = None
        https = tls or any(scheme == "https" for scheme, _ in self._hosts.values())
        self._stoppers: list[Callable[[], None]] = []  # run before moto stops
        self.aws = AwsMock(record=record, limits=limits, complete_answers=complete_answers)
        # what AWS is allowed to do to the code: "rough", or effects by name (see weather.py)
        self.weather = self.aws.weather = weather if isinstance(weather, Weather) else Weather(weather, seed)
        self.clock = self.aws.clock  # one clock: event times, S3 sequencers, SQS delays (see clock.py)
        self.aws.moto, self.aws.leave = self.moto, self.leave
        self.http = HttpMock(
            tls=https, require_sigv4=require_sigv4, sigv4_credentials=sigv4_credentials, opensearch=opensearch
        )
        self.http.clock = self.clock  # signature dates and search contexts follow it once the test moved it
        self.mysql = MysqlMock(tls=tls, clock=self.clock)
        self._twins: list[tuple[dict, dict]] = []  # (mysql stub, its rds-data twin)
        self.mysql_wanted = False  # a file has `mysql` stubs or `mysql_server`: the server starts with the test
        self._tls_on = https
        self._tls: TlsMaterial | None = None
        self.memory = self.http.memory = self.aws.memory  # one memory for AWS and HTTP stubs
        self.log = self.aws.log = self.http.log = self.mysql.log = CallLog()  # one numbered list of AWS and HTTP calls
        self.files: list[Path] = []
        self.to_copy = ""  # --mockkit-fill: the new stubs of a Jsonnet file, which is not written to
        self._values: dict[Path, dict[str, Any] | None] = {}  # what filled in the arguments of a Jsonnet file
        self.scene = Scene()  # env / resources / expect from the mock files
        self._env, self._apply_env = dict(env or {}), apply_env  # the pytest plugin sets env through monkeypatch
        self._env_before: dict[str, str | None] = {}
        # what the test looked at, for the check of weak tests (see weak.py)
        self.looked_at: set[int] = set()  # numbers of the calls that `verify` returned
        self.looked_at_all = False  # the test read `calls`, or functions received the messages it sent
        self.counted = False  # `verify` or `in_order` was used
        self.replaced: list[Replacement] = []  # Python functions, newest last (see replace.py)
        self._sleep = waits.mode(sleep, "sleep=")
        self.waits: list[float] = []  # seconds the code would have slept, with sleep="skip"
        self._entered = self._settled = False
        self._file_limits = False  # a file set `limits`: the first one (the test's own) wins over later files
        self.meetings: list[Meeting] = []
        self._read: set[Path] = set()  # mock files read so far: one that two files include counts once
        self.aws.meetings = self.http.meetings = self.meetings
        self._add_access({"deny": deny, "policy": policy}, "Kit", self.base)
        self.load_files(files, values)

    def _not_left(self, *services: str) -> None:
        for service in services:
            if service in self.leave:
                raise MockError(
                    f"{service} is left to another tool (leave=, mockkit_leave), and moto or a simulator is to hold "
                    f"its state here: one of the two"
                )

    def _add_access(self, doc: dict, name: str, folder: Path) -> None:
        """The rules of `deny` and `policy`; those of every file and of the Kit count together."""
        new = rules(doc, name, folder)
        if (new.deny or new.policy is not None) and not self.aws_on:
            raise MockError(f"{name}: `deny` and `policy` refuse AWS calls, and AWS stubs are off for this test")
        self.aws.access.add(new)

    def deny(self, action: str, resource: str = "*", *, lenient: bool = False) -> None:
        """The code may not do this: `kit.deny("dynamodb:PutItem", "arn:aws:dynamodb:*:*:table/orders")`. Such a call
        gets the service's access-denied error, before any stub or moto. `*` and `?` work as in IAM. A rule no call hits
        fails the test at the end, like an unused stub, unless `lenient`."""
        rule = {"action": action, "resource": resource, "lenient": lenient}
        self._add_access({"deny": [rule]}, "kit.deny", self.base)

    def as_role(self, policy: Any = None, name: str = "role") -> AbstractContextManager[None]:
        """`with kit.as_role():` puts calls the test makes itself under `deny` and `policy`. Without it those written in
        the test file or a conftest.py, and those of a Given or a Then, are the test's own and are not refused.
        `kit.as_role(policy, "worker")` is a role of its own, instead of the `policy` of the test."""
        access = self.aws.access
        return access.as_role(access.role(name, policy, self.base) if policy is not None else None)

    def unused_permissions(self) -> list[str]:
        """What the policies allow and no call of this test needed, one line for each action. Run the whole work of a
        function under its policy, then `assert kit.unused_permissions() == []`: the role has nothing to spare."""
        return self.aws.access.unused_permissions()

    def together(self, *calls: Any, timeout: float = 30.0) -> list[Any]:
        """Run callers at the same moment, each in its own thread, and return their values in order:
        `kit.together(10, fn)` calls `fn(0)` to `fn(9)`; `kit.together(ship, read)` calls each once. The first error is
        raised when all have ended. Threads stand for Lambdas: they share this process, so its globals and its
        environment too. `meet` makes their calls overlap at a point you choose."""
        return together(calls, timeout, self.aws.access.lend())

    def meet(
        self, target: str, count: int = 2, *, match: Any = None, plain: bool = False, timeout: float = 5.0
    ) -> None:
        """The next `count` calls to `target` ("dynamodb.GetItem", "POST /v1/labels") wait for each other, each with its
        answer ready, then all go on: every caller has read before one of them writes. Later calls do not wait. The test
        fails when fewer come. `match` and `plain` are those of `verify`."""
        if count < 2:
            raise ValueError(f"meet needs two calls or more, not {count}")
        select, label, _, _, _ = self._selector(target, None, match, plain)
        self.meetings.append(Meeting(label, select, count, timeout))

    def items(self, table: str) -> list[dict]:
        """The items a table in moto holds now, as plain JSON. Like `objects` and `messages` this is no call of the
        test: it is not counted, needs no permission and meets no weather."""
        self._needs_moto("dynamodb")
        return self.scene.table_items(table)

    def objects(self, bucket: str) -> dict[str, Any]:
        """What a bucket in moto holds now: key -> content, a JSON object or list read, other text as text, else
        bytes."""
        self._needs_moto("s3")
        return self.scene.bucket_objects(bucket)

    def messages(self, queue: str) -> list[Any]:
        """The bodies of the messages a queue in moto holds now, the oldest first, a JSON object or list read. Nothing
        is taken out."""
        self._needs_moto("sqs")
        return self.scene.queue_messages(queue)

    def load_files(self, files: Iterable[str | Path], values: dict[str, Any] | None = None) -> None:
        """Add mock files; `values` go to those that are a function, and one of them must be."""
        files, given = list(files), {}
        if values:
            for f in files:
                p = self.base / f
                try:
                    if not is_jsonnet(p) or (p.exists() and not takes_values(p)):
                        continue
                except ValueError:  # a mistake in the file: loading it says which
                    pass
                given[f] = values
            if not given:
                raise MockError(f"values= {sorted(values)}: no mock file takes them; {HOW}")
        for f in files:
            self.load(f, given.get(f))

    def load(self, file: str | Path, values: dict[str, Any] | None = None) -> dict:
        """Add a mock file. `values` are the arguments of a Jsonnet file that is a function."""
        p = self.base / file
        if self.record and is_jsonnet(p):
            raise MockError(
                f"{p.name}: a recording is JSON; record into a .json file and `import` it in the Jsonnet file"
            )
        new = (self.fill or self.record) and not self.files and not p.exists()
        if new:  # a new test: its first file is written at the end
            self.files.append(p)
            return {}
        # --mockkit-fill: a stub still holding `$todo` cannot answer yet, so it is left out instead of failing the test.
        # Another test that shares the file (pytest-xdist) may have just added it
        doc = load(p, Reading(self._read, skip_todo=self.fill), values)
        self._values[p] = values
        self._read.add(p.resolve())
        if self.record and "_recordings" in doc:
            raise MockError(f"{p.name}: a file with `include` cannot be recorded into: record a file of its own first")
        self.files.append(p)
        recordings = doc.pop("_recordings", [])
        own = [e for e in doc.get("aws", []) if e["_src"].startswith(f"{p.name}#")]
        for path, header in [*recordings, *([(p, doc.get("recorded"))] if own else [])]:
            self._check_age(header, path)
        return self._add(doc, p.parent, p.name)

    def _check_age(self, header: dict | None, p: Path) -> None:
        """A recording whose botocore is far from the installed one is noted, and refused with `strict_age`."""
        if self.record:  # recording now: the old answers are replaced
            return
        name = f"{p.parent.name}/{p.name}"
        if header is None:
            if self.strict_age is not False:
                self._age_notes.append(f"{name}: age unknown: no recording header (hand-written, or from before 0.11)")
            return
        days = None if isinstance(self.strict_age, bool) else self.strict_age
        why = doubts(header, days)
        if why:
            text = f"{name}: {'; '.join(why)}. Record it again (--mockkit-record)"
            if self.strict_age is not False:
                raise MockError(f"{text}, or run without --mockkit-strict-age")
            self._age_notes.append(text)

    def load_doc(self, doc: dict, name: str = "inline") -> dict:
        """Add a mock document built in Python (same format and checks as a file)."""
        import copy

        ready = prepare_doc(copy.deepcopy(doc), name, self.base, Reading(self._read))
        for path, header in ready.pop("_recordings", []):
            self._check_age(header, path)
        return self._add(ready, self.base, name)

    def _add(self, doc: dict, folder: Path, name: str = "mock document") -> dict:
        names = [e["name"] for e in self.aws.entries + self.http.entries + self.mysql.entries if "name" in e]
        for e in doc.get("aws", []) + doc.get("http", []) + doc.get("mysql", []):
            if isinstance(e, dict) and "name" in e:
                if e["name"] in names:
                    raise MockError(f"two stubs are named {e['name']!r}; names must be unique in a test")
                names.append(e["name"])
        http_settings = ("_set_by", "sigv4_credentials", "require_sigv4", "serverless", "store")
        before = {k: getattr(self.http, k) for k in http_settings}
        n_aws, n_http, n_mysql = len(self.aws.entries), len(self.http.entries), len(self.mysql.entries)
        if self._entered and any(k in doc for k in SCENE_KEYS):
            raise MockError(
                f"{name}: `env`, `resources` and `expect` set a test up before it starts; put them in a file the "
                f"marker names (or the test's own file), not one loaded while the test runs"
            )
        try:
            self._add_checked(doc, folder)
            self.http.configure(doc, name)
            self.scene.add(doc, name, folder)  # last: it only changes the scene when everything in it is valid
            self._add_access(doc, name, folder)  # checked when the document was prepared
            if "limits" in doc and not self._file_limits:
                self.aws.limits, self._file_limits = doc["limits"], True
            if "weather" in doc:
                self.weather.choose(doc["weather"], name)
            return doc
        except BaseException:  # a file that fails to load leaves nothing behind
            del self.aws.entries[n_aws:]
            del self.http.entries[n_http:]
            del self.mysql.entries[n_mysql:]
            for key, value in before.items():
                setattr(self.http, key, value)
            raise

    def _add_checked(self, doc: dict, folder: Path) -> dict:
        if doc.get("aws") and not self.aws_on:
            raise MockError(
                "AWS stubs are off for this test (aws=False / mockkit_aws = false): another tool answers AWS calls; "
                "remove the `aws` stubs or turn AWS stubs on"
            )
        self.aws.add(doc.get("aws", []))
        self.http.add(doc.get("http", []))
        if doc.get("mysql") or "mysql_server" in doc:
            if self.mysql.connections and "mysql_server" in doc:
                raise MockError("`mysql_server` changes who may log in; load it before the code connects")
            self.mysql.configure(**doc.get("mysql_server", {}))
            added = len(self.mysql.entries)
            self.mysql.add(doc.get("mysql", []))
            self._data_api_twins(self.mysql.entries[added:])
            self.mysql_wanted = True
        if _wants_mysql(doc.get("aws", [])):
            self.mysql_wanted = True
        if any(e.get("_openapi") for e in doc.get("http", [])) or doc.get("openapi"):
            from . import openapi

            stubs = self.http.entries[len(self.http.entries) - len(doc["http"]) :] if "http" in doc else []
            for spec, at in openapi.contracts(doc, folder):
                problems = openapi.check(spec, [doc["http"][i] for i in at])
                if problems:
                    raise MockError("mock file breaks its contract:\n" + "\n".join(problems))
                for i in at:
                    stubs[i]["_spec"] = spec  # requests answered by these stubs are checked against the contract too
        return doc

    @property
    def url(self) -> str:
        return self.http.url

    def _data_api_twins(self, entries: list[dict]) -> None:
        """A `mysql` stub with `data_api: true` also answers the RDS Data API (`rds-data` ExecuteStatement)."""
        from .rds import data_api_twin

        wanted = [e for e in entries if e.get("data_api")]
        if wanted and not self.aws_on:
            raise MockError("`data_api` answers `rds-data` calls, and AWS stubs are off for this test")
        for e in wanted:
            self.aws.add([data_api_twin(e)])
            self._twins.append((e, self.aws.entries[-1]))

    def _mysql_unused(self) -> list[str]:
        """MySQL stubs nobody used: one that the Data API answered counts as used."""
        with self.mysql._lock:
            return [e["_src"] for e in self.mysql.entries if self._never_used(e)]

    def _never_used(self, e: dict) -> bool:
        """A stub that should have been used: not a `lenient` one, nor a MySQL one whose twin the Data API used."""
        by_data_api = any(mysql is e and twin["_used"] > 0 for mysql, twin in self._twins)
        return never_used(e) and not by_data_api

    def _fill_aws_endpoints(self) -> None:
        """`{mysql_host}` / `{mysql_port}` (and `{mysql_reader_...}`) inside an AWS stub's response: the endpoint a
        DescribeDBInstances shows."""
        values = self.mysql.places()

        def fill(v: Any) -> Any:
            if isinstance(v, dict):
                return {k: fill(x) for k, x in v.items()}
            if isinstance(v, list):
                return [fill(x) for x in v]
            if isinstance(v, str) and v in values:
                return values[v]()  # the whole value: a port stays a number
            for key in values if isinstance(v, str) and "{mysql_" in v else ():  # inside a secret's JSON text
                port = key.endswith("_port}")
                v = v.replace(f'"{key}"', str(values[key]()) if port else f'"{key}"')
                v = v.replace(key, str(values[key]())) if key in v else v
            return v

        for e in self.aws.entries:
            for part in ("response", "_versions"):
                if part in e and _wants_mysql(e[part]):
                    e[part] = fill(e[part])

    @property
    def tls(self) -> bool:
        """True when the test serves HTTPS and MySQL TLS (`tls=True`); `ca_cert` is then the CA to trust."""
        return bool(self._tls_on)

    def _mysql_value(self, key: str) -> str:
        """The address behind a MySQL placeholder (the server is started if it was not)."""
        return str(self.mysql.places()[key]())

    def _ca(self) -> str:
        """The CA file of a `tls=True` test (shared by the HTTP and MySQL servers)."""
        if self._tls is not None and self._tls.ca_file:
            return self._tls.ca_file
        return self.http.ca_cert

    @property
    def ca_cert(self) -> str:
        return self._ca()

    def __enter__(self) -> Kit:
        if self.record and len(self.files) > 1:
            raise MockError("record mode writes one file; load exactly one mock file per recorded test")
        import threading

        self._thread = threading.get_ident()
        self._settled = False  # a Kit entered again starts, checks and waits again
        self.scene.reset()
        need = tuple(s for s in self.scene.services() if s not in self.simulators)
        if need and self.record:
            raise MockError("record mode writes real answers; a mock file with `resources` (moto) cannot be recorded")
        self._not_left(*need)
        if need:  # the file names its resources, so it names the moto services too
            self.moto = tuple(sorted({*self.moto, *need}))
            self.aws.moto = self.moto
        started = False
        try:
            # values that need nothing from the start (a region, a table name) first: the resources are made
            # with them, in the region the test will use
            self._set_env(self.environment(self._env, "before"))
            if self.moto:
                from . import moto_backend

                self._moto = moto_backend.start(self.moto, self.clock)
            if self.simulators:
                from .simulators import start

                self.aws.simulators = start(self.simulators, self.clock)
            if self.aws_on:
                self.aws.__enter__()
                started = True
            if self._tls_on:  # one CA for every server: the client trusts one file
                self._tls = TlsMaterial(*self._hosts)
                self.http._material = self.mysql._material = self._tls
            web = any(scheme != "mysql" for scheme, _ in self._hosts.values())
            if self.http.entries or web:
                self.http.start()
            mysql = any(scheme == "mysql" for scheme, _ in self._hosts.values())
            if self.mysql_wanted or mysql:
                self.mysql.start()
                self._fill_aws_endpoints()
            if self._hosts:
                ports = {"mysql": self.mysql.port} if mysql else {}
                if web:
                    port = urlsplit(self.http.url).port or 0  # reading it says that the code needs no `{url}`
                    ports |= {"http": port, "https": port}
                self._redirect = Redirect(self._hosts, ports, self._tls.ca_file if self._tls else None)
            self.scene.create(self)
            self._set_env(self.environment(self._env, "after"))
        except BaseException:
            try:
                self._stop_servers()
            finally:
                try:
                    if started:
                        self.aws.__exit__(None, None, None)
                finally:
                    try:
                        self._stop_moto()
                    finally:
                        self._restore_env()
            raise
        if self._sleep == "skip":
            waits.start(self)
        self._entered = True
        return self

    def _set_env(self, values: dict[str, str]) -> None:
        if not self._apply_env:
            return
        import os

        for k, v in values.items():
            self._env_before.setdefault(k, os.environ.get(k))
            os.environ[k] = v

    def environment(self, extra: dict[str, str] | None = None, part: str | None = None) -> dict[str, str]:
        """The environment variables of this test: `env` from the mock files, then `extra` (the marker's `env=`,
        which wins). `{url}` is the HTTP server, `{ca}` the CA file of a `tls=True` test, `{mysql_host}` /
        `{mysql_port}` / `{mysql_url}` the MySQL server (`{mysql_reader_host}` / ... its reader endpoint),
        `{queue.NAME}` a declared queue's URL, `{topic.NAME}` a topic's
        ARN; other braces are kept as they are. `part="before"` gives the values that need nothing from the
        start (set before the resources are made), `part="after"` the others."""
        from .scene import PLACE

        out = {}
        for k, v in {**self.scene.env, **(extra or {})}.items():
            late = any(k in v for k in ("{url}", "{ca}", *self.mysql.places())) or PLACE.search(v) is not None
            if part is not None and late != (part == "after"):
                continue
            if late:
                v = self.scene.expand(k, v)
                v = v.replace("{url}", self.url) if "{url}" in v else v
                v = v.replace("{ca}", self._ca()) if "{ca}" in v else v
                for key in self.mysql.places():
                    if key in v:
                        v = v.replace(key, self._mysql_value(key))
            out[k] = v
        return out

    def _restore_env(self) -> None:
        import os

        for k, old in self._env_before.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old
        self._env_before = {}

    def check_expect(self) -> None:
        """Run the mock file's `expect` checks now (the pytest plugin calls this when the test body has passed, so
        a broken expectation is a test failure). Waits for late calls first, as the end of a test does."""
        if not self.scene.has_expect or self.scene.checked or self.record:
            return
        self._wait_for_unused()
        self._settled = True
        problems = self._expect_problems()
        if problems:
            raise MockError("\n".join(problems))

    def _expect_problems(self) -> list[str]:
        """The `expect` checks. While one does not hold yet, a call from another thread may still be on its way
        (an audit message sent after the function returned): look again after each new call, for up to `settle`
        seconds. A test whose expectations hold does not wait."""
        import time

        end = time.monotonic() + self.settle
        while True:
            seen = self.log.rev
            self.drain()
            problems = self.scene.problems(self)
            left = end - time.monotonic()
            if not problems:
                return problems
            if left <= 0:  # an error in another thread is often why a check does not hold: show it with it
                return problems + self._thread_errors()
            self.log.wait_for_more(seen, left)

    def _stop_servers(self) -> None:
        if self._redirect is not None:
            self._redirect.stop()
            self._redirect = None
        try:
            self.http.stop()
        finally:
            try:
                self.mysql.stop()
            finally:
                if self._tls is not None:
                    self._tls.close()
                    self.http._material = self.mysql._material = self._tls = None

    def __exit__(self, exc_type: Any, *rest: Any) -> None:
        expected: list[str] = []
        try:
            # with the mocks still on: a late call from a thread must not reach AWS; a failed test only waits
            # for an answer still running, not for unused stubs
            if not self._settled:
                self._wait_for_unused(failed=exc_type is not None)
            waits.stop(self)
            if exc_type is None and not self.record and self.scene.has_expect and not self.scene.checked:
                expected = self._expect_problems()  # `with Kit(...)` without the plugin
        finally:
            try:
                try:
                    self._stop_servers()  # first: a request still being handled ends while AWS is still mocked
                finally:
                    self._busy_left = self.drain()  # then a call it let a thread start, before the AWS mocks stop
            finally:
                try:
                    if self.aws_on:
                        self.aws.__exit__(exc_type, *rest)
                finally:
                    waits.stop(self)
                    for r in reversed(self.replaced):  # of two for one function, the older one kept the real one
                        r.stop()
                    try:
                        self._stop_moto()
                    finally:
                        self._restore_env()
                        self._entered = False
        if exc_type is None:  # a failing test keeps its own error
            self.http.raise_handler_errors()
            self.mysql.raise_handler_errors()
            if self._busy_left:
                stuck = (
                    f"{self._busy_left} AWS call(s) in another thread were still being answered after "
                    f"{max(self.settle, 1.0):g} s; wait for your threads before the test ends"
                )
                raise MockError("\n".join([stuck, *self._thread_errors()]))
        if self.record:
            problems = self._thread_errors() if exc_type is None else []
            if problems:  # another thread failed: the recording would be incomplete
                raise MockError("\n".join(problems))
            # a failed run must not overwrite a committed file; a test that called nothing gets no new file
            if self.files and exc_type is None and (self.aws.recorded or self.files[0].exists()):
                self.files[0].parent.mkdir(parents=True, exist_ok=True)
                write_recording(self.files[0], self.aws.recorded, self.aws.regions)
            return
        if exc_type is None and expected:
            raise MockError("\n".join(expected))
        if exc_type is None and self.strict:
            if self.mysql.open_transactions == "note" and not self.expects_error:
                here = f"{self.where}: " if self.where else ""
                self._commit_notes = [here + text for text in self.mysql.missing_commits()]
            self._end_checks()
        elif exc_type is None:  # strict=False skips the end checks (as in 0.4), but not an error a thread hid
            problems = self._thread_errors()
            if problems:
                raise MockError("\n".join(problems))

    @property
    def moto_runs(self) -> bool:
        return self._moto is not None

    def on_stop(self, fn: Callable[[], None]) -> None:
        """`fn` runs when the kit ends, before moto stops."""
        self._stoppers.append(fn)

    def _stop_moto(self) -> None:
        while self._stoppers:
            self._stoppers.pop()()
        if self._moto is not None:
            self._moto.stop()
            self._moto = None

    def table(
        self,
        name: str,
        *items: dict,
        key: str = "pk",
        sort: str | None = None,
        region: str | None = None,
        stream: bool | str = False,
        gsi: dict[str, dict[str, str]] | None = None,
        lsi: dict[str, dict[str, str]] | None = None,
        ttl: str | None = None,
    ) -> Any:
        """With moto: create a DynamoDB table holding these items; returns the boto3 Table. `stream=True` turns its
        stream on for later writes (NEW_AND_OLD_IMAGES; or name another StreamViewType). Indexes, with all attributes:
        `gsi={"by-status": {"key": "status", "sort": "created"}}`, `lsi={"by-date": {"sort": "created"}}`. `ttl` names
        the attribute with the expiry time."""
        self._needs_moto("dynamodb")
        from . import moto_backend

        return moto_backend.table(name, items, key, sort, region, stream, gsi, lsi, ttl)

    def stream(self, name: str, *, shards: int = 1, region: str | None = None) -> str:
        """With moto: create a Kinesis data stream and return its name."""
        self._needs_moto("kinesis")
        from . import moto_backend

        return moto_backend.stream(name, shards, region)

    def invoke(
        self,
        handler: Callable[..., Any],
        event: dict,
        *,
        function_name: str | None = None,
        timeout: float = 3.0,
        policy: Any = None,
    ) -> Any:
        """Call a Lambda handler as AWS does: a copy of the event, a context object, AWS_LAMBDA_FUNCTION_NAME and
        AWS_REGION set. For an HTTP request (`sources.rest_api`, `http_api`, `function_url`, `alb`) the answer is
        checked against the format AWS documents and returned as a `sources.Response` (`.status`, `.headers`,
        `.json()`); for any other event the handler's own value is returned. An error of the handler is raised.
        `policy` is the IAM policy of this function's role, instead of the `policy` of the test."""
        from . import sources

        return sources.invoke(self, handler, event, function_name=function_name, timeout=timeout, policy=policy)

    def queue(
        self,
        name: str,
        region: str | None = None,
        *,
        visibility_timeout: int | None = None,
        delay_seconds: int | None = None,
        dead_letter: str | None = None,
        max_receive_count: int | None = None,
        content_based_deduplication: bool = False,
    ) -> str:
        """With moto: create an SQS queue and return its URL. `dead_letter` (a queue, made too if it is not there) and
        `max_receive_count` are its redrive policy; a poller of `story.on` that names none itself follows them."""
        self._needs_moto("sqs")
        from . import moto_backend

        return moto_backend.queue(
            name,
            region,
            visibility_timeout,
            delay_seconds,
            dead_letter,
            max_receive_count,
            content_based_deduplication,
        )

    def subscription(
        self,
        topic: str,
        to: str,
        *,
        filter_policy: dict | None = None,
        filter_scope: str = "attributes",
        raw: bool = False,
        region: str | None = None,
    ) -> str:
        """With moto: subscribe a queue ("pack") or a function ("lambda:mailer") to a topic; returns the subscription's
        ARN. `filter_scope` "attributes" or "body" says what the filter policy looks at; `raw` leaves out the SNS
        envelope."""
        self._needs_moto("sns")
        from . import moto_backend

        return moto_backend.subscription(topic, to, filter_policy, filter_scope, raw, region)

    def rule(
        self,
        name: str,
        pattern: dict,
        to: str | list[str],
        *,
        bus: str = "default",
        enabled: bool = True,
        region: str | None = None,
    ) -> str:
        """With moto: create an EventBridge rule that sends the events its pattern matches to queues ("audit") and
        functions ("lambda:react"); returns its name. A `bus` that is not there is made."""
        self._needs_moto("events")
        from . import moto_backend

        return moto_backend.rule(name, pattern, [to] if isinstance(to, str) else to, bus, enabled, region)

    def notification(
        self,
        bucket: str,
        to: str,
        *,
        events: list[str] | None = None,
        prefix: str = "",
        suffix: str = "",
        region: str | None = None,
    ) -> None:
        """With moto: the bucket tells a queue ("scan"), a topic ("sns:files") or a function ("lambda:scan") of its
        `events` (default: ["ObjectCreated:*"]) on keys with this prefix and suffix."""
        self._needs_moto("s3")
        from . import moto_backend

        moto_backend.notification(bucket, to, events or ["ObjectCreated:*"], prefix, suffix, region)

    def write_suggestions(self) -> tuple[int, int]:
        """--mockkit-fill: add a stub to start from for every call no stub answered to the first mock file.
        Stubs already in the file are never changed. Answers stay `$todo`, and a call with no answer gets a `$todo` on
        the stub itself, so the file refuses to load until the user has looked at each one.
        Returns (stubs added, `$todo` left in the file)."""
        from . import paste

        with self.aws._lock:
            new_aws = [dict(st) for st in self.aws.suggested]
        with self.http._lock:
            unmatched = list(self.http.unmatched)
        new_http = [paste.http_stub(r["method"], r["path"], r["query"], r["json"]) for r in unmatched]
        for st in new_aws:
            if "response" not in st:
                st["$todo"] = "check the request above, then delete this line"
        if not self.files:
            return 0, 0
        known = {paste.call_key(st) for st in self._other_stubs()}  # already in another file (maybe unfinished)
        new_aws = [st for st in new_aws if paste.call_key(st) not in known]
        new_http = [st for st in new_http if paste.call_key(st) not in known]
        if not (new_aws or new_http):  # nothing new; say how many $todo the file still holds
            p = self.files[0]
            return 0, self.todo_in(p)
        if is_jsonnet(self.files[0]):  # never rewritten: its functions and comments would be lost
            self.to_copy = json.dumps({k: v for k, v in (("aws", new_aws), ("http", new_http)) if v}, indent=2)
            return 0, self.todo_in(self.files[0])
        return paste.append_stubs(self.files[0], {"aws": new_aws, "http": new_http})

    def _url_hint(self) -> list[str]:
        """The most common first mistake: HTTP stubs that nothing could reach, because the code still calls the real
        API. Said only when nothing read mockkit.url (also through env={"X": "{url}"})."""
        if not self.http.unused() or self.http.url_read:
            return []
        return [
            "HTTP stubs were not used and nothing asked for mockkit's server address: if the code calls an HTTP API, "
            'point its base URL at mockkit.url, e.g. @pytest.mark.mockkit("mocks/x.json", env={"PAY_URL": "{url}"})'
        ]

    def todo_in(self, path: Path) -> int:
        """How many `$todo` a mock file of this test still holds."""
        from .paste import todo_left

        return todo_left(peek(path, self._values.get(path)))

    def _other_stubs(self) -> list[dict]:
        """Every stub in the test's other mock files, as written (unfinished ones too), and those of a Jsonnet file."""
        out: list[dict] = []
        for n, p in enumerate(self.files):
            if n > 0 or is_jsonnet(p):
                doc = peek(p, self._values.get(p))
                out += [st for section in ("aws", "http") for st in doc.get(section, []) if isinstance(st, dict)]
        return out

    def _paste(self, r: dict) -> str:
        known = any(
            e.get("method", "GET").upper() == r["method"] and e["_rx"].fullmatch(r["path"]) for e in self.http.entries
        )
        if known:
            return ""
        from . import paste

        return "\n" + paste.text("http", paste.http_stub(r["method"], r["path"], r["query"], r["json"]))

    def bucket(self, name: str, region: str | None = None) -> str:
        """With moto: create an S3 bucket and return its name."""
        self._needs_moto("s3")
        from . import moto_backend

        return moto_backend.bucket(name, region)

    def topic(self, name: str, region: str | None = None) -> str:
        """With moto: create an SNS topic and return its ARN."""
        self._needs_moto("sns")
        from . import moto_backend

        return moto_backend.topic(name, region)

    def _needs_moto(self, service: str) -> None:
        if service in self.aws.simulators:
            return
        if self._moto is None or service not in self.moto:
            raise MockError(f"this needs moto for {service}: @pytest.mark.mockkit(moto=[{service!r}])")

    def stub(
        self,
        target: str,
        match: Any = None,
        response: Any = None,
        *,
        error: str | dict | None = None,
        status: int | None = None,
        headers: dict[str, str] | None = None,
        times: int | None = None,
        lenient: bool = False,
        name: str | None = None,
        plain: bool = True,
    ) -> None:
        """One stub in one line, for a test that needs no file:
        `stub("dynamodb.GetItem", {"Key": {"pk": "a"}}, {"Item": {"qty": 12}})`,
        `stub("POST /v1/refunds", {"json": {"amount": 3000}}, {"id": "r-1"}, status=201)`.

        Checked like a stub in a mock file, and `match`, `times`, `lenient` and `name` mean the same. `error` is an AWS
        error code (or the whole `error` object), for HTTP a fault such as "connection_reset". An HTTP `response` is
        JSON, or a body when it is text, bytes or `{"$file": "a.pdf"}`. DynamoDB values are plain; `plain=False` takes
        the typed form ({"S": "a"})."""
        import sys

        caller = sys._getframe(1)
        where = f"{Path(caller.f_code.co_filename).name}:{caller.f_lineno}"
        kind, label, _ = parse_target(target)
        if response is not None and error is not None:
            raise MockError(f"{where}: stub {label}: give response or error, not both")
        given = {"match": match, "times": times, "name": name, "lenient": lenient or None}
        entry: dict[str, Any] = {k: v for k, v in given.items() if v is not None}
        if kind == "aws":
            if status is not None or headers is not None:
                raise MockError(
                    f"{where}: stub {label}: status= and headers= are for HTTP; use error= for an AWS error"
                )
            entry["service"], entry["operation"] = label.split(".")
            if error is not None:
                entry["error"] = {"code": error} if isinstance(error, str) else error
            else:
                entry["response"] = {} if response is None else response
            if entry["service"] in ("dynamodb", "dynamodbstreams") and plain:
                typed = typed_value(entry)
                if typed is not None:
                    raise MockError(
                        f"{where}: stub {label}: {typed!r} is a typed DynamoDB value; write plain values "
                        f'({{"pk": "a", "qty": 3}}), or pass plain=False'
                    )
                entry["plain"] = True
        else:
            entry["method"], entry["path"] = label.split(" ", 1)
            entry.update(_http_body(response))
            for key, value in (("status", status), ("headers", headers), ("fault", error)):
                if value is not None:
                    entry[key] = value
        doc = prepare_doc({kind: [entry]}, f"{where}: stub {label}", self.base)
        doc[kind][0]["_src"] = f"{where}: stub {label}" + (f" ({name})" if name else "")
        self._add(doc, self.base)
        mock = self.aws if kind == "aws" else self.http
        with mock._lock:  # before those of the files and before every `answer`: in Mockito the last stubbing wins
            put_first(mock.entries)

    def replace(
        self,
        target: str,
        *,
        returns: Any = None,
        raises: BaseException | type[BaseException] | None = None,
        runs: Callable[..., Any] | None = None,
        times: int | None = None,
        lenient: bool = False,
    ) -> Replacement:
        """A Python function gives way until the test ends: `replace("payment.charge", returns="ok")`,
        `raises=Declined`, or `runs=fn` with the same arguments; without one of them it returns None. For what
        mockkit cannot answer
        (mail, a printer) and for a crash in the middle: what the function itself does is no longer tested.

        A call that the real function would not take is a TypeError, a replacement nobody used fails the test (unless
        `lenient`), and `verify` and `in_order` know its calls by `target`. `times=1` answers one call, then the real
        function is back. The returned object has the real function as `.original`."""
        import sys

        caller = sys._getframe(1)
        src = f"{Path(caller.f_code.co_filename).name}:{caller.f_lineno}: replace {target}"
        if sum(x is not None for x in (returns, raises, runs)) > 1:
            raise MockError(f"{src}: give one of returns, raises and runs")
        if times is not None and (isinstance(times, bool) or not isinstance(times, int) or times < 1):
            raise MockError(f"{src}: times must be a whole number of calls, 1 or more; got {times!r}")
        new = Replacement(
            target, self.log, src, returns=returns, raises=raises, runs=runs, times=times, lenient=lenient
        )
        self.replaced.append(new)
        return new

    def answer(
        self,
        target: str,
        fn: Callable[[Any], Any],
        *,
        plain: bool = False,
        match: Any = None,
        times: int | None = None,
        lenient: bool = False,
        name: str | None = None,
    ) -> None:
        """Answer an AWS call with a function of its request (Mockito's thenAnswer): one function for many orders
        instead of one stub each. It gets a copy of the request (plain JSON with plain=True) and returns the
        response, which is checked against the botocore shape like a stub's. To answer with an AWS error, raise a
        botocore ClientError or BotoCoreError; any other error counts as a bug in the function and fails the test.
        `match`, `times`, `lenient` and
        `name` work as in a stub; stubs are tried in the order they were added. Keep it stateless: for reads that
        follow writes, use moto."""
        kind, label, _ = parse_target(target)
        if kind != "aws":
            raise MockError(f"{target!r}: answer takes an AWS target; for HTTP use a stub with template: true")
        service, op = label.split(".")
        entry: dict[str, Any] = {"service": service, "operation": op, "plain": plain, "response": {}}
        for key, value in (("match", match), ("times", times), ("name", name)):
            if value is not None:
                entry[key] = value
        if lenient:
            entry["lenient"] = True
        import copy

        doc = prepare_doc(copy.deepcopy({"aws": [entry]}), "answer", self.base)
        ready = doc["aws"][0]  # complete before any thread can see it
        ready["_answer"], ready["_label"] = fn, f"answer {name or label}"
        if name is None:
            ready["_src"] = f"answer {label}"
        self._add(doc, self.base)

    @property
    def calls(self) -> list[Call]:
        """Every AWS and HTTP call of this test, numbered in the order they happened."""
        self.looked_at_all = True
        return self.log.calls

    def verify(
        self,
        target: str | None = None,
        *,
        stub: str | None = None,
        times: int | None = None,
        at_least: int | None = None,
        at_most: int | None = None,
        match: Any = None,
        plain: bool = False,
        timeout: float | None = None,
        after: float | None = None,
    ) -> list[Call]:
        """Check how often a call happened (Mockito's verify) and return those calls, oldest first.

        `target` is "dynamodb.PutItem" or "POST /v1/refunds/{id}"; `stub` names the stub that answered. No count
        means exactly once; `times=0` means never. `match` uses the stub match language. `timeout` waits until
        the count is reached (for calls from other threads); `after` waits the whole time first, so it can prove
        "never" or "at most". Both: wait up to `timeout` for the calls, then `after` seconds more for extra ones.
        With no target and no stub: the end-of-test checks (unused stubs, unmatched calls)."""
        if target is None and stub is None:
            given = {"times": times, "at_least": at_least, "at_most": at_most, "match": match, "timeout": timeout}
            if any(v is not None for v in given.values()) or plain or after is not None:
                raise MockError("verify needs a target or stub= (e.g. verify('sqs.SendMessage', times=0))")
            self._end_checks()
            return []
        select, label, near, unset, pending = self._selector(target, stub, match, plain)
        got = self.log.verify(select, label, times, at_least, at_most, timeout, after, near, pending)
        if unset[0] is not None:  # still unset at the last look: fail even when the count looked right (times=0)
            raise MockError(f"{label}: match needs ${{{unset[0]}}}, which no call has set yet")
        self.counted = True
        self.looked_at.update(c.seq for c in got)
        return got

    def in_order(self, *steps: str | Call | list[Call]) -> None:
        """The calls happened in this order (Mockito's inOrder). A step is a target, or a call that verify returned.
        A target that matches several calls fails: pass the call you mean, so a convenient later call cannot
        make a wrong order pass."""
        if len(steps) < 2:
            raise MockError(f"in_order needs at least 2 steps, got {len(steps)}")
        named = [self._selector(s, None, None, False)[0]() for s in steps if isinstance(s, str)]
        # a named call still being answered is waited for, not left out; then one view for every step
        snapshot = self.log.settled_calls(lambda c: any(fits(c) for fits in named), 5.0)
        picked: list[tuple[str, list[Call]]] = []
        for s in steps:
            if isinstance(s, Call):
                picked.append((repr(s), [s]))
            elif isinstance(s, list) and all(isinstance(c, Call) for c in s):
                if not s:
                    raise MockError("in_order got an empty list: the verify before it found no call")
                if len(s) != 1:
                    raise MockError(f"a list in in_order must hold one call; pass calls[0], got {len(s)} calls")
                picked.append((repr(s[0]), list(s)))
            elif isinstance(s, str):
                select, label, _, _, _ = self._selector(s, None, None, False)
                fits = select()
                picked.append((label, [c for c in snapshot if fits(c)]))
            else:
                raise MockError(f"in_order takes targets or calls from verify, got {s!r}")
        self.log.in_order(picked, snapshot)
        self.counted = True

    def _parse(self, target: str) -> tuple[str, str, Any]:
        """A target of `verify` and `in_order`; a function that this test replaced goes by its own name."""
        mine = list(dict.fromkeys(r.target for r in self.replaced))
        if target in mine:
            return "python", target, None
        try:
            return parse_target(target)
        except MockError as e:
            raise MockError(f"{e}; replaced in this test: {', '.join(mine)}") from None if mine else e

    def _selector(
        self, target: str | None, stub: str | None, match: Any, plain: bool
    ) -> tuple[Any, str, Any, Any, Any]:
        from .aws import mismatch

        tests: list[Callable[[Call], bool]] = []
        label = ""
        kind, name, rx = self._parse(target) if target is not None else (None, None, None)
        if target is not None:
            label = name or ""
            if kind == "aws" and label.split(".")[0] in self.leave:
                raise MockError(
                    f"{label}: {label.split('.')[0]} is left to another tool, so mockkit does not see its calls; ask "
                    f"that tool"
                )
            if kind in ("aws", "python"):
                tests.append(lambda c: c.kind == kind and c.target == name)
            else:
                method = (name or "").split(" ")[0]

                def same_route(c: Call) -> bool:
                    if c.kind != "http":
                        return False
                    verb, path = c.target.split(" ", 1)
                    return verb == method and rx is not None and rx.fullmatch(path) is not None

                tests.append(same_route)
        if stub is not None:
            known = sorted(e["name"] for e in self.aws.entries + self.http.entries if "name" in e)
            if stub not in known:
                raise MockError(f"no stub is named {stub!r}; names: {', '.join(known) or 'none'}")
            if target is not None:  # a pair that can never meet would make times=0 pass
                self._stub_fits_target(stub, kind, name or "", rx)
            tests.append(lambda c: c.stub == stub)
            label = f"{label} (stub {stub})" if label else f"stub {stub}"
        if plain:
            if kind in ("http", "python"):
                raise MockError(f"{label}: plain= is for AWS calls (DynamoDB values as plain JSON)")
            if kind is None:  # stub= only: the stub says which operation
                entry = next((e for e in self.aws.entries if e.get("name") == stub), None)
                if entry is None:
                    raise MockError(f"{label}: plain= is for AWS calls (DynamoDB values as plain JSON)")
                name = f"{entry['service']}.{entry['operation']}"
        from .memory import REF, Unset

        if match is not None and not isinstance(match, dict):
            raise MockError(f"{label}: match must be an object, e.g. {{'json': {{'amount': 3000}}}}; got {match!r}")
        match = with_checks(match, f"{label}: match", kind == "http")
        check_operators(match, f"{label}: match")  # `"$exists": "false"` would make times=0 pass
        text = json.dumps(match, default=repr) if match is not None else ""
        unknown = sorted(set(REF.findall(text)) - self.memory.names)
        if unknown:  # a misspelt name would be compared as plain text, and times=0 would pass
            remembered = ", ".join(sorted(self.memory.names)) or "none"
            raise MockError(
                f"{label}: match needs ${{{unknown[0]}}}, which no call has set yet "
                f"(no stub remembers it; known: {remembered})"
            )

        def wanted() -> Any:
            """The match with remembered values put in, at the time of asking: a value another thread sets
            while verify waits is used."""
            want: Any = self.memory.resolve(match) if self.memory.used_in(match) else match
            if plain:
                service, op = (name or ".").split(".")
                want = AwsMock._normal({"service": service, "operation": op, "plain": True}, want)
            return want

        if match is not None:
            label += f" matching {match}"

        def near(calls: list[Call]) -> str:
            if match is None:
                return ""
            try:
                want = wanted()
            except Unset as unset:  # the caller fails on it; here it is one more line of the message
                return f"  match needs ${{{unset}}}, which no call has set yet"
            close = [c for c in calls if all(t(c) for t in tests) and not self._fits(c, want)]
            return "\n".join(f"  #{c.seq}: {self._why(c, want, mismatch)}" for c in close[:5])

        unset: list[str | None] = [None]

        def select() -> Callable[[Call], bool]:
            """A test for one look at the call list: remembered values are read once for the whole look."""
            checks = list(tests)
            unset[0] = None
            if match is not None:
                try:
                    want = wanted()
                except Unset as u:
                    unset[0] = str(u)
                    return lambda c: False
                checks.append(lambda c: self._fits(c, want))
            return lambda c: all(t(c) for t in checks)

        route = self._route(target, stub, tests)

        def pending() -> Callable[[Call], bool]:
            """Which calls still being answered could turn out to count: the stub is not known yet, and a
            remembered value may not be set yet, so only the target and what can be read are used."""
            try:
                want = wanted() if match is not None else None
            except Unset:
                want = None
            if want is None:
                return route
            return lambda c: route(c) and self._fits(c, want)

        return select, label, near, unset, pending

    def _route(self, target: str | None, stub: str | None, tests: list) -> Callable[[Call], bool]:
        """The target part of a check, without the stub test (for calls whose stub is not known yet)."""
        if target is not None:
            return tests[0]  # the target test is always first
        aws = next((e for e in self.aws.entries if e.get("name") == stub), None)
        if aws is not None:
            name = f"{aws['service']}.{aws['operation']}"
            return lambda c: c.target == name
        from .http import path_regex

        e = next(e for e in self.http.entries if e.get("name") == stub)
        verb, rx = e.get("method", "GET").upper(), path_regex(e["path"])
        return lambda c: (
            c.kind == "http" and c.target.split(" ", 1)[0] == verb and bool(rx.fullmatch(c.target.split(" ", 1)[1]))
        )

    def _stub_fits_target(self, stub: str, kind: str | None, label: str, rx: Any) -> None:
        from .http import path_regex

        aws = next((e for e in self.aws.entries if e.get("name") == stub), None)
        if aws is not None:
            answers = f"{aws['service']}.{aws['operation']}"
            ok = kind == "aws" and answers == label
        else:
            e = next(e for e in self.http.entries if e.get("name") == stub)
            answers = f"{e.get('method', 'GET').upper()} {e['path']}"
            method, path = label.split(" ", 1) if " " in label else ("", "")
            same_method = kind == "http" and method == e.get("method", "GET").upper()
            ok = same_method and (
                path == e["path"] or path_regex(e["path"]).fullmatch(path) is not None or rx.fullmatch(e["path"])
            )
        if not ok:
            raise MockError(f"stub {stub!r} answers {answers}, not {label}")

    def _fits(self, c: Call, want: Any) -> bool:
        if c.kind in ("aws", "python"):
            from .spec import matches

            return matches(want, c.request)
        return self.http._match({"match": want}, c.request)

    @staticmethod
    def _why(c: Call, want: Any, mismatch: Any) -> str:
        if c.kind in ("aws", "python"):
            return str(mismatch(want, c.request))
        req = c.request
        for part in ("json", "query"):
            if part in want and not _matches(want[part], req.get(part)):
                return str(mismatch(want[part], req.get(part), f"match.{part}"))
        if "headers" in want:
            heads = {k.lower(): v for k, v in want["headers"].items()}
            if not _matches(heads, req["headers"]):
                return str(mismatch(heads, req["headers"], "match.headers"))
        return "differs (json_exact or body)"

    def causes(self) -> str:
        """What mockkit saw that can explain a failed test: HTTP calls no stub answered (a 501 the code turned
        into another error) and AWS calls with no stub in other threads. Unused stubs are left out: after a
        failure they are noise."""
        with self.http._lock:  # the server thread may still be answering
            unmatched = [(r, list(self.http.why.get(id(r), []))) for r in self.http.unmatched]
        seq = {id(c.request): c.seq for c in self.log.calls if c.kind == "http"}
        with self.aws._lock:
            errors = list(self.aws.errors)
        lines: list[str] = []
        for r, why in unmatched:
            lines.append(f"{r['method']} {r['path']} (#{seq.get(id(r), '?')}): no stub answered")
            lines += why
            lines += self._paste(r).strip().splitlines()  # empty when a stub for this route exists: `why` says why
        for (ident, name), target, kind, text in errors:
            if ident != self._thread or kind == "answer":
                said = f"{target} had no stub" if kind == "no stub" else text
                lines.append(f"{said} (in thread {name})")
                if kind == "no stub":  # why each stub for this operation said no
                    lines += _stub_reasons(text)
        lines += [p for m in self.meetings if (p := m.problem())]
        lines += dict.fromkeys(self.aws.refused)
        lines += [self._mysql_problem(r) for r in self.mysql.unmatched]
        lines += [
            f"MySQL refused {c['user']!r}: {c['iam_problem']}" for c in self.mysql.connections if "iam_problem" in c
        ]
        lines += self._url_hint()
        handler = self.http._errors + self.http._server_errors()
        lines += [f"HTTP stub handler failed: {err!r}" for err in handler]
        lines += [f"request {v}" for v in self.http.contract_violations]
        return "\n".join(lines)

    def _mysql_problem(self, r: dict) -> str:
        return f"no stub matched MySQL statement: {r['sql']}" + "".join(f"\n{w}" for w in self.mysql.why.get(id(r), []))

    def _wait_for_unused(self, failed: bool = False) -> None:
        """A stub still unused at the end may be waiting for a call from another thread (an audit message sent
        after the function returned). Wait up to `settle` seconds for it; a test whose stubs are all used does
        not wait at all."""
        import time

        start = time.monotonic()
        if self.fill:  # building a test: note a late call from another thread even when every stub was used
            end = start + self.settle
            while (left := end - time.monotonic()) > 0:
                self.log.wait_for_more(self.log.rev, left)
            return
        end = start + (self.settle if self.strict and not self.record and not failed else 0.0)
        while time.monotonic() < end:
            seen = self.log.rev
            if (
                not self.aws.unused()
                + self.http.unused()
                + self._mysql_unused()
                + [r for r in self.replaced if r.unused]
            ):
                break
            self.log.wait_for_more(seen, end - time.monotonic())
        # last: an answer still being worked out in another thread (checked after the stubs, so a call that took
        # its stub just now is still waited for); bounded, and done even with settle=0
        # the last wait, for an answer still running, comes in __exit__ after the HTTP server stops

    def drain(self) -> int:
        """Wait (up to `settle`, at least 1 s) for AWS calls other threads are still answering; return how many are
        left."""
        import time

        end = time.monotonic() + (0.0 if self._gave_up else max(self.settle, 1.0))
        while self.aws.busy and time.monotonic() < end:
            time.sleep(0.01)
        if self.aws.busy:
            self._gave_up = True  # a stuck call: do not wait for it a second time
        return int(self.aws.busy)

    def _thread_errors(self) -> list[str]:
        """Errors in other threads: the test's own thread saw its errors; another thread's died unseen."""
        with self.aws._lock:
            errors = list(self.aws.errors)
        return [
            f"an AWS call had no stub (in thread {name}): {text}" if kind == "no stub" else f"{text} (in thread {name})"
            for (ident, name), _, kind, text in errors
            if ident != self._thread or kind in ("answer", "no stub")  # these count in any thread, caught or not
        ]

    def expect_no_stub(self, target: str | None = None, *, any_thread: bool = False) -> _ExpectNoStub:
        """`with kit.expect_no_stub():` for a test that calls AWS without a stub on purpose (and catches the
        MockError). A no-stub call anywhere else fails the test at the end, even when the code under test caught
        the error; here it is expected, and the block fails if no such call happens. Only calls of the thread that
        entered the block count, unless `any_thread=True`; `target`, such as "sqs.SendMessage", names the operation."""
        if target is not None:
            kind, target, _ = parse_target(target)
            if kind != "aws":
                raise MockError(f"{target!r}: expect_no_stub takes an AWS target, e.g. 'sqs.SendMessage'")
        return _ExpectNoStub(self, target, any_thread)

    def notes(self) -> list[str]:
        """What looks wrong in the loaded files but is no error. The pytest plugin prints it at the end of the run: a
        Python warning would fail the test under `filterwarnings = error`."""
        return self._age_notes + self.aws.notes + self.aws.access.notes + self._commit_notes

    def _end_checks(self) -> None:
        problems = self._thread_errors()
        problems += [p for m in self.meetings if (p := m.problem())]
        problems += [f"unused stub {s}" for s in self.aws.unused() + self.http.unused() + self._mysql_unused()]
        problems += [f"unused {r.src}: nobody called it" for r in self.replaced if r.unused]
        problems += self._url_hint()
        problems += [
            f"no stub matched HTTP {r['method']} {r['path']} query={_tidy_query(r['query'])}"
            + "".join(f"\n{w}" for w in self.http.why.get(id(r), []))
            + self._paste(r)
            for r in self.http.unmatched
        ]
        problems += [f"request {v}" for v in self.http.contract_violations]
        problems += [self._mysql_problem(r) for r in self.mysql.unmatched]
        problems += [f"MySQL stub handler failed: {err!r}" for err in self.mysql.errors]
        if self.mysql.open_transactions == "fail" and not self.expects_error:
            problems += self.mysql.missing_commits()
        if problems:  # code that caught the refusal went on without the call the unused stub waits for
            raise MockError("\n".join([*problems, *dict.fromkeys(self.aws.refused)]))


class _ExpectNoStub:
    """The calls with no stub made inside the block are expected: they leave the end-of-test problems. They are kept
    in `aws.expected`, so that an enclosing block sees them too."""

    def __init__(self, kit: Kit, target: str | None, any_thread: bool) -> None:
        self.kit, self.target, self.any_thread = kit, target, any_thread

    def __enter__(self) -> _ExpectNoStub:
        import threading

        self.thread = threading.get_ident()
        with self.kit.aws._lock:
            self.before = self.kit.aws.errors + self.kit.aws.expected
        return self

    def _fits(self, error: tuple) -> bool:
        (thread, _), target, _, _ = error
        return (self.any_thread or thread == self.thread) and self.target in (None, target)

    def __exit__(self, exc_type: Any, *rest: Any) -> None:
        aws, before = self.kit.aws, {id(e) for e in self.before}
        with aws._lock:
            new = [e for e in aws.errors + aws.expected if id(e) not in before and e[2] == "no stub"]
            seen = [e for e in new if self._fits(e)]
            taken = {id(e) for e in seen}
            aws.expected += [e for e in aws.errors if id(e) in taken]
            aws.errors[:] = [e for e in aws.errors if id(e) not in taken]
        if exc_type is None and not seen:
            what = f" to {self.target}" if self.target else ""
            others = ", ".join(dict.fromkeys(f"{target} in thread {name}" for (_, name), target, _, _ in new))
            raise MockError(
                f"expected a call with no stub{what} inside kit.expect_no_stub(), but there was none"
                + (f"; other calls with no stub: {others} (any_thread=True counts every thread)" if others else "")
            )


def _http_body(response: Any) -> dict[str, Any]:
    """The key of an HTTP stub that a body in Python goes to."""
    if response is None:
        return {}
    if isinstance(response, str):
        return {"text": response}
    if isinstance(response, (bytes, bytearray)):
        return {"body_b64": base64.b64encode(response).decode()}
    if isinstance(response, dict) and set(response) == {"$file"}:
        return {"body_file": response["$file"]}
    return {"json": response}


def _wants_mysql(stubs: Any) -> bool:
    """Does an AWS stub's response hold `{mysql_host}`, `{mysql_port}` or those of the reader?"""
    if isinstance(stubs, dict):
        return any(_wants_mysql(v) for k, v in stubs.items() if k != "match")
    if isinstance(stubs, list):
        return any(_wants_mysql(v) for v in stubs)
    return isinstance(stubs, str) and re.search(r"\{mysql_(reader_)?(host|port|url)\}", stubs) is not None


def _tidy_query(q: Any) -> Any:
    """A query in a message: secrets hidden, like in the stub to paste."""
    from .paste import tidy

    return tidy(q) if q else q


def _matches(expected: Any, actual: Any) -> bool:
    from .spec import matches

    return matches(expected, actual)


def _stub_reasons(text: str) -> list[str]:
    """The "stubs for this operation" lines of a no-stub error: why each stub said no."""
    lines = text.splitlines()
    if "stubs for this operation:" not in lines:
        return []
    out = []
    for line in lines[lines.index("stubs for this operation:") + 1 :]:
        if not line.startswith("  "):
            break
        out.append(line)
    return out
