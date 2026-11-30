"""Ingest pipeline ("Remember").

Reads the camera stream from MediaMTX (RTSP), checks about SAMPLE_FPS frames per second,
and keeps only frames that are:
  1. sharp enough  (Laplacian variance >= SHARPNESS_MIN), and
  2. a new scene   (pHash distance to the last kept frame >= HASH_MIN).
Dark frames are brightened (before check 1) and slightly blurry ones sharpened (enhance.py).
Kept frames are saved as JPEG (in MinIO or server/frames/, see storage.py) and as a row in the frames table.
The VisionWorker then adds objects, caption, OCR text and embedding to the row in two lanes:
a fast lane (YOLO, creates "Stairs ahead." / "Door ahead." alerts right away, see alerts.py)
and a slow lane (OCR), so slow OCR never delays an alert.

Everything runs in background threads, so the web server (/ask) is never blocked.
Test on its own:   python -m app.ingest   (ingest + vision + database + retention)
"""
import logging
import os
import socket
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone

import cv2
import imagehash
import numpy as np
from PIL import Image

from app import alerts, config, db, embeddings, enhance, privacy, retention, storage, vision
from app.migrate import apply_migrations

log = logging.getLogger("ingest")

# Ask OpenCV's FFmpeg to read RTSP over TCP: over UDP, lost packets on Wi-Fi
# give grey, broken frames. Must be set before the first VideoCapture is created.
os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")


# ---------- Small image helpers ----------

def open_stream(url):
    """Open the RTSP stream, with timeouts so a missing stream doesn't hang forever."""
    params = [
        cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, config.OPEN_TIMEOUT_MS,
        cv2.CAP_PROP_READ_TIMEOUT_MSEC, config.READ_TIMEOUT_MS,
    ]
    return cv2.VideoCapture(url, cv2.CAP_FFMPEG, params)


def find_video_codec(url):
    """Ask the RTSP server which video codec the stream uses (RTSP "DESCRIBE" request).
    Returns e.g. "H264", "VP8", "AV1", or None if there is no stream. Only used to explain
    WHY OpenCV could not open the stream in the log."""
    try:
        host_port = url.split("//", 1)[1].split("/", 1)[0]
        host, _, port = host_port.partition(":")
        with socket.create_connection((host, int(port or 554)), timeout=3) as sock:
            sock.sendall(f"DESCRIBE {url} RTSP/1.0\r\nCSeq: 1\r\nAccept: application/sdp\r\n\r\n".encode())
            reply = sock.recv(8192).decode(errors="replace")
    except OSError:
        return None
    in_video = False
    for line in reply.splitlines():  # SDP: "m=video ..." then "a=rtpmap:96 AV1/90000"
        if line.startswith("m="):
            in_video = line.startswith("m=video")
        elif in_video and line.startswith("a=rtpmap:"):
            return line.split()[1].split("/")[0].upper()
    return None


def explain_open_failure(url):
    """Log the real reason the stream could not be opened."""
    codec = find_video_codec(url)
    if codec is None:
        log.warning("No stream at %s (is the phone/browser publishing?), retrying in %.0f s",
                    url, config.RECONNECT_SECONDS)
    elif codec not in config.SUPPORTED_CODECS:
        log.warning("Stream found but its video codec is %s, which OpenCV cannot read. "
                    "Publish with %s instead. Retrying in %.0f s",
                    codec, " or ".join(config.SUPPORTED_CODECS), config.RECONNECT_SECONDS)
    else:
        log.warning("Stream found (%s) but OpenCV could not open it yet, retrying in %.0f s",
                    codec, config.RECONNECT_SECONDS)


def resize_to_max_width(frame, max_width):
    """Shrink a frame wider than max_width (keeps the aspect ratio). Smaller = faster later."""
    height, width = frame.shape[:2]
    if width <= max_width:
        return frame
    scale = max_width / width
    return cv2.resize(frame, (max_width, int(height * scale)), interpolation=cv2.INTER_AREA)


def measure_sharpness(gray):
    """Variance of the Laplacian (edge strength). Blurry image = few edges = low value."""
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def measure_brightness(gray):
    """Mean pixel value, 0 (black) to 255 (white)."""
    return float(gray.mean())


def compute_phash(frame):
    """Perceptual hash: similar-looking images get similar hashes, even if pixels differ a bit."""
    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)  # OpenCV is BGR, Pillow expects RGB
    return imagehash.phash(Image.fromarray(rgb))


