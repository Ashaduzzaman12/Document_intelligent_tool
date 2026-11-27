"""Durable background job queue backed by the database + worker threads.

Why not Redis/BullMQ?  The brief suggests them; this environment has no Redis, and a DB-backed
queue gives crash-safety (jobs survive restarts), atomic claiming, retries with exponential
backoff and a full audit trail without extra infrastructure.  The interface is tiny
(enqueue / claim / complete / fail) so swapping in Redis, Celery or SQS is mechanical - see
docs/ARCHITECTURE.md.

Workers can run inside the API process (WORKERS=n) or as separate processes
(`python -m app.worker`) sharing the same database.
"""
from __future__ import annotations

import logging
import threading
import time

from .config import Settings
from .db import Database
from .extraction.llm import LLMClient
from .pipeline import mark_failed, process_document
from .processing import ProcessingError

log = logging.getLogger("docintel.queue")
STALE_AFTER_S = 1800


class JobQueue:
    def __init__(self, db: Database, s: Settings, llm: LLMClient | None = None):
        self.db, self.s, self.llm = db, s, llm
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._threads: list[threading.Thread] = []

    # ---- producer side ------------------------------------------------
    def enqueue(self, document_id: str, delay_s: float = 0.0) -> int:
        now = time.time()
        with self.db.tx() as c:
            cur = c.execute("INSERT INTO jobs(document_id,status,attempts,run_at,created_at) VALUES (?, 'queued', 0, ?, ?)",
                            (document_id, now + delay_s, now))
            c.execute("UPDATE documents SET status='queued', stage='queued', progress=0, error=NULL, error_code=NULL, "
                      "updated_at=? WHERE id=?", (now, document_id))
        self._wake.set()
        return cur.lastrowid

    # ---- consumer side ------------------------------------------------
    def claim(self) -> dict | None:
        now = time.time()
        with self.db.tx() as c:
            row = c.execute("SELECT id FROM jobs WHERE status='queued' AND run_at<=? ORDER BY run_at, id LIMIT 1",
                            (now,)).fetchone()
            if row is None:
                return None
            c.execute("UPDATE jobs SET status='running', attempts=attempts+1, started_at=? WHERE id=?", (now, row["id"]))
            job = c.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()
            c.execute("UPDATE documents SET attempts=attempts+1 WHERE id=?", (job["document_id"],))
        return dict(job)

    def recover_stale(self) -> int:
        """Re-queue jobs whose worker died (running for longer than STALE_AFTER_S)."""
        cutoff = time.time() - STALE_AFTER_S
        with self.db.tx() as c:
            rows = c.execute("SELECT id, document_id FROM jobs WHERE status='running' AND started_at<?", (cutoff,)).fetchall()
            for r in rows:
                c.execute("UPDATE jobs SET status='queued', run_at=?, last_error='worker lost' WHERE id=?", (time.time(), r["id"]))
                c.execute("UPDATE documents SET status='queued' WHERE id=?", (r["document_id"],))
        return len(rows)

    def run_job(self, job: dict) -> None:
        doc_id = job["document_id"]
        try:
            process_document(self.db, self.s, doc_id, self.llm)
            self._finish(job["id"], "done", None)
        except ProcessingError as e:
            self._handle_failure(job, e.code, e.message, e.retryable)
        except Exception as e:      # noqa: BLE001 - unknown failures are treated as retryable
            log.exception("job %s crashed", job["id"])
            self._handle_failure(job, "internal_error", f"{type(e).__name__}: {e}", True)

    def _finish(self, job_id: int, status: str, err: str | None) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE jobs SET status=?, finished_at=?, last_error=? WHERE id=?", (status, time.time(), err, job_id))

    def _handle_failure(self, job: dict, code: str, message: str, retryable: bool) -> None:
        attempts = job["attempts"]
        if retryable and attempts < self.s.max_attempts:
            delay = self.s.retry_backoff_s * (2 ** (attempts - 1))
            with self.db.tx() as c:
                c.execute("UPDATE jobs SET status='queued', run_at=?, last_error=? WHERE id=?",
                          (time.time() + delay, f"{code}: {message}"[:500], job["id"]))
                c.execute("UPDATE documents SET status='queued', stage='retry_wait', error=?, error_code=? WHERE id=?",
                          (f"retrying after: {message}"[:500], code, job["document_id"]))
                self.db.event(job["document_id"], "retry", f"attempt {attempts} failed ({code}); retry in {delay:.0f}s", level="warning")
            self._wake.set()
        else:
            self._finish(job["id"], "failed", f"{code}: {message}"[:500])
            mark_failed(self.db, job["document_id"], code, message)

    # ---- worker threads -----------------------------------------------
    def _loop(self) -> None:
        last_recover = 0.0
        while not self._stop.is_set():
            try:
                if time.time() - last_recover > 60:
                    self.recover_stale()
                    last_recover = time.time()
                job = self.claim()
            except Exception:       # noqa: BLE001
                log.exception("queue claim failed")
                time.sleep(1)
                continue
            if job is None:
                self._wake.wait(timeout=1.0)
                self._wake.clear()
                continue
            self.run_job(job)
        self.db.close_thread_connection()

    def start(self, workers: int | None = None) -> None:
        n = self.s.workers if workers is None else workers
        for i in range(n):
            t = threading.Thread(target=self._loop, name=f"worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        for t in self._threads:
            t.join(timeout)
        self._threads.clear()

    def drain(self, timeout: float = 600.0) -> bool:
        """Block until no queued/running jobs remain (used by tests and the evaluation script)."""
        end = time.time() + timeout
        while time.time() < end:
            n = self.db.conn().execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]
            if n == 0:
                return True
            time.sleep(0.2)
        return False
