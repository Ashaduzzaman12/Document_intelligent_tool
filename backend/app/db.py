"""SQLite persistence layer (WAL mode, per-thread connections, nested transactions).

SQLite was chosen so the project runs anywhere with zero services.  The schema is plain
relational SQL and ports to PostgreSQL with minor changes (see docs/SCHEMA.md).
"""
from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
INSERT OR IGNORE INTO meta(key, value) VALUES ('data_version', 0);

CREATE TABLE IF NOT EXISTS documents (
    id             TEXT PRIMARY KEY,
    filename       TEXT NOT NULL,              -- original (sanitised) name
    stored_name    TEXT NOT NULL,              -- uuid-based name on disk
    file_type      TEXT,                       -- detected: pdf|jpg|png|tiff|xlsx|xls|csv
    size_bytes     INTEGER NOT NULL DEFAULT 0,
    sha256         TEXT,
    duplicate_of   TEXT,                       -- id of an earlier identical file
    status         TEXT NOT NULL DEFAULT 'queued',   -- queued|processing|completed|needs_review|failed
    stage          TEXT,                       -- detect|extract_text|extract_fields|validate|done
    progress       INTEGER NOT NULL DEFAULT 0, -- 0..100
    page_count     INTEGER NOT NULL DEFAULT 0,
    pages_done     INTEGER NOT NULL DEFAULT 0,
    ocr_pages      INTEGER NOT NULL DEFAULT 0,
    invoice_count  INTEGER NOT NULL DEFAULT 0,
    error_code     TEXT,
    error          TEXT,
    attempts       INTEGER NOT NULL DEFAULT 0,
    processing_ms  INTEGER,
    created_at     REAL NOT NULL,
    updated_at     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_documents_status ON documents(status);
CREATE INDEX IF NOT EXISTS idx_documents_sha ON documents(sha256);

CREATE TABLE IF NOT EXISTS pages (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id    TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page_no        INTEGER NOT NULL,           -- 1-based page (or sheet index for spreadsheets)
    label          TEXT,                       -- sheet name for spreadsheets
    method         TEXT NOT NULL,              -- text|ocr|sheet|none
    text           TEXT NOT NULL DEFAULT '',
    char_count     INTEGER NOT NULL DEFAULT 0,
    ocr_confidence REAL,
    error          TEXT
);
CREATE INDEX IF NOT EXISTS idx_pages_doc ON pages(document_id, page_no);

-- Full-text index over page text. rowid == pages.id
CREATE VIRTUAL TABLE IF NOT EXISTS page_fts USING fts5(
    text, tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS invoices (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id        TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    segment_index      INTEGER NOT NULL DEFAULT 0,
    page_start         INTEGER,
    page_end           INTEGER,
    source_ref         TEXT,                   -- e.g. 'Sheet1!rows 2-9'
    invoice_number     TEXT,
    invoice_number_norm TEXT,
    invoice_date       TEXT,                   -- ISO yyyy-mm-dd
    supplier_name      TEXT,
    supplier_norm      TEXT,
    customer_name      TEXT,
    subtotal           REAL,
    tax                REAL,
    total              REAL,
    currency           TEXT,
    line_items         TEXT NOT NULL DEFAULT '[]',   -- JSON
    extras             TEXT NOT NULL DEFAULT '{}',   -- JSON: discount, shipping, tax_rate
    confidence         TEXT NOT NULL DEFAULT '{}',   -- JSON field -> 0..1
    evidence           TEXT NOT NULL DEFAULT '{}',   -- JSON field -> source snippet
    extraction_warnings TEXT NOT NULL DEFAULT '[]',  -- JSON
    extraction_method  TEXT,                   -- rules|llm|hybrid|structured
    ocr_confidence     REAL,
    review_status      TEXT NOT NULL DEFAULT 'pending',   -- pending|approved
    status             TEXT NOT NULL DEFAULT 'valid',     -- valid|needs_review|approved
    corrected          INTEGER NOT NULL DEFAULT 0,
    created_at         REAL NOT NULL,
    updated_at         REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_inv_doc ON invoices(document_id);
CREATE INDEX IF NOT EXISTS idx_inv_num ON invoices(invoice_number_norm);
CREATE INDEX IF NOT EXISTS idx_inv_sup ON invoices(supplier_norm);
CREATE INDEX IF NOT EXISTS idx_inv_date ON invoices(invoice_date);
CREATE INDEX IF NOT EXISTS idx_inv_status ON invoices(status);

CREATE TABLE IF NOT EXISTS validation_issues (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id  INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    document_id TEXT NOT NULL,
    origin      TEXT NOT NULL DEFAULT 'validation',   -- validation|relation
    code        TEXT NOT NULL,
    severity    TEXT NOT NULL,                        -- error|warning|info
    field       TEXT,
    message     TEXT NOT NULL,
    details     TEXT,                                 -- JSON
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_issue_inv ON validation_issues(invoice_id);
CREATE INDEX IF NOT EXISTS idx_issue_doc ON validation_issues(document_id);

CREATE TABLE IF NOT EXISTS cross_checks (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_number_norm TEXT NOT NULL,
    left_invoice_id     INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    right_invoice_id    INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    kind                TEXT NOT NULL,                -- e.g. pdf-xlsx, pdf-pdf
    result              TEXT NOT NULL,                -- match|mismatch|duplicate
    differences         TEXT NOT NULL DEFAULT '[]',   -- JSON
    created_at          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cc_num ON cross_checks(invoice_number_norm);

CREATE TABLE IF NOT EXISTS corrections (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id  INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    field       TEXT NOT NULL,
    old_value   TEXT,
    new_value   TEXT,
    created_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS processing_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    stage       TEXT NOT NULL,
    level       TEXT NOT NULL DEFAULT 'info',         -- info|warning|error
    message     TEXT NOT NULL,
    duration_ms INTEGER,
    ts          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_doc ON processing_events(document_id, id);

CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    status      TEXT NOT NULL DEFAULT 'queued',       -- queued|running|done|failed
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    run_at      REAL NOT NULL,
    created_at  REAL NOT NULL,
    started_at  REAL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, run_at);
"""


class Database:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self._local = threading.local()

    # -- connections -----------------------------------------------------
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            c = sqlite3.connect(self.path, timeout=60, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA busy_timeout=60000")
            self._local.conn = c
            self._local.depth = 0
        return c

    def init(self) -> None:
        c = self.conn()
        c.executescript(SCHEMA)

    @contextmanager
    def tx(self):
        """Transaction; nested use joins the outer transaction."""
        c = self.conn()
        depth = getattr(self._local, "depth", 0)
        if depth == 0:
            c.execute("BEGIN IMMEDIATE")
        self._local.depth = depth + 1
        try:
            yield c
        except BaseException:
            self._local.depth = depth
            if depth == 0:
                c.execute("ROLLBACK")
            raise
        else:
            self._local.depth = depth
            if depth == 0:
                c.execute("COMMIT")

    # -- helpers ---------------------------------------------------------
    def bump_version(self) -> None:
        self.conn().execute("UPDATE meta SET value = value + 1 WHERE key='data_version'")

    def data_version(self) -> int:
        row = self.conn().execute("SELECT value FROM meta WHERE key='data_version'").fetchone()
        return int(row[0]) if row else 0

    def event(self, document_id: str, stage: str, message: str, level: str = "info",
              duration_ms: int | None = None) -> None:
        self.conn().execute(
            "INSERT INTO processing_events(document_id, stage, level, message, duration_ms, ts) "
            "VALUES (?,?,?,?,?,?)",
            (document_id, stage, level, message[:500], duration_ms, time.time()),
        )

    def close_thread_connection(self) -> None:
        c = getattr(self._local, "conn", None)
        if c is not None:
            c.close()
            self._local.conn = None
