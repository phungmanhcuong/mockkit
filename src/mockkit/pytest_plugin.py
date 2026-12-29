"""pytest plugin: `@pytest.mark.mockkit("mocks/x.json")` + the `mockkit` fixture. `--mockkit-record` records AWS."""

from __future__ import annotations

import argparse
import os
import random
from collections.abc import Callable, Generator, Iterator
from pathlib import Path
from typing import Any

import pytest

from . import Kit, MockError, aws_defaults, waits
from .calllog import transcript
from .jsonnet import imports, is_jsonnet
from .limits import mode
from .spec import either, env_flag, peek
from .stories_doc import PLANNED, check_feature
from .story import Story, only_words
from .weak import HINT, Fixtures, Seen, judge, sent_twice, unseen
from .weak import mode as weak_mode
from .weather import Weather, effects


def _days(text: str) -> int:
    if not text.isdigit():  # `--mockkit-strict-age tests/`: argparse would take the path for the number
        raise argparse.ArgumentTypeError(f"write --mockkit-strict-age=DAYS, with a whole number; got {text!r}")
    return int(text)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.getgroup("mockkit").addoption(
        "--mockkit-fill",
        action="store_true",
        help="write a stub to start from into the mock file for each call no stub answered (answers stay $todo)",
    )
    parser.getgroup("mockkit").addoption(
        "--mockkit-record",
        action="store_true",
        help="send AWS calls to real AWS and write them into the test's mock file",
    )
    parser.getgroup("mockkit").addoption(
        "--mockkit-strict-age",
        nargs="?",
        type=_days,
        const=True,
        default=False,
        metavar="DAYS",
        help="fail a test whose recording was made with a botocore far from the installed one (without this it is "
        "a note at the end), or, with =DAYS, more than DAYS days ago",
    )
    parser.getgroup("mockkit").addoption(
        "--mockkit-stories",
        metavar="PATH",
        default=None,
        help="write the story scenarios (given/when/then) as a Markdown document, e.g. docs/stories.md",
    )
    parser.getgroup("mockkit").addoption(
        "--mockkit-weather",
        metavar="WEATHER",
        default="calm",
        help="what AWS is allowed to do to the code under test (docs/weather.md): calm (default), rough, or effects by "
        "name with commas between them; the marker and a mock file win",
    )
    parser.getgroup("mockkit").addoption(
        "--mockkit-seed",
        type=int,
        metavar="N",
        default=None,
        help="the seed of --mockkit-weather, to get the weather of an earlier run again (default: random)",
    )
    parser.addini(
        "mockkit_settle",
        "seconds the end-of-test check waits for late calls (from other threads) while a stub is unused",
        default="1.0",
    )
    parser.addini(
        "mockkit_offline",
        "fake AWS keys for the whole run, no AWS profile, and any real AWS call refused (local endpoints pass)",
        type="bool",
        default=False,
    )
    parser.addini(
        "mockkit_mocks_dir",
        "folder, next to the test file, that holds its mock files: <folder>/<test file>/<test>.json is used when "
        "the marker names no file; story stub names are looked up here too",
        default="mocks",
    )
    parser.addini(
        "mockkit_aws",
        "AWS stubs on (default). false: AWS calls are left to another tool, such as a service simulator, and "
        "`story` and HTTP stubs still work",
        type="bool",
        default=True,
    )
    parser.addini(
        "mockkit_leave",
        "AWS services left to another tool, such as a simulator: their calls are not touched, stubs answer all others",
        type="args",
        default=[],
    )
    parser.addini(
        "mockkit_weak",
        "a test that checks nothing, and in a run of all tests a request that none of them looks at "
        "(docs/which-mock.md): fail (default), note, off; for one test the marker's weak= wins",
        default="fail",
    )
    parser.addini(
        "mockkit_sleep",
        "real (default), or skip: time.sleep of the code returns at once, and mockkit.waits holds the seconds; the "
        "marker's sleep= wins",
        default="real",
    )
    parser.addini(
        "mockkit_fake_aws",
        "true (default): tests without a Region get us-east-1, and tests without AWS keys, or with real ones from your "
        "shell, get fake keys; what the project sets itself stays",
        type="bool",
        default=True,
    )
    parser.addini(
        "mockkit_complete_answers",
        "AWS stubs must hold every output member the botocore model calls required; `partial` in a stub lets it out",
        type="bool",
        default=False,
    )
    parser.addini(
        "mockkit_simulators",
        "services a simulator recorded on AWS answers, not moto: dynamodb, sqs, sns, s3 (docs/simulators.md)",
        type="args",
        default=[],
    )
    parser.addini(
        "mockkit_limits",
        "requests over documented AWS limits (docs/limits.md): true (default) refuses them as AWS does, warn only "
        "warns, false does nothing; `limits` in a mock file wins",
        default="true",
    )
    parser.addini(
        "mockkit_auto",
        "mocks on for every test, marker or not; a test with no mock file has no stubs, so any AWS call fails",
        type="bool",
        default=False,
    )


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config, parser: pytest.Parser, args: list[str]) -> None:
    """mockkit_offline starts here, before the root conftest.py is imported, so a client made (or a call sent) while
    a conftest or an app module is imported is covered too."""
    record = getattr(early_config.known_args_namespace, "mockkit_record", False) or "--mockkit-record" in args
    if record and env_flag("CI") and not env_flag("MOCKKIT_ALLOW_RECORD"):  # before any conftest can call AWS
        raise pytest.UsageError(
            "--mockkit-record calls real AWS; it is refused when CI is set (MOCKKIT_ALLOW_RECORD=1 overrides)"
        )
    if early_config.getini("mockkit_offline") and not record:
        early_config.add_cleanup(_offline())  # runs even when the root conftest fails to import
        early_config.stash[_OFFLINE_ON] = True


