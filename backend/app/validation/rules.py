"""Single-invoice validation rules (pure functions, no I/O).

Each issue: {code, severity(error|warning|info), field, message, details}.
Invoices with any *error*, or any review-triggering warning, are flagged for manual review.
"""
from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal

from ..config import Settings
from ..extraction.normalize import ISO_CURRENCIES, parse_date
from ..extraction.schema import RECOMMENDED_FIELDS, REQUIRED_FIELDS

REVIEW_WARNING_CODES = {"LOW_CONFIDENCE", "OCR_LOW_QUALITY", "AMBIGUOUS_DATE", "CURRENCY_UNCERTAIN",
                        "TAX_NOT_FOUND", "LINE_ITEMS_INCOMPLETE"}
FIELD_LABELS = {"invoice_number": "invoice number", "invoice_date": "invoice date", "supplier_name": "supplier name",
                "customer_name": "customer name", "total": "total", "currency": "currency",
                "subtotal": "subtotal", "tax": "tax"}


def issue(code: str, severity: str, message: str, field: str | None = None, **details) -> dict:
    return {"code": code, "severity": severity, "field": field, "message": message, "details": details or None}


def _d(x) -> Decimal:
    return Decimal(str(x))


def _close(a: float, b: float, tol: float) -> bool:
    return abs(_d(a) - _d(b)) <= _d(tol)


