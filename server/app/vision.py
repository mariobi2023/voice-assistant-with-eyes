"""Vision: read text (OCR) and find objects in a kept frame.

- OCR:     Two readers, because one EasyOCR reader cannot mix Arabic with French:
             "latin"  ["en", "fr"]  (EasyOCR, or RapidOCR/ONNX if OCR_LATIN_ENGINE = "rapidocr")
             "arabic" ["ar", "en"]  (always EasyOCR)
           The reader of the ACTIVE language (the user's last question) is used most of the time;
           every OCR_OTHER_READER_EVERY-th frame uses the other one, so an Arabic user still
           hears French signs. Whole frames are read on a smaller copy (OCR_MAX_WIDTH).
           Frames where YOLO saw a sign or door are read first; for signs only the boxes are
           read (few pixels = fast), doors get the whole frame (their text is often beside them).
- Objects: Ultralytics YOLOE-11s-seg with our own class list (normal YOLO has no "door" or "stairs").
           The benchmarks (benchmarks/ folder) can also load other open-vocabulary models (YOLO-World).
- Caption: a short text built from the object labels (no AI call per frame).

NO face recognition: "person" is only a box with a label, never who the person is.
Models are loaded once (first use) because loading takes several seconds.
"""
import contextlib
import hashlib
import itertools
import logging
import threading
from collections import Counter

import cv2

from app import config

log = logging.getLogger("vision")

_ocr_readers = {}             # reader key ("latin" / "arabic") -> easyocr.Reader
_rapid_engine = None          # RapidOCR engine (only if OCR_LATIN_ENGINE = "rapidocr")
_ocr_frame_counter = itertools.count(1)  # numbers the whole-frame OCR runs (reader alternation)
_yolo_models = {}             # base model file name (e.g. "yoloe-11s-seg.pt") -> model with our classes
_load_lock = threading.Lock()  # load each model only once, even if two threads ask
# The two vision lanes share the same models: each model runs one frame at a time. One lock PER MODEL, so fast YOLO never waits behind slow OCR (alerts stay fresh).
_ocr_lock = threading.Lock()
_yolo_lock = threading.Lock()
_active_language = config.DEFAULT_LANGUAGE


# ---------- Active language (decides which OCR reader runs) ----------

def set_active_language(language):
    """Remember the user's language (called by /ask) so new frames use the matching OCR reader."""
    global _active_language
    if language in config.OCR_READERS and language != _active_language:
        log.info("OCR language switched to %s", language)
        _active_language = language


def get_active_language():
    """The user's language (from their last question), used for alert texts."""
    return _active_language


# ---------- Model loading ----------

def _reader_key(language):
    """Readers are shared: en and fr use the same ["en","fr"] reader."""
    return "arabic" if language == "ar" else "latin"


def other_language(language):
    """A language served by the OTHER reader: Arabic for en/fr users, English for Arabic users."""
    return "en" if language == "ar" else "ar"


def _uses_rapidocr(language, engine=None):
    """RapidOCR replaces EasyOCR only for the Latin reader (its default model has no Arabic).
    engine: "easyocr" / "rapidocr" to force one (benchmark), None = OCR_LATIN_ENGINE."""
    return (engine or config.OCR_LATIN_ENGINE) == "rapidocr" and _reader_key(language) == "latin"


def get_rapid_engine():
    """Return the RapidOCR (ONNX Runtime) engine, loading it the first time."""
    global _rapid_engine
    with _load_lock:
        if _rapid_engine is None:
            from rapidocr_onnxruntime import RapidOCR  # optional dependency, see requirements.txt
            log.info("Loading RapidOCR (ONNX) for the Latin reader...")
            _rapid_engine = RapidOCR()
        return _rapid_engine


def get_ocr_reader(language):
    """Return the EasyOCR reader for this language, loading it the first time (CPU only)."""
    key = _reader_key(language)
    with _load_lock:
        if key not in _ocr_readers:
            import easyocr  # imported here: it is slow to import and only needed once
            langs = config.OCR_READERS[language]
            log.info("Loading EasyOCR reader %s (downloads the model if missing)...", langs)
            config.EASYOCR_DIR.mkdir(parents=True, exist_ok=True)
            _ocr_readers[key] = easyocr.Reader(langs, gpu=False, verbose=False,
                                               model_storage_directory=str(config.EASYOCR_DIR))
        return _ocr_readers[key]


