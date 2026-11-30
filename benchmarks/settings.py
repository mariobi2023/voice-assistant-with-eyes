"""Benchmark settings (tests only: nothing here changes the live server).

The live system's settings (models, thresholds, keys) stay in server/app/config.py; the
benchmarks read those too, so they test the same values as the live pipeline.
"""
from benchmarks import BENCHMARKS_DIR

# ---------- Folders ----------
IMAGES_DIR = BENCHMARKS_DIR / "images"    # test pictures for the CLI (gitignored: may show people)
RESULTS_DIR = BENCHMARKS_DIR / "results"  # Excel files written by the CLI

# ---------- Gemini benchmarks (models / full / keys) ----------
# Live choice: gemini-3.5-flash-lite (config.GEMINI_MODEL). The others are compared against it.
GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.1-flash-lite"]
MAX_IMAGES = 25                 # images per upload request (each one = several model calls)
# A new image starts at most this often (free-tier rate limit). Each image = one call per
# model (full: up to two), so 25 images take about 5 minutes. 0 = no limit.
IMAGES_PER_MINUTE = 5
MAX_UPLOAD_MB = 10              # max size of ONE uploaded image
GEMINI_TIMEOUT_SECONDS = 60     # no phone waiting here: give slow models time to answer
CALL_DELAY_SECONDS = 0.5        # pause between model calls (raise it if the free tier says 429)
OVERLOAD_RETRY_SECONDS = 3.0    # model "overloaded" (HTTP 503): wait this long, try once more

# ---------- Object detectors (objects) ----------
# Live choice: yoloe-11s-seg.pt (config.YOLO_MODEL). Base .pt files in server/models/; each gets
# its own "<name>-custom-<hash>.pt" with our classes, built the first time it is used.
YOLO_MODELS = ["yoloe-11s-seg.pt", "yolov8s-worldv2.pt", "yolov8m-worldv2.pt"]
MAX_OBJECT_IMAGES = 40          # no API calls in that benchmark, so more images are allowed

# ---------- Excel ----------
PICTURE_WIDTH = 320             # thumbnails in the "Pictures" sheet (pixels wide)
