"""mockkit stories: given/when/then inside pytest, and the living document they produce. Written before the code."""

import json
import re

import pytest
import requests  # noqa: F401  loaded once: pytester in-process runs would re-import it and mix its classes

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
    assert "steps after this were not run" in out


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
    r.assert_outcomes(failed=1)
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
    assert "<details>" in doc and re.search(r"\| Stock \| 4 \| 3 \| 1 \| 0 \|", doc)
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
