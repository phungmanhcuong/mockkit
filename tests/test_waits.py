"""`sleep="skip"`: the code does not wait, the clock of the test moves on, and `mockkit.waits` holds the seconds."""

import asyncio
import threading
import time

import pytest

from mockkit import Kit, MockError

APP = """
import asyncio, time
from time import sleep
from time import sleep as pause
from asyncio import sleep as nap
def patient(): time.sleep(1); sleep(20); pause(300)
async def calm(): await asyncio.sleep(4); return await nap(5, "slept")
"""


@pytest.fixture
def app(tmp_path, monkeypatch):
    tmp_path.joinpath("sleepy_app.py").write_text(APP)
    monkeypatch.syspath_prepend(tmp_path)
    import sleepy_app

    return sleepy_app


def test_every_way_to_sleep_is_skipped_and_noted(app):
    start = time.perf_counter()
    with Kit(sleep="skip") as kit:
        app.patient()
        assert asyncio.run(app.calm()) == "slept"
        assert kit.waits == [1, 20, 300, 4, 5]
        assert kit.clock.elapsed() == 330
    assert time.perf_counter() - start < 1


def test_afterwards_python_sleeps_again(app):
    real = time.sleep
    with Kit(sleep="skip"):
        assert time.sleep is not real and app.sleep is not real
        kept = time.sleep
    assert time.sleep is real and app.sleep is real and app.pause is real and asyncio.sleep is app.nap
    start = time.perf_counter()
    kept(0.05)  # what somebody kept is real again, too
    assert time.perf_counter() - start >= 0.04


def test_without_skip_nothing_changes(app):
    real = time.sleep
    with Kit() as kit:
        assert time.sleep is real and kit.waits == []


def test_a_delayed_message_comes_while_the_code_waits(app):
    with Kit(sleep="skip") as kit:
        seen = []
        kit.clock.listeners.append(lambda: seen.append(kit.clock.elapsed()))
        app.patient()
        assert seen == [1, 21, 321]


@pytest.mark.parametrize(("seconds", "error"), [(-1, ValueError), ("1", TypeError), (None, TypeError)])
def test_a_wrong_number_is_pythons_error(seconds, error):
    with Kit(sleep="skip") as kit:
        with pytest.raises(error):
            time.sleep(seconds)
        assert kit.waits == []


def test_a_library_that_is_not_waiting_for_the_code_really_waits(tmp_path):
    """Its server would spin, or answer too early."""
    library = compile("import time\ndef go(): time.sleep(0.05)", threading.__file__, "exec")
    retries = {"__name__": "tenacity.nap"}
    names = {"__name__": "some_server.loop"}
    exec(library, names)
    exec(library, retries)
    with Kit(sleep="skip") as kit:
        start = time.perf_counter()
        names["go"]()
        assert time.perf_counter() - start >= 0.04 and kit.waits == []
        retries["go"]()
        assert kit.waits == [0.05]


def test_a_loop_that_waits_for_a_thread_ends():
    done = threading.Event()
    with Kit(sleep="skip"):
        threading.Timer(0.05, done.set).start()
        while not done.is_set():
            time.sleep(1)


def test_two_kits_inside_each_other():
    with Kit(sleep="skip") as outer:
        with Kit(sleep="skip") as inner:
            time.sleep(1)
        time.sleep(2)
        assert (outer.waits, inner.waits) == ([2], [1])


def test_a_kit_that_does_not_start_leaves_nothing_behind():
    real = time.sleep
    with pytest.raises(MockError), Kit(sleep="skip", moto=["sqs"]) as kit:
        kit.stub("sqs.NoSuch")
    assert time.sleep is real
    with pytest.raises(MockError, match="sleep=: 'skpi' is not one of real, skip"):
        Kit(sleep="skpi")


def test_marker_and_ini(pytester):
    pytester.makepyfile(
        "import time, pytest\n"
        "def test_a(mockkit):\n    time.sleep(3)\n    assert mockkit.waits == [3]\n"
        '@pytest.mark.mockkit(sleep="real")\ndef test_b(mockkit):\n    time.sleep(0)\n    assert mockkit.waits == []\n'
    )
    pytester.makeini("[pytest]\nmockkit_sleep = skip\n")
    pytester.runpytest("-p", "no:cacheprovider").assert_outcomes(passed=2)
    pytester.makeini("[pytest]\n")
    pytester.runpytest("-p", "no:cacheprovider").assert_outcomes(passed=1, failed=1)
    pytester.makeini("[pytest]\nmockkit_sleep = often\n")
    out = pytester.runpytest("-p", "no:cacheprovider")
    assert out.ret != 0 and "ini mockkit_sleep: 'often' is not one of real, skip" in out.stderr.str()


def test_a_case_in_json_does_not_wait_either(pytester):
    pytester.makepyfile(slow_app="import time\ndef go():\n    time.sleep(50)\n    return 1\n")
    pytester.path.joinpath("a.cases.json").write_text(
        '{"call": "slow_app:go", "path": ["."], "cases": [{"name": "x", "input": [], "output": 1}]}'
    )
    pytester.makeini("[pytest]\nmockkit_sleep = skip\n")
    pytester.runpytest("-p", "no:cacheprovider").assert_outcomes(passed=1)