# environment variables through which boto3 could find real credentials or a real account
_REAL = (
    "AWS_PROFILE",
    "AWS_DEFAULT_PROFILE",
    "AWS_SESSION_TOKEN",
    "AWS_SECURITY_TOKEN",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_ROLE_ARN",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
    "AWS_ACCOUNT_ID",
    "AWS_CREDENTIAL_EXPIRATION",
    "AWS_CREDENTIAL_FILE",
)


def _local(host: str) -> bool:
    """This machine: localhost, a *.localhost name, or a loopback address (127.0.0.0/8, ::1)."""
    import ipaddress

    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _offline() -> Callable[[], None]:
    """Fake keys, no profile or other credential source, and botocore refuses to send to any host that is not
    local. Returns the function that puts everything back."""
    import os
    from urllib.parse import urlsplit

    import botocore.endpoint

    real = [k for k in os.environ if k.startswith("AWS_BEARER_TOKEN_")] + list(_REAL)
    saved = {k: os.environ.get(k) for k in (*real, *_FAKE, "AWS_DEFAULT_REGION")}
    for k in real:
        os.environ.pop(k, None)
    os.environ.update(_FAKE)
    if not os.environ.get("AWS_DEFAULT_REGION"):
        os.environ["AWS_DEFAULT_REGION"] = "us-east-1"
    import boto3

    session = boto3.DEFAULT_SESSION  # made before the run, maybe with real keys: boto3 would keep using it
    boto3.DEFAULT_SESSION = None
    send = botocore.endpoint.Endpoint._send

    def _send(self: Any, request: Any) -> Any:
        if not _local(urlsplit(request.url).hostname or ""):
            raise RuntimeError(f"mockkit_offline: a real AWS call was refused: {request.method} {request.url}")
        return send(self, request)

    botocore.endpoint.Endpoint._send = _send

    def undo() -> None:
        botocore.endpoint.Endpoint._send = send
        boto3.DEFAULT_SESSION = session
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    return undo


_FAKE = {
    "AWS_ACCESS_KEY_ID": "testing",
    "AWS_SECRET_ACCESS_KEY": "testing",
    "AWS_EC2_METADATA_DISABLED": "true",
    "AWS_ACCOUNT_ID": "123456789012",  # AWS's documentation example account; account-id endpoints need one
    "AWS_CONFIG_FILE": os.devnull,  # a profile named in code (Session(profile_name=...)) is not found
    "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
    "BOTO_CONFIG": os.devnull,  # the old boto config (~/.boto) is another place real keys can come from
}


_OFFLINE_ON = pytest.StashKey[bool]()


def pytest_configure(config: pytest.Config) -> None:
    record = config.getoption("mockkit_record")
    if record and env_flag("CI") and not env_flag("MOCKKIT_ALLOW_RECORD"):  # plugin loaded late: refuse here too
        raise pytest.UsageError(
            "--mockkit-record calls real AWS; it is refused when CI is set (MOCKKIT_ALLOW_RECORD=1 overrides)"
        )
    # plugins loaded by hand (PYTEST_DISABLE_PLUGIN_AUTOLOAD, pytest_plugins = [...]) miss the early hook: start here,
    # later, so the tests are still covered (code that runs while the root conftest is imported is not)
    if (
        config.getini("mockkit_offline")
        and not config.getoption("mockkit_record")
        and not config.stash.get(_OFFLINE_ON, False)
    ):
        config.add_cleanup(_offline())
        config.stash[_OFFLINE_ON] = True
    try:
        effects(config.getoption("mockkit_weather"), "--mockkit-weather")
        _weak(config)
        waits.mode(str(config.getini("mockkit_sleep")).strip().lower(), "ini mockkit_sleep")
    except MockError as e:
        raise pytest.UsageError(str(e)) from None
    if config.getini("mockkit_fake_aws") and not record:
        config.add_cleanup(aws_defaults.with_region())
    if config.getoption("mockkit_seed") is None:  # pytest-xdist: the workers take the controller's
        sent = getattr(config, "workerinput", {}).get("mockkit_seed")
        config.option.mockkit_seed = random.randrange(1_000_000) if sent is None else sent
    config.addinivalue_line(
        "markers",
        "mockkit(*files, strict=True, moto=[], env={}, aws=True, tls=False): mock files (paths relative to the "
        'test file), moto services, environment variables ("{url}" = the HTTP server, "{ca}" = its CA file with '
        "tls=True), aws=False leaves AWS to another tool, leave= the services in its list, tls=True serves HTTPS, "
        'sleep="skip": time.sleep returns at once; '
        "require_sigv4=, sigv4_credentials=, "
        "opensearch= set the HTTP server up (docs/opensearch.md); deny=, policy= refuse AWS calls "
        '(docs/permissions.md); weather=, seed=: what AWS may do (docs/weather.md); weak="off": the test may pass '
        "whatever the code does (docs/which-mock.md)",
    )
    config.addinivalue_line(
        "markers",
        "feature(name, rule=None): the business feature a story scenario belongs to, and the rule it is an example of",
    )
    config.addinivalue_line("markers", "no_mockkit: with ini mockkit_auto, leave this test without the mocks")
    if config.getoption("mockkit_fill") and config.getoption("mockkit_record"):
        raise pytest.UsageError("--mockkit-fill and --mockkit-record both write the mock file: use one at a time")
    out = config.getoption("mockkit_stories")
    if out and not hasattr(config, "workerinput"):  # pytest-xdist workers send records; the controller writes
        from .stories_doc import Collector

        config.pluginmanager.register(
            Collector(
                Path(out).resolve(), Path(config.rootpath), bool(config.option.keyword or config.option.markexpr)
            ),
            "mockkit-stories",
        )


