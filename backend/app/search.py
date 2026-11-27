"""Keyword (SQLite FTS5 / BM25) and semantic (TF-IDF vector) search with structured filters.

Semantic search backend
    No embedding model or network is available in the build environment, so the default
    "semantic" index is a sparse vector space: word 1-2-grams + character 3-5-grams (robust to
    OCR typos), TF-IDF weighted, cosine similarity, plus a small finance-domain synonym
    expansion (bill~invoice, vendor~supplier, ...).  The `VectorIndex` class is the single seam
    where a dense-embedding model + vector DB (pgvector, Qdrant, ...) would plug in.
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.preprocessing import normalize as l2_normalize

from .db import Database

SYNONYMS = {
    "bill": ["invoice"], "bills": ["invoices"], "vendor": ["supplier"], "vendors": ["suppliers"],
    "seller": ["supplier"], "client": ["customer"], "buyer": ["customer"], "payee": ["supplier"],
    "amount": ["total"], "price": ["total", "amount"], "cost": ["total", "amount"], "vat": ["tax"], "gst": ["tax"],
    "receipt": ["invoice"], "purchase": ["invoice"], "stationery": ["paper", "office"],
}


def expand_query(q: str) -> str:
    toks = re.findall(r"\w+", q.lower())
    extra: list[str] = []
    for t in toks:
        extra += SYNONYMS.get(t, [])
    return q + " " + " ".join(extra) if extra else q


def fts_query(q: str) -> str | None:
    toks = [t for t in re.findall(r"[\w#\-/.]+", q, re.UNICODE) if len(t) > 0]
    toks = [re.sub(r'["\']', "", t) for t in toks]
    toks = [t for t in toks if re.search(r"\w", t)]
    if not toks:
        return None
    return " ".join('"%s"*' % t.replace('"', "") if len(t) >= 2 else '"%s"' % t for t in toks)


@dataclass
class Unit:
    document_id: str
    page_no: int
    text: str


class VectorIndex:
    def __init__(self):
        self.version = -1
        self.units: list[Unit] = []
        self.word = TfidfVectorizer(analyzer="word", ngram_range=(1, 2), sublinear_tf=True, min_df=1,
                                    token_pattern=r"(?u)\b[\w#\-/.]*\w\b", lowercase=True, max_features=300_000)
        self.char = TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), sublinear_tf=True, min_df=1,
                                    lowercase=True, max_features=300_000)
        self.Xw = self.Xc = None
        self.lock = threading.Lock()

    def ensure(self, db: Database) -> None:
        v = db.data_version()
        if v == self.version and self.Xw is not None:
            return
        with self.lock:
            v = db.data_version()
            if v == self.version and self.Xw is not None:
                return
            c = db.conn()
            units = [Unit(r["document_id"], r["page_no"], r["text"]) for r in c.execute(
                "SELECT document_id, page_no, substr(text,1,20000) AS text FROM pages WHERE char_count>0")]
            # structured summary per invoice so field-level phrases are searchable semantically
            for r in c.execute("SELECT document_id, invoice_number, invoice_date, supplier_name, customer_name, total, currency, "
                               "COALESCE(page_start,1) AS p FROM invoices"):
                units.append(Unit(r["document_id"], r["p"],
                                  f"invoice {r['invoice_number'] or ''} dated {r['invoice_date'] or ''} supplier vendor "
                                  f"{r['supplier_name'] or ''} customer client {r['customer_name'] or ''} total amount "
                                  f"{r['total'] if r['total'] is not None else ''} {r['currency'] or ''}"))
            self.units = units
            if units:
                corpus = [u.text for u in units]
                self.Xw = l2_normalize(self.word.fit_transform(corpus))
                self.Xc = l2_normalize(self.char.fit_transform(corpus))
            else:
                self.Xw = self.Xc = None
            self.version = v

    def query(self, q: str, allowed: set[str] | None, limit: int) -> list[tuple[str, int, float]]:
        if not self.units or self.Xw is None:
            return []
        qe = expand_query(q)
        sw = (self.Xw @ l2_normalize(self.word.transform([qe])).T).toarray().ravel()
        sc = (self.Xc @ l2_normalize(self.char.transform([qe])).T).toarray().ravel()
        score = 0.6 * sw + 0.4 * sc
        best: dict[str, tuple[int, float]] = {}
        for idx in np.argsort(-score)[: max(limit * 20, 200)]:
            u = self.units[idx]
            if allowed is not None and u.document_id not in allowed:
                continue
            if score[idx] <= 0.02:
                break
            if u.document_id not in best:
                best[u.document_id] = (u.page_no, float(score[idx]))
        out = sorted(((d, p, s) for d, (p, s) in best.items()), key=lambda x: -x[2])
        return out[:limit]


_index = VectorIndex()


def _filter_sql(f: dict) -> tuple[str, list]:
    where, args = [], []
    def like(col, key):
        if f.get(key):
            where.append(f"i.{col} LIKE ?"); args.append(f"%{f[key]}%")
    like("supplier_name", "supplier"); like("customer_name", "customer")
    if f.get("invoice_number"):
        where.append("i.invoice_number_norm LIKE ?"); args.append("%" + re.sub(r"[^A-Za-z0-9]", "", f["invoice_number"]).upper() + "%")
    if f.get("currency"):
        where.append("i.currency = ?"); args.append(f["currency"].upper())
    if f.get("status"):
        where.append("i.status = ?"); args.append(f["status"])
    if f.get("date_from"):
        where.append("i.invoice_date >= ?"); args.append(f["date_from"])
    if f.get("date_to"):
        where.append("i.invoice_date <= ?"); args.append(f["date_to"])
    if f.get("min_total") is not None:
        where.append("i.total >= ?"); args.append(f["min_total"])
    if f.get("max_total") is not None:
        where.append("i.total <= ?"); args.append(f["max_total"])
    return (" AND ".join(where), args)


def search(db: Database, q: str | None, mode: str = "hybrid", filters: dict | None = None,
           limit: int = 20, offset: int = 0) -> dict:
    filters = filters or {}
    c = db.conn()
    q = (q or "").strip()
    where, args = _filter_sql(filters)
    doc_where = []
    dargs: list = []
    if filters.get("file_type"):
        doc_where.append("d.file_type = ?"); dargs.append(filters["file_type"])
    if filters.get("doc_status"):
        doc_where.append("d.status = ?"); dargs.append(filters["doc_status"])

    # candidate documents from structured filters
    has_filter = bool(where or doc_where)
    allowed: set[str] | None = None
    if has_filter:
        sql = "SELECT DISTINCT d.id FROM documents d LEFT JOIN invoices i ON i.document_id=d.id WHERE 1=1"
        if where:
            sql += " AND " + where
        if doc_where:
            sql += " AND " + " AND ".join(doc_where)
        allowed = {r["id"] for r in c.execute(sql, args + dargs)}

    scored: list[tuple[str, int | None, float, str | None]] = []   # doc, page, score, snippet
    if not q:
        rows = c.execute("SELECT id FROM documents ORDER BY created_at DESC").fetchall()
        for r in rows:
            if allowed is None or r["id"] in allowed:
                scored.append((r["id"], None, 0.0, None))
    else:
        ranks: dict[str, dict] = {}
        if mode in ("keyword", "hybrid"):
            fq = fts_query(q)
            if fq:
                sql = ("SELECT p.document_id, p.page_no, bm25(page_fts) AS s, "
                       "snippet(page_fts, 0, '<mark>', '</mark>', ' … ', 14) AS snip "
                       "FROM page_fts JOIN pages p ON p.id = page_fts.rowid WHERE page_fts MATCH ? ORDER BY s LIMIT 600")
                seen: set[str] = set()
                for r in c.execute(sql, (fq,)):
                    if allowed is not None and r["document_id"] not in allowed:
                        continue
                    if r["document_id"] in seen:
                        continue
                    seen.add(r["document_id"])
                    ranks.setdefault(r["document_id"], {})["kw"] = (len(seen), r["page_no"], r["snip"])
            # also match structured columns (supplier, customer, invoice number)
            like = f"%{q}%"
            for r in c.execute("SELECT DISTINCT document_id FROM invoices WHERE supplier_name LIKE ? OR customer_name LIKE ? "
                               "OR invoice_number LIKE ? OR invoice_number_norm LIKE ?",
                               (like, like, like, re.sub(r"[^A-Za-z0-9]", "", q).upper() and "%" + re.sub(r"[^A-Za-z0-9]", "", q).upper() + "%")):
                if allowed is None or r["document_id"] in allowed:
                    ranks.setdefault(r["document_id"], {}).setdefault("kw", (len(ranks) + 1, None, None))
        if mode in ("semantic", "hybrid"):
            _index.ensure(db)
            for i, (doc, page, sc) in enumerate(_index.query(q, allowed, 200), start=1):
                ranks.setdefault(doc, {})["sem"] = (i, page, sc)
        # reciprocal-rank fusion
        for doc, r in ranks.items():
            score = 0.0
            page = snip = None
            if "kw" in r:
                score += 1.0 / (30 + r["kw"][0]); page, snip = r["kw"][1], r["kw"][2]
            if "sem" in r:
                score += 1.0 / (30 + r["sem"][0]); page = page or r["sem"][1]
            if mode == "semantic":
                score = r["sem"][2]
            scored.append((doc, page, score, snip))
        scored.sort(key=lambda x: -x[2])

    total = len(scored)
    page_items = scored[offset: offset + limit]
    results = []
    for doc, page, score, snip in page_items:
        d = c.execute("SELECT id, filename, file_type, status, page_count, invoice_count, created_at FROM documents WHERE id=?", (doc,)).fetchone()
        if d is None:
            continue
        invs = [dict(r) for r in c.execute(
            "SELECT id, invoice_number, invoice_date, supplier_name, customer_name, total, currency, status "
            "FROM invoices WHERE document_id=? ORDER BY segment_index LIMIT 5", (doc,))]
        if not snip and page is not None:
            row = c.execute("SELECT substr(text,1,220) AS t FROM pages WHERE document_id=? AND page_no=? LIMIT 1", (doc, page)).fetchone()
            snip = row["t"] if row else None
        results.append({"document": dict(d), "invoices": invs, "page": page, "score": round(score, 5), "snippet": snip})
    return {"query": q, "mode": mode, "total": total, "limit": limit, "offset": offset, "results": results}
