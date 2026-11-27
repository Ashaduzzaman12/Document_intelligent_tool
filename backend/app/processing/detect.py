"""Content-based file type detection (never trust the extension alone)."""
from __future__ import annotations

import zipfile
from pathlib import Path

from .types import ProcessingError

_EXT_ALIASES = {"jpeg": "jpg", "tif": "tiff"}


def detect_file_type(path: Path, claimed_ext: str | None = None) -> str:
    """Return one of pdf|jpg|png|tiff|xlsx|xls|csv based on magic bytes."""
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
    except OSError as e:
        raise ProcessingError("file_unreadable", f"Cannot read file: {e}")
    if not head:
        raise ProcessingError("empty_file", "File is empty")

    ext = (claimed_ext or path.suffix.lstrip(".")).lower()
    ext = _EXT_ALIASES.get(ext, ext)

    if head.lstrip(b"\x00\r\n ")[:5] == b"%PDF-" or b"%PDF-" in head[:1024]:
        return "pdf"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head[:4] in (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+"):
        return "tiff"
    if head.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(path) as z:
                names = set(z.namelist())
        except zipfile.BadZipFile:
            raise ProcessingError("corrupt_file", "Spreadsheet archive is corrupted")
        if any(n.startswith("xl/") for n in names):
            return "xlsx"
        raise ProcessingError("unsupported_type", "ZIP archive is not an Excel workbook")
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "xls"

    if head.startswith((b"\xff\xfe", b"\xfe\xff")):       # UTF-16 text (BOM): CSV exported from Excel
        return "csv"
    # Text based: CSV
    if ext == "csv" or ext in ("txt", "tsv"):
        if b"\x00" in head:
            raise ProcessingError("corrupt_file", "CSV contains binary data")
        return "csv"
    if ext in ("pdf", "jpg", "png", "tiff", "xlsx", "xls"):
        raise ProcessingError(
            "corrupt_file", f"File claims to be .{ext} but its content is not a valid {ext.upper()}")
    if b"\x00" not in head:
        try:
            head.decode("utf-8")
            return "csv"
        except UnicodeDecodeError:
            pass
    raise ProcessingError("unsupported_type", "Unsupported or unrecognised file type")
