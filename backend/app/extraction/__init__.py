"""Extraction orchestrator: structured parsing for spreadsheets, rules (+LLM fallback) for text."""
from __future__ import annotations

from ..config import Settings
from ..processing.types import DocumentContent
from . import rules, tabular
from .llm import LLMClient, apply_llm
from .normalize import norm_invoice_no, norm_name


def extract_invoices(content: DocumentContent, s: Settings, llm: LLMClient | None = None) -> list[dict]:
    """Return a list of invoice dicts (possibly empty) for a processed document."""
    if content.is_spreadsheet:
        invoices = tabular.extract_spreadsheet(content.pages)
        if not invoices:                     # unrecognised layout -> try generic text rules on the sheet text
            invoices = [i for i in rules.extract_document(content.pages) if _has_signal(i)]
            for i in invoices:
                i["method"] = "rules"
                i["warnings"].append("spreadsheet layout not recognised; text heuristics used")
    else:
        invoices = [i for i in rules.extract_document(content.pages) if _has_signal(i)]
        if s.llm_enabled:
            client = llm or LLMClient(s)
            for inv in invoices:
                apply_llm(inv, s, client)
    for inv in invoices:
        inv.pop("_text", None)
        inv["invoice_number_norm"] = norm_invoice_no(inv.get("invoice_number"))
        inv["supplier_norm"] = norm_name(inv.get("supplier_name"))
    return invoices


def _has_signal(inv: dict) -> bool:
    """Drop empty segments (e.g. a cover page) so they do not become phantom invoices."""
    return any(inv.get(k) is not None for k in ("invoice_number", "total", "subtotal")) or bool(inv["line_items"])
