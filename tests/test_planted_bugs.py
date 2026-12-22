"""Roadmap 3.4: the tests have teeth. Each row plants one bug in a copy of `src/` and runs the test that is named for
it; that test must fail. A control run on the unchanged copy must pass, so a failure is the bug's, not the setup's.

Every row is a behaviour added or fixed by the roadmap (phases 0 to 3)."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# (id, file, old text, new text, the test that must catch it)
BUGS = [
    (
        "swallowed-no-stub",
        "src/mockkit/__init__.py",
        'kind in ("answer", "no stub")',
        'kind in ("answer",)',
        "tests/test_no_stub_always_fails.py::test_a_swallowed_no_stub_error_still_fails_the_test",
    ),
    (
        "status-from-model",
        "src/mockkit/aws.py",
        "return COMMON_STATUS.get(code, 400)",
        "return 400",
        "tests/test_error_status.py::test_service_unavailable_without_status_is_retried_by_a_standard_client",
    ),
    (
        "event-invoke-202",
        "src/mockkit/aws.py",
        'LAMBDA_NO_REPLY = {"Event": 202, "DryRun": 204}',
        "LAMBDA_NO_REPLY = {}",
        "tests/test_lambda_invoke_rules.py::test_event_invocation_answers_202_with_no_payload_whatever_the_stub_says",
    ),
    (
        "payload-parsed",
        "src/mockkit/aws.py",
        "if not isinstance(request, dict) or not members:",
        "if True:",
        "tests/test_lambda_invoke_rules.py::test_a_payload_is_matched_after_parsing",
    ),
    (
        "recording-header",
        "src/mockkit/aws.py",
        'doc["recorded"] = {',
        'doc["recorded_"] = {',
        "tests/test_recording_header.py::test_a_recording_carries_a_header",
    ),
    (
        "bulk-item-count",
        "src/mockkit/http.py",
        "if actions != len(items):",
        "if False:",
        "tests/test_opensearch.py::test_a_bulk_answer_with_fewer_items_than_actions_fails_the_test",
    ),
    (
        "iam-token-lifetime",
        "src/mockkit/rds.py",
        "if age > min(lifetime, IAM_TOKEN_LIFETIME):",
        "if False:",
        "tests/test_iam_token.py::test_a_bad_token_is_refused_with_the_reason",
    ),
    (
        "iam-token-user",
        "src/mockkit/rds.py",
        'if q.get("DBUser") != user:',
        "if False:",
        "tests/test_iam_token.py::test_the_server_refuses_a_token_for_another_user_or_an_old_one",
    ),
    (
        "limit-off-by-one",
        "src/mockkit/limits.py",
        'over = got is not None and got > row["max"]\n            elif',
        'over = got is not None and got >= row["max"]\n            elif',
        "tests/test_limits.py::test_at_the_limit_the_stub_answers_and_one_over_gets_the_aws_error",
    ),
    (
        "limits-skipped",
        "src/mockkit/aws.py",
        "and limits.in_force(active):",
        "and False:",
        "tests/test_limits.py::test_a_request_over_the_limit_is_refused_before_moto_answers",
    ),
    (
        "enum-unchecked",
        "src/mockkit/aws.py",
        "if allowed and value not in allowed",
        "if False and value not in allowed",
        "tests/test_value_checks.py::test_a_value_the_model_does_not_list_fails_at_load_and_names_the_allowed_ones",
    ),
    (
        "poller-batch-not-returned",
        "src/mockkit/story.py",
        'failed, problem = batch, f"{type(e).__name__}: {e}"',
        "failed, problem = [], None",
        "tests/test_poller.py::test_when_the_function_raises_the_whole_batch_comes_back_with_a_higher_receive_count",
    ),
    (
        "poller-no-dead-letter",
        "src/mockkit/story.py",
        "if limit is None or m.receives < limit:",
        "if True:",
        "tests/test_poller.py::test_a_message_received_max_receive_count_times_moves_to_the_dead_letter_queue",
    ),
    (
        "poller-bad-response-ignored",
        "src/mockkit/story.py",
        "if not isinstance(items, list):\n            return batch, bad",
        "if not isinstance(items, list):\n            return [], None",
        "tests/test_poller.py::test_an_invalid_partial_batch_response_fails_the_whole_batch",
    ),
    (
        "async-retries-off",
        "src/mockkit/story.py",
        "if attempt == c.retries or isinstance(sys.exc_info()[1], MockError):",
        "if True:",
        "tests/test_async_retries.py::test_a_failing_function_is_called_three_times_in_all_with_retries_2",
    ),
    (
        "textract-pages-too-big",
        "src/mockkit/jobs.py",
        "PAGE = 1000",
        "PAGE = 100000",
        "tests/test_jobs.py::test_a_textract_job_goes_through_in_progress_to_succeeded_with_blocks",
    ),
    (
        "sigv4-signature-unchecked",
        "src/mockkit/http.py",
        "if not hmac.compare_digest(expected, signature):",
        "if False:",
        "tests/test_sigv4_verify.py::test_a_request_signed_with_other_credentials_does_not_match_and_says_why",
    ),
    (
        "require-sigv4-ignored",
        "src/mockkit/http.py",
        "            if refused:",
        "            if False:",
        "tests/test_sigv4_verify.py::test_require_sigv4_refuses_unsigned_and_wrongly_signed_requests_and_fails_the_test",
    ),
    (
        "cases-output-not-compared",
        "src/mockkit/cases.py",
        "    found = diff(c.output, actual, partial=c.partial)",
        "    found = None",
        "tests/test_cases.py::test_a_wrong_output_fails_and_shows_case_input_expected_and_actual",
    ),
    (
        "cases-raises-ignored",
        "src/mockkit/cases.py",
        "        why = _error_matches(raised, c.raises)\n        return why",
        "        return None",
        "tests/test_cases.py::test_a_wrong_error_type_message_or_no_error_fails",
    ),
    (
        "stub-region-ignored",
        "src/mockkit/aws.py",
        'if e.get("region") and e["region"] != region:',
        "if False:",
        "tests/test_region_scope.py::test_a_client_in_another_region_gets_no_answer_and_the_reason",
    ),
    (
        "strict-xfail-off",
        "pyproject.toml",
        "xfail_strict = true",
        "xfail_strict = false",
        "tests/test_ci_knobs.py::test_an_xfail_that_passes_fails_the_run",
    ),
]


def run(tree: Path, test: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in ("MOCKKIT_NO_SKIPS", "PYTEST_ADDOPTS")}
    env["PYTHONPATH"] = str(tree / "src")
    cmd = [sys.executable, "-m", "pytest", "-q", "-x", "-c", "pyproject.toml", "-p", "no:cacheprovider", test]
    return subprocess.run(cmd, cwd=tree, env=env, capture_output=True, text=True, timeout=300)


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    """A copy of the repository, so a planted bug never touches the real files and the real run's coverage."""
    dst = tmp_path_factory.mktemp("planted") / "repo"
    ignore = shutil.ignore_patterns(
        ".git", "__pycache__", ".venv", ".pytest_cache", ".mypy_cache", ".ruff_cache", "mutants"
    )
    shutil.copytree(ROOT, dst, ignore=ignore)
    return dst


def test_the_copy_imports_its_own_code_and_the_control_passes(tree):
    out = subprocess.run(
        [sys.executable, "-c", "import mockkit; print(mockkit.__file__)"],
        cwd=tree,
        env={**os.environ, "PYTHONPATH": str(tree / "src")},
        capture_output=True,
        text=True,
    )
    assert str(tree) in out.stdout, out.stdout + out.stderr
    done = run(tree, BUGS[0][4])
    assert done.returncode == 0, done.stdout[-800:]


@pytest.mark.parametrize("bug", BUGS, ids=[b[0] for b in BUGS])
def test_the_named_test_catches_the_planted_bug(tree, bug):
    name, rel, old, new, test = bug
    path = tree / rel
    original = path.read_text(encoding="utf-8")
    assert original.count(old) == 1, f"{name}: the text to change is not there exactly once in {rel}"
    path.write_text(original.replace(old, new), encoding="utf-8")
    try:
        done = run(tree, test)
    finally:
        path.write_text(original, encoding="utf-8")
    assert done.returncode != 0, f"{name}: {test} still passes with the bug planted:\n{done.stdout[-600:]}"
