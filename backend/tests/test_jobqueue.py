"""Background queue: retries, backoff, permanent failure, crash recovery, concurrency."""
import time

import pytest

from app import jobqueue
from app.jobqueue import JobQueue
from app.processing import ProcessingError
from app.services import save_upload


def _doc(db, settings, queue, path):
    with open(path, "rb") as f:
        return save_upload(db, settings, queue, path.name, f)["id"]


def _wait(queue, timeout=30):
    assert queue.drain(timeout), "queue did not drain"


def test_job_completes_successfully(db, settings, digital_pdf):
    q = JobQueue(db, settings); q.start(1)
    try:
        d = _doc(db, settings, q, digital_pdf()[0]); _wait(q)
    finally:
        q.stop()
    row = db.conn().execute("SELECT status, progress, processing_ms FROM documents WHERE id=?", (d,)).fetchone()
    assert row["status"] in ("completed", "needs_review") and row["progress"] == 100 and row["processing_ms"] >= 0
    assert db.conn().execute("SELECT status FROM jobs WHERE document_id=?", (d,)).fetchone()[0] == "done"


def test_retryable_error_is_retried_then_succeeds(db, settings, digital_pdf, monkeypatch):
    calls = {"n": 0}
    real = jobqueue.process_document
    def flaky(db_, s_, doc_id, llm=None):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ProcessingError("ocr_failed", "temporary glitch", retryable=True)
        return real(db_, s_, doc_id, llm)
    monkeypatch.setattr(jobqueue, "process_document", flaky)
    q = JobQueue(db, settings); q.start(1)
    try:
        d = _doc(db, settings, q, digital_pdf()[0]); _wait(q)
    finally:
        q.stop()
    assert calls["n"] == 3
    row = db.conn().execute("SELECT status, attempts FROM documents WHERE id=?", (d,)).fetchone()
    assert row["status"] in ("completed", "needs_review") and row["attempts"] == 3
    events = [e["message"] for e in db.conn().execute("SELECT message FROM processing_events WHERE document_id=? AND stage='retry'", (d,))]
    assert len(events) == 2


def test_retries_exhausted_marks_failed(db, settings, digital_pdf, monkeypatch):
    def always(*a, **k): raise ProcessingError("ocr_failed", "still broken", retryable=True)
    monkeypatch.setattr(jobqueue, "process_document", always)
    settings.max_attempts = 2
    q = JobQueue(db, settings); q.start(1)
    try:
        d = _doc(db, settings, q, digital_pdf()[0]); _wait(q)
    finally:
        q.stop()
    row = db.conn().execute("SELECT status, error_code, attempts FROM documents WHERE id=?", (d,)).fetchone()
    assert row["status"] == "failed" and row["error_code"] == "ocr_failed" and row["attempts"] == 2


def test_non_retryable_error_fails_immediately(db, settings, tmp_path):
    bad = tmp_path / "bad.pdf"; bad.write_bytes(b"not a pdf at all" * 10)
    q = JobQueue(db, settings); q.start(1)
    try:
        d = _doc(db, settings, q, bad); _wait(q)
    finally:
        q.stop()
    row = db.conn().execute("SELECT status, error_code, attempts FROM documents WHERE id=?", (d,)).fetchone()
    assert row["status"] == "failed" and row["error_code"] == "corrupt_file" and row["attempts"] == 1


def test_unexpected_exception_is_contained_and_retried(db, settings, digital_pdf, monkeypatch):
    def crash(*a, **k): raise ZeroDivisionError("bug")
    monkeypatch.setattr(jobqueue, "process_document", crash)
    settings.max_attempts = 2
    q = JobQueue(db, settings); q.start(1)
    try:
        d = _doc(db, settings, q, digital_pdf()[0]); _wait(q)
    finally:
        q.stop()
    row = db.conn().execute("SELECT status, error_code FROM documents WHERE id=?", (d,)).fetchone()
    assert row["status"] == "failed" and row["error_code"] == "internal_error"


def test_stale_running_job_is_recovered(db, settings, digital_pdf):
    q = JobQueue(db, settings)             # no workers yet
    d = _doc(db, settings, q, digital_pdf()[0])
    job = q.claim()
    assert job and job["attempts"] == 1
    db.conn().execute("UPDATE jobs SET started_at=? WHERE id=?", (time.time() - jobqueue.STALE_AFTER_S - 5, job["id"]))
    assert q.recover_stale() == 1
    q.start(1)
    try:
        _wait(q)
    finally:
        q.stop()
    assert db.conn().execute("SELECT status FROM documents WHERE id=?", (d,)).fetchone()[0] in ("completed", "needs_review")


def test_claim_is_atomic_across_workers(db, settings, digital_pdf, make_inv):
    q = JobQueue(db, settings)
    ids = [_doc(db, settings, q, digital_pdf(make_inv(), name=f"{i}.pdf")[0]) for i in range(6)]
    import threading
    claimed, lock = [], threading.Lock()
    def grab():
        while True:
            j = q.claim()
            if not j:
                return
            with lock:
                claimed.append(j["id"])
    ts = [threading.Thread(target=grab) for _ in range(4)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert len(claimed) == 6 and len(set(claimed)) == 6     # nobody processed a job twice


def test_parallel_workers_process_many_documents(db, settings, digital_pdf, make_inv):
    settings.workers = 3
    q = JobQueue(db, settings)
    ids = [_doc(db, settings, q, digital_pdf(make_inv(), name=f"{i}.pdf")[0]) for i in range(12)]
    q.start()
    try:
        _wait(q, 60)
    finally:
        q.stop()
    sts = [db.conn().execute("SELECT status FROM documents WHERE id=?", (i,)).fetchone()[0] for i in ids]
    assert all(s in ("completed", "needs_review") for s in sts)
    assert db.conn().execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 12
