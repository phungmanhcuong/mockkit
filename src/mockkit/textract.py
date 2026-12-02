"""Textract responses built from a real .docx/PDF by aws-textract-simulator (optional extra `mockkit[textract]`)."""

from __future__ import annotations

from typing import Any

from .spec import MockError

DEFAULT_FEATURES = ["LAYOUT", "TABLES"]


def build(e: dict, operation: str, params: dict) -> dict:
    try:
        import textract_simulator as ts
    except ImportError:
        raise MockError(f"{e['_src']}: `from_document` needs the extra: pip install 'mockkit[textract]'") from None
    path = e["_dir"] / e["from_document"]
    features = e.get("features") or params.get("FeatureTypes") or DEFAULT_FEATURES
    if operation == "AnalyzeDocument":
        resp: Any = ts.analyze_document(path, features, response="sync")
    elif operation == "DetectDocumentText":
        resp = ts.detect_document_text(path, response="sync")
    elif operation in ("GetDocumentAnalysis", "GetDocumentTextDetection"):
        key = (operation, tuple(features), params.get("MaxResults", 1000))
        cache = e.setdefault("_pages", {})
        if key not in cache:  # simulate once per stub, not once per page
            full = (
                ts.analyze_document(path, features)
                if operation == "GetDocumentAnalysis"
                else ts.detect_document_text(path)
            )
            cache[key] = ts.paginate(full, key[2])
        pages = cache[key]
        token = params.get("NextToken")
        idx = 0 if token is None else next((i + 1 for i, p in enumerate(pages) if p.get("NextToken") == token), -1)
        if idx < 0:
            raise MockError(f"{e['_src']}: NextToken {token!r} was not issued by this stub")
        resp = dict(pages[idx])
    else:
        raise MockError(
            f"{e['_src']}: `from_document` works for AnalyzeDocument, DetectDocumentText, "
            f"GetDocumentAnalysis, GetDocumentTextDetection, not {operation}"
        )
    resp.pop("ResponseMetadata", None)
    return dict(resp)
