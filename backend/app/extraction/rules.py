"""Deterministic, label-driven extraction from page text (digital PDFs and OCR output).

Principles
  * a value is only returned when it is anchored to a label or a strongly typed pattern;
  * everything else stays ``None`` (reported as missing, never guessed);
  * every returned field carries a confidence and the source snippet it came from;
  * OCR confidence scales field confidence, and arithmetic agreement (subtotal+tax=total) raises it.
"""
from __future__ import annotations

import re

from ..processing.types import PageResult
from .normalize import (ISO_CURRENCIES, PREFIXED, CURRENCY_SYMBOLS, norm_invoice_no, normalize_currency_code,
                        parse_amount, parse_date)
from .schema import empty_invoice, set_field

# ------------------------------------------------------------------ regex building blocks
_CUR = r"(?:[A-Za-z]{3}\s?|US\$\s?|[$€£৳₹¥]\s?|Tk\.?\s?|Rs\.?\s?)"
MONEY = rf"(?:{_CUR})?\(?-?\d[\d.,]*\d\)?|(?:{_CUR})?\(?-?\d\)?"
MONEY_STRICT = rf"(?:{_CUR})?\(?-?\d{{1,3}}(?:[.,]\d{{3}})*[.,]\d{{2}}\)?|(?:{_CUR})?\(?-?\d+[.,]\d{{2}}\)?"
_NUM_TOKEN = r"[A-Za-z0-9][A-Za-z0-9\-/_.#]*[A-Za-z0-9]|[A-Za-z0-9]"

INV_NO_PATTERNS = [
    re.compile(r"(?i)\b(?:tax\s+)?(?:i?nvoice|inv|bill|receipt)\s*(?:no\.?|number|num\.?|nr\.?|#|id)[\s:.\-#]*"
               rf"({_NUM_TOKEN})"),
    re.compile(rf"(?i)\b(?:receipt\s*/\s*invoice|invoice)\s*[:#][\s:#]*({_NUM_TOKEN})"),
    re.compile(rf"(?i)\bref(?:erence)?\s*(?:no\.?|number|#)[\s:.\-#]*({_NUM_TOKEN})"),
]
DATE_FRAG = (r"(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|"
             r"\d{1,2}(?:st|nd|rd|th)?[\s\-/.]+[A-Za-z]{3,9}\.?,?[\s\-/.]+\d{2,4}|"
             r"[A-Za-z]{3,9}\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{2,4})")
DATE_LABELS = [
    (re.compile(rf"(?i)\binvoice\s*date\s*[:\-]?\s*{DATE_FRAG}"), 0.95),
    (re.compile(rf"(?i)\b(?:date\s+of\s+issue|issue\s*date|billing\s*date|bill\s*date|dated)\s*[:\-]?\s*{DATE_FRAG}"), 0.92),
    (re.compile(rf"(?i)(?<!due )(?<!due-)(?<!ship )(?<!order )(?<!delivery )(?<!payment )\bdate\s*[:\-]\s*{DATE_FRAG}"), 0.85),
    (re.compile(rf"(?i)(?<!due )(?<!ship )(?<!order )(?<!delivery )^date\s+{DATE_FRAG}", re.M), 0.8),
]
SUPPLIER_LABELS = re.compile(r"(?i)^\s*(?:sold\s*by|supplier(?:\s*name)?|vendor(?:\s*name)?|seller|issued\s*by|from|payee|remit\s*to)\s*[:\-]\s*(.+?)\s*$")
CUSTOMER_LABELS = re.compile(r"(?i)^\s*(?:bill(?:ed)?\s*to|sold\s*to|customer(?:\s*name)?|client(?:\s*name)?|buyer|ship\s*to|invoice\s*to|attention)\s*[:\-]?\s*(.*?)\s*$")
SUPPLIER_STOP = re.compile(r"(?i)^(?:tax\s+invoice|invoice|receipt|bill|statement|credit\s+note|proforma(?:\s+invoice)?|"
                           r"original|duplicate|copy|page\s+\d+.*|date.*|invoice\s+(?:no|number|date|#).*)$")
COMPANY_HINT = re.compile(r"(?i)\b(ltd|limited|llc|inc|corp|co|gmbh|pvt|plc|llp|company|traders|group|services|"
                          r"industries|enterprises?|works|supplies|stationers|mills|solutions|logistics)\b\.?")
HEADER_WORDS = re.compile(r"(?i)\b(description|item|qty|quantity|unit\s*price|rate|amount|particulars)\b")