def pytest_report_header(config: pytest.Config) -> str | None:
    if not effects(config.getoption("mockkit_weather")):
        return None
    weather, seed = config.getoption("mockkit_weather"), config.getoption("mockkit_seed")
    return f"mockkit weather: {weather}, seed {seed} (again: --mockkit-weather={weather} --mockkit-seed={seed})"


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: Any) -> None:
    node.workerinput["mockkit_seed"] = node.config.getoption("mockkit_seed")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Generator[None, Any, None]:
    outcome: Any = yield
    rep = outcome.get_result()
    if rep.when in ("setup", "call") and not rep.passed:  # failed, skipped or xfailed: not a clean run
        item.stash[_FAILED] = True
    weather = item.stash.get(_WEATHER, None)
    if rep.failed and weather is not None and weather.effects:  # also at the end of the test: an unused stub
        _section(rep, "mockkit weather", weather.report())
    kit = item.stash.get(_KIT, None)
    if rep.failed and rep.when in ("setup", "call") and kit is not None:
        kit.drain()  # an answer still running in another thread may be the cause
        cause = kit.causes()
        if cause:
            _section(rep, "mockkit", cause)
        if kit.log.calls and not kit.record:  # a recording talks to AWS: its requests are not for a report
            _section(rep, "mockkit: what was sent", transcript(kit.log.calls))
    story = item.stash.get(_STORY, None)
    if story is None and "story" not in getattr(item, "fixturenames", ()):  # also `request.getfixturevalue("story")`
        return
    if rep.failed and story is not None:
        if rep.when == "call":
            story.attribute_late_problems(unused=False)  # e.g. the unmatched HTTP call behind an HTTPError
        _section(rep, "Story", story.transcript())
    if item.config.getoption("mockkit_stories"):
        from .stories_doc import KEY, base_record

        record = base_record(item)
        if story is not None:
            record["steps"] = [s.as_dict() for s in story.steps]
        if rep.failed and call.excinfo is not None:
            record["error"] = (str(call.excinfo.value).strip().splitlines() or [call.excinfo.typename])[0]
        elif rep.failed:  # e.g. a strict xfail that passed
            record["error"] = (str(rep.longrepr).strip().splitlines() or ["failed"])[0]
        rep.user_properties.append((KEY, record))


def _section(rep: pytest.TestReport, title: str, text: str) -> None:
    """Text under the failure. On the traceback itself when possible: report sections are hidden by
    --show-capture=no."""
    add = getattr(rep.longrepr, "addsection", None)
    if add is not None:
        add(title, text)
    else:
        rep.sections.append((title, text))


_FAILED = pytest.StashKey[bool]()
OPTIONS = (  # of the marker
    "strict",
    "moto",
    "env",
    "aws",
    "tls",
    "require_sigv4",
    "sigv4_credentials",
    "opensearch",
    "deny",
    "policy",
    "weather",
    "seed",
    "simulators",
    "values",
    "hosts",
    "leave",
    "weak",
    "sleep",
)
_KIT = pytest.StashKey[Kit]()
_STORY = pytest.StashKey["Story"]()
_IN_TEST = pytest.StashKey[bool]()  # the test itself has started: its fixtures are done
_WEATHER = pytest.StashKey[Weather]()


@pytest.fixture(autouse=True)
def _mockkit_marker_activates(request: pytest.FixtureRequest) -> None:
    """A `mockkit` marker turns the mocks on even when the test does not take the `mockkit` fixture.
    Without this, a forgotten fixture argument silently sends the calls to the real service.
    Also when the test does take it: this autouse fixture runs before the fixtures a test names, so in
    `def test(app, mockkit)` the `app` fixture already runs with the mocks on."""
    if getattr(request.node, "path", None) is not None:
        _no_orphans(request)  # for every test: a file whose only test lacks the marker is never loaded either
    if _mocks_on(request.node):
        request.getfixturevalue("mockkit")


