"""Optional LLM extraction (Anthropic Messages API over plain HTTPS) with *grounding checks*.

The LLM is a fallback for what the deterministic rules could not read confidently.  Anything it
returns must be verifiable in the source text before it is accepted:
  * strings must occur in the text (whitespace/case-insensitive),
  * amounts must equal a number that is actually printed in the text,
  * dates must be printed (we parse them ourselves).
Ungrounded values are discarded and recorded as warnings - this is the "do not invent values"
guarantee, enforced in code rather than only requested in the prompt.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Callable

import requests

from ..config import Settings
from .normalize import normalize_currency_code, parse_amount, parse_date
from .prompts import EXTRACTION_SYSTEM, EXTRACTION_USER
from .rules import MONEY, ocr_factor
from .schema import REQUIRED_FIELDS, SCALAR_FIELDS, set_field

log = logging.getLogger("docintel.llm")
API_URL = "https://api.anthropic.com/v1/messages"

Transport = Callable[[str, dict, dict, float], dict]


def _default_transport(url: str, headers: dict, payload: dict, timeout: float) -> dict:
    r = requests.post(url, headers=headers, json=payload, timeout=timeout)
    r.raise_for_status()
    return r.json()


class LLMClient:
    def __init__(self, s: Settings, transport: Transport | None = None):
        self.s = s
        self.transport = transport or _default_transport

    def extract(self, text: str, focus: list[str]) -> dict | None:
        text = _truncate(text, self.s.llm_max_chars)
        payload = {
            "model": self.s.llm_model,
            "max_tokens": 4096,
            "temperature": 0,
            "system": EXTRACTION_SYSTEM,
            "messages": [{"role": "user", "content": EXTRACTION_USER.format(focus=", ".join(focus) or "all", text=text)}],
        }
        headers = {"x-api-key": self.s.anthropic_api_key, "anthropic-version": "2023-06-01",
                   "content-type": "application/json"}
        try:
            data = self.transport(API_URL, headers, payload, self.s.llm_timeout_s)
        except Exception as e:      # noqa: BLE001 - network/API errors must not fail the document
            log.warning("LLM call failed: %s", e)
            return None
        try:
            raw = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        except AttributeError:
            return None
        return parse_json_object(raw)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = int(limit * 0.6)
    return text[:head] + "\n...[truncated]...\n" + text[-(limit - head):]


def parse_json_object(raw: str) -> dict | None:
    raw = raw.strip()
    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
    try:
        v = json.loads(raw)
        return v if isinstance(v, dict) else None
    except json.JSONDecodeError:
        pass
    a, b = raw.find("{"), raw.rfind("}")
    if a >= 0 and b > a:
        try:
            v = json.loads(raw[a:b + 1])
            return v if isinstance(v, dict) else None
        except json.JSONDecodeError:
            return None
    return None


# ---------------------------------------------------------------- grounding
def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().casefold()


def printed_amounts(text: str) -> set[float]:
    out: set[float] = set()
    for tok in re.findall(MONEY, text):
        v = parse_amount(tok.strip())
        if v is not None:
            out.add(round(v, 2))
    return out


def _amount_grounded(v, amounts: set[float]) -> bool:
    p = parse_amount(v)
    return p is not None and any(abs(p - a) < 0.006 for a in amounts)


def ground_llm_output(data: dict, text: str) -> tuple[dict, list[str]]:
    """Return (accepted_values, warnings).  Only verifiable values survive."""
    ntext = _norm(text)
    amounts = printed_amounts(text)
    acc: dict = {}
    warns: list[str] = []
    for f in ("invoice_number", "supplier_name", "customer_name"):
        v = data.get(f)
        if v is None or str(v).strip() == "":
            continue
        v = str(v).strip()
        if _norm(v) in ntext or (f == "invoice_number" and _norm(v).lstrip("#") in ntext):
            acc[f] = v
        else:
            warns.append(f"LLM value for {f} rejected (not found in document text)")
    v = data.get("invoice_date")
    if v:
        if _norm(str(v)) in ntext:
            iso, amb = parse_date(str(v))
            if iso:
                acc["invoice_date"] = iso
                if amb:
                    acc["_date_ambiguous"] = True
            else:
                warns.append("LLM invoice_date could not be parsed")
        else:
            warns.append("LLM value for invoice_date rejected (not found in document text)")
    for f in ("subtotal", "tax", "total"):
        v = data.get(f)
        if v is None:
            continue
        if _amount_grounded(v, amounts):
            acc[f] = parse_amount(v)
        else:
            warns.append(f"LLM value for {f} rejected (number not printed in document)")
    v = data.get("currency")
    if v:
        code = normalize_currency_code(v)
        if code and (re.search(rf"\b{code}\b", text, re.I) or _currency_symbol_present(code, text)):
            acc["currency"] = code
        else:
            warns.append("LLM value for currency rejected (not stated in document)")
    items = []
    for it in data.get("line_items") or []:
        if not isinstance(it, dict):
            continue
        desc = str(it.get("description") or "").strip()
        amt = it.get("amount")
        if not desc or _norm(desc) not in ntext:
            continue
        if amt is not None and not _amount_grounded(amt, amounts):
            continue
        items.append({"description": desc, "quantity": parse_amount(it.get("quantity")),
                      "unit_price": parse_amount(it.get("unit_price")), "amount": parse_amount(amt)})
    if items:
        acc["line_items"] = items
    return acc, warns


def _currency_symbol_present(code: str, text: str) -> bool:
    sym = {"USD": "$", "EUR": "€", "GBP": "£", "BDT": "৳", "INR": "₹", "JPY": "¥"}.get(code)
    return bool(sym and sym in text)


# ---------------------------------------------------------------- merge policy
def needs_llm(inv: dict, threshold: float = 0.6) -> list[str]:
    """Fields worth a (paid, slower) LLM call: missing, low-confidence, or arithmetically inconsistent."""
    focus = [f for f in REQUIRED_FIELDS if inv.get(f) is None or inv["confidence"].get(f, 0) < threshold]
    for f in ("subtotal", "tax"):
        if inv.get(f) is None or inv["confidence"].get(f, 0) < threshold:
            focus.append(f)
    if not inv["line_items"]:
        focus.append("line_items")
    sub, tax, tot = inv.get("subtotal"), inv.get("tax"), inv.get("total")
    if sub is not None and tax is not None and tot is not None and abs(sub + tax - tot) > 0.02:
        focus += [f for f in ("subtotal", "tax", "total") if f not in focus]
    items = inv["line_items"]
    if items and sub is not None and all(i.get("amount") is not None for i in items) and abs(sum(i["amount"] for i in items) - sub) > 0.02:
        focus.append("line_items")
    return list(dict.fromkeys(focus))


def apply_llm(inv: dict, s: Settings, client: LLMClient) -> dict:
    text = inv.get("_text") or ""
    focus = needs_llm(inv, s.review_confidence_threshold)
    if not text or not focus:
        return inv
    data = client.extract(text, focus)
    if data is None:
        inv["warnings"].append("LLM extraction unavailable; rule-based result kept")
        return inv
    acc, warns = ground_llm_output(data, text)
    inv["warnings"].extend(warns)
    f = ocr_factor(inv.get("ocr_confidence"))
    used = False
    for k in SCALAR_FIELDS:
        if k not in acc:
            continue
        cur_conf = inv["confidence"].get(k, 0)
        if inv.get(k) is None or cur_conf < s.review_confidence_threshold or k in focus:
            if inv.get(k) is not None and inv[k] != acc[k]:
                inv["warnings"].append(f"{k}: rule value {inv[k]!r} replaced by grounded LLM value {acc[k]!r}")
            set_field(inv, k, acc[k], 0.82 * f, "llm (verified in text)")
            used = True
    if acc.get("_date_ambiguous"):
        inv["warnings"].append("invoice date is ambiguous (day/month order unknown); assumed day-first")
    if "line_items" in acc and _items_better(inv, acc["line_items"]):
        inv["line_items"] = acc["line_items"]
        used = True
    if used:
        inv["method"] = "hybrid"
    return inv


def _items_sum(items: list[dict]) -> float | None:
    vals = [i.get("amount") for i in items]
    return round(sum(vals), 2) if vals and all(v is not None for v in vals) else None


def _items_better(inv: dict, new: list[dict]) -> bool:
    old = inv["line_items"]
    if not old:
        return True
    sub = inv.get("subtotal")
    if sub is None:
        return False
    so, sn = _items_sum(old), _items_sum(new)
    return (so is None or abs(so - sub) > 0.02) and sn is not None and abs(sn - sub) <= 0.02
