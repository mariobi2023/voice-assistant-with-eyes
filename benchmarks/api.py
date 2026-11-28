"""/benchmark/* endpoints: upload test images in Swagger and compare Gemini models, object
detectors, OCR engines, the image enhancement, retrieval and frame selection. Logic: core.py.

This is its OWN small web server, separate from the live backend (which no longer has these
routes). Run it from the repository root with the server's virtual environment:

    server\\.venv\\Scripts\\python -m uvicorn benchmarks.api:app --port 8001
    → http://localhost:8001/docs

It loads its own copy of the models, needs no database and no stream, so the live server can
run at the same time (both on the CPU: measured speeds are lower while both work).

Every POST takes the images as multipart files and `?format=json` (default) or `?format=xlsx`
(downloads a formatted Excel file). Nothing is stored. One benchmark runs at a time (409 otherwise).
"""
import json
import re
import threading
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response

from benchmarks import core, excel, settings  # first: puts server/ on the import path for "app"
from app import config
from app.ingest import setup_logging
from app.languages import normalize_language

router = APIRouter(prefix="/benchmark", tags=["benchmark"])
_busy = threading.Lock()  # a benchmark uses the CPU models and the API keys: one at a time

# Shared parameter types (shown in Swagger with these descriptions).
Files = Annotated[list[UploadFile], File(description=f"1 to {settings.MAX_IMAGES} JPEG/PNG images")]
Language = Annotated[str, Form(description="en, fr or ar (OCR reader + answer language)")]
Format = Annotated[Literal["json", "xlsx"], Query(description="json = see it here, xlsx = Excel file")]
Question = Annotated[str, Form(min_length=1, max_length=500, description="Asked about every image")]
Models = Annotated[str, Form(description="Comma-separated Gemini models (empty = default list)")]
Expected = Annotated[str, Form(description="Optional comma-separated words: an answer containing "
                                           "one of them counts as correct (e.g. exit,sortie)")]
Mode = Annotated[Literal["auto", "force"], Form(description="auto = pipeline rules (only dark / "
                                                            "slightly blurry images), force = always")]


@router.get("/config")
def benchmark_config():
    """Default settings of the benchmarks. Shows how many API keys are set, never the keys."""
    return {
        "default_models": settings.GEMINI_MODELS,
        "default_yolo_models": settings.YOLO_MODELS,
        "yolo_models_in_folder": sorted(p.name for p in config.MODELS_DIR.glob("*.pt")
                                        if "-custom-" not in p.name),
        "api_keys_configured": len(config.GEMINI_API_KEYS),
        "live_yolo_model": config.YOLO_MODEL,
        "ask_model": config.GEMINI_MODEL,
        "ask_fallback_model": config.GEMINI_FALLBACK_MODEL,
        "fallback_key_configured": bool(config.GEMINI_FALLBACK_API_KEY),
        "max_images": settings.MAX_IMAGES,
        "gemini_images_per_minute": settings.IMAGES_PER_MINUTE,
        "max_upload_mb": settings.MAX_UPLOAD_MB,
        "gemini_timeout_seconds": settings.GEMINI_TIMEOUT_SECONDS,
        "call_delay_seconds": settings.CALL_DELAY_SECONDS,
        "overload_retry_seconds": settings.OVERLOAD_RETRY_SECONDS,
    }


@router.post("/enhancement")
def enhancement(files: Files, language: Language = "en", mode: Mode = "auto",
                format: Format = "json"):
    """OCR text and detected objects on each image BEFORE vs AFTER enhancement
    (brightness, sharpness, words read, OCR confidence, objects gained/lost, time)."""
    images = _load_images(files)
    return _run(format, core.run_enhancement, images, normalize_language(language), mode)


