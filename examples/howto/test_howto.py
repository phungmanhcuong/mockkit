"""How to use mockkit: one short test per feature. Run: uv run pytest examples/howto -v

The pattern is always the same:
  1. write the responses a test needs in a JSON file under mocks/ (or record them, see the end of this file);
  2. put @pytest.mark.mockkit("mocks/<file>.json") on the test (path relative to this file);
  3. call your code normally. Every boto3 call and every HTTP call to `mockkit.url` is answered from the file.
At the end of the test, a stub that was never used, or an HTTP call that matched no stub, fails the test.
"""

import json
from pathlib import Path

import inventory
import pytest

from mockkit import AwsMock, Kit, MockError

pytestmark = pytest.mark.usefixtures("env")  # env vars + fake AWS credentials (conftest.py)
HERE = Path(__file__).parent


# 1. DynamoDB: return an item --------------------------------------------------------------------------------------
@pytest.mark.mockkit("mocks/01_stock_found.json")
def test_get_stock():
    assert inventory.get_stock("kettle") == 12


# 2. DynamoDB: no item -------------------------------------------------------------------------------------------
@pytest.mark.mockkit("mocks/02_stock_missing.json")
def test_get_stock_unknown_sku():
    assert inventory.get_stock("nope") is None


# 3. DynamoDB: an AWS error, raised exactly as botocore raises it ------------------------------------------------
@pytest.mark.mockkit("mocks/03_reserve_out_of_stock.json")
def test_reserve_more_than_in_stock():
    with pytest.raises(inventory.OutOfStock):
        inventory.reserve("kettle", 50)


# 4. DynamoDB: pagination with `times: 1` and the `$exists` operator ---------------------------------------------
@pytest.mark.mockkit("mocks/04_scan_two_pages.json")
def test_all_skus_reads_every_page(mockkit):
    assert inventory.all_skus() == ["kettle", "toaster", "mug"]
    # every AWS call is logged, in the JSON form the mock files use
    assert [c["operation"] for c in mockkit.aws.calls] == ["Scan", "Scan"]
    assert mockkit.aws.calls[1]["params"]["ExclusiveStartKey"] == {"pk": {"S": "SKU#toaster"}}


# 5. Lambda: Payload written as JSON; one file, two behaviours chosen by `match` ----------------------------------
@pytest.mark.mockkit("mocks/05_tax_lambda.json", strict=False)  # each test uses one of the two stubs
def test_price_with_tax():
    assert inventory.price_with_tax(1000, "SG") == 1090


@pytest.mark.mockkit("mocks/05_tax_lambda.json", strict=False)
def test_price_with_tax_function_error():
    with pytest.raises(inventory.TaxError, match="unknown country XX"):
        inventory.price_with_tax(1000, "XX")


# 6. Textract: the response is built from a real document ---------------------------------------------------------
@pytest.mark.mockkit("mocks/06_invoice_textract.json")
def test_invoice_total():
    assert inventory.invoice_total(b"(the bytes are not read by the stub)") == "$31,544.60"


# 7. HTTP API: a 503 then a success, matched on body and header ---------------------------------------------------
@pytest.mark.mockkit("mocks/07_shipping_retry.json")
def test_shipping_quote_retries_once(mockkit):
    assert inventory.shipping_quote("kettle", 2, "SG") == 1500
    assert len(mockkit.http.calls) == 2  # every HTTP request is logged: method, path, query, json, headers
    assert mockkit.http.calls[1]["json"] == {"sku": "kettle", "qty": 2, "country": "SG"}


# 8. OpenSearch: a shared base response + a per-test merge patch --------------------------------------------------
@pytest.mark.mockkit("mocks/08_search.json")
def test_search_products():
    assert inventory.search_products("kettle") == ["Kettle 1.7 L", "Travel kettle"]


# 9. Stubs generated from an OpenAPI contract, and checked against it on every load -----------------------------
#    made with: mockkit openapi specs/shipping.yaml -o mocks/09_shipping_from_contract.json  (run in examples/howto)
@pytest.mark.mockkit("mocks/09_shipping_from_contract.json")
def test_shipping_quote_from_the_contract():
    assert inventory.shipping_quote("kettle", 1, "SG") == 1500


def test_a_stub_that_breaks_the_contract_fails_at_load(tmp_path):
    doc = json.loads((HERE / "mocks/09_shipping_from_contract.json").read_text())
    doc["openapi"] = str(HERE / "specs/shipping.yaml")
    doc["http"][0]["json"]["currency"] = "GBP"  # not in the contract's enum
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(doc))
    with pytest.raises(MockError, match="'GBP' is not one of"):
        Kit(bad)


# 10. No file at all: inline stubs for a one-off case ----------------------------------------------------------
def test_inline_stub_without_a_file():
    stub = {"service": "dynamodb", "operation": "GetItem", "plain": True, "response": {"Item": {"qty": 0}}}
    with AwsMock([stub]):
        assert inventory.get_stock("kettle") == 0


# 11. Mistakes in a stub are caught before any call, with a hint ------------------------------------------------
def test_a_typo_in_a_stub_is_reported():
    with pytest.raises(MockError) as e:
        AwsMock([{"service": "dynamodb", "operation": "GetItems", "response": {}}])
    assert "did you mean ['GetItem'" in str(e.value)


def test_a_call_that_matches_no_stub_explains_why(mockkit):
    stub = {
        "service": "dynamodb",
        "operation": "GetItem",
        "plain": True,
        "match": {"Key": {"pk": "SKU#kettle"}},
        "response": {},
    }
    # the call has no stub on purpose; any other call without a stub fails the test at its end
    with AwsMock([stub]), mockkit.expect_no_stub(), pytest.raises(MockError) as e:
        inventory.get_stock("toaster")
    assert "stub wants 'SKU#kettle', request has 'SKU#toaster'" in str(e.value)


# 12. Recording instead of writing stubs by hand (not run here: it calls real AWS) ------------------------------
#   1. Point the test at a sandbox account (AWS_PROFILE=sandbox) and an empty mock file, e.g. mocks/recorded.json
#      containing {}.
#   2. uv run pytest examples/howto/test_howto.py::test_x --mockkit-record
#      Each AWS call goes to real AWS and is written into the file: sorted, account ids masked, secrets redacted.
#   3. Read the diff, then commit the file. From then on the test runs offline from it.
#   Recording is refused when CI is set. For third-party HTTP APIs, record with pytest-recording (VCR.py).
