"""Document processing entry point: detect type -> route to the right pipeline."""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from ..config import Settings
from .detect import detect_file_type
from .image import process_image
from .pdf import process_pdf
from .spreadsheet import process_spreadsheet
from .types import DocumentContent, PageResult, ProcessingError

__all__ = ["process_file", "detect_file_type", "DocumentContent", "PageResult", "ProcessingError"]


def process_file(path: str | Path, s: Settings, claimed_ext: str | None = None,
                 progress: Callable[[int, int, str], None] | None = None) -> DocumentContent:
    path = Path(path)
    ftype = detect_file_type(path, claimed_ext)
    if ftype == "pdf":
        return process_pdf(str(path), s, progress)
    if ftype in ("jpg", "png", "tiff"):
        return process_image(str(path), ftype, s, progress)
    if ftype in ("xlsx", "xls", "csv"):
        return process_spreadsheet(str(path), ftype, s)
    raise ProcessingError("unsupported_type", f"Unsupported type: {ftype}")
