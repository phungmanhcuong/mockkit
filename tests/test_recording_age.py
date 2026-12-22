"""Design P, the rest: a recording made with a botocore far from the installed one is noted at the end of the run and by
`mockkit doctor`; `--mockkit-strict-age[=DAYS]` makes it fail."""

import json
from datetime import date, timedelta

import botocore
import pytest

from mockkit import Kit, MockError
from mockkit.age import RELEASES_APART, doubts
from mockkit.cli import main

TODAY = date.today().isoformat()
STUB = {"service": "sqs", "operation": "ListQueues", "response": {}, "lenient": True}
FRESH = {"botocore": botocore.__version__, "date": TODAY, "mockkit": "0.11.0", "regions": ["us-east-1"]}
OLD = {**FRESH, "botocore": "1.20.0", "date": "2021-02-01"}


def write(folder, name="r.json", head=None):
    folder.joinpath(name).write_text(json.dumps({"aws": [STUB], **({"recorded": head} if head is not None else {})}))
    return folder / name


@pytest.mark.parametrize(
    "recorded,installed,says",
    [
        ("1.43.117", "1.43.117", None),
        ("1.43.10", f"1.43.{10 + RELEASES_APART}", None),
        ("1.43.10", f"1.43.{11 + RELEASES_APART}", f"at least {RELEASES_APART + 1} releases"),
        (f"1.43.{11 + RELEASES_APART}", "1.43.10", f"at least {RELEASES_APART + 1} releases"),  # an older one installed
        ("1.42.80", "1.43.5", None),  # 6 releases at least; how many 1.42 had is not in a version number
        ("1.42.80", f"1.43.{RELEASES_APART}", f"at least {RELEASES_APART + 1} releases"),
        ("1.41.80", "1.43.1", "2 minor versions"),
        ("1.43.1", "2.0.0", "another major version"),
        ("?", "1.43.1", "botocore version '?' is not readable"),
    ],
)
def test_how_far_apart_two_botocore_versions_may_be(monkeypatch, recorded, installed, says):
    monkeypatch.setattr(botocore, "__version__", installed)
    got = doubts({**FRESH, "botocore": recorded})
    assert (says is None and got == []) or (len(got) == 1 and says in got[0]), got


def test_days_count_only_when_a_limit_is_given():
    head = {**FRESH, "date": (date.today() - timedelta(days=31)).isoformat()}
    assert doubts(head) == [] and doubts(head, 31) == []
    assert "31 days ago; the limit is 30" in doubts(head, 30)[0]
    assert "age is unknown" in doubts({"botocore": botocore.__version__})[0]


def test_an_old_recording_loads_with_a_note(tmp_path):
    kit = Kit(write(tmp_path, head=OLD), settle=0)
    (note,) = kit.notes()
    assert (
        "r.json" in note and "botocore 1.20.0" in note and botocore.__version__ in note and "--mockkit-record" in note
    )
    assert Kit(write(tmp_path, head=FRESH), settle=0).notes() == Kit(write(tmp_path), settle=0).notes() == []


def test_strict_age_refuses_it(tmp_path):
    with pytest.raises(MockError, match="r.json.*botocore 1.20.0"):
        Kit(write(tmp_path, head=OLD), strict_age=True)
    old = {**FRESH, "date": "2021-02-01"}
    assert Kit(write(tmp_path, head=old), strict_age=True)
    with pytest.raises(MockError, match="days ago; the limit is 90"):
        Kit(write(tmp_path, head=old), strict_age=90)
    kit = Kit(write(tmp_path), strict_age=True)  # hand-written, or recorded before 0.11: nobody can tell
    assert "age unknown" in kit.notes()[0]


def test_a_new_recording_replaces_an_old_one_under_strict_age(tmp_path):
    assert Kit(write(tmp_path, head=OLD), strict_age=True, record=True).notes() == []


@pytest.fixture
def project(pytester):
    pytester.makeini("[pytest]\nfilterwarnings = error\n")
    write(pytester.path, "old.json", OLD)
    write(pytester.path, "new.json", FRESH)
    pytester.makepyfile(
        test_x="""
        import pytest
        @pytest.mark.mockkit("old.json")
        def test_old(): pass
        @pytest.mark.mockkit("old.json")
        def test_old_again(): pass
        @pytest.mark.mockkit("new.json")
        def test_new(): pass
        """
    )
    case = {"name": "n", "input": ["ab"], "output": 2, "mocks": "old.json"}
    (pytester.path / "one.cases.json").write_text(json.dumps({"call": "builtins:len", "cases": [case]}))
    return pytester


def test_the_end_report_names_it_once(project):
    result = project.runpytest("-p", "no:cacheprovider")
    result.assert_outcomes(passed=4)
    text = result.stdout.str()
    assert "mockkit notes" in text and text.count("botocore 1.20.0") == 1 and "new.json" not in text


def test_a_json_case_reports_it_too(project):
    result = project.runpytest("-p", "no:cacheprovider", "one.cases.json")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["*mockkit notes*", "*old.json*botocore 1.20.0*"])


def test_strict_age_on_the_command_line(project):
    result = project.runpytest("-p", "no:cacheprovider", "--mockkit-strict-age")
    result.assert_outcomes(passed=1, errors=2, failed=1)
    result = project.runpytest("-p", "no:cacheprovider", "--mockkit-strict-age=30", "test_x.py")
    result.assert_outcomes(passed=1, errors=2)


def test_a_path_is_not_taken_for_the_days(project):
    result = project.runpytest("-p", "no:cacheprovider", "--mockkit-strict-age", "test_x.py")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*--mockkit-strict-age=DAYS*test_x.py*"])


def test_doctor_says_which_to_record_again(tmp_path, capsys):
    write(tmp_path, "old.json", OLD)
    write(tmp_path, "new.json", FRESH)
    write(tmp_path, "plain.json")
    assert main(["doctor", str(tmp_path)]) == 0
    old, new, plain = capsys.readouterr().out.splitlines()
    assert "old.json" in old and "record again" in old and "minor versions" in old
    assert "new.json" in new and "record again" not in new
    assert "plain.json" in plain and "no recording header" in plain and "age unknown" in plain
