"""ASGI entry point:  uvicorn app.main:app --host 0.0.0.0 --port 8000"""
import logging
import os

from .api import create_app

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
app = create_app()