@pytest.fixture
def mockkit(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[Kit]:
    """Files from the closest marker first (function, class, module), so a test's own stubs win.
    `env=` goes through pytest's own monkeypatch: it is undone after this fixture (so after the end-of-test wait), and
    in the right order with what the test itself set through monkeypatch."""
    files: list[tuple[list[str], Any]] = []  # of each marker, with its values
    strict = None
    for m in _markers(request.node):
        unknown = sorted(set(m.kwargs) - set(OPTIONS))
        if unknown:  # a typo such as evn= would otherwise be ignored without a word
            raise MockError(f"@pytest.mark.mockkit: unknown option {unknown[0]}=; the options are {', '.join(OPTIONS)}")
        if m.args:
            files.append((list(m.args), _values(m)))
        if strict is None and "strict" in m.kwargs:
            strict = bool(m.kwargs["strict"])
    moto = next((m.kwargs["moto"] for m in _markers(request.node) if "moto" in m.kwargs), ())
    simulators = next(
        (m.kwargs["simulators"] for m in _markers(request.node) if "simulators" in m.kwargs),
        request.config.getini("mockkit_simulators"),
    )
    leave = next(
        (m.kwargs["leave"] for m in _markers(request.node) if "leave" in m.kwargs),
        request.config.getini("mockkit_leave"),
    )
    aws = next(
        (bool(m.kwargs["aws"]) for m in _markers(request.node) if "aws" in m.kwargs),
        bool(request.config.getini("mockkit_aws")),
    )
    # the closest marker wins; a mock file can set these too
    server: dict[str, Any] = {
        k: next((m.kwargs[k] for m in _markers(request.node) if k in m.kwargs), None)
        for k in ("require_sigv4", "sigv4_credentials", "opensearch", "deny", "policy")
    }
    tls = any(bool(m.kwargs["tls"]) for m in _markers(request.node) if "tls" in m.kwargs)
    _no_orphans(request)
    own = own_file(request.node)
    writes = request.config.getoption("mockkit_fill") or request.config.getoption("mockkit_record")
    if not files and own is not None and (own.exists() or writes):
        given = next((_values(m) for m in _markers(request.node) if "values" in m.kwargs), None)
        files = [([str(own)], given)]  # no file named: the test's own file, <mocks dir>/<test file>/<test>.json
    elif not files and any("values" in m.kwargs for m in _markers(request.node)):
        raise MockError(
            "@pytest.mark.mockkit: values= needs a mock file, named in the marker or found by the test's name"
        )
    record = request.config.getoption("mockkit_record")
    if record and env_flag("CI") and not env_flag("MOCKKIT_ALLOW_RECORD"):
        pytest.fail("--mockkit-record calls real AWS; it is refused when CI is set (MOCKKIT_ALLOW_RECORD=1 overrides)")
    settle = float(request.config.getini("mockkit_settle"))
    fill = bool(request.config.getoption("mockkit_fill"))
    weather = _weather(
        request.node,
        next((m.kwargs["weather"] for m in _markers(request.node) if "weather" in m.kwargs), None),
        next((m.kwargs["seed"] for m in _markers(request.node) if "seed" in m.kwargs), None),
    )
    weak = next(
        (
            weak_mode(m.kwargs["weak"], "@pytest.mark.mockkit: weak=")
            for m in _markers(request.node)
            if "weak" in m.kwargs
        ),
        _weak(request.config),
    )
    sleep = next(
        (
            waits.mode(m.kwargs["sleep"], "@pytest.mark.mockkit: sleep=")
            for m in _markers(request.node)
            if "sleep" in m.kwargs
        ),
        waits.mode(str(request.config.getini("mockkit_sleep")).strip().lower(), "ini mockkit_sleep"),
    )
    env = _env(request)  # checked before the mocks start, so a mistake cannot leave them on
    hosts = [h for m in _markers(request.node) for h in _hosts(m)]  # of the test, its class and its module
    kit = Kit(
        base=Path(request.node.path).parent,
        record=record,
        strict=strict is not False,
        moto=moto,
        simulators=simulators,
        settle=settle,
        fill=fill,
        apply_env=False,  # through monkeypatch below
        aws=aws,
        tls=tls,
        complete_answers=bool(request.config.getini("mockkit_complete_answers")),
        strict_age=request.config.getoption("mockkit_strict_age"),
        limits=_limits(request.config),
        weather=weather,
        hosts=list(dict.fromkeys(hosts)),
        leave=leave,
        sleep=sleep,
        **server,
    )
    for names, given in files:
        kit.load_files(names, given)
    kit.where = request.node.nodeid
    if aws and not (record or leave) and request.config.getini("mockkit_fake_aws"):
        fake, drop = aws_defaults.environment()
        for k in drop:
            monkeypatch.delenv(k)
        for k, v in fake.items():
            monkeypatch.setenv(k, v)
    for k, v in kit.environment(env, "before").items():  # e.g. the region the resources are made in
        monkeypatch.setenv(k, v)
    kit.__enter__()
    try:
        for k, v in kit.environment(env, "after").items():
            monkeypatch.setenv(k, v)
    except BaseException as e:
        kit.__exit__(type(e), e, e.__traceback__)  # a failed start: record mode must not write a recording
        raise
    request.node.stash[_KIT] = kit
    request.node.stash[_FAILED] = False  # a rerun of the same test (pytest-rerunfailures) starts clean
    try:
        yield kit
    finally:
        # a failed test: report that failure, not "unused stub" noise, and never write a recording
        failed = request.node.stash.get(_FAILED, False)
        try:
            kit.__exit__(AssertionError if failed else None, None, None)
            if not (failed or fill or record):  # last: unused stubs are said first
                _judge(request, kit, weak if kit.strict else "off")
        finally:
            del request.node.stash[_KIT]  # a rerun of the test must not see this kit
            request.node.user_properties += [(_NOTE, n) for n in kit.notes()]
            if fill:  # after the end-of-test wait, so a late call from another thread is included
                _fill(request, kit)


def _weather(item: Any, value: Any = None, seed: int | None = None) -> Weather:
    """The weather of one test, kept with it for the report. The marker's `value` and `seed` win over the run's."""
    run = item.config.getoption("mockkit_weather"), item.config.getoption("mockkit_seed")
    seed = run[1] if seed is None else seed
    item.stash[_WEATHER] = Weather(value, seed, default=run[0], node=item.nodeid, test_file=item.path)
    return item.stash[_WEATHER]


_REQUESTS = pytest.StashKey[dict[str, Seen]]()  # test -> what it says about the requests its mocks answered
_WORKERS = pytest.StashKey[list[bool]]()  # of each pytest-xdist worker: did it run all its tests?


def _weak(config: pytest.Config) -> str:
    return weak_mode(str(config.getini("mockkit_weak")).strip().lower(), "ini mockkit_weak")


def _judge(request: pytest.FixtureRequest, kit: Kit, weak: str) -> None:
    """A test that passed: does it check anything, and which requests does it look at? (weak.py)"""
    code = _code_of(request)
    nothing, seen = judge(kit, *code)
    if weak != "off":
        request.node.user_properties += [(_NOTE, f"{request.node.nodeid}: {t}") for t in sent_twice(kit, *code)]
    if weak == "off":  # it says nothing against itself, and what it looks at still counts for the others
        seen, nothing = seen._replace(unlooked=[]), ""
    request.config.stash.setdefault(_REQUESTS, {})[request.node.nodeid] = seen
    if nothing and weak == "note":
        request.node.user_properties.append((_NOTE, f"{request.node.nodeid}: weak test: {nothing}"))
    elif nothing:
        raise MockError(f'weak test: {nothing}\n(weak="off" on the marker, ini mockkit_weak: docs/which-mock.md)')


def _whole_run(session: pytest.Session) -> bool:
    """Did this run hold every test? Of a part of them nothing can be said: the test that looks may be in the rest."""
    config, option = session.config, session.config.option
    if session.testsfailed or session.shouldstop or session.shouldfail or config.stash.get(_DESELECTED, None):
        return False
    if option.keyword or option.markexpr or option.collectonly or option.ignore or option.ignore_glob:
        return False
    workers: list[bool] = config.stash.get(_WORKERS, [])
    if not all(workers):
        return False
    given = [str(a) for a in config.args]
    if any("::" in a or not Path(config.invocation_params.dir, a).is_dir() for a in given):
        return False
    folders = {Path(config.invocation_params.dir, a).resolve() for a in given}
    root = config.rootpath.resolve()
    wanted = [root / t for t in config.getini("testpaths")] or [root]
    if folders == {root / "tests"}:  # `pytest tests`, with no testpaths set
        wanted = wanted if config.getini("testpaths") else [root / "tests"]
    return all(any(w == f or f in w.parents for f in folders) for w in wanted)


@pytest.hookimpl(tryfirst=True)  # before the terminal writes its summary
def pytest_sessionfinish(session: pytest.Session) -> None:
    config = session.config
    if hasattr(config, "workeroutput"):  # a pytest-xdist worker: the controller sees all of them
        config.workeroutput["mockkit"] = [
            {test: tuple(seen) for test, seen in config.stash.get(_REQUESTS, {}).items()},
            not config.stash.get(_DESELECTED, None),
        ]
        return
    weak = _weak(config)
    if weak == "off" or not _whole_run(session):
        return
    config.stash[_UNSEEN] = unseen(config.stash.get(_REQUESTS, {}))
    if config.stash[_UNSEEN] and weak == "fail" and session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


_UNSEEN = pytest.StashKey[list[str]]()


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any) -> None:
    sent = getattr(node, "workeroutput", {}).get("mockkit")
    if sent is None:  # it crashed
        node.config.stash.setdefault(_WORKERS, []).append(False)
        return
    tests, whole = sent
    node.config.stash.setdefault(_WORKERS, []).append(whole)
    node.config.stash.setdefault(_REQUESTS, {}).update(
        {test: Seen([tuple(u) for u in unlooked], looked) for test, (unlooked, looked) in tests.items()}
    )