SUBTOTAL_RX = re.compile(r"(?i)\b(?:sub\s*-?\s*total|net\s*(?:amount|total)|amount\s*before\s*tax|taxable\s*(?:amount|value))\b")
TOTAL_STRONG_RX = re.compile(r"(?i)\b(?:grand\s*total|total\s*due|amount\s*due|balance\s*due|invoice\s*total|total\s*amount|total\s*payable|amount\s*payable|total\s*\(?incl[^)]*\)?)\b")
TOTAL_RX = re.compile(r"(?i)\btotal\b")
TAX_RX = re.compile(r"(?i)\b(?:vat|gst|hst|igst|cgst|sgst|sales\s*tax|tax)\b")
TAX_NOISE_RX = re.compile(r"(?i)\b(?:vat|gst|tax)\s*(?:id|no\.?|number|reg\w*|nr\.?)\b|\btin\b|\btax\s+invoice\b|\bbin\b")
SUMMARY_LINE_RX = re.compile(r"(?i)\b(?:sub\s*-?\s*total|total|vat|gst|hst|tax|discount|shipping|freight|balance|amount\s*due|"
                             r"rounding|paid|deposit|currency|date|invoice|bill|customer|supplier|vendor|phone|tel|fax|email|"
                             r"account|iban|swift|bank)\b")
SUMMARY_START_RX = re.compile(r"(?i)^(?:sub\s*-?\s*total|total|grand|vat|gst|hst|tax|balance|amount\s*due|net\s|discount|rounding|paid)\b")
PCT_RX = re.compile(r"\(?\s*\d+(?:\.\d+)?\s*%\s*\)?")

ITEM_PATTERNS = [
    # "2 x Widget @ $5.00   $10.00"
    re.compile(rf"^(?P<qty>\d+(?:\.\d+)?)\s*[x×]\s*(?P<desc>.+?)\s*@\s*(?P<unit>{MONEY_STRICT})\s+(?P<amt>{MONEY_STRICT})$", re.I),
    # "Widget   2   $5.00   $10.00"
    re.compile(rf"^(?P<desc>.+?)\s+(?P<qty>\d+(?:\.\d+)?)\s+(?P<unit>{MONEY})\s+(?P<amt>{MONEY})$"),
]
ITEM_FALLBACKS = [
    # "Widget   2   $10.00"   (qty + amount only)
    re.compile(rf"^(?P<desc>[A-Za-z].+?)\s+(?P<qty>\d{{1,4}}(?:\.\d+)?)\s+(?P<amt>{MONEY_STRICT})$"),
    # "Widget   $10.00"
    re.compile(rf"^(?P<desc>[A-Za-z].+?)\s{{2,}}(?P<amt>{MONEY_STRICT})$"),
]


def _clean_lines(text: str) -> list[str]:
    return [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines() if ln.strip()]


def ocr_factor(ocr_conf: float | None) -> float:
    """Map tesseract mean word confidence (0-100) to a multiplier for field confidence."""
    if ocr_conf is None:
        return 1.0
    return max(0.3, min(1.0, 0.35 + ocr_conf / 100 * 0.65 / 0.9 * 0.9))   # 95 -> ~0.97, 65 -> ~0.77, 40 -> ~0.61


# ------------------------------------------------------------------ individual field extractors
def find_invoice_number(text: str) -> tuple[str | None, float, str | None]:
    for i, rx in enumerate(INV_NO_PATTERNS):
        for m in rx.finditer(text):
            tok = m.group(1).strip(".-/_#")
            if not re.search(r"\d", tok) or len(tok) < 3:
                continue
            if re.fullmatch(r"(?i)(?:date|number|no|invoice)", tok):
                continue
            return tok, (0.95 if i == 0 else 0.85 if i == 1 else 0.6), m.group(0)
    return None, 0.0, None


def find_date(text: str) -> tuple[str | None, float, str | None, bool]:
    for rx, base in DATE_LABELS:
        for m in rx.finditer(text):
            iso, ambiguous = parse_date(m.group(1).strip())
            if iso:
                return iso, base * (0.8 if ambiguous else 1.0), m.group(0), ambiguous
    return None, 0.0, None, False


def find_supplier(lines: list[str]) -> tuple[str | None, float, str | None]:
    for ln in lines:
        m = SUPPLIER_LABELS.match(ln)
        if m and len(m.group(1)) > 2:
            return m.group(1).strip(" :-"), 0.93, ln
    for ln in lines[:8]:
        if SUPPLIER_STOP.match(ln) or CUSTOMER_LABELS.match(ln):
            continue
        if re.search(r"(?i)\b(invoice|receipt|date|total|bill|page)\b", ln) and not COMPANY_HINT.search(ln):
            continue
        letters = sum(c.isalpha() for c in ln)
        if letters < 4 or letters / max(1, len(ln)) < 0.6 or HEADER_WORDS.search(ln):
            continue
        if re.match(r"^\d", ln):        # street address / numbers
            continue
        return ln, (0.72 if COMPANY_HINT.search(ln) else 0.5), ln
    return None, 0.0, None