def yolo_prompts():
    """Every word the detector looks for: our classes, then their aliases ("glass door"...)."""
    words = list(config.YOLO_CLASSES)
    for aliases in config.YOLO_CLASS_ALIASES.values():
        words += aliases
    return list(dict.fromkeys(words))  # no duplicates, order kept


def class_for(word):
    """The class reported for a detected word: "glass door" -> "door", "chair" -> "chair"."""
    for label, aliases in config.YOLO_CLASS_ALIASES.items():
        if word in aliases:
            return label
    return word


def min_conf_for(label):
    """Confidence needed to keep a detection of this class (lower for door / stairs)."""
    return config.YOLO_CLASS_MIN_CONF.get(label, config.YOLO_MIN_CONF)


def custom_yolo_path(model_name):
    """File for `model_name` with OUR classes, e.g. "yoloe-11s-seg-custom-55da32d0.pt".
    The name contains the base model AND a hash of the word list, so changing YOLO_MODEL,
    YOLO_CLASSES or YOLO_CLASS_ALIASES in config.py builds a new file (never a stale one)."""
    key = hashlib.md5("|".join(yolo_prompts()).encode("utf-8")).hexdigest()[:8]
    stem = model_name.rsplit(".", 1)[0]
    return config.MODELS_DIR / f"{stem}-custom-{key}.pt"


def _build_custom_yolo(model_name, path):
    """One-time: the model's text encoder turns our class words into vectors, then we save the
    result. Later starts load the saved file directly: no text encoder needed (faster, less RAM).
    Works for both families: YOLO-World (CLIP text encoder) and YOLOE (MobileCLIP)."""
    from ultralytics import YOLO
    import ultralytics.nn.text_model as text_model
    text_model.WEIGHTS_DIR = config.MODELS_DIR  # keep the CLIP download in server/models/clip/
    if model_name.startswith("yoloe") and not (config.SERVER_DIR / config.YOLOE_TEXT_ENCODER).exists():
        # Ultralytics would download it here, inside the request (572 MB: can take hours).
        raise RuntimeError(f"{model_name} needs its text encoder once: download {config.YOLOE_TEXT_ENCODER_URL} "
                           f"(572 MB) and put {config.YOLOE_TEXT_ENCODER} in the server/ folder")
    log.info("Building %s from %s with %d classes (one time, needs the text encoder)...",
             path.name, model_name, len(yolo_prompts()))
    # Ultralytics looks for the YOLOE text encoder in the CURRENT folder: work from server/ so it
    # is found also when started elsewhere (e.g. the benchmarks run from the repository root).
    with contextlib.chdir(config.SERVER_DIR):
        # YOLO() picks YOLOWorld or YOLOE from the checkpoint. Downloads the base model if missing.
        model = YOLO(str(config.MODELS_DIR / model_name))
        model.set_classes(yolo_prompts())  # tell the model which words to look for
        model.save(str(path))


def get_yolo_model(model_name=None):
    """Return the detector with our class list, loading it the first time.
    model_name: a base model file in MODELS_DIR (benchmark), None = YOLO_MODEL (live pipeline)."""
    model_name = model_name or config.YOLO_MODEL
    with _load_lock:
        if model_name not in _yolo_models:
            from ultralytics import YOLO
            config.MODELS_DIR.mkdir(parents=True, exist_ok=True)
            path = custom_yolo_path(model_name)
            if not path.exists():
                _build_custom_yolo(model_name, path)
            log.info("Loading %s", path.name)
            _yolo_models[model_name] = YOLO(str(path))
        return _yolo_models[model_name]


def _load_ocr(language):
    """Load the OCR engine that serves this language."""
    if _uses_rapidocr(language):
        get_rapid_engine()
    else:
        get_ocr_reader(language)


def load_models():
    """Load everything at startup, so the first frame is not slow.
    Both readers are loaded when the second reader is used (they alternate)."""
    _load_ocr(_active_language)
    if config.OCR_OTHER_READER_EVERY or config.OCR_OTHER_READER_ON_EMPTY_CROPS:
        _load_ocr(other_language(_active_language))
    get_yolo_model()


# ---------- OCR: one image → text pieces ----------

def shrink_for_ocr(frame):
    """Smaller copy of the frame for OCR (at most OCR_MAX_WIDTH wide): OCR time grows with
    the number of pixels, and signs are still readable at this size."""
    height, width = frame.shape[:2]
    if width <= config.OCR_MAX_WIDTH:
        return frame
    scale = config.OCR_MAX_WIDTH / width
    return cv2.resize(frame, (config.OCR_MAX_WIDTH, int(height * scale)), interpolation=cv2.INTER_AREA)


