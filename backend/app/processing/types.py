"""Shared data types and errors for the processing layer."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class ProcessingError(Exception):
    """A document-level failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


@dataclass
class PageResult:
    page_no: int
    method: str                    # text | ocr | sheet | none
    text: str = ""
    label: str | None = None       # sheet name
    ocr_confidence: float | None = None
    error: str | None = None
    table: list[list[Any]] | None = None     # raw cell grid for spreadsheets

    @property
    def char_count(self) -> int:
        return len(self.text or "")


@dataclass
class DocumentContent:
    file_type: str
    pages: list[PageResult] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # Spreadsheet only: parsed structured invoices (list of dict) are produced later by extraction.
    is_spreadsheet: bool = False

    @property
    def full_text(self) -> str:
        return "\n\n".join(p.text for p in self.pages if p.text)

    @property
    def ocr_pages(self) -> int:
        return sum(1 for p in self.pages if p.method == "ocr")
