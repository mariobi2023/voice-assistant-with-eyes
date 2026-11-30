"""Retention: automatically delete old frames — database rows AND images.

Every RETENTION_CHECK_SECONDS a background thread:
  1. deletes frame rows older than RETENTION_MINUTES and their images;
  2. sweeps the image storage (MinIO bucket or frames/ folder, see storage.py) for leftover
     images older than that (e.g. one saved while the DB was down), so no image is ever kept
     longer than allowed.
"""
import logging
import threading

from app import config, db, storage

log = logging.getLogger("retention")


def run_retention_once():
    """One cleanup pass. Returns (rows deleted, images deleted)."""
    paths = db.delete_frames_older_than(config.RETENTION_MINUTES)  # rows first...
    images = storage.delete_frames(paths)                           # ...then their images
    images += storage.delete_older_than(config.RETENTION_MINUTES * 60)  # ...then any leftovers
    if paths or images:
        log.info("Retention: deleted %d rows and %d images older than %s min",
                 len(paths), images, config.RETENTION_MINUTES)
    return len(paths), images


def _retention_loop(stop_event):
    """Run a cleanup pass now and then every RETENTION_CHECK_SECONDS until stopped."""
    while not stop_event.is_set():
        try:
            run_retention_once()
        except Exception:
            # e.g. DB or MinIO briefly down: keep the thread alive, retry next time
            log.exception("Retention pass failed, will retry")
        stop_event.wait(config.RETENTION_CHECK_SECONDS)


def start_retention_thread(stop_event):
    """Start the cleanup loop in a background (daemon) thread."""
    thread = threading.Thread(target=_retention_loop, args=(stop_event,), name="retention", daemon=True)
    thread.start()
    log.info("Retention started: keeping frames for %s min, checking every %s s (storage: %s)",
             config.RETENTION_MINUTES, config.RETENTION_CHECK_SECONDS, config.STORAGE)
    return thread