@router.post("/ocr")
def ocr(files: Files, language: Language = "en", expected: Expected = "",
        enhance: Annotated[bool, Form(description="Enhance images first, like the pipeline")] = True,
        format: Format = "json"):
    """OCR engines compared: EasyOCR vs RapidOCR (ONNX), on the whole frame vs only the crops of
    YOLO sign/door boxes. Text, words, confidence, time and frames per minute per variant."""
    images = _load_images(files)
    return _run(format, core.run_ocr_engines, images, normalize_language(language),
                _split(expected), enhance)


@router.post("/objects")
def objects(files: Annotated[list[UploadFile], File(description=f"1 to {settings.MAX_OBJECT_IMAGES} "
                                                                 "JPEG/PNG images")],
            expected: Annotated[str, Form(description='Optional JSON: labels in each image, e.g. '
                                          '{"stairs1.jpg": ["stairs"], "hall.jpg": ["door", "person"], '
                                          '"kitchen.jpg": []}. Use names from YOLO_CLASSES.')] = "",
            models: Annotated[str, Form(description="Comma-separated .pt files in server/models/ "
                                        "(empty = YOLO_MODELS)")] = "",
            enhance: Annotated[bool, Form(description="Enhance images first, like the pipeline")] = True,
            format: Format = "json"):
    """Object detectors compared (YOLOE-11s = live model, YOLO-World s / m...): labels found / missed / wrong,
    precision, recall, stairs/door alerts right or wrong, speed per frame, model details, and
    (in the Excel file) every image with each model's boxes drawn."""
    parsed = _parse_expected(expected)
    images = _load_images(files, max_images=settings.MAX_OBJECT_IMAGES)
    return _run(format, core.run_objects, images, parsed, _parse_yolo_models(models), enhance)


@router.post("/keys")
def keys(models: Models = "", format: Format = "json"):
    """Does every Gemini API key in .env work? One tiny text request per key × model
    (default: the /ask model and its fallback). Shows status (ok / 429 / invalid...) and latency."""
    chosen = _split(models) or list(dict.fromkeys([config.GEMINI_MODEL, config.GEMINI_FALLBACK_MODEL]))
    return _run(format, core.run_keys, chosen)


@router.post("/models")
def models(files: Files, question: Question, language: Language = "en", models: Models = "",
           expected: Expected = "", enhance: Annotated[bool, Form(description="Enhance images "
                                                                  "first, like the pipeline")] = True,
           format: Format = "json"):
    """Every Gemini model answers the same question on every image: answer, latency,
    'I'm not sure', 'safe' sentences removed, correct (if `expected` is given). Summary per model."""
    images = _load_images(files)
    return _run(format, core.run_models, images, question, normalize_language(language),
                _parse_models(models), _split(expected), enhance)


@router.post("/full")
def full(files: Files, question: Question, language: Language = "en", models: Models = "",
         expected: Expected = "", mode: Mode = "auto", format: Format = "json"):
    """Everything at once: OCR/objects before vs after enhancement, and every model answering
    on the original AND the enhanced image (does enhancement change the answer?)."""
    images = _load_images(files)
    return _run(format, core.run_full, images, question, normalize_language(language),
                _parse_models(models), _split(expected), mode)


@router.post("/retrieval")
def retrieval(files: Files,
              questions: Annotated[str, Form(description='JSON list, e.g. [{"question": "What did '
                                             'the sign say?", "expected": "exit.jpg"}] ("expected" '
                                             '= file name of the image that answers it)')],
              language: Language = "en", format: Format = "json"):
    """Embedding search quality: similarity of every question to every image, the image ranked
    first, and whether it is the expected one (top-1 accuracy)."""
    parsed = _parse_questions(questions)
    images = _load_images(files)
    return _run(format, core.run_retrieval, images, parsed, normalize_language(language))


@router.post("/frame-selection")
def frame_selection(files: Files, format: Format = "json"):
    """Would the ingest pipeline keep or drop each image (in upload order, like a stream)?
    Brightness, sharpness, enhancement, distance to the last kept image, decision + reason."""
    images = _load_images(files, blur=False)  # numbers only: the image is never shown to a model
    return _run(format, core.run_frame_selection, images)


# ---------- Helpers ----------

