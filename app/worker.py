"""Background worker loop. Run in-process or as a separate container/process."""
from __future__ import annotations

import logging
import os
import signal
import socket
import threading
import time

from .config import get_settings
from .db import init_db
from .pipeline import claim_next_job, recover_pending_jobs, run_claimed_job

log = logging.getLogger(__name__)


def _worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{threading.get_ident()}"


def worker_loop(stop_event: threading.Event | None = None, worker_id: str | None = None) -> None:
    stop_event = stop_event or threading.Event()
    worker_id = worker_id or _worker_id()
    settings = get_settings()
    init_db()
    try:
        recovered = recover_pending_jobs()
        if recovered:
            log.info("Recovered %d pending claim job(s) on worker start", recovered)
    except Exception as exc:  # pragma: no cover
        log.warning("Job recovery skipped: %s", exc)
    log.info("Claims worker %s started (poll=%.2fs)", worker_id, settings.worker_poll_seconds)
    while not stop_event.is_set():
        try:
            claimed = claim_next_job(worker_id)
        except Exception as exc:  # pragma: no cover
            log.exception("Error claiming job: %s", exc)
            stop_event.wait(2.0)
            continue
        if claimed is None:
            stop_event.wait(settings.worker_poll_seconds)
            continue
        job_id, claim_id, attempts, max_attempts = claimed
        log.info("Processing claim %s (job %s, attempt %s/%s)", claim_id, job_id, attempts, max_attempts)
        run_claimed_job(job_id, claim_id, attempts, max_attempts, worker_id)
    log.info("Claims worker %s stopped", worker_id)


def start_worker_thread() -> tuple[threading.Thread, threading.Event]:
    stop_event = threading.Event()
    thread = threading.Thread(target=worker_loop, args=(stop_event,), name="claims-worker", daemon=True)
    thread.start()
    return thread, stop_event


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    init_db()
    stop = threading.Event()

    def _handle(_signum, _frame):
        log.info("Shutdown signal received")
        stop.set()

    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)
    worker_loop(stop)


if __name__ == "__main__":
    main()