def _code_of(request: pytest.FixtureRequest) -> tuple[Any, Fixtures]:
    """The test function and the functions of its fixtures, to see whether one of them checks something."""
    node: Any = request.node
    info = node._fixtureinfo
    found = {name: defs[-1].func for name, defs in info.name2fixturedefs.items() if defs}
    asked = {*info.argnames, *(n for m in node.iter_markers("usefixtures") for n in m.args)}
    return node.obj, Fixtures({name: (fn, name in asked) for name, fn in found.items()})


def _limits(config: pytest.Config) -> bool | str:
    text = str(config.getini("mockkit_limits")).strip().lower()
    words = {**dict.fromkeys(("1", "yes", "true", "on"), True), **dict.fromkeys(("0", "no", "false", "off"), False)}
    return mode(words.get(text, text), "ini mockkit_limits")  # the words pytest takes for its own on/off options


def own_file(node: Any) -> Path | None:
    """The mock file a test gets when its marker names none: `<mocks dir>/<test file>/<test>.json` (or `.jsonnet`) next
    to the test file, `<Class>__<test>.json` for a method. All parameter sets of a parametrized test share it."""
    path = getattr(node, "path", None)
    if path is None or not isinstance(node, pytest.Function):
        return None
    parts = [n.name for n in node.listchain() if isinstance(n, pytest.Class)]  # not from the node id: a
    parts.append(getattr(node, "originalname", None) or node.name.split("[")[0])  # parameter id may hold "::"
    folder = Path(path).parent / str(node.config.getini("mockkit_mocks_dir")) / Path(path).stem
    return either(folder / ("__".join(parts) + ".json"))


