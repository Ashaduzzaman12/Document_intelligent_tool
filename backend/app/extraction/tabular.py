"""Structured extraction from spreadsheet grids (XLSX / XLS / CSV).

Supports the three layouts seen in practice:
  1. *records*  - a header row with an invoice-number column; one row per invoice (summary) or one
                  row per line item (flat export, invoice fields repeated);
  2. *items sheet* - a separate sheet/table keyed by invoice number, joined to the summary rows;
  3. *form*     - a printed-form style sheet: label/value cells plus an item table.
No value is ever inferred: absent columns/cells give ``None``.
"""
from __future__ import annotations

import re
from collections import OrderedDict
from typing import Any

from ..processing.types import PageResult
from .normalize import norm_invoice_no, normalize_currency_code, parse_amount, parse_date
from .schema import empty_invoice, set_field

SYNONYMS: dict[str, list[str]] = {
    "invoice_number": ["invoice no", "invoice number", "invoice #", "invoice num", "inv no", "inv #", "inv number",
                       "invoice id", "bill no", "bill number", "invoice", "document no", "doc no"],
    "invoice_date": ["invoice date", "inv date", "bill date", "date of issue", "issue date", "date", "dated"],
    "supplier_name": ["supplier", "supplier name", "vendor", "vendor name", "seller", "sold by", "from", "issued by"],
    "customer_name": ["customer", "customer name", "client", "client name", "bill to", "billed to", "buyer", "sold to"],
    "currency": ["currency", "currency code", "curr", "ccy"],
    "subtotal": ["subtotal", "sub total", "net amount", "net total", "taxable amount", "taxable value", "amount before tax"],
    "tax": ["tax", "vat", "gst", "tax amount", "vat amount", "gst amount", "sales tax"],
    "total": ["total", "grand total", "invoice total", "total amount", "amount due", "total due", "gross amount"],
    "description": ["description", "item", "item description", "product", "particulars", "details", "service"],
    "quantity": ["qty", "quantity", "units", "no of units"],
    "unit_price": ["unit price", "price", "rate", "unit cost", "unit rate", "price each"],
    "line_amount": ["line amount", "amount", "line total", "extended", "extended price", "item total", "line_amount"],
}
_LOOKUP: dict[str, str] = {}
for _field, _names in SYNONYMS.items():
    for _n in _names:
        _LOOKUP.setdefault(_n, _field)

SCALARS = ["invoice_number", "invoice_date", "supplier_name", "customer_name", "currency", "subtotal", "tax", "total"]
ITEM_FIELDS = ["description", "quantity", "unit_price", "line_amount"]


