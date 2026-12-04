"""HTTP-only sample app: books a parcel with a carrier API and reads its tracking."""

from __future__ import annotations

import os

import requests


def book(order_id: str, weight_g: int) -> str:
    base = os.environ["CARRIER_URL"]
    r = requests.post(f"{base}/v1/labels", json={"order": order_id, "weight_g": weight_g}, timeout=5)
    r.raise_for_status()
    label = r.json()["label_id"]
    t = requests.get(f"{base}/v1/tracking/{label}", timeout=5)
    t.raise_for_status()
    return t.json()["status"]
