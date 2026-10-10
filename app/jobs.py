"""Processing queue: one worker thread runs the extractions one after another.

Docling is serialized by a lock anyway; with FastAPI background tasks every waiting upload
would hold a thread of the pool that also serves the API, so a batch would freeze the UI.
The queue lives in memory: the app runs as a single process (no `uvicorn --workers`).
"""

import logging
import threading
from collections import deque
from typing import Callable

log = logging.getLogger(__name__)


class ProcessingQueue:
    def __init__(self, handler: Callable[[str, str], None], exists: Callable[[str], bool] = lambda _id: True):
        self._handler = handler
        self._exists = exists
        self._jobs: deque[tuple[str, str]] = deque()
        self._current: str | None = None
        self._cond = threading.Condition()
        self._thread: threading.Thread | None = None
        self._stopping = False

    def start(self) -> None:
        with self._cond:
            if self._thread and self._thread.is_alive():
                return
            self._stopping = False
            self._thread = threading.Thread(target=self._run, name="processing-queue", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 5) -> None:
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
        if self._thread:
            self._thread.join(timeout)

    def enqueue(self, doc_id: str, provider: str) -> int:
        """Returns the position: 0 = running now, n = n-th waiting."""
        with self._cond:
            self._jobs.append((doc_id, provider))
            self._cond.notify()
            return self._position(doc_id)

    def cancel(self, doc_id: str) -> bool:
        """Remove a waiting job; a running one can't be cancelled."""
        with self._cond:
            before = len(self._jobs)
            self._jobs = deque(j for j in self._jobs if j[0] != doc_id)
            return len(self._jobs) != before

    def position(self, doc_id: str) -> int | None:
        with self._cond:
            return self._position(doc_id)

    def snapshot(self) -> dict[str, int]:
        with self._cond:
            offset = 0 if self._current is None else 1
            out = {doc_id: i + offset for i, (doc_id, _) in enumerate(self._jobs)}
            if self._current:
                out[self._current] = 0
            return out

    def _position(self, doc_id: str) -> int | None:
        if doc_id == self._current:
            return 0
        offset = 0 if self._current is None else 1
        for i, (d, _) in enumerate(self._jobs):
            if d == doc_id:
                return i + offset
        return None

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._jobs and not self._stopping:
                    self._cond.wait()
                if self._stopping:
                    return
                doc_id, provider = self._jobs.popleft()
                self._current = doc_id
            try:
                if self._exists(doc_id):  # deleted while waiting
                    self._handler(doc_id, provider)
            except Exception:  # noqa: BLE001 — one failing job must not stop the queue
                log.exception("doc %s: job failed", doc_id)
            finally:
                with self._cond:
                    self._current = None
