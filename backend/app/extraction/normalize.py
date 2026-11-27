"""Value normalisation shared by the extractors, spreadsheet parser and validators.

Design rule: normalisation may *reformat* a value that is present in the source but must
never *invent* one.  Anything ambiguous returns a flag so callers can lower confidence.
"""
from __future__ import annotations

import datetime as dt
import difflib
import re
from decimal import Decimal, InvalidOperation

CURRENCY_SYMBOLS = {"€": "EUR", "£": "GBP", "৳": "BDT", "₹": "INR", "¥": "JPY", "₩": "KRW", "₫": "VND"}
ISO_CURRENCIES = {
    "USD", "EUR", "GBP", "BDT", "INR", "JPY", "CNY", "CAD", "AUD", "CHF", "SGD", "AED", "SAR",
    "PKR", "LKR", "NPR", "MYR", "THB", "IDR", "HKD", "NZD", "ZAR", "SEK", "NOK", "DKK", "KRW",
    "BRL", "MXN", "RUB", "PLN", "CZK", "HUF", "PHP", "VND", "EGP", "NGN", "KES",
}
PREFIXED = {"US$": "USD", "CA$": "CAD", "C$": "CAD", "A$": "AUD", "AU$": "AUD", "S$": "SGD",
            "NZ$": "NZD", "HK$": "HKD"}

MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
MONTHS.update({"sept": 9})

_COMPANY_SUFFIX = re.compile(
    r"\b(ltd|limited|llc|l\.l\.c|inc|incorporated|corp|corporation|co|company|gmbh|pvt|plc|"
    r"llp|sa|srl|bv|ag|pty|pte|bhd|enterprises?|traders?|industries|group|holdings)\b\.?", re.I)


def parse_amount(value) -> float | None:
    """Parse '1,234.56', '1.234,56', '($12.00)', '12.50-', 1234 -> float.  None if unparseable."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return round(float(value), 4)
    if isinstance(value, Decimal):
        return round(float(value), 4)
    s = str(value).strip()
    if not s:
        return None
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg, s = True, s[1:-1]
    if s.endswith("-") and not s.startswith("-"):
        neg, s = True, s[:-1]
    s = re.sub(r"(?i)\b(cr|dr)\b\.?$", "", s).strip()
    for sym in list(CURRENCY_SYMBOLS) + ["$", "Tk.", "Tk", "Rs.", "Rs"]:
        s = s.replace(sym, "")
    s = re.sub(r"(?i)\b[A-Z]{3}\b", "", s).strip()
    s = s.replace(" ", " ").replace(" ", "")
    if s.startswith("-"):
        neg, s = True, s[1:]
    if s.startswith("+"):
        s = s[1:]
    if not re.fullmatch(r"\d[\d.,]*", s):
        return None
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):          # 1.234,56
            s = s.replace(".", "").replace(",", ".")
        else:                                     # 1,234.56
            s = s.replace(",", "")
    elif "," in s:
        head, _, tail = s.rpartition(",")
        if len(tail) == 3 and head:               # 1,234 or 1,234,567 -> thousands
            s = s.replace(",", "")
        elif len(tail) in (1, 2) and "," not in head:   # 12,5 / 12,50 -> decimal comma
            s = head + "." + tail
        else:
            s = s.replace(",", "")
    elif s.count(".") > 1:                        # 1.234.567
        s = s.replace(".", "")
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    out = float(d)
    return round(-out if neg else out, 4)


_DATE_PATTERNS = [
    # (regex, kind)
    (re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$"), "ymd"),
    (re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4}|\d{2})$"), "dmy_or_mdy"),
    (re.compile(r"^(\d{1,2})(?:st|nd|rd|th)?[\s\-/.]+([A-Za-z]{3,9})\.?,?[\s\-/.]+(\d{4}|\d{2})$"), "d_mon_y"),
    (re.compile(r"^([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4}|\d{2})$"), "mon_d_y"),
]


def _year(y: str) -> int:
    n = int(y)
    if len(y) == 2:
        n += 2000 if n <= 69 else 1900
    return n


def _mk(y: int, m: int, d: int) -> str | None:
    try:
        return dt.date(y, m, d).isoformat()
    except ValueError:
        return None


def parse_date(value) -> tuple[str | None, bool]:
    """Return (iso_date | None, ambiguous).  Ambiguous = 03/04/2024 style (day/month unknowable)."""
    if value is None:
        return None, False
    if isinstance(value, dt.datetime):
        return value.date().isoformat(), False
    if isinstance(value, dt.date):
        return value.isoformat(), False
    s = str(value).strip()
    if not s:
        return None, False
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}.*", s):
        s = s[:10]
    for rx, kind in _DATE_PATTERNS:
        m = rx.match(s)
        if not m:
            continue
        if kind == "ymd":
            return _mk(int(m[1]), int(m[2]), int(m[3])), False
        if kind == "dmy_or_mdy":
            a, b, y = int(m[1]), int(m[2]), _year(m[3])
            if a > 12 and b <= 12:
                return _mk(y, b, a), False
            if b > 12 and a <= 12:
                return _mk(y, a, b), False
            if a == b:
                return _mk(y, a, b), False
            if a <= 12 and b <= 12:
                return _mk(y, b, a), True      # assume day-first, flag ambiguity
            return None, False
        if kind == "d_mon_y":
            mon = MONTHS.get(m[2][:4].lower()) or MONTHS.get(m[2][:3].lower())
            return (_mk(_year(m[3]), mon, int(m[1])), False) if mon else (None, False)
        if kind == "mon_d_y":
            mon = MONTHS.get(m[1][:4].lower()) or MONTHS.get(m[1][:3].lower())
            return (_mk(_year(m[3]), mon, int(m[2])), False) if mon else (None, False)
    return None, False


def norm_invoice_no(s) -> str | None:
    if s is None:
        return None
    n = re.sub(r"[^A-Z0-9]", "", str(s).upper())
    return n or None


def norm_name(s) -> str | None:
    if not s:
        return None
    n = str(s).lower()
    n = _COMPANY_SUFFIX.sub(" ", n)
    n = re.sub(r"[^a-z0-9 ]+", " ", n)
    n = re.sub(r"\s+", " ", n).strip()
    return n or None


def name_similarity(a: str | None, b: str | None) -> float:
    na, nb = norm_name(a), norm_name(b)
    if not na or not nb:
        return 0.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def amounts_equal(a: float | None, b: float | None, tol: float = 0.01) -> bool:
    if a is None or b is None:
        return a is b
    return abs(Decimal(str(a)) - Decimal(str(b))) <= Decimal(str(tol))


def normalize_currency_code(value) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if s in CURRENCY_SYMBOLS:
        return CURRENCY_SYMBOLS[s]
    if s in PREFIXED:
        return PREFIXED[s]
    if s == "$":
        return "USD"
    u = s.upper().replace(".", "")
    if u in ISO_CURRENCIES:
        return u
    if u in ("TK", "TAKA"):
        return "BDT"
    return None