def _norm_header(v: Any) -> str:
    s = str(v or "").lower().replace("_", " ").replace("-", " ")
    s = re.sub(r"[^a-z0-9# ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _blank(v: Any) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def _find_header(grid: list[list[Any]]) -> tuple[int, dict[str, int]] | None:
    """Locate the header row: the first row (within 40) that maps >=3 columns to known fields."""
    for r, row in enumerate(grid[:40]):
        mapping: dict[str, int] = {}
        for c, cell in enumerate(row):
            if _blank(cell) or not isinstance(cell, str):
                continue
            f = _LOOKUP.get(_norm_header(cell))
            if f and f not in mapping:
                mapping[f] = c
        if len(mapping) >= 3 and (("invoice_number" in mapping) or ("description" in mapping and
                                                                     ("line_amount" in mapping or "quantity" in mapping))):
            return r, mapping
    return None


def _num(v: Any) -> float | None:
    return parse_amount(v)


def _text(v: Any) -> str | None:
    if _blank(v):
        return None
    return re.sub(r"\s+", " ", str(v)).strip()


def _item(row: list[Any], m: dict[str, int]) -> dict | None:
    g = lambda k: row[m[k]] if k in m and m[k] < len(row) else None  # noqa: E731
    desc, qty, unit, amt = _text(g("description")), _num(g("quantity")), _num(g("unit_price")), _num(g("line_amount"))
    if desc is None and amt is None:
        return None
    return {"description": desc, "quantity": qty, "unit_price": unit, "amount": amt}


def _apply_scalar(inv: dict, field: str, raw: Any, ref: str, conf: float = 0.97) -> None:
    if _blank(raw):
        return
    if field == "invoice_date":
        iso, amb = parse_date(raw)
        if iso is None:
            inv["warnings"].append(f"invoice_date '{raw}' could not be parsed")
            return
        if amb:
            inv["warnings"].append("invoice date is ambiguous (day/month order unknown); assumed day-first")
            conf *= 0.8
        set_field(inv, field, iso, conf, ref)
    elif field in ("subtotal", "tax", "total"):
        v = _num(raw)
        if v is None:
            inv["warnings"].append(f"{field} '{raw}' is not a valid number")
            return
        set_field(inv, field, v, conf, ref)
    elif field == "currency":
        code = normalize_currency_code(raw)
        if code is None:
            inv["warnings"].append(f"currency '{raw}' not recognised")
            return
        set_field(inv, field, code, conf, ref)
    elif field == "invoice_number":
        set_field(inv, field, str(raw).strip() if not isinstance(raw, float) else f"{raw:g}", conf, ref)
    else:
        set_field(inv, field, _text(raw), conf, ref)


def _ref(label: str, r: int, c: int | None = None) -> str:
    return f"{label}!R{r + 1}" + (f"C{c + 1}" if c is not None else "")


def _records_sheet(page: PageResult, hdr_row: int, m: dict[str, int]) -> tuple[list[dict], dict[str, list[dict]]]:
    """Parse a records table.  Returns (invoices, items_by_invoice_no_norm)."""
    grid = page.table or []
    label = page.label or "sheet"
    groups: "OrderedDict[str, dict]" = OrderedDict()
    has_header_fields = any(f in m for f in ("total", "subtotal", "invoice_date", "supplier_name"))
    item_rows: dict[str, list[dict]] = {}
    anon = 0
    for r in range(hdr_row + 1, len(grid)):
        row = grid[r]
        if all(_blank(c) for c in row):
            continue
        raw_no = row[m["invoice_number"]] if "invoice_number" in m and m["invoice_number"] < len(row) else None
        if _blank(raw_no):
            if "invoice_number" in m:
                continue                      # skip subtotal/footer rows in a keyed table
            key = f"__anon{anon}"
        else:
            key = norm_invoice_no(raw_no) or str(raw_no)
        item = _item(row, m)
        if item:
            item_rows.setdefault(key, []).append(item)
        if not has_header_fields:
            continue
        g = groups.get(key)
        if g is None:
            inv = empty_invoice()
            inv["source_ref"] = f"{label}!row {r + 1}"
            inv["page_start"] = inv["page_end"] = page.page_no
            for f in SCALARS:
                if f in m and m[f] < len(row):
                    _apply_scalar(inv, f, row[m[f]], _ref(label, r, m[f]))
            inv["method"] = "structured"
            groups[key] = inv
        else:
            # flat export: fill fields that were blank on the first row, flag conflicting repeats
            for f in SCALARS:
                if f in m and m[f] < len(row) and not _blank(row[m[f]]):
                    if g.get(f) is None:
                        _apply_scalar(g, f, row[m[f]], _ref(label, r, m[f]))
                    else:
                        probe = empty_invoice()
                        _apply_scalar(probe, f, row[m[f]], "")
                        if probe.get(f) is not None and probe[f] != g[f]:
                            g["warnings"].append(f"{f} differs between rows ({g[f]} vs {probe[f]})")
    invoices = list(groups.values())
    for key, inv in groups.items():
        inv["line_items"] = item_rows.get(key, [])
        inv["_key"] = key
    return invoices, item_rows


def _form_sheet(page: PageResult) -> dict | None:
    """Printed-form layout: label cell followed by a value cell, plus an item table."""
    grid = page.table or []
    label = page.label or "sheet"
    inv = empty_invoice()
    inv["source_ref"] = label
    inv["page_start"] = inv["page_end"] = page.page_no
    inv["method"] = "structured"
    found = 0
    first_text = None
    for r, row in enumerate(grid):
        for c, cell in enumerate(row):
            if _blank(cell):
                continue
            if first_text is None and isinstance(cell, str) and r < 3 and ":" not in cell:
                first_text = (cell, r, c)
            if not isinstance(cell, str):
                continue
            f = _LOOKUP.get(_norm_header(cell.rstrip(":")))
            if f in SCALARS and inv.get(f) is None:
                for c2 in range(c + 1, len(row)):
                    if not _blank(row[c2]):
                        before = inv.get(f)
                        _apply_scalar(inv, f, row[c2], _ref(label, r, c2))
                        found += inv.get(f) is not None and before is None
                        break
    if found < 2:
        return None
    if inv["supplier_name"] is None and first_text and not _LOOKUP.get(_norm_header(first_text[0])):
        set_field(inv, "supplier_name", _text(first_text[0]), 0.6, _ref(label, first_text[1], first_text[2]))
    hdr = _find_header(grid)
    if hdr:
        hr, m = hdr
        items = []
        for r in range(hr + 1, len(grid)):
            row = grid[r]
            if all(_blank(c) for c in row):
                if items:
                    break
                continue
            it = _item(row, m)
            if it and it["description"] and not _LOOKUP.get(_norm_header(it["description"])):
                items.append(it)
            elif items:
                break
        inv["line_items"] = items
    return inv


def extract_spreadsheet(pages: list[PageResult]) -> list[dict]:
    headers: list[dict] = []
    items_all: dict[str, list[dict]] = {}
    forms: list[dict] = []
    for pg in pages:
        if not pg.table:
            continue
        hdr = _find_header(pg.table)
        if hdr and "invoice_number" in hdr[1]:
            invs, items = _records_sheet(pg, *hdr)
            headers.extend(invs)
            for k, v in items.items():
                items_all.setdefault(k, []).extend(v)
        else:
            f = _form_sheet(pg)
            if f is not None:
                forms.append(f)
    for inv in headers:
        key = inv.pop("_key", None)
        if not inv["line_items"] and key in items_all:
            inv["line_items"] = items_all[key]
        elif key in items_all and items_all[key] is not inv["line_items"] and not inv["line_items"]:
            inv["line_items"] = items_all[key]
    out = headers + forms
    for inv in out:
        # line_amount missing but qty*unit present is *not* filled in - keep what the file says
        inv["line_items"] = [i for i in inv["line_items"] if i["description"] or i["amount"] is not None]
    return out
