"""Canonical invoice record produced by every extractor (text rules, tabular, LLM)."""
from __future__ import annotations

from typing import Any

SCALAR_FIELDS = ["invoice_number", "invoice_date", "supplier_name", "customer_name",
                 "subtotal", "tax", "total", "currency"]
REQUIRED_FIELDS = ["invoice_number", "invoice_date", "supplier_name", "customer_name", "total", "currency"]
RECOMMENDED_FIELDS = ["subtotal", "tax"]


def empty_invoice() -> dict[str, Any]:
    """Missing information is represented by None - never by a guessed or placeholder value."""
    return {
        "invoice_number": None, "invoice_date": None, "supplier_name": None, "customer_name": None,
        "subtotal": None, "tax": None, "total": None, "currency": None,
        "line_items": [],
        "extras": {},                 # e.g. tax_rate, discount, shipping
        "confidence": {},             # field -> 0..1  (absent when the field is null)
        "evidence": {},               # field -> short source snippet / cell reference
        "warnings": [],               # extraction-level notes ("ambiguous date", "ungrounded LLM value")
        "page_start": None, "page_end": None, "source_ref": None,
        "method": None, "ocr_confidence": None,
    }


def set_field(inv: dict, name: str, value: Any, confidence: float, evidence: str | None = None) -> None:
    if value is None or value == "":
        return
    inv[name] = value
    inv["confidence"][name] = round(max(0.0, min(1.0, confidence)), 3)
    if evidence:
        inv["evidence"][name] = evidence[:160]
