"""Stand-alone worker process:  python -m app.worker   (set WORKERS=0 on the API to use this)."""
import logging
import os
import signal
import threading

from .config import Settings
from .db import Database
from .jobqueue import JobQueue

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def main() -> None:
    s = Settings()
    s.ensure_dirs()
    db = Database(s.db_path)
    db.init()
    q = JobQueue(db, s)
    q.recover_stale()
    q.start()
    done = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: done.set())
    logging.getLogger("docintel.worker").info("worker running with %d thread(s)", s.workers)
    done.wait()
    q.stop()


if __name__ == "__main__":
    main()