def check_and_enhance(frame):
    """Enhancement + sharpness check on one (resized) frame. Does not change `frame`.
    Returns a dict: frame (maybe enhanced), brightness (of the ORIGINAL frame), sharpness
    (after brightening), enhanced, steps (list of what was done), drop_reason (None = keep).
    Used by the ingest thread and by the benchmark (same decision in both)."""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    brightness = measure_brightness(gray)  # of the ORIGINAL frame (stored in the database)
    steps = []

    # Enhancement 1: dark? Brighten BEFORE the sharpness check: dark images have weak
    # edges, so they would otherwise be dropped as "blurry".
    if enhance.is_dark(brightness):
        frame = enhance.brighten(frame)
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        steps.append("brighten")

    # Check 1: sharp?
    sharpness = measure_sharpness(gray)
    drop_reason = None
    if sharpness < config.SHARPNESS_MIN:
        drop_reason = f"blurry (sharpness {sharpness:.0f} < {config.SHARPNESS_MIN:.0f})"
    # Enhancement 2: only slightly blurry? A mild unsharp mask helps OCR read the text.
    elif enhance.is_slightly_blurry(sharpness):
        frame = enhance.sharpen(frame)
        steps.append("sharpen")

    return {"frame": frame, "brightness": brightness, "sharpness": sharpness,
            "enhanced": bool(steps), "steps": steps, "drop_reason": drop_reason}


# ---------- The ingest worker ----------