def _hosts(marker: Any) -> Any:
    given = marker.kwargs.get("hosts", ())
    return [given] if isinstance(given, str) else given


def _values(marker: Any) -> dict[str, Any] | None:
    """`values={...}` of a marker: the arguments of its Jsonnet files."""
    given = marker.kwargs.get("values")
    if given is not None and not (isinstance(given, dict) and all(isinstance(k, str) for k in given)):
        raise MockError(f'values= takes a dict of names to JSON values, e.g. {{"status": "paid"}}; got {given!r}')
    return given


_CHECKED = pytest.StashKey[set]()
_DESELECTED = pytest.StashKey[set]()


def pytest_deselected(items: list[pytest.Item]) -> None:
    for item in items:  # per test file: tests left out of one file say nothing about the others
        item.config.stash.setdefault(_DESELECTED, set()).add(getattr(item, "path", None))


def _markers(node: Any) -> list[Any]:
    """The `mockkit` markers that apply to a test, closest first. A `no_mockkit` marker on the way out ends the
    list: what a file says beyond it does not reach the test."""
    out: list[Any] = []
    if any(m.name == "no_mockkit" for m in getattr(node, "own_markers", ())):
        return out  # on the test itself, or on one of its parameter sets (pytest lists those last)
    for m in node.iter_markers():
        if m.name == "no_mockkit":
            break
        if m.name == "mockkit":
            out.append(m)
    return out


def _mocks_on(item: Any) -> bool:
    """Are the mocks on for this test? With a `mockkit` marker, with the `mockkit` fixture among its arguments
    (or those of its fixtures), or with ini `mockkit_auto`. A `no_mockkit` marker turns them off; when both
    markers apply, the nearer one wins (a test's own over its class's, a class's over its module's)."""
    if "mockkit" in getattr(item, "fixturenames", ()):
        return True  # pytest runs a fixture the test asks for, whatever a marker says
    if any(m.name == "no_mockkit" for m in getattr(item, "own_markers", ())):
        return False  # on the test itself or on one parameter set: off, also next to a `mockkit` marker
    for m in item.iter_markers():  # closest first: the nearer of `mockkit` and `no_mockkit` decides
        if m.name in ("mockkit", "no_mockkit"):
            return bool(m.name == "mockkit")
    return bool(item.config.getini("mockkit_auto")) and isinstance(item, pytest.Function)


def _uses_own_file(item: Any) -> bool:
    """Does this test load the file found by its name? Only when the mocks are on for it and no marker names a
    file. Otherwise that file would sit there unused."""
    return _mocks_on(item) and not any(m.args for m in _markers(item))


def _content_files(mock_file: Path, seen: frozenset[Path] = frozenset(), values: Any = None) -> set[Path]:
    """Files a mock file uses: those it includes or imports, the answers of its stubs (`response_file`, `body_file`,
    `{"$file": ...}`) and bucket content."""
    out = set(imports(mock_file)) if is_jsonnet(mock_file) else set()
    doc = peek(mock_file, values)
    names = doc.get("include", [])
    for name in [names] if isinstance(names, str) else names if isinstance(names, list) else []:
        under = (mock_file.parent / str(name)).resolve()
        if under not in seen:
            out |= {under, *_content_files(under, seen | {under})}
    named: list[Any] = []
    for section in ("resources", "expect"):
        part = doc.get(section)
        buckets = part.get("buckets") if isinstance(part, dict) else None
        for objects in buckets.values() if isinstance(buckets, dict) else ():
            for body in objects.values() if isinstance(objects, dict) else ():
                named += [body.get("file"), body.get("$file")] if isinstance(body, dict) else []
    for section in ("aws", "http"):
        for stub in doc[section] if isinstance(doc.get(section), list) else ():
            if isinstance(stub, dict):
                named += [stub.get("response_file"), stub.get("body_file")]
                named += [x for part in ("match", "response") for x in _files_in(stub.get(part))]
    return out | {(mock_file.parent / name).resolve() for name in named if isinstance(name, str)}


def _files_in(v: Any) -> Iterator[Any]:
    """The names in `{"$file": name}`, at any depth."""
    if isinstance(v, dict):
        yield v.get("$file")
    for x in v.values() if isinstance(v, dict) else v if isinstance(v, list) else ():
        yield from _files_in(x)


