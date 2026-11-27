"""Run the real ASGI app under uvicorn in a background thread (for integration tests and evaluation)."""
from __future__ import annotations

import socket
import tempfile
import threading
import time

import requests
import uvicorn

from app.api import create_app
from app.config import Settings


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LiveServer:
    def __init__(self, data_dir: str | None = None, **overrides):
        self._tmp = None if data_dir else tempfile.TemporaryDirectory(prefix="docintel-")
        s = Settings()
        s.data_dir = __import__("pathlib").Path(data_dir or self._tmp.name)
        for k, v in overrides.items():
            setattr(s, k, v)
        self.settings = s
        self.app = create_app(s)
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        cfg = uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning", lifespan="on")
        self.server = uvicorn.Server(cfg)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.session = requests.Session()
        if s.api_key:
            self.session.headers["X-API-Key"] = s.api_key

    def __enter__(self):
        self.thread.start()
        for _ in range(100):
            try:
                if requests.get(self.base + "/api/health", timeout=1).status_code == 200:
                    return self
            except requests.RequestException:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    def __exit__(self, *a):
        self.server.should_exit = True
        self.thread.join(10)
        if self._tmp:
            self._tmp.cleanup()

    # helpers
    def url(self, path: str) -> str:
        return self.base + path

    def upload(self, paths: list[str]) -> dict:
        files = [("files", (p.rsplit("/", 1)[-1], open(p, "rb"))) for p in paths]
        try:
            return self.session.post(self.url("/api/documents"), files=files, timeout=120).json()
        finally:
            for _, (_, fh) in files:
                fh.close()

    def wait_all(self, timeout: float = 900) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            st = self.session.get(self.url("/api/stats")).json()
            q = st["queue"]
            if q.get("queued", 0) + q.get("running", 0) == 0:
                return True
            time.sleep(0.3)
        return False