class Ingestor:
    """Background thread: stream → frame selection → JPEG in storage."""

    def __init__(self, on_frame_kept=None):
        # Called as on_frame_kept(frame, info) for every kept frame
        # (store_and_queue in start_pipeline: database row + OCR/YOLO queue).
        self.on_frame_kept = on_frame_kept
        self.stream_connected = False  # shown by GET /status
        self.fps = 0.0                 # frames checked per second, shown by GET /status
        self._last_hash = None         # pHash of the last kept frame
        self._prev_frame = None        # last checked frame, to detect a frozen video
        self._frozen_since = None      # time the picture stopped changing (None = it changes)
        self._latest = None            # (frame, time) of the last frame read: the LIVE picture
        self._keep_lock = threading.Lock()  # ingest thread and /ask both keep frames: one at a time
        self._stop_event = threading.Event()
        self._thread = None

    def start(self):
        """Start reading the stream in a background (daemon) thread."""
        self._thread = threading.Thread(target=self._run, name="ingest", daemon=True)
        self._thread.start()

    def stop(self):
        """Ask the thread to finish and wait for it."""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=config.READ_TIMEOUT_MS / 1000 + 1)

    def _run(self):
        """Outer loop: connect, read until the stream drops (or freezes), reconnect."""
        while not self._stop_event.is_set():
            frozen = False
            cap = open_stream(config.RTSP_URL)
            if not cap.isOpened():
                explain_open_failure(config.RTSP_URL)
            else:
                log.info("Connected to %s", config.RTSP_URL)
                self.stream_connected = True
                self._prev_frame, self._frozen_since = None, None
                frozen = self._read_loop(cap) == "frozen"
                if not frozen:
                    log.warning("Stream lost, reconnecting in %.0f s", config.RECONNECT_SECONDS)
            cap.release()
            if frozen:
                continue  # the stream is still there: reconnect at once
            self.stream_connected = False
            self.fps = 0.0
            self._stop_event.wait(config.RECONNECT_SECONDS)

    def _is_frozen(self, frame, now):
        """True if the picture has not changed AT ALL for FREEZE_SECONDS.
        A live camera never gives two pixel-identical frames (sensor noise), so this means
        OpenCV's decoder is stuck. It happens when the browser/phone changes the video
        resolution (e.g. 640x360 → 1280x720) a few seconds after it starts sending:
        OpenCV keeps returning the old picture. A new connection gets the new size."""
        same = (self._prev_frame is not None and frame.shape == self._prev_frame.shape
                and np.array_equal(frame, self._prev_frame))
        self._prev_frame = frame
        if not same:
            self._frozen_since = None
            return False
        if self._frozen_since is None:
            self._frozen_since = now
        return now - self._frozen_since >= config.FREEZE_SECONDS

    def _read_loop(self, cap):
        """Inner loop: read every frame (so we never lag behind), but only check SAMPLE_FPS per second.
        Returns "frozen" if the video froze, None if the stream ended."""
        interval = 1.0 / config.SAMPLE_FPS
        next_check = time.monotonic()
        checked, window_start = 0, time.monotonic()

        while not self._stop_event.is_set():
            # grab() takes the next frame from the stream without converting it (cheap).
            if not cap.grab():
                return  # stream ended or read timed out
            now = time.monotonic()
            if now < next_check:
                continue  # not time to check a frame yet: skip it
            next_check = now + interval

            ok, frame = cap.retrieve()  # convert the grabbed frame into an image
            if ok and frame is not None:
                if self._is_frozen(frame, now):
                    log.warning("Video frozen for %.0f s (sender probably changed resolution), reconnecting",
                                config.FREEZE_SECONDS)
                    return "frozen"
                # process_frame may blur faces IN PLACE, so it gets a copy. The original stays
                # untouched: it is the live picture AND _prev_frame for the freeze check above.
                self._latest = (frame, now)
                self.process_frame(frame.copy())
                checked += 1

            # Update the measured fps every 5 seconds.
            if now - window_start >= 5:
                self.fps = round(checked / (now - window_start), 1)
                checked, window_start = 0, now

    def keep_live_frame(self):
        """For "what is in front of me": store the latest frame read from the stream, even if
        it looks like the last kept frame (when the camera is still, nothing new is kept).
        Returns the info of the stored frame, or None if there is no fresh live frame."""
        latest = self._latest
        if latest is None:
            return None
        frame, seen_at = latest
        age = time.monotonic() - seen_at
        if age > config.LIVE_FRAME_MAX_AGE_SECONDS:
            return None  # stream stopped: the "live" picture is old
        captured_at = datetime.now(timezone.utc) - timedelta(seconds=age)
        return self.process_frame(frame.copy(), captured_at=captured_at, live=True)

    def process_frame(self, frame, captured_at=None, live=False):
        """Run the selection checks on one frame. Returns info about the kept frame, or None if dropped.
        live=True (asked by /ask) skips the "same scene" check: the user wants the picture NOW."""
        with self._keep_lock:
            return self._select_and_keep(frame, captured_at or datetime.now(timezone.utc), live)

    def _select_and_keep(self, frame, captured_at, live):
        """The checks + saving (see process_frame). Runs under _keep_lock."""
        frame = resize_to_max_width(frame, config.FRAME_MAX_WIDTH)
        checked = check_and_enhance(frame)
        if checked["drop_reason"]:
            log.info("Frame dropped: %s", checked["drop_reason"])
            return None
        frame, sharpness = checked["frame"], checked["sharpness"]
        brightness, enhanced = checked["brightness"], checked["enhanced"]

        # Check 2: new scene? (subtracting two hashes gives the number of different bits)
        frame_hash = compute_phash(frame)
        if self._last_hash is not None and not live:
            distance = frame_hash - self._last_hash
            if distance < config.HASH_MIN:
                log.info("Frame dropped: same scene (hash distance %d < %d)", distance, config.HASH_MIN)
                return None

        # Privacy: blur faces BEFORE anything is written to disk or the database.
        # If blurring fails the frame is still saved (unblurred), so the assistant keeps working;
        # retention deletes it after RETENTION_MINUTES like every other frame.
        try:
            faces = privacy.blur_faces(frame)
        except Exception as error:
            log.warning("Face blurring failed, frame saved WITHOUT blurring: %s", error)
            faces = 0

        # Kept: save it (MinIO or disk, see storage.py) and remember its hash for the next comparison.
        try:
            image_path = storage.save_frame(frame, captured_at)  # "frames/20261116_153012_123.jpg"
        except Exception as error:  # one line, no traceback: this repeats while MinIO is down
            log.warning("Frame dropped: could not save the image (is MinIO running?): %s", error)
            return None
        self._last_hash = frame_hash
        info = {
            "captured_at": captured_at,
            "image_path": image_path,
            "sharpness": sharpness,
            "brightness": brightness,
            "enhanced": enhanced,  # saved in the database; the dashboard shows an "enhanced" tag
        }
        log.info("Frame kept%s%s: %s (sharpness %.0f, brightness %.0f, %d face(s) blurred)",
                 " (live, for a question)" if live else "", " (enhanced)" if enhanced else "",
                 image_path, sharpness, brightness, faces)

        if self.on_frame_kept:
            try:
                self.on_frame_kept(frame, info)
            except Exception:
                # e.g. database down: log it, but keep reading the stream.
                # (The image stays in storage; retention's sweep removes it later.)
                log.exception("Could not store kept frame %s", image_path)
        return info


