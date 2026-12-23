"""Where the SDK sends data when no URL is given.

Nothing leaves your machine unless you point the SDK at a server: the default is a
TraceMind running locally (`uvicorn backend.main:app --port 8000`). Set
TRACEMIND_BASE_URL, or pass base_url=..., to use a hosted instance.
"""
import os

LOCAL_URL = "http://localhost:8000"


def default_base_url() -> str:
    return (os.getenv("TRACEMIND_BASE_URL") or LOCAL_URL).rstrip("/")
