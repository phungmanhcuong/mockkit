"""mockkit stories: given/when/then inside pytest, and the living document they produce. Written before the code."""

import json
import re

import pytest
import requests  # noqa: F401  loaded once: pytester in-process runs would re-import it and mix its classes

pytestmark = pytest.mark.usefixtures("weak_stubs")  # the stubs here are weak on purpose

STOCK = {
    "aws": [
        {
            "service": "dynamodb",
            "operation": "GetItem",
            "plain": True,
            "response": {"Item": {"pk": "SKU#kettle", "qty": 12}},
        }
    ]
}

SERVICE = """
import boto3

class OutOfStock(Exception):
    pass

def stock(sku):
    c = boto3.resource("dynamodb", region_name="ap-southeast-1").Table("inventory")
    item = c.get_item(Key={"pk": f"SKU#{sku}"}).get("Item")
    return int(item["qty"]) if item else None

def reserve(sku, n):
    available = stock(sku)
    if n > available:
        raise OutOfStock(f"{n} requested, {available} available")
    return available - n
"""


@pytest.fixture
def project(pytester, monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    pytester.makepyfile(service=SERVICE)
    (pytester.path / "mocks" / "stock").mkdir(parents=True)
    (pytester.path / "mocks" / "stock" / "kettles_12.json").write_text(json.dumps(STOCK))
    pytester.syspathinsert()
    return pytester


def run(project, body, *args):
    project.makepyfile(test_shop="import pytest\nimport service\nfrom mockkit.story import feature, Fact\n\n" + body)
    return project.runpytest("-p", "no:cacheprovider", "--strict-markers", *args)


# -- the API ------------------------------------------------------------------------------------------------------
def test_given_when_then_with_a_stub_named_by_business_fact(project):
    r = run(
        project,
        '''
@feature("Stock")
def test_refused(story):
    """A customer cannot reserve more kettles than are in stock."""
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    result = story.when("the customer reserves 50 kettles", service.reserve, "kettle", 50)
    with story.then("the reservation is refused as out of stock"):
        assert result.raised(service.OutOfStock)
''',
    )
    r.assert_outcomes(passed=1)


def test_when_returns_the_value_and_plain_asserts_keep_their_diff(project):
    r = run(
        project,
        """
def test_left(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    left = story.when("the customer reserves 5 kettles", service.reserve, "kettle", 5)
    with story.then("8 kettles are left"):
        assert left.value == 8
""",
    )
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(
        [
            "*assert 7 == 8*",
            "*Story*",
            "*Given 12 kettles are in stock*",
            "*When the customer reserves 5 kettles*",
            "*Then 8 kettles are left*",
        ]
    )


def test_failure_names_the_business_step(project):
    r = run(
        project,
        """
def test_left(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    left = story.when("the customer reserves 5 kettles", service.reserve, "kettle", 5)
    with story.then("8 kettles are left"):
        assert left.value == 8
    with story.then("the customer gets a receipt"):
        assert True
""",
    )
    out = r.stdout.str()
    assert re.search(r"✅ Given 12 kettles are in stock", out)
    assert re.search(r"❌ Then 8 kettles are left", out)
    assert "not run: Then the customer gets a receipt" not in out  # steps after a failure are unknown, not invented
    assert "(the test stopped here)" in out


def test_an_error_nobody_checks_still_fails(project):
    r = run(
        project,
        """
def test_unchecked(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    story.when("the customer reserves 50 kettles", service.reserve, "kettle", 50)
    with story.then("nothing is checked"):
        pass
""",
    )
    r.assert_outcomes(passed=1, errors=1)  # reported when the story ends (a later Then may still check it)
    r.stdout.fnmatch_lines(["*OutOfStock: 50 requested, 12 available*"])


def test_value_of_a_failed_action_raises_the_real_error(project):
    r = run(
        project,
        """
def test_value(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    left = story.when("the customer reserves 50 kettles", service.reserve, "kettle", 50)
    with story.then("some are left"):
        assert left.value > 0
""",
    )
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(["*OutOfStock: 50 requested, 12 available*"])


def test_with_block_form_for_multi_line_actions(project):
    r = run(
        project,
        """
def test_block(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    with story.when("the customer reserves 3 kettles, then 4 more") as result:
        service.reserve("kettle", 3)
        result.value = service.reserve("kettle", 4)
    with story.then("8 kettles are left after the second reservation"):
        assert result.value == 8
""",
    )
    r.assert_outcomes(passed=1)


def test_fact_keeps_the_text_and_the_data_in_one_place(project):
    r = run(
        project,
        """
def in_stock(sku, qty):
    stub = {"aws": [{"service": "dynamodb", "operation": "GetItem", "plain": True,
                     "response": {"Item": {"pk": f"SKU#{sku}", "qty": qty}}}]}
    return Fact(f"{qty} {sku}s are in stock", stub)

@pytest.mark.parametrize("qty", [3, 9])
def test_left(story, qty):
    story.given(in_stock("kettle", qty))
    left = story.when("the customer reserves 2 kettles", service.reserve, "kettle", 2)
    with story.then(f"{qty - 2} kettles are left"):
        assert left.value == qty - 2
""",
    )
    r.assert_outcomes(passed=2)


def test_unknown_stub_name_is_a_clear_error(project):
    r = run(
        project,
        """
def test_missing(story):
    story.given("a fact with no file", stub="stock/nope")
""",
    )
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(["*no stub file*stock/nope*mocks/stock/nope.json*"])


# -- the living document ------------------------------------------------------------------------------------------
DOC_TESTS = '''
@feature("Stock")
def test_refused(story):
    """A customer cannot reserve more kettles than are in stock."""
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    result = story.when("the customer reserves 50 kettles", service.reserve, "kettle", 50)
    with story.then("the reservation is refused as out of stock"):
        assert result.raised(service.OutOfStock)

@feature("Stock")
def test_counts_left_wrong(story):
    """Kettles left after a reservation."""
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    left = story.when("the customer reserves 5 kettles", service.reserve, "kettle", 5)
    with story.then("8 kettles are left"):
        assert left.value == 8

@feature("Stock")
@pytest.mark.parametrize("n", [pytest.param(2, id="small order"), pytest.param(12, id="whole stock")])
def test_reserving_reduces_stock(story, n):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    left = story.when(f"the customer reserves {n} kettles", service.reserve, "kettle", n)
    with story.then(f"{12 - n} kettles are left"):
        assert left.value == 12 - n

@feature("Delivery")
@pytest.mark.skip(reason="carrier API not ready")
def test_delivery(story):
    story.given("a carrier")

def test_plain_test_without_story():
    assert True
'''


def test_living_document(project):
    r = run(project, DOC_TESTS, "--mockkit-stories=docs/stories.md")
    r.assert_outcomes(passed=4, failed=1, skipped=1)
    doc = (project.path / "docs" / "stories.md").read_text()
    assert doc.index("## Delivery") < doc.index("## Stock")  # features sorted
    assert "### ✅ A customer cannot reserve more kettles than are in stock" in doc
    assert "- **Given** 12 kettles are in stock" in doc
    assert "### ❌ Kettles left after a reservation" in doc
    assert "❌ **Then** 8 kettles are left" in doc and "assert 7 == 8" in doc
    assert "### ⏭️ Delivery" in doc and "carrier API not ready" in doc  # skipped, title from the name
    assert "| small order | 2 | ✅ |" in doc and "| whole stock | 12 | ✅ |" in doc  # one table, not two scenarios
    assert doc.count("Reserving reduces stock") == 1
    assert "plain test without story" not in doc.lower()
    assert "[`mocks/stock/kettles_12.json`](../mocks/stock/kettles_12.json)" in doc
    assert "<details>" in doc and re.search(r"\| Stock \| 3 \| 4 \| 3 \| 1 \| 0 \|", doc)
    first = doc
    run(project, DOC_TESTS, "--mockkit-stories=docs/stories.md")
    assert (project.path / "docs" / "stories.md").read_text() == first  # deterministic: no timestamps


def test_living_document_with_xdist_matches_a_serial_run(project):
    pytest.importorskip("xdist")
    run(project, DOC_TESTS, "--mockkit-stories=serial.md")
    r = run(project, DOC_TESTS, "--mockkit-stories=parallel.md", "-n", "2")
    r.assert_outcomes(passed=4, failed=1, skipped=1)
    assert (project.path / "parallel.md").read_text() == (project.path / "serial.md").read_text()


def test_no_document_and_no_cost_without_the_option(project):
    r = run(project, DOC_TESTS)
    r.assert_outcomes(passed=4, failed=1, skipped=1)
    assert not (project.path / "docs").exists()


# -- found by measuring the rewritten examples ----------------------------------------------------------------------
def test_a_stub_mismatch_is_not_taken_as_the_business_outcome(project):
    """A request no stub matches is a test problem, not an outcome: `when` must not swallow it."""
    r = run(
        project,
        """
def test_refused(story):
    story.given("12 kettles are in stock", stub={"aws": [{"service": "dynamodb", "operation": "GetItem",
        "plain": True, "match": {"Key": {"pk": "SKU#teapot"}}, "response": {"Item": {"pk": "SKU#teapot", "qty": 1}}}]})
    result = story.when("the customer reserves 50 kettles", service.reserve, "kettle", 50)
    with story.then("the reservation is refused as out of stock"):
        assert result.raised(service.OutOfStock)
""",
    )
    r.assert_outcomes(failed=1)
    out = r.stdout.str()
    assert "💥 When the customer reserves 50 kettles" in out
    assert "match.Key.pk.S: stub wants 'SKU#teapot', request has 'SKU#kettle'" in out


CARRIER = """
import os, requests

def create_label(order_id, weight):
    r = requests.post(os.environ["CARRIER_URL"] + "/labels", json={"order_id": order_id, "weight_g": weight}, timeout=5)
    return r.json()
"""
CONTRACT = """
openapi: 3.0.3
info: {title: carrier, version: "1"}
paths:
  /labels:
    post:
      requestBody:
        required: true
        content:
          application/json:
            schema: {type: object, required: [order_id, weight_g], properties: {weight_g: {type: integer}}}
      responses:
        "200": {description: ok, content: {application/json: {schema: {type: object}}}}
"""


def test_problems_found_after_the_test_are_tied_to_the_step_that_caused_them(project, monkeypatch):
    project.makepyfile(carrier=CARRIER)
    (project.path / "carrier.yaml").write_text(CONTRACT)
    (project.path / "mocks" / "carrier").mkdir()
    (project.path / "mocks" / "carrier" / "labels.json").write_text(
        json.dumps(
            {"openapi": "../../carrier.yaml", "http": [{"method": "POST", "path": "/labels", "json": {"ok": True}}]}
        )
    )
    r = run(
        project,
        """
import carrier

@pytest.fixture(autouse=True)
def url(monkeypatch, mockkit):
    monkeypatch.setenv("CARRIER_URL", mockkit.url)

def test_label(story):
    story.given("the carrier creates labels", stub="carrier/labels")
    label = story.when("a label is requested for 750 g", carrier.create_label, "o-9", "750")
    with story.then("the label is created"):
        assert label.value == {"ok": True}
""",
    )
    r.assert_outcomes(passed=1, errors=1)
    out = r.stdout.str()
    assert re.search(
        r"❌ When a label is requested for 750 g  — request POST /labels breaks the contract: "
        r"body at weight_g: '750' is not of type 'integer'",
        out,
    )


# -- round-2 review (Gemini Neon High): written before the fixes ---------------------------------------------------
def test_r2_raised_marks_checked_only_on_a_match(project):
    """`assert not result.raised(KeyError)` must not silence an unexpected OutOfStock."""
    r = run(
        project,
        """
def test_wrong_check(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    result = story.when("the customer reserves 50 kettles", service.reserve, "kettle", 50)
    with story.then("no key error"):
        assert not result.raised(KeyError)
""",
    )
    assert r.ret != 0
    r.stdout.fnmatch_lines(["*OutOfStock: 50 requested, 12 available*"])


def test_r2_an_error_may_be_checked_in_a_later_then(project):
    r = run(
        project,
        """
def test_two_thens(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    result = story.when("the customer reserves 50 kettles", service.reserve, "kettle", 50)
    with story.then("the stock is unchanged"):
        assert service.stock("kettle") == 12
    with story.then("the reservation is refused"):
        assert result.raised(service.OutOfStock)
""",
    )
    r.assert_outcomes(passed=1)


def test_r2_with_block_mock_error_marks_the_when_step(project):
    r = run(
        project,
        """
def test_block(story):
    story.given("a teapot", stub={"aws": [{"service": "dynamodb", "operation": "GetItem", "plain": True,
        "match": {"Key": {"pk": "SKU#teapot"}}, "response": {}}]})
    with story.when("the clerk looks up kettles"):
        service.stock("kettle")
""",
    )
    r.assert_outcomes(failed=1)
    assert "💥 When the clerk looks up kettles" in r.stdout.str()


def test_r2_transcript_shows_the_mismatch_line(project):
    r = run(
        project,
        """
def test_refused(story):
    story.given("a teapot", stub={"aws": [{"service": "dynamodb", "operation": "GetItem", "plain": True,
        "match": {"Key": {"pk": "SKU#teapot"}}, "response": {}}]})
    story.when("the clerk looks up kettles", service.stock, "kettle")
""",
    )
    assert re.search(
        r"💥 When the clerk looks up kettles  — .*match\.Key\.pk\.S: stub wants 'SKU#teapot', request has 'SKU#kettle'",
        r.stdout.str(),
    )


def test_r2_a_then_that_fails_names_the_error_the_when_raised(project):
    r = run(
        project,
        """
def test_crash(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    result = story.when("the customer reserves kettles", service.reserve, "kettle", "fifty")
    with story.then("the reservation is refused as out of stock"):
        assert result.raised(service.OutOfStock)
""",
    )
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(["*TypeError*", "*The above exception was the direct cause*"])


def test_r2_fact_and_stub_together_is_an_error(project):
    r = run(
        project,
        """
def test_both(story):
    story.given(Fact("12 kettles are in stock", "stock/kettles_12"), stub="stock/kettles_12")
""",
    )
    r.stdout.fnmatch_lines(["*TypeError*Fact*stub*"])


DOC2 = """
__doc__ = "Stock: what the warehouse holds."  # run() puts imports first, so set the module docstring explicitly

class TestShop:
    @feature("Stock")
    @pytest.mark.parametrize("n", [1, 2])
    def test_same_name(self, story, n):
        story.given("12 kettles | in stock", stub="stock/kettles_12")
        left = story.when(f"the customer reserves {n}", service.reserve, "kettle", n)
        with story.then("some are left"):
            assert left.value > 0

class TestOther:
    @feature("Stock")
    @pytest.mark.parametrize("m", [5])
    def test_same_name(self, story, m):
        story.given("12 kettles are in stock", stub="stock/kettles_12")
        left = story.when(f"the customer reserves {m}", service.reserve, "kettle", m)
        with story.then("some are left"):
            assert left.value > 0

@feature("Stock")
@pytest.mark.xfail(reason="rounding bug #12")
def test_expected_failure(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    left = story.when("the customer reserves 5", service.reserve, "kettle", 5)
    with story.then("8 are left"):
        assert left.value == 8
"""


def test_r2_document_classes_xfail_counts_banner_feature_text(project):
    r = run(project, DOC2, "--mockkit-stories=docs/stories.md")
    r.assert_outcomes(passed=3, xfailed=1)
    doc = (project.path / "docs" / "stories.md").read_text()
    assert doc.count("Same name") == 2  # one scenario per class, not merged
    assert "expected to fail: rounding bug #12" in doc
    assert re.search(r"\| Stock \| 3 \| 4 \| 3 \| 0 \| 1 \|", doc)  # scenarios, cases, passed, failed, skipped
    assert re.search(r"\| \*\*Total\*\* \| 3 \| 4 \|", doc)
    assert "Every AWS and HTTP dependency" in doc  # scope banner
    assert "Stock: what the warehouse holds." in doc  # module docstring under the feature
    assert "12 kettles \\| in stock" in doc  # pipes escaped in Markdown


def test_r2_partial_run_is_marked(project):
    run(project, DOC2 + "\n\ndef test_other(story):\n    pass\n", "--mockkit-stories=docs/stories.md", "-k", "expected")
    doc = (project.path / "docs" / "stories.md").read_text()
    assert "Partial run" in doc


def test_r2_collect_only_does_not_overwrite_the_document(project):
    (project.path / "docs").mkdir()
    (project.path / "docs" / "stories.md").write_text("keep me")
    run(project, DOC2, "--mockkit-stories=docs/stories.md", "--collect-only")
    assert (project.path / "docs" / "stories.md").read_text() == "keep me"


def test_guide_with_block_sets_the_value_and_feature_marker_selects(project):
    """Claims in docs/writing-stories.md: the multi-line `with` form, and `pytest -m feature`."""
    r = run(
        project,
        """
@feature("Stock")
def test_block_value(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    with story.when("the clerk reserves 2 kettles, then 3") as result:
        service.reserve("kettle", 2)
        result.value = service.reserve("kettle", 3)
    with story.then("the second reservation leaves 9 (this fake service does not store reservations)"):
        assert result.value == 9

def test_unmarked(story):
    pass
""",
        "-m",
        "feature",
    )
    r.assert_outcomes(passed=1, deselected=1)


# -- round-3 review (Gemini Neon High): written before the fixes ---------------------------------------------------
def test_r3_skip_in_then_stays_a_skip(project):
    r = run(
        project,
        """
def test_skipped(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    result = story.when("the customer reserves 50 kettles", service.reserve, "kettle", 50)
    with story.then("checked later"):
        pytest.skip("not ready")
""",
        "--mockkit-stories=docs/stories.md",
    )
    r.assert_outcomes(skipped=1)
    doc = (project.path / "docs" / "stories.md").read_text()
    assert "*Skipped: not ready*" in doc and "❌" not in doc.split("## General")[1]


def test_r3_document_kept_when_nothing_ran_and_marked_when_stopped_early(project):
    (project.path / "docs").mkdir()
    (project.path / "docs" / "stories.md").write_text("keep me")
    body = "\ndef test_a(story):\n    assert False\n\ndef test_b(story):\n    pass\n"
    run(project, body, "--mockkit-stories=docs/stories.md", "--setup-plan")
    assert (project.path / "docs" / "stories.md").read_text() == "keep me"
    run(project, body, "--mockkit-stories=docs/stories.md", "-x")
    assert "Partial run" in (project.path / "docs" / "stories.md").read_text()


def test_r3_stubs_next_to_the_test_when_mocks_dir_is_empty(project):
    project.makeini("[pytest]\nmockkit_mocks_dir =\n")
    (project.path / "stock").mkdir()
    (project.path / "stock" / "kettles_12.json").write_text(json.dumps(STOCK))
    r = run(
        project,
        """
def test_here(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    stock = story.when("the clerk looks up kettles", service.stock, "kettle")
    with story.then("12"):
        assert stock.value == 12
""",
    )
    r.assert_outcomes(passed=1)


def test_r3_pytest_fail_in_an_action_marks_the_when(project):
    r = run(
        project,
        """
def broken():
    pytest.fail("cannot run")

def test_fail(story):
    story.when("the clerk does something", broken)
""",
    )
    r.assert_outcomes(failed=1)
    assert "💥 When the clerk does something" in r.stdout.str()


DOC3 = """
@pytest.mark.parametrize("n", [pytest.param(1, marks=pytest.mark.skip(reason="later")), 2])
def test_first_case_skipped(story, n):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    left = story.when(f"the customer reserves {n}", service.reserve, "kettle", n)
    with story.then("some are left"):
        assert left.value > 0

@pytest.mark.feature(name="Pricing")
def test_keyword_feature(story):
    story.given("nothing")

@pytest.mark.xfail(strict=True, reason="should fail")
def test_strict_xpass(story):
    story.given("nothing")
"""


def test_r3_document_skipped_first_case_keyword_feature_strict_xpass(project):
    r = run(project, DOC3, "--mockkit-stories=docs/stories.md")
    r.assert_outcomes(passed=1, skipped=2, failed=1)  # a story of words is planned: it is skipped
    doc = (project.path / "docs" / "stories.md").read_text()
    first = doc.split("First case skipped")[1].split("<details>")[0]
    assert "**When** the customer reserves 2" in first  # steps of a case that ran
    assert "## Pricing" in doc
    xpass = doc.split("Strict xpass")[1].split("<details>")[0]
    assert "XPASS" in xpass


def test_r3_an_unchecked_error_found_at_the_end_keeps_the_later_steps(project):
    r = run(
        project,
        """
def test_unchecked(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    story.when("the customer reserves 50 kettles", service.reserve, "kettle", 50)
    with story.then("nothing about it"):
        pass
""",
    )
    out = r.stdout.str()
    assert "💥 When the customer reserves 50 kettles" in out and "✅ Then nothing about it" in out


def test_r3_unused_stub_is_tied_to_the_step_that_loaded_it(project):
    (project.path / "mocks" / "other").mkdir()
    (project.path / "mocks" / "other" / "kettles_12.json").write_text(
        json.dumps({"aws": [{"service": "dynamodb", "operation": "PutItem", "plain": True, "response": {}}]})
    )
    r = run(
        project,
        """
def test_two(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    story.given("a second warehouse", stub="other/kettles_12")
    stock = story.when("the clerk looks up kettles", service.stock, "kettle")
    with story.then("12"):
        assert stock.value == 12
""",
    )
    out = r.stdout.str()
    assert "✅ Given 12 kettles are in stock" in out
    assert re.search(r"❌ Given a second warehouse  — stub kettles_12.json#aws\[0\] was never used", out)


def test_r3_an_error_read_through_value_is_blamed_on_the_when(project):
    r = run(
        project,
        """
def test_crash(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    result = story.when("the customer reserves kettles", service.reserve, "kettle", "fifty")
    with story.then("2 are left"):
        assert result.value == 2
""",
    )
    assert re.search(r"💥 When the customer reserves kettles  — TypeError", r.stdout.str())


def test_r3_async_action_is_refused(project):
    r = run(
        project,
        """
async def act():
    return 1

def test_async(story):
    story.when("the clerk acts", act)
""",
    )
    r.stdout.fnmatch_lines(["*TypeError*coroutine*with story.when*"])


def test_r3_assert_inside_a_when_block_fails_the_when(project):
    r = run(
        project,
        """
def test_assert(story):
    with story.when("the clerk checks") as result:
        assert 1 == 2
""",
    )
    r.assert_outcomes(failed=1)
    assert "❌ When the clerk checks" in r.stdout.str()


def test_r3_raised_match_and_repr(project):
    r = run(
        project,
        """
def test_match(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    result = story.when("the customer reserves 50 kettles", service.reserve, "kettle", 50)
    with story.then("refused, naming the numbers"):
        assert result.raised(service.OutOfStock, match=r"50 requested, 12 available")
    with story.then("not some other message"):
        assert not result.raised(service.OutOfStock, match="nope")
    assert "OutOfStock('50 requested, 12 available')" in repr(result)
""",
    )
    r.assert_outcomes(passed=1)


def test_r3_transcript_says_where_the_test_stopped(project):
    r = run(
        project,
        """
def test_stop(story):
    with story.then("one"):
        assert False
""",
    )
    assert "(the test stopped here)" in r.stdout.str()


# -- round-4 review (Gemini Neon High): written before the fixes ---------------------------------------------------
def test_r4_value_read_outside_a_then_marks_the_when(project):
    r = run(
        project,
        """
def test_outside(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    left = story.when("the customer reserves kettles", service.reserve, "kettle", "fifty").value
""",
    )
    assert re.search(r"💥 When the customer reserves kettles  — TypeError", r.stdout.str())


def test_r4_value_read_in_a_later_then_keeps_the_earlier_then(project):
    r = run(
        project,
        """
def test_later(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    result = story.when("the customer reserves kettles", service.reserve, "kettle", "fifty")
    with story.then("the stock is unchanged"):
        assert service.stock("kettle") == 12
    with story.then("2 are left"):
        assert result.value == 2
""",
    )
    out = r.stdout.str()
    assert "💥 When the customer reserves kettles" in out and "✅ Then the stock is unchanged" in out


def test_r4_when_with_action_keyword_is_an_error(project):
    r = run(
        project,
        """
def test_kw(story):
    story.when("the clerk acts", action=service.stock)
""",
    )
    r.stdout.fnmatch_lines(["*TypeError*positional*"])


def test_r4_forgotten_await_in_a_when_block_is_an_error(project):
    r = run(
        project,
        """
async def act():
    return 1

def test_block(story):
    with story.when("the clerk acts") as result:
        result.value = act()
""",
    )
    r.stdout.fnmatch_lines(["*TypeError*coroutine*await*"])


def test_r4_unmatched_http_named_on_a_when_that_broke(project):
    r = run(
        project,
        """
import requests

def test_http(story, mockkit):
    story.given("the carrier is up", stub={"http": [{"method": "GET", "path": "/quote", "json": {"cents": 1500}}]})
    label = lambda: requests.get(mockkit.url + "/labels").raise_for_status()
    quote = story.when("the customer asks for a label", label)
    with story.then("there is a label"):
        assert quote.value
""",
    )
    assert re.search(
        r"💥 When the customer asks for a label  — HTTPError: 501.*; no stub matched HTTP GET /labels", r.stdout.str()
    )


DOC4 = """
@pytest.mark.feature("Orders | Returns")
@pytest.mark.parametrize("n", [pytest.param(1, marks=pytest.mark.skip(reason="later")), 2])
def test_backticks(story, n):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    with story.then("a `code` check"):
        assert n == 3, "got `n`"

@pytest.mark.xfail
def test_no_reason(story):
    story.given("nothing")
    assert False
"""


def test_r4_document_escapes_and_captions(project):
    run(project, DOC4, "--mockkit-stories=docs/stories.md")
    doc = (project.path / "docs" / "stories.md").read_text()
    assert "| Orders \\| Returns |" in doc
    assert "<br>`` got `n` ``" in doc  # a code span that holds a backtick
    assert "Steps shown for the failing example (2)" in doc
    assert "*Skipped: expected to fail*" in doc


def test_r4_xdist_with_k_is_marked_partial(project):
    run(
        project,
        "\ndef test_one(story):\n    pass\n\ndef test_two(story):\n    pass\n",
        "--mockkit-stories=docs/stories.md",
        "-n",
        "2",
        "-k",
        "one",
    )
    assert "Partial run" in (project.path / "docs" / "stories.md").read_text()


def test_r4_story_requested_dynamically_is_recorded(project):
    run(
        project,
        """
def test_dyn(request):
    st = request.getfixturevalue("story")
    st.given("12 kettles are in stock", stub="stock/kettles_12")
    st.when("the clerk looks up kettles", service.stock, "kettle")
""",
        "--mockkit-stories=docs/stories.md",
    )
    assert "**Given** 12 kettles are in stock" in (project.path / "docs" / "stories.md").read_text()


# -- stories next to another tool that answers AWS (aws=False / mockkit_aws = false) -----------------------------
OTHER_TOOL = '''
import boto3
from botocore.stub import Stubber


def stubbed_table():
    """Stands in for a service simulator: something other than mockkit answers the AWS call."""
    client = boto3.client("dynamodb", region_name="ap-southeast-1")
    stub = Stubber(client)
    stub.add_response("get_item", {"Item": {"pk": {"S": "SKU#kettle"}, "qty": {"N": "12"}}})
    stub.activate()
    return client


def qty(client):
    return int(client.get_item(TableName="inventory", Key={"pk": {"S": "SKU#kettle"}})["Item"]["qty"]["N"])
'''


def test_with_aws_off_a_story_runs_next_to_another_tool_that_answers_aws(project):
    project.makepyfile(other=OTHER_TOOL)
    r = run(
        project,
        """
import other

@pytest.mark.mockkit(aws=False)
def test_stock(story):
    \"\"\"A simulator answers the AWS call; the story only tells it.\"\"\"
    story.given("12 kettles are in stock")
    client = other.stubbed_table()
    with story.when("the stock is read") as left:
        left.value = other.qty(client)
    with story.then("it is 12"):
        assert left.value == 12
""",
    )
    r.assert_outcomes(passed=1)


def test_the_ini_setting_turns_aws_stubs_off_for_every_test(project):
    project.makepyfile(other=OTHER_TOOL)
    project.makeini("[pytest]\nmockkit_aws = false\n")
    r = run(
        project,
        """
import other

def test_stock(story):
    client = other.stubbed_table()
    left = story.when("the stock is read", other.qty, client)
    with story.then("it is 12"):
        assert left.value == 12
""",
    )
    r.assert_outcomes(passed=1)


def test_with_aws_on_mockkit_still_refuses_a_call_it_has_no_stub_for(project):
    project.makepyfile(other=OTHER_TOOL)
    r = run(
        project,
        """
import other

def test_stock(story):
    client = other.stubbed_table()
    left = story.when("the stock is read", other.qty, client)
    with story.then("it is 12"):
        assert left.value == 12
""",
    )
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(["*no stub for dynamodb.GetItem*"])


def test_with_aws_off_an_aws_stub_is_refused_with_a_reason(project):
    r = run(
        project,
        """
@pytest.mark.mockkit(aws=False)
def test_stock(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
""",
    )
    r.assert_outcomes(failed=1)
    r.stdout.fnmatch_lines(["*AWS stubs are off for this test*"])


def test_aws_off_cannot_be_combined_with_moto():
    from mockkit import Kit, MockError

    with pytest.raises(MockError, match="aws=False"):
        Kit(aws=False, moto=["sqs"])


def test_the_document_says_stubs_answer_only_when_stubs_were_used(project, tmp_path):
    project.makepyfile(other=OTHER_TOOL)
    run(
        project,
        """
import other

@pytest.mark.mockkit(aws=False)
def test_simulated(story):
    story.given("12 kettles are in stock")
    client = other.stubbed_table()
    with story.when("the stock is read") as left:
        left.value = other.qty(client)
    with story.then("it is 12"):
        assert left.value == 12
""",
        f"--mockkit-stories={tmp_path / 'plain.md'}",
    )
    assert "answered from mockkit stub files" not in (tmp_path / "plain.md").read_text()
    run(
        project,
        """
def test_stubbed(story):
    story.given("12 kettles are in stock", stub="stock/kettles_12")
    with story.then("the stub is loaded"):
        assert True
""",
        f"--mockkit-stories={tmp_path / 'stubbed.md'}",
    )
    assert "answered from mockkit stub files" in (tmp_path / "stubbed.md").read_text()