def find_customer(lines: list[str]) -> tuple[str | None, float, str | None]:
    for i, ln in enumerate(lines):
        m = CUSTOMER_LABELS.match(ln)
        if not m:
            continue
        label_only = ln.lower().startswith(("ship to", "attention"))
        val = m.group(1).strip(" :-")
        if not val and i + 1 < len(lines):           # value on next line
            val = lines[i + 1].strip()
            if HEADER_WORDS.search(val) or CUSTOMER_LABELS.match(val) or re.match(r"^[\d\W]+$", val):
                continue
        if not val or HEADER_WORDS.search(val) and len(val.split()) <= 3:
            continue
        if label_only:
            continue
        return val, 0.92, ln
    return None, 0.0, None


def _amount_on_line(line: str, strip_pct: bool = True) -> float | None:
    ln = PCT_RX.sub(" ", line) if strip_pct else line
    toks = re.findall(MONEY, ln)
    for tok in reversed(toks):
        v = parse_amount(tok.strip())
        if v is not None:
            return v
    return None


def find_amounts(lines: list[str]) -> dict[str, tuple[float, float, str]]:
    """Return {field: (value, confidence, evidence)} for subtotal / tax / total."""
    sub = tax_parts = None
    out: dict[str, tuple[float, float, str]] = {}
    strong = std = None
    tax_vals: list[tuple[float, str]] = []
    for ln in lines:
        low = ln.lower()
        is_sub = bool(SUBTOTAL_RX.search(ln))
        if is_sub:
            v = _amount_on_line(SUBTOTAL_RX.split(ln, maxsplit=1)[-1] or ln)
            if v is not None:
                sub = (v, 0.93, ln)
            continue
        if TOTAL_STRONG_RX.search(ln):
            v = _amount_on_line(TOTAL_STRONG_RX.split(ln, maxsplit=1)[-1] or ln)
            if v is not None:
                strong = (v, 0.95, ln)
            continue
        if TAX_RX.search(ln) and not TAX_NOISE_RX.search(ln):
            tail = TAX_RX.split(ln, maxsplit=1)[-1]
            v = _amount_on_line(tail)
            if v is not None and not re.search(r"(?i)\btotal\b", low):
                tax_vals.append((v, ln))
            continue
        if TOTAL_RX.search(ln) and not re.search(r"(?i)\b(?:item|description|qty|rate|unit)\b", ln):
            v = _amount_on_line(TOTAL_RX.split(ln, maxsplit=1)[-1])
            if v is not None:
                std = (v, 0.9, ln)
    if sub:
        out["subtotal"] = sub
    total = strong or std
    if total:
        out["total"] = total
    if tax_vals:
        s = round(sum(v for v, _ in tax_vals), 2)
        out["tax"] = (s, 0.92 if len(tax_vals) == 1 else 0.85, tax_vals[-1][1])
    pct = None
    for ln in lines:
        if TAX_RX.search(ln) and not TAX_NOISE_RX.search(ln):
            m = re.search(r"(\d+(?:\.\d+)?)\s*%", ln)
            if m:
                pct = float(m.group(1))
    if pct is not None:
        out["_tax_rate"] = (pct, 0.9, "")
    return out


def find_currency(text: str) -> tuple[str | None, float, str | None]:
    m = re.search(r"(?i)\bcurrency\s*(?:code)?\s*[:\-]?\s*([A-Za-z]{3}|[$€£৳₹])", text)
    if m:
        code = normalize_currency_code(m.group(1))
        if code:
            return code, 0.96, m.group(0)
    m = re.search(r"(?i)\ball\s+amounts?\s+(?:are\s+)?in\s+([A-Za-z]{3})\b", text)
    if m and m.group(1).upper() in ISO_CURRENCIES:
        return m.group(1).upper(), 0.95, m.group(0)
    counts: dict[str, int] = {}
    for m in re.finditer(r"\b([A-Z]{3})\s?\d", text):
        if m.group(1) in ISO_CURRENCIES:
            counts[m.group(1)] = counts.get(m.group(1), 0) + 1
    for m in re.finditer(r"(US\$|CA\$|C\$|A\$|AU\$|S\$|NZ\$|HK\$)\s?\d", text):
        c = PREFIXED[m.group(1)]
        counts[c] = counts.get(c, 0) + 1
    for sym, code in CURRENCY_SYMBOLS.items():
        n = len(re.findall(re.escape(sym) + r"\s?\d", text))
        if n:
            counts[code] = counts.get(code, 0) + n
    if counts:
        code = max(counts, key=counts.get)
        return code, 0.9, f"amount prefix {code}"
    if re.search(r"\$\s?\d", text):
        return "USD", 0.7, "'$' symbol only - assumed USD (could also be CAD/AUD/etc.)"
    return None, 0.0, None


