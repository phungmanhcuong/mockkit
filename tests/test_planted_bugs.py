"""Roadmap 3.4: the tests have teeth. Each row plants one bug in a copy of `src/` and runs the test that is named for
it; that test must fail. A control run on the unchanged copy must pass, so a failure is the bug's, not the setup's.

Every row is a behaviour added or fixed by the roadmap."""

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
    (
        "fifo-group-not-blocked",
        "src/mockkit/flow.py",
        "return any(e.fifo_group == m.fifo_group for e in earlier)",
        "return False",
        "tests/test_poller_fifo.py::test_a_hidden_message_blocks_its_group_until_the_clock_gets_there",
    ),
    (
        "poller-leaves-the-message-in-moto",
        "src/mockkit/story.py",
        'for m in handled:\n            self._moto(m, "delete")',
        "for m in handled:\n            pass",
        "tests/test_poller_moto.py::test_a_handled_message_is_deleted_from_the_moto_queue",
    ),
    (
        "delayed-message-forgotten",
        "src/mockkit/story.py",
        "problems += [self._hidden(m) for m, _ in self._waiting.hidden]",
        "pass",
        "tests/test_flow_delays.py::test_a_delayed_message_the_clock_never_reached_fails_the_flow_and_is_named",
    ),
    (
        "backoff-not-recorded",
        "src/mockkit/aws.py",
        "waited += float(retry)  # what",
        "waited += 0.0  # what",
        "tests/test_retry_backoff.py::test_the_wait_is_the_one_botocore_asks_for",
    ),
    (
        "filter-policy-ignored",
        "src/mockkit/router.py",
        "accepts = matcher is None or matcher.matches(attributes, message)",
        "accepts = True",
        "tests/test_router_functions.py::test_a_filter_policy_decides_what_a_subscribed_function_gets",
    ),
    (
        "sns-envelope-missing",
        "src/mockkit/events.py",
        'm = _sqs(f"https://sqs/{account}/{name}", held.body, attrs,',
        'm = _sqs(f"https://sqs/{account}/{name}", json.loads(held.body).get("Message", held.body), attrs,',
        "tests/test_router_queues.py::test_a_message_published_to_a_topic_reaches_the_subscribed_queue_in_an_sns_envelope",
    ),
    (
        "multipart-upload-silent",
        "src/mockkit/events.py",
        'S3_CALLS = ("PutObject", "CopyObject", "CompleteMultipartUpload",',
        'S3_CALLS = ("PutObject", "CopyObject",',
        "tests/test_router_producers.py::test_copies_and_uploads_in_parts_send_their_event",
    ),
    (
        "multipart-upload-silent-in-moto",
        "src/mockkit/router.py",
        "if event_name == names.OBJECT_CREATED_PUT_EVENT and key.multipart is not None:",
        "if key.multipart is not None:",
        "tests/test_router_producers.py::test_a_9_mb_upload_fileobj_triggers_the_s3_handler",
    ),
    (
        "disabled-rule-delivers",
        "src/mockkit/router.py",
        'return rule.state != "DISABLED" and bool(',
        "return bool(",
        "tests/test_router_functions.py::test_a_disabled_rule_and_a_schedule_match_no_event",
    ),
    (
        "dropped-message-is-silent",
        "src/mockkit/story.py",
        "problems = [self._refusal(r) for r in lost]",
        "problems: list[str] = []",
        "tests/test_router_queues.py::test_a_filter_policy_that_does_not_match_delivers_nothing_and_fails_the_test",
    ),
    (
        "stream-checkpoint-highest",
        "src/mockkit/flow.py",
        "at = min(numbers.index(str(ident)) for ident in named)",
        "at = max(numbers.index(str(ident)) for ident in named)",
        "tests/test_sources_streams.py::test_the_checkpoint_of_a_partial_batch_response",
    ),
    (
        "stream-failed-batch-does-not-block",
        "src/mockkit/flow.py",
        "waiting.insert(0, _Batch(left, tries))",
        "self.records[shard] += left",
        "tests/test_sources_streams.py::test_a_failing_batch_holds_up_its_shard_and_no_other",
    ),
    (
        "stream-record-of-a-no-op-write",
        "src/mockkit/sources.py",
        'if view == "NEW_AND_OLD_IMAGES" and old == new:',
        "if False:",
        "tests/test_sources_streams.py::test_a_dynamodb_stream_handler_gets_the_writes_of_the_step",
    ),
    (
        "http-answer-unchecked",
        "src/mockkit/sources.py",
        "    if bad:",
        "    if False:",
        "tests/test_sources.py::test_the_parts_each_front_door_needs",
    ),
    (
        "weather-strikes-every-time",
        "src/mockkit/weather.py",
        "return self._chances[effect, on] == self._drawn(effect, on)",
        "return True",
        "tests/test_weather_rules.py::test_each_effect_strikes_once_for_each_target",
    ),
    (
        "weather-stale-with-consistent-read",
        "src/mockkit/weather.py",
        'return any(p.get("ConsistentRead") for p in (request, *parts))',
        "return False",
        "tests/test_weather_rules.py::test_every_kind_of_write_can_be_seen_late_by_every_kind_of_read",
    ),
    (
        "weather-eats-the-stub",
        "src/mockkit/weather.py",
        "self._late.setdefault(call.target, []).append((group, _bare(as_json), done[0]))",
        "pass",
        "tests/test_weather_rules.py::test_the_rest_may_come_back_among_new_entries_with_another_id",
    ),
    (
        "weather-reorders-fifo",
        "src/mockkit/weather.py",
        'return self._applies(effect, kind) and not consumer.source.endswith(".fifo")',
        "return self._applies(effect, kind)",
        "tests/test_weather_rules.py::test_a_fifo_queue_keeps_its_order_and_gives_each_message_once",
    ),
    (
        "strict-pages-any-token",
        "src/mockkit/aws.py",
        "if want in (sent, _without_accounts(sent)):",
        "if True:",
        "tests/test_strict_pages.py::test_another_token_gets_no_page",
    ),
    (
        "service-fault-is-500",
        "src/mockkit/aws.py",
        'if _SESSION.get_service_data(sm.service_name)["shapes"][shape.name].get("fault"):',
        "if False:",
        "tests/test_error_status_table.py::test_codes_aws_sdks_retry_are_retried_with_their_documented_status",
    ),
    (
        "async-body",
        "src/mockkit/aws.py",
        "    if not is_async:\n        return StreamingBody(",
        "    if True:\n        return StreamingBody(",
        "tests/test_async_answers.py::test_a_body_can_be_awaited",
    ),
    (
        "expect-no-stub-any-thread",
        "src/mockkit/__init__.py",
        "(self.any_thread or thread == self.thread)",
        "True",
        "tests/test_expect_no_stub.py::test_a_call_of_another_thread_is_not_forgiven",
    ),
    (
        "limit-per-table-only",
        "src/mockkit/limits.py",
        'yield "", sum(len(node) for _, node in found if isinstance(node, (list, dict)))',
        'yield "", 0',
        "tests/test_limits.py::test_each_table_in_a_batch_is_checked_alone_and_then_all_tables_together",
    ),
    (
        "limit-hint-in-the-aws-message",
        "src/mockkit/aws.py",
        'parsed["ResponseMetadata"]["HTTPHeaders"]["x-mockkit-limit"] = over["hint"]',
        'parsed["Error"]["Message"] += over["hint"]',
        "tests/test_limits.py::test_at_the_limit_the_stub_answers_and_one_over_gets_the_aws_error",
    ),
    (
        "limit-refusal-not-named",
        "src/mockkit/__init__.py",
        "[*problems, *dict.fromkeys(self.aws.refused)]",
        "problems",
        "tests/test_limits_table.py::test_an_unused_stub_names_the_refusal_the_code_swallowed",
    ),
    (
        "limit-attributes-not-counted",
        "src/mockkit/limits.py",
        "yield key, k\n",
        "pass\n",
        "tests/test_limits_rules.py::test_message_attributes_count_with_name_type_and_value",
    ),
    (
        "deny-does-not-stop-the-call",
        "src/mockkit/aws.py",
        "        if denied:\n",
        "        if False:\n",
        "tests/test_permissions.py::test_a_function_that_writes_to_a_table_it_may_only_read_fails_and_the_error_names_the_action",
    ),
    (
        "policy-allows-what-it-does-not-name",
        "src/mockkit/access.py",
        "        if allowed:\n",
        "        if True:\n",
        "tests/test_permissions.py::test_the_same_function_with_a_read_only_policy",
    ),
    (
        "role-refuses-the-tests-own-reads",
        "src/mockkit/access.py",
        "return self.active and not self.in_role and tests_own()",
        "return False",
        "tests/test_permissions.py::test_the_tests_own_reads_are_not_the_roles",
    ),
    (
        "declared-region-ignored",
        "src/mockkit/scene.py",
        'kit.table(n, *t["items"], region=region, **{',
        'kit.table(n, *t["items"], **{',
        "tests/test_resource_places.py::test_a_client_in_the_wrong_region_gets_not_found",
    ),
    (
        "async-recording-not-awaited",
        "src/mockkit/aws.py",
        'if rec is not None and inspect.iscoroutinefunction(getattr(parsed.get(streaming), "read", None)):',
        "if False:",
        "tests/test_async_record.py::test_a_body_is_recorded_and_the_code_still_reads_it",
    ),
    (
        "mysql-missing-commit",
        "src/mockkit/__init__.py",
        "problems += self.mysql.missing_commits()",
        "pass",
        "tests/test_mysql_state.py::test_planted_a_missing_commit_fails_the_test",
    ),
    (
        "mysql-reader-refuses-writes",
        "src/mockkit/mysql.py",
        'if ctx["endpoint"].role == "reader":',
        "if False:",
        "tests/test_mysql_state.py::test_planted_writing_to_the_old_writer_after_a_failover",
    ),
    (
        "mysql-token-reads-the-clock",
        "src/mockkit/mysql.py",
        "why = iam_token_problem(given, user, want, m.clock.moments())",
        "why = iam_token_problem(given, user, want, time.time())",
        "tests/test_mysql_state.py::test_planted_a_token_cached_for_20_minutes",
    ),
    (
        "data-api-finished-transaction",
        "src/mockkit/rds.py",
        'max(self._open.get(request["transactionId"], 1) - 1, 0)',
        "1",
        "tests/test_data_api.py::test_a_finished_or_unknown_transaction_id_is_not_found",
    ),
    (
        "sigv4-host-not-signed",
        "src/mockkit/http.py",
        'if "host" not in names:',
        "if False:",
        "tests/test_sigv4_rules.py::test_host_and_x_amz_headers_must_be_signed_for_the_day_of_the_request",
    ),
    (
        "presigned-url-never-expires",
        "src/mockkit/http.py",
        "if age > int(expires):",
        "if False:",
        "tests/test_sigv4_rules.py::test_a_presigned_url_expires_when_the_clock_passes_its_time",
    ),
    (
        "stale-seq-no-accepted",
        "src/mockkit/opensearch_state.py",
        'if (int(seq), int(term)) != (old["seq"], old["term"]):',
        "if False:",
        "tests/test_opensearch_state.py::test_a_stale_if_seq_no_gives_409",
    ),
    (
        "serverless-list-ignored",
        "src/mockkit/opensearch_state.py",
        "    if not found:\n",
        "    if False:\n",
        "tests/test_opensearch_serverless.py::test_a_stored_script_call_fails_and_a_search_passes",
    ),
    (
        "cases-json-operator-partial",
        "src/mockkit/cases.py",
        'return diff(want, value, f"{path} (as JSON)", partial)',
        'return diff(want, value, f"{path} (as JSON)", True)',
        "tests/test_cases_strict.py::test_json_in_an_expected_output_is_exact_and_partial_relaxes_it",
    ),
    (
        "cases-input-mistake-is-the-expected-error",
        "src/mockkit/cases.py",
        "problem = _not_called(c, fn, args, kwargs, raised) if isinstance(raised, TypeError) else None",
        "problem = None",
        "tests/test_cases_strict.py::test_an_input_that_does_not_fit_the_function_is_an_input_error",
    ),
    (
        "duplicate-json-key-dropped",
        "src/mockkit/spec.py",
        "if len(out) != len(items):",
        "if False:",
        "tests/test_cases_strict.py::test_a_key_given_twice_in_a_mock_file_is_a_load_error",
    ),
    (
        "textract-token-parameters-ignored",
        "src/mockkit/jobs.py",
        "if earlier == request:",
        "if True:",
        "tests/test_jobs_ids.py::test_a_token_reused_with_other_parameters_is_the_aws_error",
    ),
    (
        "stub-mode-limit-row",
        "src/mockkit/data/limits.json",
        '"path": "PublishBatchRequestEntries",\n  "max": 10,',
        '"path": "PublishBatchRequestEntry",\n  "max": 10,',
        "conformance/test_conformance.py::test_mockkit_with_stubs_does_as_aws_did[sns.publish-batch.max-10]",
    ),
    (
        "stub-mode-error-status",
        "src/mockkit/aws.py",
        'status = shape.metadata.get("error", {}).get("httpStatusCode")',
        "status = 400",
        "conformance/test_conformance.py::test_mockkit_with_stubs_does_as_aws_did[s3.get-object.missing-key]",
    ),
    (
        "flow-one-receive-too-many",
        "src/mockkit/story.py",
        "if limit is None or m.receives < limit:",
        "if limit is None or m.receives <= limit:",
        "conformance/test_conformance.py::test_a_flow_consumer_is_handed_what_aws_delivered[sqs.dead-letter.after-max-receive]",
    ),
    (
        "snapshot-without-request-ids",
        "conformance/framework.py",
        'if not any(r.get("phase") == "case" for r in requests):',
        "if False:",
        "conformance/test_provenance.py::test_a_snapshot_without_request_ids_fails",
    ),
    (
        "xfail-not-counted",
        "tests/conftest.py",
        'for k in ("skipped", "xfailed"))',
        'for k in ("skipped", "skipped"))',
        "tests/test_ci_knobs.py::test_an_xfail_that_never_runs_is_a_failure_when_ci_says_so",
    ),
    (
        "guard-believes-any-label",
        "tools/dod_guard.py",
        "if actor.lower() not in who:",
        "if False:",
        "tests/test_dod_guard.py::test_a_label_that_does_not_cover_the_pull_request_fails",
    ),
    (
        "canary-believes-exit-0",
        "tools/run_proof.py",
        "if done.returncode == 1 else",
        "if True else",
        "tests/test_dod_run_proof.py::test_a_root_conftest_that_hides_a_failure_is_caught_three_ways",
    ),
    (
        "lock-misses-added-files",
        "tools/dodlock.py",
        "for f in sorted(new.keys() - old.keys())]",
        "for f in ()]",
        "tests/test_dodlock.py::test_verify",
    ),
    (
        "consumer-borrows-the-senders-role",
        "src/mockkit/story.py",
        "self.kit.aws.access.as_role(c.role)",
        "self.kit.aws.access.as_role()",
        "tests/test_roles.py::test_a_consumer_cannot_borrow_a_permission_of_the_function_before_it",
    ),
    (
        "environment-of-overlapping-functions",
        "src/mockkit/flow.py",
        "            if at < len(_RUNNING):",
        "            if False:",
        "tests/test_roles.py::test_functions_that_overlap_leave_neither_their_role_nor_their_environment_behind",
    ),
    (
        "meet-does-not-wait",
        "src/mockkit/races.py",
        "if self._came == self.count:",
        "if True:",
        "tests/test_races.py::test_meet_makes_the_lost_update_happen_every_time",
    ),
    (
        "two-conditional-writes-win",
        "src/mockkit/moto_backend.py",
        '_ATOMIC.get(event_name.split(".")[1]) or nullcontext()',
        "nullcontext()",
        "tests/test_races.py::test_moto_answers_these_services_one_request_after_the_other",
    ),
    (
        "included-stubs-come-first",
        "src/mockkit/spec.py",
        "out[section] = [*out.get(section, []), *under.pop(section)]",
        "out[section] = [*under.pop(section), *out.get(section, [])]",
        "tests/test_include.py::test_a_file_builds_on_another_and_wins_where_both_speak",
    ),
    (
        "thread-of-a-function-is-the-tests-own",
        "src/mockkit/access.py",
        "return bool(self._stacks if mine is None else mine)",
        "return bool(mine)",
        "tests/test_roles.py::test_the_thread_of_a_handler_in_the_test_file_is_not_the_tests_own",
    ),
    (
        "file-included-twice",
        "src/mockkit/spec.py",
        "if path.resolve() in how.done:",
        "if False:",
        "tests/test_include.py::test_a_file_that_two_files_include_counts_once",
    ),
    (
        "two-clients-made-at-once",
        "src/mockkit/races.py",
        "            with turn:\n",
        "            if True:\n",
        "tests/test_races.py::test_together_lets_one_thread_at_a_time_make_a_client",
    ),
    (
        "motos-extra-members",
        "src/mockkit/moto_backend.py",
        "            if parsed.get(member) == []:",
        "            if False:",
        "tests/test_simulators.py::test_an_answer_has_the_members_aws_sends_and_no_more",
    ),
    (
        "batch-one-key-twice",
        "src/mockkit/moto_backend.py",
        "                if one in seen:",
        "                if False:",
        "tests/test_simulators.py::test_a_batch_names_each_key_of_a_table_once",
    ),
    (
        "simulator-errors-guessed",
        "src/mockkit/simulators.py",
        "    except NotImplementedError as e:",
        "    except ZeroDivisionError as e:",
        "tests/test_simulators.py::test_what_no_simulator_does_is_said_and_not_guessed",
    ),
    (
        "lambda-too-large-code",
        "src/mockkit/data/limits.json",
        '"message": "{n} byte payload is too large for the Event',
        '"message": "Request is too large for the Event',
        "tests/test_limits_rules.py::test_a_lambda_payload_has_the_limit_of_its_invocation_type",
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