def _load_images(files, blur=True, max_images=settings.MAX_IMAGES):
    """Check the uploads (count, size) and decode them (faces blurred). 422 if invalid."""
    if not 1 <= len(files) <= max_images:
        raise HTTPException(422, f"Send between 1 and {max_images} images")
    max_bytes = int(settings.MAX_UPLOAD_MB * 1024 * 1024)
    images, seen = [], {}
    for upload in files:
        data = upload.file.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise HTTPException(422, f"{upload.filename}: larger than {settings.MAX_UPLOAD_MB} MB")
        name = upload.filename or "image"
        seen[name] = seen.get(name, 0) + 1
        if seen[name] > 1:  # two files with the same name: keep the rows apart
            name = f"{name} #{seen[name]}"
        images.append(core.decode_image(name, data, blur=blur))
    return images


def _split(text):
    """'a, b,,c' → ['a', 'b', 'c']"""
    return [part.strip() for part in text.split(",") if part.strip()]


def _parse_models(text):
    """The models to compare: the given list, or the default one from config.py."""
    models = _split(text) or settings.GEMINI_MODELS
    if len(models) > 5:
        raise HTTPException(422, "At most 5 models per benchmark (free-tier rate limits)")
    return list(dict.fromkeys(models))  # no duplicates


def _parse_yolo_models(text):
    """The detectors to compare: plain .pt file names in server/models/ (no paths, for safety)."""
    names = list(dict.fromkeys(_split(text) or settings.YOLO_MODELS))
    for name in names:
        if not re.fullmatch(r"[\w.-]+\.pt", name):
            raise HTTPException(422, f"{name}: give a .pt file name from server/models/, e.g. yoloe-11s-seg.pt")
        if not (config.MODELS_DIR / name).exists():
            raise HTTPException(422, f"{name} is not in server/models/: copy the file there first")
    if len(names) > 5:
        raise HTTPException(422, "At most 5 models per benchmark")
    return names


def _parse_expected(text):
    """The expected labels: JSON {"image.jpg": ["door", ...]} ('' = no labels, nothing judged)."""
    if not text.strip():
        return {}
    try:
        items = json.loads(text)
    except json.JSONDecodeError as error:
        raise HTTPException(422, f"expected is not valid JSON: {error}")
    if not isinstance(items, dict) or not all(isinstance(v, list) for v in items.values()):
        raise HTTPException(422, 'expected must look like {"image.jpg": ["door", "person"], "b.jpg": []}')
    return {str(name): [str(label).strip().lower() for label in labels] for name, labels in items.items()}


def _parse_questions(text):
    """The retrieval questions: a JSON list of {"question", "expected"} objects."""
    try:
        items = json.loads(text)
    except json.JSONDecodeError as error:
        raise HTTPException(422, f"questions is not valid JSON: {error}")
    if (not isinstance(items, list) or not items
            or not all(isinstance(i, dict) and str(i.get("question", "")).strip() for i in items)):
        raise HTTPException(422, 'questions must be a non-empty list of {"question": ..., "expected": ...}')
    return [{"question": str(i["question"]).strip(), "expected": str(i.get("expected") or "")}
            for i in items]


def _run(output_format, function, *args):
    """Run one benchmark (only one at a time) and return it as JSON or as an Excel download."""
    if not _busy.acquire(blocking=False):
        raise HTTPException(409, "A benchmark is already running, try again when it is finished")
    try:
        result = function(*args)
    finally:
        _busy.release()
    if output_format == "json":
        if result.pop("pictures", None):  # JPEG bytes can't go into JSON
            result["info"]["pictures"] = "only in the Excel file (format=xlsx)"
        return result
    filename = f"benchmark_{result['info']['benchmark']}_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    return Response(
        excel.build_workbook(result),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------- The benchmark web server (separate from the live backend) ----------

setup_logging()  # same log format as the live server
app = FastAPI(title="Voice Assistant With Eyes — Benchmarks")
app.include_router(router)