def find_line_items(lines: list[str]) -> list[dict]:
    items: list[dict] = []
    for ln in lines:
        item = None
        if not SUMMARY_START_RX.match(ln):
            for rx in ITEM_PATTERNS:
                m = rx.match(ln)
                if m:
                    item = _item_from_match(m)
                    if item:
                        break
        if item is None and not SUMMARY_LINE_RX.search(ln) and not (
                HEADER_WORDS.search(ln) and not re.search(r"\d+[.,]\d{2}", ln)):
            for rx in ITEM_FALLBACKS:
                m = rx.match(ln)
                if m:
                    item = _item_from_match(m)
                    if item:
                        item["partial"] = True
                        break
        if item:
            items.append(item)
    return items


def _item_from_match(m: re.Match) -> dict | None:
    gd = m.groupdict()
    desc = (gd.get("desc") or "").strip(" -:@")
    amt = parse_amount(gd.get("amt"))
    if not desc or amt is None:
        return None
    if re.fullmatch(r"[\W\d_]+", desc):
        return None
    qty = parse_amount(gd.get("qty")) if gd.get("qty") else None
    unit = parse_amount(gd.get("unit")) if gd.get("unit") else None
    return {"description": desc, "quantity": qty, "unit_price": unit, "amount": amt}


# ------------------------------------------------------------------ segment -> invoice
def extract_from_text(text: str, ocr_conf: float | None = None) -> dict:
    inv = empty_invoice()
    lines = _clean_lines(text)
    f = ocr_factor(ocr_conf)

    v, c, ev = find_invoice_number(text)
    set_field(inv, "invoice_number", v, c * f, ev)
    iso, c, ev, ambiguous = find_date(text)
    set_field(inv, "invoice_date", iso, c * f, ev)
    if ambiguous:
        inv["warnings"].append("invoice date is ambiguous (day/month order unknown); assumed day-first")
    v, c, ev = find_supplier(lines)
    set_field(inv, "supplier_name", v, c * f, ev)
    v, c, ev = find_customer(lines)
    set_field(inv, "customer_name", v, c * f, ev)
    v, c, ev = find_currency(text)
    set_field(inv, "currency", v, c * f, ev)
    amts = find_amounts(lines)
    for k in ("subtotal", "tax", "total"):
        if k in amts:
            val, c, ev = amts[k]
            set_field(inv, k, val, c * f, ev)
    if "_tax_rate" in amts:
        inv["extras"]["tax_rate_percent"] = amts["_tax_rate"][0]
    inv["line_items"] = find_line_items(lines)
    inv["ocr_confidence"] = ocr_conf
    inv["method"] = "rules"
    _boost_by_arithmetic(inv)
    return inv


def _boost_by_arithmetic(inv: dict) -> None:
    """If subtotal + tax == total the three numbers (very likely) were read correctly."""
    s, t, g = inv.get("subtotal"), inv.get("tax"), inv.get("total")
    if s is not None and t is not None and g is not None and abs(s + t - g) <= 0.011:
        for k in ("subtotal", "tax", "total"):
            inv["confidence"][k] = max(inv["confidence"].get(k, 0), 0.97)


# ------------------------------------------------------------------ document -> invoices
def segment_pages(pages: list[PageResult]) -> list[list[PageResult]]:
    """Group consecutive pages into invoices.

    A page starts a new invoice when it carries an invoice number different from the current
    one; pages without a number (continuations) or repeating the same number are appended.
    """
    segments: list[list[PageResult]] = []
    cur_no: str | None = None
    for p in pages:
        if not p.text or not p.text.strip():
            if segments:
                segments[-1].append(p)
            continue
        tok, _, _ = find_invoice_number(p.text)
        no = norm_invoice_no(tok)
        if not segments:
            segments.append([p]); cur_no = no
        elif no is None or no == cur_no:
            segments[-1].append(p)
        else:
            segments.append([p]); cur_no = no
    return segments


def extract_document(pages: list[PageResult]) -> list[dict]:
    invoices: list[dict] = []
    for seg in segment_pages(pages):
        text = "\n".join(p.text for p in seg if p.text)
        confs = [p.ocr_confidence for p in seg if p.ocr_confidence is not None]
        ocr_conf = sum(confs) / len(confs) if confs else None
        inv = extract_from_text(text, ocr_conf)
        inv["page_start"], inv["page_end"] = seg[0].page_no, seg[-1].page_no
        inv["_text"] = text         # kept in memory for the optional LLM pass; stripped before persisting
        invoices.append(inv)
    return invoices
