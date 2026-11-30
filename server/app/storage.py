"""Where frame JPEGs are kept: MinIO (object storage, default) or a local folder.

Choose with STORAGE in server/.env:  STORAGE=minio  or  STORAGE=disk.
Either way a frame has the same name, stored in the database as image_path:
"frames/20261116_153012_123.jpg". On disk it is a path relative to server/; in MinIO it is
the object name inside MINIO_BUCKET. The rest of the code only calls the functions below.

Retention (deleting after 30 min) is done by OUR retention thread for both: MinIO's own
lifecycle rules only count whole days. A 1-day rule is added as a safety net in case the
server was off when frames should have been deleted.
"""
import io
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import cv2
import numpy as np

from app import config

log = logging.getLogger("storage")

PREFIX = "frames/"  # every image_path starts with this

_client = None
_minio_down_until = 0.0  # time.monotonic() until which saves skip MinIO (it just failed)
_client_lock = threading.Lock()  # ingest, retention and web requests may all ask for it first


def use_minio():
    """True if frames go to MinIO, False if they go to the local frames/ folder."""
    return config.STORAGE == "minio"


# ---------- MinIO connection ----------

def get_client():
    """The MinIO client (created once). Creates the bucket the first time if needed."""
    global _client
    with _client_lock:
        if _client is None:
            import urllib3
            from minio import Minio  # imported here so STORAGE=disk works without the package
            # Short timeouts, no retry: if MinIO is down, a frame save must fail fast
            # instead of stalling the ingest thread (the client's default retries take long).
            http = urllib3.PoolManager(timeout=urllib3.Timeout(connect=2, read=5),
                                       retries=urllib3.Retry(total=0))
            client = Minio(config.MINIO_ENDPOINT, access_key=config.MINIO_ACCESS_KEY,
                           secret_key=config.MINIO_SECRET_KEY, secure=config.MINIO_SECURE,
                           http_client=http)
            _ensure_bucket(client)
            _client = client
        return _client


def _ensure_bucket(client):
    """Create the bucket if missing, with a 1-day expiry rule as a safety net."""
    from minio.commonconfig import ENABLED, Filter
    from minio.lifecycleconfig import Expiration, LifecycleConfig, Rule

    if client.bucket_exists(config.MINIO_BUCKET):
        return
    client.make_bucket(config.MINIO_BUCKET)
    rule = Rule(ENABLED, rule_filter=Filter(prefix=PREFIX), rule_id="expire-frames",
                expiration=Expiration(days=1))
    client.set_bucket_lifecycle(config.MINIO_BUCKET, LifecycleConfig([rule]))
    log.info("Created MinIO bucket %s (1-day expiry as backup)", config.MINIO_BUCKET)


# ---------- Disk helper ----------

def _disk_path(image_path):
    """Full path of a frame file, or None if image_path points outside frames/ (refused)."""
    full_path = (config.SERVER_DIR / image_path).resolve()
    if config.FRAMES_DIR.resolve() not in full_path.parents:
        log.warning("Refusing a path outside frames/: %s", image_path)
        return None
    return full_path


# ---------- Save / load ----------

def save_frame(frame, captured_at):
    """Encode the frame as JPEG and store it. Returns its image_path ("frames/<time>.jpg")."""
    image_path = PREFIX + captured_at.strftime("%Y%m%d_%H%M%S_%f")[:-3] + ".jpg"
    jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, config.JPEG_QUALITY])[1].tobytes()
    if use_minio():
        _minio_put(image_path, jpeg)
    else:
        config.FRAMES_DIR.mkdir(parents=True, exist_ok=True)
        (config.SERVER_DIR / image_path).write_bytes(jpeg)
    return image_path


def _minio_put(image_path, jpeg):
    """Upload one JPEG. After a failure MinIO is skipped for MINIO_RETRY_SECONDS: each failed
    attempt costs a few seconds, and the ingest thread must not stall on every frame."""
    global _minio_down_until
    if time.monotonic() < _minio_down_until:
        raise RuntimeError("MinIO unavailable (last attempt failed), frame not saved")
    try:
        get_client().put_object(config.MINIO_BUCKET, image_path, io.BytesIO(jpeg), len(jpeg),
                                content_type="image/jpeg")
    except Exception:
        _minio_down_until = time.monotonic() + config.MINIO_RETRY_SECONDS
        raise


def load_bytes(image_path):
    """The JPEG bytes of a stored frame, or None if it does not exist (any more)."""
    if use_minio():
        from minio.error import S3Error
        try:
            response = get_client().get_object(config.MINIO_BUCKET, image_path)
        except S3Error as error:
            if error.code == "NoSuchKey":
                return None  # already deleted by retention
            raise
        try:
            return response.read()
        finally:
            response.close()
            response.release_conn()
    path = _disk_path(image_path)
    return path.read_bytes() if path and path.is_file() else None


def load_image(image_path):
    """A stored frame as an OpenCV image (BGR array), or None if it does not exist."""
    jpeg = load_bytes(image_path)
    if jpeg is None:
        return None
    return cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)


# ---------- Delete (used by retention.py) ----------

def delete_frames(image_paths):
    """Delete these frames' images. Returns how many paths were given a delete request
    (MinIO does not say whether an object existed; on disk only real files are counted)."""
    image_paths = [p for p in image_paths if p.startswith(PREFIX)]
    if not image_paths:
        return 0
    if use_minio():
        return _minio_delete(image_paths)
    removed = 0
    for image_path in image_paths:
        path = _disk_path(image_path)
        if path and path.is_file():
            path.unlink(missing_ok=True)
            removed += 1
    return removed


def delete_older_than(max_age_seconds):
    """Delete ANY stored image older than max_age_seconds (leftovers, e.g. saved while the
    database was down, so they never got a row). Returns how many."""
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds)
    if use_minio():
        objects = get_client().list_objects(config.MINIO_BUCKET, prefix=PREFIX, recursive=True)
        old = [o.object_name for o in objects if o.last_modified < cutoff]
        return _minio_delete(old) if old else 0
    if not config.FRAMES_DIR.exists():
        return 0
    removed = 0
    for path in config.FRAMES_DIR.glob("*.jpg"):
        if path.stat().st_mtime < cutoff.timestamp():
            path.unlink(missing_ok=True)
            removed += 1
    return removed


def _minio_delete(object_names):
    """Delete many MinIO objects in one request. Returns how many were requested."""
    from minio.deleteobjects import DeleteObject
    errors = get_client().remove_objects(config.MINIO_BUCKET,
                                         [DeleteObject(name) for name in object_names])
    for error in errors:  # the deletes only happen while we loop over this result
        log.warning("Could not delete %s from MinIO: %s", error.name, error.message)
    return len(object_names)