def validate_invoice(inv: dict, s: Settings, today: dt.date | None = None) -> list[dict]:
    today = today or dt.date.today()
    tol = s.amount_tolerance
    out: list[dict] = []

    # ---- completeness
    for f in REQUIRED_FIELDS:
        if inv.get(f) in (None, ""):
            out.append(issue("MISSING_FIELD", "error", f"Required field '{FIELD_LABELS[f]}' was not found", f))
    for f in RECOMMENDED_FIELDS:
        if inv.get(f) is None:
            out.append(issue("MISSING_OPTIONAL_FIELD", "info", f"'{FIELD_LABELS[f]}' was not found", f))
    items = inv.get("line_items") or []
    if not items:
        out.append(issue("LINE_ITEMS_MISSING", "warning", "No line items were extracted", "line_items"))

    # ---- numeric sanity
    for f in ("subtotal", "tax", "total"):
        v = inv.get(f)
        if v is None:
            continue
        if not isinstance(v, (int, float)) or isinstance(v, bool) or math.isnan(v) or math.isinf(v):
            out.append(issue("INVALID_NUMBER", "error", f"'{f}' is not a valid number", f, value=str(v)))
        elif v < 0:
            out.append(issue("NEGATIVE_AMOUNT", "warning", f"'{f}' is negative ({v}); credit note?", f, value=v))
    if inv.get("total") is not None and isinstance(inv["total"], (int, float)) and inv["total"] == 0:
        out.append(issue("ZERO_TOTAL", "warning", "Invoice total is zero", "total"))
    for i, it in enumerate(items, start=1):
        for k in ("quantity", "unit_price", "amount"):
            v = it.get(k)
            if v is not None and (not isinstance(v, (int, float)) or math.isnan(v) or math.isinf(v)):
                out.append(issue("INVALID_NUMBER", "error", f"Line {i}: '{k}' is not a valid number", "line_items", line=i))

    # ---- date
    d = inv.get("invoice_date")
    if d:
        iso, _ = parse_date(d)
        if iso is None:
            out.append(issue("INVALID_DATE", "error", f"Invoice date '{d}' is not a valid date", "invoice_date"))
        else:
            dd = dt.date.fromisoformat(iso)
            if dd > today + dt.timedelta(days=1):
                out.append(issue("DATE_IN_FUTURE", "warning", f"Invoice date {iso} is in the future", "invoice_date"))
            elif dd.year < 2000:
                out.append(issue("DATE_TOO_OLD", "warning", f"Invoice date {iso} is before 2000", "invoice_date"))
    if any("ambiguous" in w for w in inv.get("warnings", [])):
        out.append(issue("AMBIGUOUS_DATE", "warning", "Date format is ambiguous (day/month order unknown)", "invoice_date"))

    # ---- currency
    cur = inv.get("currency")
    if cur and cur not in ISO_CURRENCIES:
        out.append(issue("CURRENCY_UNKNOWN", "warning", f"Currency '{cur}' is not a recognised ISO code", "currency"))
    if cur and inv.get("confidence", {}).get("currency", 1) < 0.6:
        out.append(issue("CURRENCY_UNCERTAIN", "warning", "Currency inferred from an ambiguous symbol", "currency"))

    # ---- arithmetic consistency (values already reported as INVALID_NUMBER are excluded)
    def usable(v):
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None
    sub, tax, tot = usable(inv.get("subtotal")), usable(inv.get("tax")), usable(inv.get("total"))
    items = [{**it, **{k: usable(it.get(k)) for k in ("quantity", "unit_price", "amount")}} for it in items]
    complete_lines = bool(items) and all(it.get("amount") is not None for it in items)
    line_sum = float(sum(_d(it["amount"]) for it in items)) if complete_lines else None
    for i, it in enumerate(items, start=1):
        q, u, a = it.get("quantity"), it.get("unit_price"), it.get("amount")
        if q is not None and u is not None and a is not None and not _close(float(_d(q) * _d(u)), a, max(tol, 0.01)):
            out.append(issue("LINE_AMOUNT_MISMATCH", "error",
                             f"Line {i} ({(it.get('description') or '')[:40]}): {q:g} x {u:,.2f} = {float(_d(q) * _d(u)):,.2f}, "
                             f"but amount is {a:,.2f}", "line_items", line=i, expected=float(_d(q) * _d(u)), actual=a))
    if complete_lines and sub is not None and not _close(line_sum, sub, tol):
        out.append(issue("SUBTOTAL_MISMATCH", "error",
                         f"Sum of line items ({line_sum:,.2f}) does not match subtotal ({sub:,.2f})",
                         "subtotal", expected=line_sum, actual=sub))
    if sub is not None and tax is not None and tot is not None:
        if not _close(float(_d(sub) + _d(tax)), tot, tol):
            out.append(issue("TOTAL_MISMATCH", "error",
                             f"Subtotal ({sub:,.2f}) + tax ({tax:,.2f}) = {float(_d(sub) + _d(tax)):,.2f}, "
                             f"but total is {tot:,.2f}", "total", expected=float(_d(sub) + _d(tax)), actual=tot))
    elif sub is not None and tax is None and tot is not None and not _close(sub, tot, tol):
        out.append(issue("TAX_NOT_FOUND", "warning",
                         f"Total ({tot:,.2f}) differs from subtotal ({sub:,.2f}) but no tax amount was found",
                         "tax", difference=float(_d(tot) - _d(sub))))
    elif sub is None and tax is not None and tot is not None and complete_lines:
        if not _close(float(_d(line_sum) + _d(tax)), tot, tol):
            out.append(issue("TOTAL_MISMATCH", "error",
                             f"Line items ({line_sum:,.2f}) + tax ({tax:,.2f}) != total ({tot:,.2f})", "total",
                             expected=float(_d(line_sum) + _d(tax)), actual=tot))
    elif sub is None and tax is None and tot is not None and complete_lines and not _close(line_sum, tot, tol):
        out.append(issue("TOTAL_MISMATCH", "error", f"Line items sum ({line_sum:,.2f}) != total ({tot:,.2f})", "total",
                         expected=line_sum, actual=tot))
    if sub and tax is not None and sub > 0 and tax / sub > 0.4:
        out.append(issue("TAX_RATE_UNUSUAL", "warning", f"Tax is {tax / sub:.0%} of subtotal", "tax"))
    if items and not complete_lines:
        out.append(issue("LINE_ITEMS_INCOMPLETE", "warning", "Some line items have no amount", "line_items"))

    # ---- extraction quality
    conf = inv.get("confidence", {})
    low = [f for f in REQUIRED_FIELDS + RECOMMENDED_FIELDS
           if inv.get(f) is not None and conf.get(f, 1.0) < s.review_confidence_threshold]
    if low:
        out.append(issue("LOW_CONFIDENCE", "warning", "Low extraction confidence for: " + ", ".join(low),
                         low[0], fields=low))
    oc = inv.get("ocr_confidence")
    if oc is not None and oc < s.ocr_low_confidence:
        out.append(issue("OCR_LOW_QUALITY", "warning", f"Poor scan quality (OCR confidence {oc:.0f}/100)", None,
                         ocr_confidence=oc))
    return out


def needs_review(issues: list[dict]) -> bool:
    return any(i["severity"] == "error" or i["code"] in REVIEW_WARNING_CODES for i in issues)