def _no_orphans(request: pytest.FixtureRequest) -> None:
    """A JSON file in a test file's own mock folder that none of its tests uses is a mistake: a misspelled name, or
    a test that was renamed. Without this check such a file is silently not used. Checked once per test file, with
    the first of its tests that uses mockkit; not when only some tests were selected (-k, -m, a node id)."""
    config, path = request.config, Path(request.node.path)
    folder = path.parent / str(config.getini("mockkit_mocks_dir")) / path.stem
    done = config.stash.setdefault(_CHECKED, set())
    if folder in done:
        return
    picked = path in config.stash.get(_DESELECTED, set()) or any(
        "::" in str(a) and (Path(config.invocation_params.dir) / str(a).split("::")[0]).resolve() == path.resolve()
        for a in config.args
    )
    if picked or not folder.is_dir():
        done.add(folder)
        return
    used: dict[Path, list[Any]] = {}  # file -> the values its tests give it
    names = []
    off: dict[str, bool] = {}  # file name -> its test is marked no_mockkit
    for item in request.session.items:
        if getattr(item, "path", None) != request.node.path:
            continue
        own = own_file(item)
        if own is not None and _uses_own_file(item):
            names.append(own.name)
            given = next((_values(m) for m in _markers(item) if "values" in m.kwargs), None)
            used.setdefault(own.resolve(), []).append(given)
        elif own is not None and not _mocks_on(item):
            off[own.name] = item.get_closest_marker("no_mockkit") is not None
        for m in _markers(item):
            for f in m.args:
                if isinstance(f, (str, Path)):
                    used.setdefault((path.parent / str(f)).resolve(), []).append(_values(m))
    reached = set(used)
    for f, all_values in used.items():
        if f.parent == folder.resolve() and f.exists() and not is_jsonnet(f):
            import json

            try:
                json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:  # said here: the test that owns the file may be skipped
                raise MockError(f"mock file {f}: {e}") from None
        for given in all_values if is_jsonnet(f) else [None]:  # other values may include other files
            reached |= _content_files(f, values=given)
    orphans = sorted(
        f.name for kind in ("*.json", "*.jsonnet") for f in folder.glob(kind) if f.resolve() not in reached
    )
    if not orphans:
        done.add(folder)  # only a clean folder is remembered: the error is raised for every test of the file,
    if orphans:  # so an xfail mark or a rerun of the first test cannot hide it
        hint = "".join(
            f" {n} belongs to a test marked no_mockkit."
            if off[n]
            else f" {n} belongs to a test that runs without the mocks: mark it @pytest.mark.mockkit, or set "
            f"mockkit_auto = true."
            for n in orphans
            if n in off
        )
        raise MockError(
            f"{folder}: no test in {path.name} uses {orphans}. A mock file is found by its test's name "
            f"({', '.join(dict.fromkeys(sorted(names))) or 'here: none'}); rename the file, name it in a marker, "
            f"or delete it.{hint}"
        )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, Any, None]:
    """The mock file's `expect` checks run when the test body has passed, with the mocks still on, so a broken
    expectation is a failure of the test itself (and an xfail test stays an xfail)."""
    item.stash[_IN_TEST] = True
    if (told := item.stash.get(_STORY, None)) is not None:
        told.in_test = True
    outcome: Any = yield
    kit, story = item.stash.get(_KIT, None), item.stash.get(_STORY, None)  # also `request.getfixturevalue("story")`
    if kit is not None and outcome.excinfo is None:
        try:
            if story is not None and not item.get_closest_marker("xfail") and only_words(getattr(item, "obj", None)):
                pytest.skip(PLANNED)
            if story is not None:
                story.check_steps()
            kit.check_expect()
        except BaseException as e:
            outcome.force_exception(e)


def _env(request: pytest.FixtureRequest) -> dict[str, str]:
    """`env={...}` from the mockkit markers, the closest marker winning. "{url}" is replaced with the HTTP server URL
    once it runs (plain text replace, so other braces are kept)."""
    env: dict[str, str] = {}
    for m in reversed(list(_markers(request.node))):
        if "env" not in m.kwargs:
            continue
        given = m.kwargs["env"]
        if not isinstance(given, dict) or not all(
            isinstance(k, str) and k and "=" not in k and "\x00" not in k and isinstance(v, str) and "\x00" not in v
            for k, v in given.items()
        ):
            raise MockError(
                f'env= takes a dict of names to text, e.g. env={{"PAY_URL": "{{url}}"}}; a name is not empty and has '
                f"no '=' or null character, and a value has no null character; got {given!r}"
            )
        env.update(given)
    return env


def _fill(request: pytest.FixtureRequest, kit: Kit) -> None:
    """The message goes with the test report (so pytest-xdist workers send it too) and is printed at the end of the
    run: a warning would become an error under `filterwarnings = error`."""
    if not kit.files:
        if kit.aws.suggested or kit.http.unmatched:
            note = f"{request.node.nodeid}: --mockkit-fill needs a mock file in the marker to write to"
            request.node.user_properties.append((_FILL, note))
        return
    added, left = kit.write_suggestions()
    if kit.to_copy:
        name = kit.files[0].name
        note = f"{request.node.nodeid}: mockkit does not write into Jsonnet. Copy into {name}:\n{kit.to_copy}"
        request.node.user_properties.append((_FILL, note))
    for n, path in enumerate(kit.files):
        try:  # from the project root, so mocks/x.json in two folders are two lines; ".." resolved
            name = Path(os.path.normpath(path)).relative_to(request.config.rootpath).as_posix()
        except ValueError:
            name = Path(os.path.normpath(path)).as_posix()
        if n > 0:  # other files are only read; their $todo stubs were left out of this test
            added, left = 0, kit.todo_in(path)
        if added or left:
            request.node.user_properties.append((_FILL, f"{name}\t{added}\t{left}"))