def _read_pieces(image, language, engine=None):
    """OCR one image with the engine of `language`. Returns [(text, confidence)] above OCR_MIN_CONF."""
    with _ocr_lock:  # one OCR at a time (the vision lane and the benchmark share the models)
        if _uses_rapidocr(language, engine):
            results, _elapsed = get_rapid_engine()(image)  # [[box, text, score]] or None
        else:
            results = get_ocr_reader(language).readtext(image)  # [(box, text, confidence)]
    pieces = [(str(text).strip(), float(conf)) for _box, text, conf in results or []]
    return [(t, c) for t, c in pieces if t and c >= config.OCR_MIN_CONF]


def _join_pieces(pieces):
    """[(text, conf)] → ("all the text", mean confidence), or ("", None) if empty."""
    if not pieces:
        return "", None
    text = " ".join(t for t, _ in pieces)
    return text, round(sum(c for _, c in pieces) / len(pieces), 3)


def run_ocr(frame, language=None, engine=None):
    """Read the text in the WHOLE frame (on a smaller copy). Returns (text, mean confidence),
    or ("", None) if none."""
    return _join_pieces(_read_pieces(shrink_for_ocr(frame), language or _active_language, engine))


# ---------- OCR: sign crops (read only where YOLO saw a sign) ----------

def has_priority_label(objects):
    """True if YOLO saw something that often carries text (sign, door...): OCR it first."""
    return any(o["label"] in config.OCR_PRIORITY_LABELS and o["conf"] >= config.OCR_CROP_MIN_CONF
               for o in objects)


def sign_boxes(objects):
    """The best OCR_CROP_MAX boxes worth reading on their own (sign, exit sign, stop sign)."""
    boxes = [o["box"] for o in objects
             if o["label"] in config.OCR_CROP_LABELS and o["conf"] >= config.OCR_CROP_MIN_CONF]
    return boxes[:config.OCR_CROP_MAX]  # objects are sorted best first


def crop_box(frame, box):
    """Cut one box [x, y, w, h] out of the frame, with OCR_CROP_PADDING around it.
    Small crops are scaled up to OCR_CROP_MIN_HEIGHT: OCR misses tiny letters."""
    x, y, w, h = box
    pad_x, pad_y = int(w * config.OCR_CROP_PADDING), int(h * config.OCR_CROP_PADDING)
    height, width = frame.shape[:2]
    crop = frame[max(0, y - pad_y):min(height, y + h + pad_y), max(0, x - pad_x):min(width, x + w + pad_x)]
    if 0 < crop.shape[0] < config.OCR_CROP_MIN_HEIGHT:
        scale = config.OCR_CROP_MIN_HEIGHT / crop.shape[0]
        crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    return crop


def run_ocr_on_crops(frame, boxes, language=None, engine=None):
    """Read only the sign crops (from the full 960 px frame, so letters stay sharp).
    If the user's reader finds nothing, the other reader tries (crops are small, so it's cheap).
    Returns (text, mean confidence), or ("", None)."""
    language = language or _active_language
    crops = [c for c in (crop_box(frame, b) for b in boxes) if c.size]
    languages = [language]
    if config.OCR_OTHER_READER_ON_EMPTY_CROPS:
        languages.append(other_language(language))
    for lang in languages:
        pieces = [p for crop in crops for p in _read_pieces(crop, lang, engine)]
        if pieces:
            return _join_pieces(pieces)
    return "", None


# ---------- OCR: what the slow vision lane calls ----------

def pick_whole_frame_language():
    """Usually the user's language; every OCR_OTHER_READER_EVERY-th frame the other reader,
    so text in the other script (e.g. a French sign for an Arabic user) is not missed for good."""
    n = next(_ocr_frame_counter)
    if config.OCR_OTHER_READER_EVERY and n % config.OCR_OTHER_READER_EVERY == 0:
        return other_language(_active_language)
    return _active_language


def read_frame_text(frame, objects=None, whole_frame=True):
    """OCR for one stored frame. Sign crops first (if YOLO saw a sign), else the whole frame.
    whole_frame=False: the whole frame was already read (found nothing): try the crops only.
    Returns (text, confidence, how) where how = "crops" / "frame:<language>" / "skipped"."""
    boxes = sign_boxes(objects or [])
    if boxes:
        text, conf = run_ocr_on_crops(frame, boxes)
        if len(text.replace(" ", "")) >= config.OCR_CROP_MIN_CHARS:  # fewer = noise, not a sign
            return text, conf, "crops"
    if not whole_frame:
        return "", None, "skipped"
    language = pick_whole_frame_language()
    text, conf = run_ocr(frame, language)
    return text, conf, f"frame:{language}"


