"""More common cases, beyond test_howto.py. Every snippet on the cookbook page comes from this file or test_howto.py."""

import json
from pathlib import Path

import inventory
import pytest
import requests
from botocore.exceptions import ClientError

from mockkit import HttpMock
from mockkit.llm import fake

pytestmark = pytest.mark.usefixtures("env")
HERE = Path(__file__).parent


@pytest.mark.mockkit("mocks/20_restock_conflict.json")
def test_restock_lost_the_race_reports_the_stored_version():
    assert inventory.restock("kettle", qty=20, version=7) == {"saved": False, "current_version": 8}


@pytest.mark.mockkit("mocks/21_throttled.json")
def test_throttling_reaches_the_caller():
    with pytest.raises(ClientError) as e:
        inventory.get_stock("kettle")
    assert e.value.response["Error"]["Code"] == "ProvisionedThroughputExceededException"


@pytest.mark.mockkit("mocks/22_notify_async.json")
def test_low_stock_notification_is_fire_and_forget():
    assert inventory.notify_low_stock("kettle") == 202


@pytest.mark.mockkit("mocks/23_textract_job.json")
def test_async_textract_reads_every_result_page(mockkit):
    lines = inventory.scan_document_async("scans", "fy2025.pdf")
    assert len(lines) > 100
    get_calls = [c for c in mockkit.aws.calls if c["operation"] == "GetDocumentAnalysis"]
    assert len(get_calls) == 2  # 1,451 blocks = two pages of at most 1,000
    assert "NextToken" in get_calls[1]["params"]


@pytest.mark.mockkit("mocks/24_tracking.json")
def test_unknown_parcel_then_timeout():
    assert inventory.track_parcel("ZX123") is None
    with pytest.raises(requests.exceptions.ReadTimeout):
        inventory.track_parcel("ZX123")


@pytest.mark.mockkit("mocks/25_bulk_index.json")
def test_bulk_index_products(mockkit):
    assert inventory.index_products([{"sku": "kettle", "name": "Kettle"}, {"sku": "mug", "name": "Mug"}]) == 2
    assert mockkit.http.calls[0]["headers"]["content-encoding"] == "gzip"


@pytest.mark.mockkit("mocks/26_search_serverless.json")
def test_serverless_search_is_signed_for_aoss():
    assert inventory.search_products_signed("kettle") == ["Kettle 1.7 L"]


# Fake data from OpenAI, cached in a JSON file. Normally you run `mockkit fake ...` once and commit the cache;
# here the OpenAI endpoint is itself a mockkit HttpMock, so the test needs no key and no network.
def test_fake_records_are_generated_once_then_read_from_the_cache(tmp_path, monkeypatch):
    schema = {
        "type": "object",
        "required": ["sku", "name", "qty"],
        "additionalProperties": False,
        "properties": {"sku": {"type": "string"}, "name": {"type": "string"}, "qty": {"type": "integer", "minimum": 0}},
    }
    records = [
        {"sku": "kettle-17", "name": "Kettle 1.7 L", "qty": 12},
        {"sku": "mug-03", "name": "Mug 300 ml", "qty": 0},
    ]
    openai = HttpMock(
        [
            {
                "method": "POST",
                "path": "/v1/responses",
                "times": 1,
                "json": {
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": json.dumps({"records": records})}],
                        }
                    ],
                },
            }
        ]
    ).start()
    monkeypatch.setenv("OPENAI_BASE_URL", openai.url + "/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.delenv("CI", raising=False)
    cache = tmp_path / "fake" / "products.json"
    assert fake(schema, count=2, cache=cache, hint="kitchen shop") == records  # calls the model, checks, caches
    assert fake(schema, count=2, cache=cache, hint="kitchen shop") == records  # read from the cache file
    assert len(openai.calls) == 1
    openai.stop()


# -- features learned from similar projects (LOG-229) -----------------------------------------------------------
@pytest.mark.mockkit("mocks/28_throttle_then_item.json")
def test_a_throttled_read_is_retried_by_botocore(mockkit):
    assert inventory.get_stock("kettle") == 12
    assert len(mockkit.aws.calls) == 2  # the throttled call and botocore's retry


@pytest.mark.mockkit("mocks/29_async_stock.json")
def test_async_client():
    import asyncio

    assert asyncio.run(inventory.get_stock_async("kettle")) == 12


@pytest.mark.mockkit("mocks/30_carrier_connection_reset.json")
def test_carrier_connection_reset_shows_unknown(monkeypatch, mockkit):
    monkeypatch.setenv("SHIPPING_URL", mockkit.url)
    assert inventory.parcel_status_or_unknown("ZX123") == "unknown"


@pytest.mark.mockkit("mocks/31_label_template.json")
def test_label_echoes_the_order(monkeypatch, mockkit):
    monkeypatch.setenv("SHIPPING_URL", mockkit.url)
    label = inventory.create_label("o-9", 750)
    assert label == {"order_id": "o-9", "weight_g": 750, "label_url": "https://labels.example/o-9.pdf"}


@pytest.mark.mockkit("mocks/32_label_exact.json")
def test_label_request_is_exactly_this(monkeypatch, mockkit):
    monkeypatch.setenv("SHIPPING_URL", mockkit.url)
    assert inventory.create_label("o-9", 750)["label_url"].endswith("o-9.pdf")


@pytest.mark.mockkit("mocks/33_label_contract.json")
def test_label_request_and_response_follow_the_contract(monkeypatch, mockkit):
    monkeypatch.setenv("SHIPPING_URL", mockkit.url)
    assert inventory.create_label("o-9", 750)["order_id"] == "o-9"
