# Architecture

![architecture](diagrams/architecture.png)

## Request / processing flow

![pipeline](diagrams/pipeline.png)

## Components

| Component | Responsibility | Key decisions |
|---|---|---|
| `api.py` | HTTP routing, auth, rate limit, CORS, security headers, error envelope | Starlette/ASGI; handlers are `async` but call blocking services through a thread pool so uploads never block the event loop. Errors are `{"error": {"code","message","details"}}`; internals are never leaked. |
| `services.py` | Upload ingestion, reads, corrections, reprocessing, deletion | Streams uploads to disk in 1 MB chunks, enforcing the size limit while reading. Corrections are validated/coerced server-side (never trusts the UI). |
| `jobqueue.py` | Durable queue + workers | `claim()` is one `BEGIN IMMEDIATE` transaction (atomic across threads/processes). Retries: exponential backoff, max attempts; `ProcessingError.retryable` decides. Stale jobs (>30 min `running`) are re-queued. |
| `pipeline.py` | One document end-to-end | Progress is throttled DB writes. All results (pages, FTS rows, invoices, issues, relations, document status) are written in **one transaction** so readers never see half-processed data. |
| `processing/` | Turn bytes into text/grids | Magic-byte detection; per-page OCR fallback; OCR in a thread pool (Tesseract runs as a subprocess, so threads parallelise). A bad page degrades, never kills, the document. |
| `extraction/` | Text/grids → structured invoices | Deterministic rules first; LLM only to fill gaps, with code-enforced grounding. Confidence + evidence on every field. |
| `validation/rules.py` | Per-invoice checks | Pure functions → easy to test. Decimal arithmetic avoids float artefacts. |
| `validation/relations.py` | Cross-document checks | Same-family (doc/doc or sheet/sheet) → duplicate; different family (PDF vs Excel) → reconciliation. Only the newer record of a duplicate is flagged. Recomputed for all counterparts on every insert/correction/delete. |
| `search.py` | Keyword + semantic + filters | FTS5 BM25 with snippet highlighting; TF-IDF word+char n-gram index rebuilt lazily when `data_version` changes; hybrid = reciprocal-rank fusion. |

## Design decisions & trade-offs

* **Rules-first, LLM-as-fallback.** Cheap, deterministic, explainable and fast; the LLM is consulted only when a required field is missing/low-confidence or the arithmetic does not reconcile. Trade-off: new vendor layouts need the LLM (or new rules) to reach high accuracy.
* **"Never invent" is enforced, not requested.** Missing → `null` + `MISSING_FIELD`; LLM values must be present in the text; a lone `$` is recorded as an assumption; ambiguous `03/04/2024` dates are flagged for review rather than silently resolved.
* **Confidence is evidence-based.** Field confidence = label strength × OCR quality; arithmetic agreement (subtotal + tax = total) raises amount confidence to ≥ 0.97 because an OCR misread rarely satisfies the equation.
* **Safety over automation.** Anything with an error, low confidence, ambiguous date or poor OCR goes to a human review queue; approvals and corrections are audited (`corrections` table).
* **One DB, one transaction per document.** Simplicity and consistency over micro-throughput; WAL mode gives concurrent readers while workers write. For multi-host scale, port to PostgreSQL (`SELECT … FOR UPDATE SKIP LOCKED` replaces `BEGIN IMMEDIATE` in `claim()`; `tsvector`/`pgvector` replace FTS5/TF-IDF).
* **Why not Redis here:** no Redis in the build environment and the DB queue already provides durability and visibility (job table is queryable, used for the status API).

## Scaling path

1. More worker threads/processes (`WORKERS`, `python -m app.worker`) on one machine.
2. Move DB to PostgreSQL, run N API + M worker containers; object storage (S3) for uploads instead of local disk.
3. Replace TF-IDF with dense embeddings in `search.VectorIndex` + a vector DB.
4. Split OCR into its own worker pool (CPU-bound) separate from extraction workers.
