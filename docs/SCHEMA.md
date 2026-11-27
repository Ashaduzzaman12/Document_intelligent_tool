# Database schema

![schema](diagrams/schema.png)

The authoritative DDL is `backend/app/db.py` (`SCHEMA`). SQLite in WAL mode; portable to PostgreSQL (`INTEGER PRIMARY KEY AUTOINCREMENT` → `BIGSERIAL`, JSON text → `JSONB`, `page_fts` → `tsvector` + GIN index).

| Table | Purpose | Notes |
|---|---|---|
| `documents` | One row per uploaded file: metadata, status, stage, progress, attempts, timing, error | `sha256` detects byte-identical re-uploads; `stored_name` is a random UUID name, never the user's filename. |
| `pages` | Extracted text per PDF page / image frame / sheet | `method` ∈ text, ocr, sheet, none; `ocr_confidence` 0-100. |
| `page_fts` | FTS5 index over `pages.text` (rowid = `pages.id`) | Keyword search, BM25, snippets. |
| `invoices` | Structured result per invoice | Scalars as columns (indexed: number-norm, supplier-norm, date, status); `line_items`, `confidence`, `evidence`, `extraction_warnings` as JSON. `status`: valid / needs_review / approved. |
| `validation_issues` | Why an invoice needs review | `origin` = validation (intrinsic) or relation (duplicates / cross-mismatch); `code`, `severity`, `field`, `message`, `details` JSON. |
| `cross_checks` | Pairwise comparison of invoices sharing a number | `kind` (e.g. pdf-xlsx), `result` ∈ match / mismatch / duplicate, `differences` JSON. |
| `corrections` | Audit trail of manual edits | old → new value per field (line-item edits stored as JSON). |
| `processing_events` | Processing history | Stage, level, message, duration. Shown in the UI timeline. |
| `jobs` | Durable queue | `status`, `attempts`, `run_at` (backoff), `last_error`. |
| `meta` | `data_version` counter | Bumped on writes; invalidates the in-memory semantic index. |

Issue codes: `MISSING_FIELD`, `MISSING_OPTIONAL_FIELD`, `LINE_ITEMS_MISSING`, `INVALID_NUMBER`, `NEGATIVE_AMOUNT`, `ZERO_TOTAL`, `INVALID_DATE`, `DATE_IN_FUTURE`, `DATE_TOO_OLD`, `AMBIGUOUS_DATE`, `CURRENCY_UNKNOWN`, `CURRENCY_UNCERTAIN`, `LINE_AMOUNT_MISMATCH`, `SUBTOTAL_MISMATCH`, `TOTAL_MISMATCH`, `TAX_NOT_FOUND`, `TAX_RATE_UNUSUAL`, `LINE_ITEMS_INCOMPLETE`, `LOW_CONFIDENCE`, `OCR_LOW_QUALITY`, `DUPLICATE_INVOICE`, `CROSS_MISMATCH`.