_FILL = "mockkit-fill"
_NOTE = "mockkit-note"  # with the report, like _FILL: pytest-xdist workers send it, and no warning is raised


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if report.when == "teardown":
        _SEEN.update(dict.fromkeys(str(v) for k, v in report.user_properties if k == _NOTE))
    notes = [str(v) for k, v in report.user_properties if k == _FILL]
    if notes and report.when == "teardown":
        _NOTES.extend(notes)


_NOTES: list[str] = []
_SEEN: dict[str, None] = {}  # each note once, in the order of the tests


def pytest_terminal_summary(terminalreporter: Any) -> None:
    lines = terminalreporter.config.stash.get(_UNSEEN, [])
    if lines:
        fails = _weak(terminalreporter.config) == "fail"
        terminalreporter.write_sep("=", "mockkit: requests no test looks at", red=fails, yellow=not fails, bold=True)
        terminalreporter.write_line("A wrong request to these passes every test of this run:")
        for line in lines:
            terminalreporter.write_line(line)
        terminalreporter.write_line(HINT)
        if fails:
            terminalreporter.write_line("The run fails because of this (exit code 1).", red=True)
    if _SEEN:
        terminalreporter.write_sep("-", "mockkit notes")
        for note in _SEEN:
            terminalreporter.write_line(note)
        _SEEN.clear()
    if not _NOTES:
        return
    terminalreporter.write_sep("-", "mockkit fill")
    added: dict[str, int] = {}  # one line per file: stubs added by all tests, and the latest $todo count
    left: dict[str, int] = {}
    for note in _NOTES:
        parts = note.split("\t")
        if len(parts) != 3:  # "needs a mock file in the marker"
            terminalreporter.write_line(note)
            continue
        added[parts[0]] = added.get(parts[0], 0) + int(parts[1])
        left[parts[0]] = int(parts[2])
    for name, n in added.items():
        if n:
            terminalreporter.write_line(f"added {n} stub{'s' if n != 1 else ''} to {name} ({left[name]} $todo left)")
        else:
            terminalreporter.write_line(f"{name}: {left[name]} $todo left")
    if any(left.values()):
        terminalreporter.write_line("Fill in each $todo in these files, then run again.")
    _NOTES.clear()


@pytest.fixture
def story(request: pytest.FixtureRequest, mockkit: Kit) -> Iterator[Story]:
    """Given / when / then in business words; see mockkit.story."""
    st = Story(
        mockkit,
        base=Path(request.node.path).parent,
        root=Path(request.config.rootpath),
        mocks_dir=str(request.config.getini("mockkit_mocks_dir")),
    )
    check_feature(request.node)
    st.in_test = request.node.stash.get(_IN_TEST, False)
    request.node.stash[_STORY] = st
    yield st
    if request.node.stash.get(_FAILED, False):  # failed, skipped or xfailed: that outcome stands
        return
    try:
        st.check_results()  # an action's error that no Then looked at
    except BaseException:
        request.node.stash[_FAILED] = True  # so the mockkit teardown neither records nor adds unused-stub noise
        raise
    if mockkit.strict:
        try:
            st.check_flow()  # a consumer no message reached, a message nobody was given
        except BaseException:
            request.node.stash[_FAILED] = True
            raise
        st.attribute_late_problems()  # before the mockkit fixture's teardown checks report them


# -- tests written in JSON: `*.cases.json`, `*.cases.jsonnet` (see cases.py) ------------------------------------------


def pytest_collect_file(file_path: Path, parent: pytest.Collector) -> pytest.Collector | None:
    if file_path.name.endswith((".cases.json", ".cases.jsonnet")):
        return CasesFile.from_parent(parent, path=file_path)
    return None


class CasesFile(pytest.File):
    """One `*.cases.json` file: each case in it is a test."""

    def collect(self) -> Iterator[pytest.Item]:
        from . import cases

        try:
            loaded = cases.load(self.path)
        except MockError as e:
            raise self.CollectError(str(e)) from None
        for c in loaded:
            yield CaseItem.from_parent(self, name=c.name, case=c)


class CaseItem(pytest.Item):
    def __init__(self, *, case: Any, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.case = case

    def runtest(self) -> None:
        from . import cases

        notes = cases.run(
            self.case,
            settle=float(self.config.getini("mockkit_settle")),
            limits=_limits(self.config),
            complete_answers=bool(self.config.getini("mockkit_complete_answers")),
            strict_age=self.config.getoption("mockkit_strict_age"),
            weather=_weather(self),
            leave=self.config.getini("mockkit_leave"),
            sleep=str(self.config.getini("mockkit_sleep")).strip().lower(),
            seen=self.config.stash.setdefault(_REQUESTS, {}),
        )
        self.user_properties += [(_NOTE, n) for n in notes]

    def reportinfo(self) -> tuple[Path, int, str]:
        return self.path, 0, f"case: {self.case.name}"

    def repr_failure(self, excinfo: Any, style: Any = None) -> Any:
        from .cases import CaseFailed

        if isinstance(excinfo.value, (CaseFailed, MockError)):
            return str(excinfo.value)  # the message names the case, the input and the first difference
        return super().repr_failure(excinfo, style)