# ---------- Object detection ----------

def detect_objects(frame, model_name=None):
    """Find our custom classes. Returns [{"label", "conf", "box": [x, y, w, h], "position"}], best first.
    position = "left" / "center" / "right", from the REAL width of this frame (the stream may be
    narrower than FRAME_MAX_WIDTH, e.g. 640 px when WebRTC lowers the resolution on weak Wi-Fi).
    model_name: None = the live model (YOLO_MODEL); the benchmark passes other models."""
    model = get_yolo_model(model_name)
    frame_width = frame.shape[1]
    lowest = min([config.YOLO_MIN_CONF, *config.YOLO_CLASS_MIN_CONF.values()])
    with _yolo_lock:  # ask for everything above the LOWEST threshold, filter per class below
        result = model.predict(frame, conf=lowest, imgsz=config.YOLO_IMAGE_SIZE, verbose=False)[0]
    objects = []
    for box in result.boxes:
        label, conf = class_for(result.names[int(box.cls)]), round(float(box.conf), 3)
        if conf < min_conf_for(label):
            continue  # e.g. a chair at 0.18: only door / stairs are kept that low
        x1, y1, x2, y2 = (int(v) for v in box.xyxy[0].tolist())
        xywh = [x1, y1, x2 - x1, y2 - y1]  # top-left corner + width/height, as in the schema
        objects.append({
            "label": label,
            "conf": conf,
            "box": xywh,
            "position": horizontal_position(xywh, frame_width),
        })
    objects.sort(key=lambda o: o["conf"], reverse=True)
    return drop_duplicates(objects)


def _intersection(a, b):
    """Area shared by two [x, y, w, h] boxes (0 if they don't touch)."""
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
    return max(0, x2 - x1) * max(0, y2 - y1)


def box_overlap(a, b):
    """Intersection over union of two [x, y, w, h] boxes (0 = apart, 1 = the same box)."""
    inter = _intersection(a, b)
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union else 0.0


def mostly_inside(a, b):
    """True if the smaller of two [x, y, w, h] boxes is at least 80 % inside the other one
    (e.g. a doorknob box inside its door box)."""
    smaller = min(a[2] * a[3], b[2] * b[3])
    return smaller > 0 and _intersection(a, b) / smaller >= 0.8


def drop_duplicates(objects):
    """One door found as "door" AND "glass door" (or its doorknob) = several boxes on the same
    object: keep the best one. `objects` must be sorted best first."""
    kept = []
    for o in objects:
        if not any(k["label"] == o["label"] and (box_overlap(k["box"], o["box"]) >= config.DUPLICATE_IOU
                                                 or mostly_inside(k["box"], o["box"]))
                   for k in kept):
            kept.append(o)
    return kept


def build_caption(objects):
    """Short text from the labels, e.g. "door, 2 chairs, exit sign" ("" if nothing found)."""
    counts = Counter(o["label"] for o in objects)  # keeps the order of first appearance (best first)
    parts = [label if n == 1 else f"{n} {label}s" for label, n in counts.items()]
    return ", ".join(parts)


def horizontal_position(box, frame_width=config.FRAME_MAX_WIDTH):
    """Where a box [x, y, w, h] sits in the picture: "left", "center" or "right" (thirds).
    detect_objects passes the real frame width; the default (FRAME_MAX_WIDTH) is only a guess
    for objects saved before "position" was stored."""
    center_x = box[0] + box[2] / 2
    if center_x < frame_width / 3:
        return "left"
    return "center" if center_x < 2 * frame_width / 3 else "right"


def build_caption_with_positions(objects):
    """Like build_caption, with where each object was in the picture, for the model's evidence:
    "door (center), 2 chairs (left, right)". Not stored: the plain caption is what we embed."""
    positions = {}  # label → its positions in order of first appearance (no repeats)
    for o in objects:
        label_positions = positions.setdefault(o["label"], [])
        position = o.get("position") or horizontal_position(o["box"])  # older rows: no "position"
        if position not in label_positions:
            label_positions.append(position)
    counts = Counter(o["label"] for o in objects)
    parts = [f'{label if counts[label] == 1 else f"{counts[label]} {label}s"} ({", ".join(where)})'
             for label, where in positions.items()]
    return ", ".join(parts)
