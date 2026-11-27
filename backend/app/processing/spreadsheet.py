"""Spreadsheet parsing: XLSX / XLS / CSV -> one PageResult per sheet with a raw cell grid.

* multiple sheets, hidden sheets (flagged), empty sheets (skipped)
* CSV encoding detection (utf-8-sig, utf-16, cp1252, latin-1) and delimiter sniffing
* streaming reads (openpyxl read_only) so large workbooks do not exhaust memory
The text rendering (tab separated) feeds search; the grid feeds structured extraction.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import zipfile
from typing import Any

from ..config import Settings
from .types import DocumentContent, PageResult, ProcessingError

MAX_ROWS = 200_000
MAX_COLS = 200
TEXT_CAP = 400_000


def _cell_str(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, dt.datetime):
        return v.date().isoformat() if v.time() == dt.time(0) else v.isoformat(sep=" ")
    if isinstance(v, dt.date):
        return v.isoformat()
    if isinstance(v, float):
        return repr(round(v, 6)).rstrip("0").rstrip(".") if v != int(v) else str(int(v))
    return str(v).strip()


def _trim(grid: list[list[Any]]) -> list[list[Any]]:
    grid = [r[:MAX_COLS] for r in grid]
    while grid and all(c is None or str(c).strip() == "" for c in grid[-1]):
        grid.pop()
    return grid


def _page(idx: int, label: str, grid: list[list[Any]]) -> PageResult:
    grid = _trim(grid)
    lines = []
    size = 0
    for r in grid:
        line = "\t".join(_cell_str(c) for c in r).rstrip("\t")
        if line.strip():
            lines.append(line)
            size += len(line) + 1
            if size > TEXT_CAP:
                lines.append("... (truncated)")
                break
    return PageResult(page_no=idx, method="sheet", label=label, text="\n".join(lines), table=grid)


def _decode(raw: bytes) -> tuple[str, str]:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16"), "utf-16"
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1"), "latin-1"


def parse_csv(path: str) -> DocumentContent:
    with open(path, "rb") as f:
        raw = f.read()
    if b"\x00" in raw[:4096] and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise ProcessingError("corrupt_file", "CSV contains binary data")
    text, enc = _decode(raw)
    if not text.strip():
        raise ProcessingError("empty_document", "CSV file is empty")
    sample = text[:20000]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows: list[list[Any]] = []
    reader = csv.reader(io.StringIO(text), dialect)
    try:
        for i, row in enumerate(reader):
            if i >= MAX_ROWS:
                break
            rows.append(row)
    except csv.Error as e:
        raise ProcessingError("corrupt_file", f"CSV could not be parsed: {e}")
    content = DocumentContent(file_type="csv", is_spreadsheet=True)
    content.pages.append(_page(1, "csv", rows))
    if enc != "utf-8-sig":
        content.warnings.append(f"CSV decoded as {enc}")
    if not content.pages[0].table:
        raise ProcessingError("empty_document", "CSV contains no data")
    return content


def parse_xlsx(path: str) -> DocumentContent:
    import openpyxl
    from openpyxl.utils.exceptions import InvalidFileException

    try:
        with zipfile.ZipFile(path) as z:
            bad = z.testzip()
            if bad:
                raise ProcessingError("corrupt_file", f"Workbook archive is damaged ({bad})")
            total = sum(i.file_size for i in z.infolist())
            if total > 800 * 1024 * 1024:
                raise ProcessingError("file_too_large", "Workbook expands to an unsafe size")
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except ProcessingError:
        raise
    except (zipfile.BadZipFile, InvalidFileException, KeyError, ValueError, OSError) as e:
        raise ProcessingError("corrupt_file", f"Workbook could not be opened: {e}")
    except Exception as e:
        raise ProcessingError("corrupt_file", f"Workbook could not be opened: {e}")

    content = DocumentContent(file_type="xlsx", is_spreadsheet=True)
    try:
        for idx, ws in enumerate(wb.worksheets, start=1):
            if ws.sheet_state != "visible":
                content.warnings.append(f"sheet '{ws.title}' is {ws.sheet_state}; processed anyway")
            rows: list[list[Any]] = []
            try:
                for i, row in enumerate(ws.iter_rows(values_only=True)):
                    if i >= MAX_ROWS:
                        content.warnings.append(f"sheet '{ws.title}' truncated at {MAX_ROWS} rows")
                        break
                    rows.append(list(row))
            except Exception as e:
                content.warnings.append(f"sheet '{ws.title}' unreadable: {e}")
                content.pages.append(PageResult(page_no=idx, method="none", label=ws.title,
                                                error=f"sheet_unreadable: {e}"))
                continue
            pg = _page(idx, ws.title, rows)
            if not pg.table:
                content.warnings.append(f"sheet '{ws.title}' is empty")
                continue
            content.pages.append(pg)
    finally:
        wb.close()
    if not any(p.table for p in content.pages):
        raise ProcessingError("empty_document", "Workbook contains no data")
    return content


def parse_xls(path: str) -> DocumentContent:
    import xlrd

    try:
        wb = xlrd.open_workbook(path, on_demand=True)
    except Exception as e:
        raise ProcessingError("corrupt_file", f"Legacy workbook could not be opened: {e}")
    content = DocumentContent(file_type="xls", is_spreadsheet=True)
    try:
        for idx in range(wb.nsheets):
            sh = wb.sheet_by_index(idx)
            rows: list[list[Any]] = []
            for r in range(min(sh.nrows, MAX_ROWS)):
                row = []
                for c in range(min(sh.ncols, MAX_COLS)):
                    cell = sh.cell(r, c)
                    v = cell.value
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        try:
                            v = xlrd.xldate_as_datetime(v, wb.datemode)
                        except Exception:
                            pass
                    elif cell.ctype == xlrd.XL_CELL_EMPTY or cell.ctype == xlrd.XL_CELL_BLANK:
                        v = None
                    elif cell.ctype == xlrd.XL_CELL_ERROR:
                        v = None
                    row.append(v)
                rows.append(row)
            pg = _page(idx + 1, sh.name, rows)
            if pg.table:
                content.pages.append(pg)
            else:
                content.warnings.append(f"sheet '{sh.name}' is empty")
    finally:
        wb.release_resources()
    if not content.pages:
        raise ProcessingError("empty_document", "Workbook contains no data")
    return content


def process_spreadsheet(path: str, file_type: str, s: Settings | None = None) -> DocumentContent:
    if file_type == "csv":
        return parse_csv(path)
    if file_type == "xlsx":
        return parse_xlsx(path)
    if file_type == "xls":
        return parse_xls(path)
    raise ProcessingError("unsupported_type", f"Not a spreadsheet type: {file_type}")