# ---------- The vision worker (OCR + YOLO + embedding) ----------

class NewestSlot:
    """A waiting place for ONE normal frame and ONE urgent frame. Putting a new frame replaces
    an older one of the same kind still waiting: the freshest picture matters most.
    take() gives the urgent frame first (used by the OCR lane for frames where YOLO saw a sign)."""

    def __init__(self):
        self._items = {"urgent": None, "normal": None}
        self._changed = threading.Condition()

    def put(self, item, urgent=False):
        """Store `item`; return the older item of the same kind it replaced (None if empty)."""
        kind = "urgent" if urgent else "normal"
        with self._changed:
            replaced, self._items[kind] = self._items[kind], item
            self._changed.notify()
        return replaced

    def take(self, timeout):
        """Return the waiting item (urgent first) and remove it, or None after `timeout` seconds."""
        with self._changed:
            if not any(self._items.values()):
                self._changed.wait(timeout)
            for kind in ("urgent", "normal"):
                if self._items[kind] is not None:
                    item, self._items[kind] = self._items[kind], None
                    return item
        return None


class VisionWorker:
    """Analyzes stored frames in two background threads ("lanes"):

    - fast lane: YOLO objects (~0.15 s) → stairs/door alerts right away → objects saved.
      If YOLO saw a sign/door, the frame is also given to the OCR lane as URGENT, with its boxes.
    - slow lane: OCR (seconds on a CPU) on the newest frame whenever it is free → text saved.
      Urgent (sign) frames go first, and only their sign crops are read (much faster).

    Before, both ran one after the other in ONE thread: frames waited behind slow OCR, so
    alerts were often older than ALERT_MAX_AGE_SECONDS and thrown away. Now OCR can't delay them.
    None of this runs in the Ingestor thread, so the live stream and /ask are never blocked.
    """

    def __init__(self):
        self._fast_slot = NewestSlot()   # (frame_id, frame, captured_at) waiting for YOLO
        # (frame_id, frame, captured_at, objects) waiting for OCR; objects only for urgent frames
        self._ocr_slot = NewestSlot()
        self._ocr_done = deque(maxlen=20)  # ids fully read, so a frame is not read twice
        self._whole_empty = deque(maxlen=20)  # ids whose WHOLE frame was read and had no text
        self._save_lock = threading.Lock()  # both lanes update the same row + its embedding
        self._stop_event = threading.Event()

    def start(self):
        """Load the models, then start both lanes."""
        vision.load_models()
        embeddings.get_model()
        lanes = [("vision-fast", self._fast_slot, self.detect_and_alert),
                 ("vision-ocr", self._ocr_slot, self.read_text)]
        for name, slot, work in lanes:
            threading.Thread(target=self._run, args=(slot, work), name=name, daemon=True).start()

    def stop(self):
        """Ask both lanes to finish (they check every second)."""
        self._stop_event.set()

    def submit(self, frame_id, frame, captured_at):
        """Give a new frame to both lanes. A frame still waiting in a lane is replaced."""
        if self._fast_slot.put((frame_id, frame, captured_at)):
            log.info("YOLO busy: an older frame skipped object detection")
        skipped = self._ocr_slot.put((frame_id, frame, captured_at, None))
        if skipped:
            log.debug("OCR busy: frame %d kept without text", skipped[0])  # normal on a CPU

    def _run(self, slot, work):
        """One lane: take the newest frame from its slot and analyze it, until stopped."""
        while not self._stop_event.is_set():
            item = slot.take(timeout=1)
            if item is None:
                continue
            try:
                work(*item)
            except Exception:
                log.exception("Vision failed for frame %d", item[0])  # keep the thread alive

    def detect_and_alert(self, frame_id, frame, captured_at):
        """Fast lane: objects → alerts (first, so they are as fresh as possible) → save."""
        started = time.monotonic()
        objects = vision.detect_objects(frame)
        delay = (datetime.now(timezone.utc) - captured_at).total_seconds()
        try:
            alerts.check_objects(frame_id, objects, captured_at)
        except Exception:
            log.exception("Alert check failed for frame %d", frame_id)  # still save the objects
        if vision.has_priority_label(objects):  # a sign/door may carry text: read it first
            self._ocr_slot.put((frame_id, frame, captured_at, objects), urgent=True)
        caption = vision.build_caption(objects)
        with self._save_lock:
            row = db.update_frame_objects(frame_id, objects, caption)
            self._save_embedding(frame_id, row)
        log.info("Frame %d objects in %.2f s (%.1f s after capture): [%s]",
                 frame_id, time.monotonic() - started, delay, caption)

    def read_text(self, frame_id, frame, captured_at, objects=None):
        """Slow lane: OCR (sign crops first if `objects` has signs) → save the text
        (the embedding is rebuilt with the objects)."""
        if frame_id in self._ocr_done:
            return  # already read (it was waiting both as urgent and as normal)
        whole_already_read = frame_id in self._whole_empty
        started = time.monotonic()
        ocr_text, ocr_conf, how = vision.read_frame_text(frame, objects,
                                                         whole_frame=not whole_already_read)
        # Done for good, unless a whole-frame read found nothing: then the sign crops (if YOLO
        # saw a sign) may still read the frame later, from the urgent slot.
        if ocr_text or objects is not None:
            self._ocr_done.append(frame_id)
        if not ocr_text:
            if whole_already_read:
                return  # still nothing: the row already says "no text", nothing to save
            if how.startswith("frame"):
                self._whole_empty.append(frame_id)  # don't read this whole frame again
        with self._save_lock:
            row = db.update_frame_ocr(frame_id, ocr_text, ocr_conf)
            self._save_embedding(frame_id, row)
        log.info("Frame %d OCR (%s) in %.1f s: %r", frame_id, how, time.monotonic() - started, ocr_text)

    def _save_embedding(self, frame_id, row):
        """Embed "Objects: ... Text: ..." from the row as it is NOW (both lanes' results).
        `row` is (ocr_text, caption) returned by the update, or None if the frame was deleted."""
        if row is None:
            log.info("Frame %d was deleted before analysis finished", frame_id)
            return
        text = embeddings.build_frame_text(*row)
        embedding = embeddings.embed_text(text)  # None if nothing was read or seen yet
        if embedding is not None:
            db.update_frame_embedding(frame_id, embedding)


# ---------- Starting everything together ----------

_running_ingestor = None  # set by start_pipeline()


def capture_live_frame():
    """Store the current live picture and return its database row (same keys as db.newest_frame),
    or None if the stream gives no fresh frame or it could not be stored.
    Used by the assistant for "what is in front of me?"."""
    if _running_ingestor is None:
        return None
    info = _running_ingestor.keep_live_frame()
    if not info or "id" not in info:  # dropped (blurry / storage down) or database error
        return None
    return db.get_frame(info["id"])


def start_pipeline():
    """Start ingest + vision + retention threads. Returns (ingestor, stop_pipeline function).
    Used by main.py (the web server) and by `python -m app.ingest` (test without the API)."""
    apply_migrations()  # make sure the tables exist
    stop_event = threading.Event()
    retention.start_retention_thread(stop_event)

    try:
        privacy.get_face_detector()  # load (or download) now, so the first frame is not slow
    except Exception:
        log.exception("Face detector not available: frames are saved WITHOUT blurring until it loads")

    vision_worker = VisionWorker()
    vision_worker.start()  # loads the models (can take ~30 s the first time: downloads)

    def store_and_queue(frame, info):
        """on_frame_kept: save the row right away (fast), then queue the frame for analysis."""
        info["id"] = db.insert_frame(info)
        log.info("Frame stored in database with id %d", info["id"])
        vision_worker.submit(info["id"], frame, info["captured_at"])

    global _running_ingestor
    ingestor = Ingestor(on_frame_kept=store_and_queue)
    ingestor.start()
    _running_ingestor = ingestor  # so capture_live_frame() (used by /ask) can reach it

    def stop_pipeline():
        stop_event.set()
        vision_worker.stop()
        ingestor.stop()
        db.close_pool()

    return ingestor, stop_pipeline


def setup_logging():
    """Log to the console in UTF-8: the Windows console default (cp1252) cannot print
    Arabic OCR text and would show logging errors instead."""
    sys.stderr.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def main():
    """Run the whole pipeline without the web server (test). Stop with Ctrl+C."""
    setup_logging()
    _ingestor, stop_pipeline = start_pipeline()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        log.info("Stopping...")
        stop_pipeline()


if __name__ == "__main__":
    main()
