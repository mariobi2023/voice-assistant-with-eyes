"""Benchmark logic on test images (used by the /benchmark/* endpoints in api.py and by cli.py).

What can be compared:
  - enhancement      OCR + YOLO on the original image vs the enhanced image (enhance.py)
  - ocr              EasyOCR vs RapidOCR, whole frame vs YOLO sign crops (speed + words read)
  - objects          object detectors compared (YOLOE-11s live, YOLO-World s / m): accuracy, alerts, speed
  - keys             does every Gemini API key work with each model?
The Excel files also get a "Pictures" sheet (thumbnails with the detected boxes drawn).
  - models           several Gemini models answering the same question on the same images
  - full             both at once: every model on the original AND the enhanced image
  - retrieval        does the embedding search find the right image for each question?
  - frame selection  would the ingest pipeline keep or drop each image, and why?

Rules (same as the live system):
  - Faces are blurred right after decoding, before OCR, YOLO or any model sees the image.
  - Nothing is stored: images stay in memory, nothing goes to the database or to disk.
  - Answers use the same prompt as /ask and go through remove_safe_claims().

Every run returns {"info": {...settings...}, "tables": {"Summary": [rows], ...}}: a row is a
flat dict, so the same result can be sent as JSON or written as an Excel sheet.
"""
import logging
import statistics
import time
from datetime import datetime, timezone

import cv2
import numpy as np

from benchmarks import settings  # first: puts server/ on the import path for "app"
from app import alerts, assistant, config, embeddings, enhance, privacy, vision
from app.ingest import check_and_enhance, compute_phash, measure_brightness, measure_sharpness, \
    resize_to_max_width
from app.languages import NOT_SURE

log = logging.getLogger("benchmark")


# ---------- Loading the uploaded images ----------

def decode_image(name, data, blur=True):
    """Bytes of an uploaded file → {"name", "frame", "faces", "error"}.
    The frame is resized like a stream frame (FRAME_MAX_WIDTH) and its faces are blurred
    (blur=False only for the frame-selection test, which never shows the image to a model)."""
    image = {"name": name, "frame": None, "faces": 0, "error": None}
    frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        image["error"] = "not a readable image (use JPEG or PNG)"
        return image
    frame = resize_to_max_width(frame, config.FRAME_MAX_WIDTH)
    if blur:
        try:
            image["faces"] = privacy.blur_faces(frame)  # in place; never analyze an unblurred face
        except Exception as error:
            image["error"] = f"face blurring failed ({error}), image skipped"
            return image
    image["frame"] = frame
    return image


def measure(frame):
    """(brightness, sharpness) of a frame, the same measures as the ingest pipeline."""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    return round(measure_brightness(gray), 1), round(measure_sharpness(gray), 1)


def enhanced_version(frame, mode):
    """The enhanced frame and the steps used.
    mode "auto":  the pipeline rules (only dark → brighten, only slightly blurry → sharpen).
    mode "force": always brighten + sharpen, to see the effect on every image."""
    if mode == "force":
        return enhance.sharpen(enhance.brighten(frame)), ["brighten", "sharpen"]
    checked = check_and_enhance(frame)
    return checked["frame"], checked["steps"]


# ---------- Vision (OCR + YOLO) on one frame ----------

def analyze(frame, language):
    """Objects + OCR on one frame, with the time each one took."""
    started = time.monotonic()
    objects = vision.detect_objects(frame)
    yolo_done = time.monotonic()
    ocr_text, ocr_conf = vision.run_ocr(frame, language)
    ocr_done = time.monotonic()
    return {
        "ocr_text": ocr_text,
        "ocr_conf": ocr_conf,
        "ocr_words": len(ocr_text.split()),
        "objects": objects,
        "caption": vision.build_caption(objects),
        "object_count": len(objects),
        "object_mean_conf": round(statistics.mean(o["conf"] for o in objects), 3) if objects else None,
        "yolo_ms": int((yolo_done - started) * 1000),
        "ocr_ms": int((ocr_done - yolo_done) * 1000),
    }


def change(before, after):
    """'better' / 'worse' / 'same' when comparing two numbers (None counts as 0)."""
    before, after = before or 0, after or 0
    if after > before:
        return "better"
    if after < before:
        return "worse"
    return "same"


def vision_row(image, original, enhanced, steps, language):
    """One row of the enhancement comparison: the same image before and after enhancement."""
    before = analyze(original, language)
    # Nothing was enhanced (auto mode, normal image): "after" is the same picture, don't run it twice.
    after = analyze(enhanced, language) if steps else before
    labels_before = {o["label"] for o in before["objects"]}
    labels_after = {o["label"] for o in after["objects"]}
    brightness_before, sharpness_before = measure(original)
    brightness_after, sharpness_after = measure(enhanced)
    # OCR is better if it reads more words; with the same number of words, if it is more confident.
    ocr_change = change(before["ocr_words"], after["ocr_words"])
    if ocr_change == "same":
        ocr_change = change(before["ocr_conf"], after["ocr_conf"])
    return {
        "image": image["name"],
        "faces_blurred": image["faces"],
        "enhancement": " + ".join(steps) or "none",
        "brightness_before": brightness_before, "brightness_after": brightness_after,
        "sharpness_before": sharpness_before, "sharpness_after": sharpness_after,
        "ocr_text_before": before["ocr_text"], "ocr_text_after": after["ocr_text"],
        "ocr_words_before": before["ocr_words"], "ocr_words_after": after["ocr_words"],
        "ocr_conf_before": before["ocr_conf"], "ocr_conf_after": after["ocr_conf"],
        "ocr_change": ocr_change,
        "objects_before": before["caption"], "objects_after": after["caption"],
        "object_count_before": before["object_count"], "object_count_after": after["object_count"],
        "object_conf_before": before["object_mean_conf"], "object_conf_after": after["object_mean_conf"],
        "objects_change": change(before["object_count"], after["object_count"]),
        "labels_gained": ", ".join(sorted(labels_after - labels_before)),
        "labels_lost": ", ".join(sorted(labels_before - labels_after)),
        "ocr_ms_before": before["ocr_ms"], "ocr_ms_after": after["ocr_ms"],
        "yolo_ms_before": before["yolo_ms"], "yolo_ms_after": after["yolo_ms"],
    }, before, after


def summarize_vision(rows):
    """Summary of the enhancement comparison: how often enhancement helped OCR / objects."""
    def count(column, value):
        return sum(1 for r in rows if r[column] == value)
    enhanced_rows = [r for r in rows if r["enhancement"] != "none"]
    return [{
        "images": len(rows),
        "images_enhanced": len(enhanced_rows),
        "ocr_better": count("ocr_change", "better"),
        "ocr_same": count("ocr_change", "same"),
        "ocr_worse": count("ocr_change", "worse"),
        "objects_better": count("objects_change", "better"),
        "objects_same": count("objects_change", "same"),
        "objects_worse": count("objects_change", "worse"),
        "avg_ocr_words_before": _mean(r["ocr_words_before"] for r in rows),
        "avg_ocr_words_after": _mean(r["ocr_words_after"] for r in rows),
        "avg_objects_before": _mean(r["object_count_before"] for r in rows),
        "avg_objects_after": _mean(r["object_count_after"] for r in rows),
    }]


# ---------- Gemini answers ----------

class ImagePacer:
    """At most IMAGES_PER_MINUTE images per minute in the Gemini benchmarks, so the
    free-tier rate limit is not hit: wait() sleeps until the next image may start."""

    def __init__(self, total_images):
        per_minute = settings.IMAGES_PER_MINUTE
        self.interval = 60 / per_minute if per_minute else 0  # seconds between image starts
        self.next_start = 0.0
        if self.interval and total_images > 1:
            log.info("Gemini benchmark: %d images at %d per minute, about %.0f min",
                     total_images, per_minute, (total_images - 1) * self.interval / 60)

    def wait(self):
        """Call before each image: sleeps if the previous image started less than `interval` ago."""
        delay = self.next_start - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self.next_start = time.monotonic() + self.interval


def error_kind(text):
    """Short name for a Gemini error, for the Excel sheets (never contains the key itself)."""
    t = text.upper()
    if "429" in t or "RESOURCE_EXHAUSTED" in t:
        return "rate limited (429)"
    if "503" in t or "UNAVAILABLE" in t:
        return "overloaded (503)"
    if "API_KEY_INVALID" in t or "API KEY NOT VALID" in t or "PERMISSION_DENIED" in t:
        return "invalid key"
    if "404" in t or "NOT_FOUND" in t:
        return "model not found (404)"
    if "THINKING" in t:
        return "thinking not supported"
    if "TIMEOUT" in t or "TIMED OUT" in t or "DEADLINE" in t:
        return "timeout"
    return "other error"


def call_gemini(model, system_prompt, user_text, images):
    """One benchmark call to a Gemini model.
    Returns (answer, error, key number, latency_ms, attempts) where attempts = [(key number, result)]
    for every try, e.g. [(1, "rate limited (429)"), (2, "ok")] (used by the "API keys" sheet).
    - HTTP 429 (free-tier rate limit) → try again with the next API key, once per key.
    - Model refuses the "thinking" setting (e.g. gemini-3.8-flash) → try again without it.
    - HTTP 503 (model overloaded, "high demand") → wait a little and try once more."""
    keys = len(config.GEMINI_API_KEYS)
    if keys == 0:
        return None, "no Gemini API key configured (GEMINI_API_KEYS in .env)", None, None, []
    thinking = config.GEMINI_THINKING_LEVEL
    rate_limited, attempts, last_error, overload_retried = 0, [], "", False
    while rate_limited < keys:
        if settings.CALL_DELAY_SECONDS:
            time.sleep(settings.CALL_DELAY_SECONDS)  # be gentle with the free tier
        key = assistant.next_key_index()
        started = time.monotonic()
        try:
            answer = assistant.ask_gemini(system_prompt, user_text, images, model=model, key_index=key,
                                          thinking_level=thinking,
                                          timeout_seconds=settings.GEMINI_TIMEOUT_SECONDS)
            attempts.append((key + 1, "ok"))
            return answer, None, key + 1, int((time.monotonic() - started) * 1000), attempts
        except Exception as error:
            last_error = str(error)[:300]
            attempts.append((key + 1, error_kind(last_error)))
            if thinking and "thinking" in last_error.lower():
                log.info("%s does not accept thinking_level, retrying without it", model)
                thinking = None
            elif "429" in last_error or "RESOURCE_EXHAUSTED" in last_error:
                log.info("%s: key %d rate limited, trying the next key", model, key + 1)
                rate_limited += 1
            elif ("503" in last_error or "UNAVAILABLE" in last_error) and not overload_retried:
                log.info("%s is overloaded (503), retrying in %.0f s", model,
                         settings.OVERLOAD_RETRY_SECONDS)
                overload_retried = True
                time.sleep(settings.OVERLOAD_RETRY_SECONDS)
            else:
                return None, last_error, key + 1, None, attempts
    return None, f"rate limited on all {keys} key(s): {last_error}", None, None, attempts


def find_expected(answer, expected):
    """The first expected word found in the answer (case ignored), or None."""
    lowered = answer.casefold()
    return next((word for word in expected if word.casefold() in lowered), None)


def answer_row(image_name, version, model, frame, analysis, question, language, expected):
    """Ask one model about one image (same prompt + 'safe' filter as /ask). Returns one table row."""
    evidence = {"id": 1, "age_seconds": 0, "ocr_text": analysis["ocr_text"], "caption": analysis["caption"]}
    system_prompt, user_text = assistant.build_prompts(question, language, [evidence])
    image = assistant.encode_jpeg(frame, config.GEMINI_IMAGE_WIDTH)
    raw, error, key, latency_ms, attempts = call_gemini(model, system_prompt, user_text, [image])
    answer = assistant.remove_safe_claims(raw) if raw else ""
    row = {
        "image": image_name, "version": version, "model": model,
        "answer": answer, "latency_ms": latency_ms, "error": error or "",
        "said_not_sure": bool(answer) and NOT_SURE[language].rstrip(".") in answer,
        "safe_removed": bool(raw) and answer != raw.strip(),
        "api_key": key, "tries": len(attempts),
        # e.g. "key 1: rate limited (429) → key 2: ok" (key NUMBERS only, never the keys)
        "key_attempts": " → ".join(f"key {k}: {result}" for k, result in attempts),
        "_attempts": attempts,  # for summarize_keys(); removed before the result is returned
    }
    if expected:
        found = find_expected(answer, expected) if answer else None
        row["expected_found"] = found or ""
        row["correct"] = found is not None
    log.info("Benchmark %s on %s (%s): %s", model, image_name, version, error or answer)
    return row


def summarize_answers(rows, by=("model",)):
    """One summary row per model (or per model + version): speed, success, accuracy."""
    groups = {}
    for row in rows:
        groups.setdefault(tuple(row[k] for k in by), []).append(row)
    summary = []
    for key, group in groups.items():
        answered = [r for r in group if not r["error"]]
        latencies = [r["latency_ms"] for r in answered if r["latency_ms"] is not None]
        item = dict(zip(by, key))
        item.update({
            "calls": len(group),
            "answered": len(answered),
            "errors": len(group) - len(answered),
            "success_pct": _pct(len(answered), len(group)),
            "avg_latency_ms": int(statistics.mean(latencies)) if latencies else None,
            "median_latency_ms": int(statistics.median(latencies)) if latencies else None,
            "max_latency_ms": max(latencies) if latencies else None,
            "said_not_sure": sum(1 for r in answered if r["said_not_sure"]),
            "safe_removed": sum(1 for r in answered if r["safe_removed"]),
        })
        if "correct" in group[0]:
            item["correct"] = sum(1 for r in group if r["correct"])
            item["accuracy_pct"] = _pct(item["correct"], len(group))
        summary.append(item)
    return summary


def summarize_keys(rows):
    """Sheet "API keys": what happened on each Gemini key during the run (every try counts,
    also the ones retried on another key). Keys are shown by NUMBER only (order in .env)."""
    per_key = {}
    for row in rows:
        for key, result in row.get("_attempts", []):
            per_key.setdefault(key, []).append(result)
    latencies = {}
    for row in rows:
        if row.get("_attempts") and row["latency_ms"] is not None:
            latencies.setdefault(row["api_key"], []).append(row["latency_ms"])
    summary = []
    for key in sorted(per_key):
        results = per_key[key]
        summary.append({
            "api_key": f"key {key}",
            "tries": len(results),
            "ok": results.count("ok"),
            "rate_limited_429": results.count("rate limited (429)"),
            "overloaded_503": results.count("overloaded (503)"),
            "other_errors": sum(1 for r in results if r not in ("ok", "rate limited (429)", "overloaded (503)")),
            "success_pct": _pct(results.count("ok"), len(results)),
            "avg_latency_ms": int(statistics.mean(latencies[key])) if latencies.get(key) else None,
        })
    return summary


def _drop_private(rows):
    """Remove the helper column "_attempts" (a list, not Excel/JSON friendly) from answer rows."""
    for row in rows:
        row.pop("_attempts", None)
    return rows


# ---------- Pictures for the Excel file ----------

def picture(frame, objects=None):
    """JPEG thumbnail (PICTURE_WIDTH wide) for the Excel "Pictures" sheet, with the
    detected boxes and labels drawn on it. Faces were already blurred when the image was decoded."""
    scale = min(1.0, settings.PICTURE_WIDTH / frame.shape[1])
    image = cv2.resize(frame, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    for o in objects or []:
        x, y, w, h = (int(v * scale) for v in o["box"])
        color = (0, 0, 255) if o["label"] in config.ALERT_LABELS.values() else (0, 200, 0)  # alerts red
        cv2.rectangle(image, (x, y), (x + w, y + h), color, 2)
        cv2.putText(image, f'{o["label"]} {o["conf"]:.2f}', (x + 2, max(12, y - 4)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.4, color, 1, cv2.LINE_AA)
    return cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 80])[1].tobytes()


# ---------- API keys check ----------

def check_key(label, api_key, model):
    """One tiny text request with one key and one model. Returns one row of the "Keys" sheet."""
    started, thinking = time.monotonic(), config.GEMINI_THINKING_LEVEL
    for _ in range(2):  # 2nd try only if the model refuses the "thinking" setting
        try:
            answer = assistant.ask_gemini("Reply with one word.", "Say OK.", [], model=model,
                                          api_key=api_key, thinking_level=thinking,
                                          timeout_seconds=settings.GEMINI_TIMEOUT_SECONDS)
            return {"api_key": label, "model": model, "status": "ok", "working": True,
                    "latency_ms": int((time.monotonic() - started) * 1000),
                    "answer": (answer or "").strip()[:50], "error": ""}
        except Exception as error:
            message = str(error)[:300]
            if thinking and "thinking" in message.lower():
                thinking = None
                continue
            return {"api_key": label, "model": model, "status": error_kind(message), "working": False,
                    "latency_ms": int((time.monotonic() - started) * 1000), "answer": "", "error": message}


def run_keys(models):
    """Does every configured Gemini key work with each model? (One tiny request per key × model.)"""
    keys = [(f"key {i + 1}", k) for i, k in enumerate(config.GEMINI_API_KEYS)]
    if config.GEMINI_FALLBACK_API_KEY:
        keys.append(("fallback key", config.GEMINI_FALLBACK_API_KEY))
    rows = [check_key(label, key, model) for label, key in keys for model in models]
    summary = []
    for label, _key in keys:
        own = [r for r in rows if r["api_key"] == label]
        ok = [r for r in own if r["working"]]
        summary.append({"api_key": label, "models_tested": len(own), "models_working": len(ok),
                        "all_working": len(ok) == len(own),
                        "avg_latency_ms": int(statistics.mean(r["latency_ms"] for r in ok)) if ok else None,
                        "problems": ", ".join(sorted({r["status"] for r in own if not r["working"]}))})
    info = {"models": ", ".join(models), "keys_configured": len(keys),
            "note": "Keys are shown by number (order of GEMINI_API_KEYS in .env), never the key itself."}
    return _result("keys", info, {"Summary": summary, "Keys": rows})


# ---------- Object detection: compare YOLO models ----------

def model_description(model_name):
    """What kind of model this is (the "logic" columns of the Models sheet), from its file name."""
    size = {"n": "nano", "s": "small", "m": "medium", "l": "large", "x": "extra large"}
    if model_name.startswith("yoloe"):
        letter = model_name.split("-")[1][-1:]  # "yoloe-11s-seg.pt" → "s"
        return {"family": "YOLOE (2025)", "size": size.get(letter, "?"), "text_encoder": "MobileCLIP",
                "output": "boxes + masks (segmentation model; only boxes are used)",
                "how_it_works": "Class words → MobileCLIP vectors, folded into the detector head "
                                "(no text model needed at run time). Successor of YOLO-World."}
    if "world" in model_name:
        letter = model_name.split("-")[0][-1:]  # "yolov8s-worldv2.pt" → "s"
        return {"family": "YOLO-World" + (" v2" if "worldv2" in model_name else "") + " (2024)",
                "size": size.get(letter, "?"), "text_encoder": "CLIP ViT-B/32", "output": "boxes",
                "how_it_works": "Class words → CLIP vectors, compared with image regions "
                                "(open vocabulary: any word, not only the 80 COCO classes)."}
    return {"family": "other", "size": "?", "text_encoder": "?", "output": "?", "how_it_works": ""}


def load_yolo(model_name):
    """Load one model with our classes. Returns (model, load seconds, row of the Models sheet)."""
    started = time.monotonic()
    model = vision.get_yolo_model(model_name)
    load_s = round(time.monotonic() - started, 1)
    base = config.MODELS_DIR / model_name
    return model, load_s, {
        "model": model_name, **model_description(model_name),
        "parameters_millions": round(sum(p.numel() for p in model.model.parameters()) / 1e6, 1),
        "file_mb": round(base.stat().st_size / 1e6, 1) if base.exists() else None,
        "load_s": load_s,  # includes the one-time build of the class file on the first run
        "license": "AGPL-3.0 (free; commercial closed-source use needs an Ultralytics licence)",
    }


def label_check(objects, expected, evaluated):
    """Image-level check of one detection result against the expected labels.
    Only classes in `evaluated` (the ones listed somewhere in `expected`) are judged."""
    best = {}
    for o in objects:  # best confidence per label
        best[o["label"]] = max(best.get(o["label"], 0), o["conf"])
    detected = set(best) & evaluated
    return {"best": best, "correct": expected & detected, "missed": expected - detected,
            "wrong": detected - expected}


def alert_check(objects, expected):
    """Would each alert ("Stairs ahead." / "Door ahead.") fire, and should it have?
    Returns {alert type: "correct" / "false alarm" / "missed" / None (nothing either way)}."""
    results = {}
    for alert, label in config.ALERT_LABELS.items():
        fired = any(o["label"] == label and o["conf"] >= alerts.alert_min_conf(label) for o in objects)
        should = expected is not None and label in expected
        results[alert] = ("correct" if fired and should else "false alarm" if fired
                          else "missed" if should else None)
    return results


def detection_row(name, model_name, objects, ms, expected, evaluated):
    """One row of the Detections sheet: one model on one image."""
    row = {"image": name, "model": model_name, "detect_ms": ms,
           "detected": ", ".join(f'{o["label"]} {o["conf"]:.2f}' for o in objects)}
    if expected is not None:
        check = label_check(objects, expected, evaluated)
        row.update({"expected": ", ".join(sorted(expected)), "correct": ", ".join(sorted(check["correct"])),
                    "missed": ", ".join(sorted(check["missed"])), "wrong": ", ".join(sorted(check["wrong"])),
                    "all_right": not check["missed"] and not check["wrong"]})
    alerts = alert_check(objects, expected)
    row.update({f"alert_{a}": r or "" for a, r in alerts.items()})
    return row


def summarize_models(runs, model_rows, evaluated):
    """Sheets "Summary" (one row per model) and "Per class" (one row per model × class)."""
    summary, per_class = [], []
    for info in model_rows:
        model_name = info["model"]
        own = [r for r in runs if r["model"] == model_name]
        labelled = [r for r in own if r["expected"] is not None]
        checks = [label_check(r["objects"], r["expected"], evaluated) for r in labelled]
        tp, fp, fn = (sum(len(c[k]) for c in checks) for k in ("correct", "wrong", "missed"))
        precision, recall = _ratio(tp, tp + fp), _ratio(tp, tp + fn)
        alerts = [a for r in own for a in alert_check(r["objects"], r["expected"]).values() if a]
        times = [r["ms"] for r in own]
        summary.append({
            "model": model_name, "family": info["family"], "size": info["size"],
            "parameters_millions": info["parameters_millions"],
            "avg_detect_ms": int(statistics.mean(times)) if times else None,
            "median_detect_ms": int(statistics.median(times)) if times else None,
            "frames_per_second": round(1000 / statistics.mean(times), 1) if times else None,
            "labelled_images": len(labelled),
            "correct_labels": tp, "wrong_labels": fp, "missed_labels": fn,
            "precision": precision, "recall": recall,
            "f1": round(2 * precision * recall / (precision + recall), 3) if precision and recall else None,
            "images_all_right": sum(1 for c in checks if not c["missed"] and not c["wrong"]),
            "alerts_correct": alerts.count("correct"), "alerts_false": alerts.count("false alarm"),
            "alerts_missed": alerts.count("missed"),
        })
        for label in sorted(evaluated):
            hits = [c for c in checks if label in c["correct"]]
            found, wrong = len(hits), sum(1 for c in checks if label in c["wrong"])
            missed = sum(1 for c in checks if label in c["missed"])
            per_class.append({
                "model": model_name, "class": label, "images_with_class": found + missed,
                "found": found, "missed": missed, "wrong": wrong,
                "precision": _ratio(found, found + wrong), "recall": _ratio(found, found + missed),
                "avg_conf_when_found": _mean((c["best"][label] for c in hits), 3),
            })
    return summary, per_class


def run_objects(images, expected, models, use_enhancement):
    """Compare object detectors (YOLOE-11s = live model, YOLO-World s/m...) on the same images.
    expected: {image name: [labels]}; images not in it are shown but not judged."""
    errors = [_error_row(i) for i in images if i["error"]]
    frames = [(i["name"], enhanced_version(i["frame"], "auto")[0] if use_enhancement else i["frame"])
              for i in images if not i["error"]]
    unknown = sorted({l for labels in expected.values() for l in labels} - set(config.YOLO_CLASSES))
    errors += [{"image": "", "error": f'"{l}" is not in YOLO_CLASSES (config.py): ignored'} for l in unknown]
    evaluated = {l for labels in expected.values() for l in labels} & set(config.YOLO_CLASSES)
    model_rows, runs, rows = [], [], []
    pictures = {name: {"image": name} for name, _ in frames}
    for model_name in models:
        try:
            _model, _load_s, info = load_yolo(model_name)
        except Exception as error:
            errors.append({"image": "", "model": model_name, "error": f"could not load: {error}"[:300]})
            continue
        model_rows.append(info)
        if frames:
            vision.detect_objects(frames[0][1], model_name)  # warm-up: the first run is always slow
        for name, frame in frames:
            started = time.monotonic()
            objects = vision.detect_objects(frame, model_name)
            ms = int((time.monotonic() - started) * 1000)
            labels = set(expected[name]) & evaluated if name in expected else None
            runs.append({"model": model_name, "objects": objects, "expected": labels, "ms": ms})
            rows.append(detection_row(name, model_name, objects, ms, labels, evaluated))
            pictures[name][model_name] = picture(frame, objects)
    summary, per_class = summarize_models(runs, model_rows, evaluated)
    info = {"models": ", ".join(models), "enhancement": "auto" if use_enhancement else "off",
            "classes_judged": ", ".join(sorted(evaluated)) or "none (no expected labels given)",
            "min_conf": config.YOLO_MIN_CONF, "alert_min_conf": config.ALERT_MIN_CONF,
            "class_min_conf": ", ".join(f"{k} {v}" for k, v in config.YOLO_CLASS_MIN_CONF.items()) or "none",
            "alert_class_min_conf": ", ".join(f"{k} {v}" for k, v in config.ALERT_CLASS_MIN_CONF.items())
                                    or "none",
            "class_aliases": "; ".join(f"{k} = {', '.join(v)}" for k, v in config.YOLO_CLASS_ALIASES.items())
                             or "none",
            "note": "Image-level check: is each expected label detected (conf >= its min_conf)? "
                    "Only classes listed in `expected` are judged; list them on EVERY image that "
                    "shows them. detect_ms = one frame on this computer's CPU (after a warm-up)."}
    return _result("objects", info,
                   {"Summary": summary, "Per class": per_class, "Detections": rows,
                    "Models": model_rows, "Errors": errors},
                   pictures=_pictures(["image"] + [m["model"] for m in model_rows], pictures.values()))


# ---------- The benchmarks ----------

def run_enhancement(images, language, mode):
    """OCR + objects before vs after enhancement, for every image."""
    rows, errors, pictures = [], [], []
    for image in images:
        if image["error"]:
            errors.append(_error_row(image))
            continue
        enhanced, steps = enhanced_version(image["frame"], mode)
        row, before, after = vision_row(image, image["frame"], enhanced, steps, language)
        rows.append(row)
        pictures.append({"image": image["name"], "original": picture(image["frame"], before["objects"]),
                         "enhanced": picture(enhanced, after["objects"])})
    return _result("enhancement", {"language": language, "mode": mode},
                   {"Summary": summarize_vision(rows), "Vision": rows, "Errors": errors},
                   pictures=_pictures(["image", "original", "enhanced"], pictures))


def run_models(images, question, language, models, expected, use_enhancement):
    """Every model answers the same question about every image."""
    rows, errors, pictures = [], [], []
    pacer = ImagePacer(sum(1 for i in images if not i["error"]))
    for image in images:
        if image["error"]:
            errors.append(_error_row(image))
            continue
        pacer.wait()  # at most IMAGES_PER_MINUTE images per minute (free tier)
        frame, steps = (enhanced_version(image["frame"], "auto") if use_enhancement
                        else (image["frame"], []))
        version = "enhanced" if steps else "original"
        analysis = analyze(frame, language)  # OCR + objects once, shared by all models
        pictures.append({"image": image["name"], "sent to the models": picture(frame, analysis["objects"])})
        for model in models:
            rows.append(answer_row(image["name"], version, model, frame, analysis, question,
                                   language, expected))
    info = {"question": question, "language": language, "models": ", ".join(models),
            "expected": ", ".join(expected), "enhancement": "auto" if use_enhancement else "off",
            "api_keys_configured": len(config.GEMINI_API_KEYS),
            "images_per_minute": settings.IMAGES_PER_MINUTE or "no limit"}
    keys = summarize_keys(rows)
    return _result("models", info,
                   {"Summary": summarize_answers(rows), "API keys": keys,
                    "Answers": _drop_private(rows), "Errors": errors},
                   pictures=_pictures(["image", "sent to the models"], pictures))


def run_full(images, question, language, models, expected, mode):
    """Every model on the original AND the enhanced image, plus the vision comparison."""
    vision_rows, answers, comparison, errors, pictures = [], [], [], [], []
    pacer = ImagePacer(sum(1 for i in images if not i["error"]))
    for image in images:
        if image["error"]:
            errors.append(_error_row(image))
            continue
        pacer.wait()  # at most IMAGES_PER_MINUTE images per minute (free tier)
        enhanced, steps = enhanced_version(image["frame"], mode)
        row, before, after = vision_row(image, image["frame"], enhanced, steps, language)
        vision_rows.append(row)
        pictures.append({"image": image["name"], "original": picture(image["frame"], before["objects"]),
                         "enhanced": picture(enhanced, after["objects"])})
        for model in models:
            a = answer_row(image["name"], "original", model, image["frame"], before, question,
                           language, expected)
            # Not enhanced: the "enhanced" answer would be the same picture, don't spend a call
            # (and don't count its key attempts twice in the "API keys" sheet).
            b = (answer_row(image["name"], "enhanced", model, enhanced, after, question, language,
                            expected) if steps else {**a, "version": "enhanced", "_attempts": []})
            answers += [a, b]
            comparison.append(_compare_answers(image["name"], model, row["enhancement"], a, b))
    info = {"question": question, "language": language, "models": ", ".join(models),
            "expected": ", ".join(expected), "mode": mode,
            "api_keys_configured": len(config.GEMINI_API_KEYS),
            "images_per_minute": settings.IMAGES_PER_MINUTE or "no limit"}
    keys = summarize_keys(answers)
    return _result("full", info, {
        "Summary": summarize_answers(answers, by=("model", "version")),
        "Vision summary": summarize_vision(vision_rows),
        "API keys": keys,
        "Before vs after": comparison,
        "Vision": vision_rows,
        "Answers": _drop_private(answers),
        "Errors": errors,
    }, pictures=_pictures(["image", "original", "enhanced"], pictures))


def run_retrieval(images, questions, language):
    """For each question: which image does the embedding search rank first? Is it the expected one?
    Images are analyzed like stored frames (pipeline enhancement, then OCR + objects)."""
    names, vectors, image_rows, errors = [], [], [], []
    for image in images:
        if image["error"]:
            errors.append(_error_row(image))
            continue
        frame, _steps = enhanced_version(image["frame"], "auto")
        analysis = analyze(frame, language)
        text = embeddings.build_frame_text(analysis["ocr_text"], analysis["caption"])
        names.append(image["name"])
        vectors.append(embeddings.embed_text(text))  # None: nothing read or seen → never found
        image_rows.append({"image": image["name"], "embedded_text": text or "(nothing read or seen)"})

    rows = []
    for item in questions:
        query = embeddings.embed_text(item["question"])
        # Vectors are normalized, so the dot product IS the cosine similarity used by pgvector.
        sims = {n: (round(float(np.dot(query, v)), 3) if v is not None else None)
                for n, v in zip(names, vectors)}
        ranked = sorted((s, n) for n, s in sims.items() if s is not None)[::-1]
        top_sim, top_name = ranked[0] if ranked else (None, "")
        expected = item.get("expected") or ""
        rank = next((i + 1 for i, (_s, n) in enumerate(ranked) if n == expected), None)
        row = {
            "question": item["question"],
            "route": assistant.route_question(item["question"], language),
            "expected": expected,
            "top1": top_name,
            "top1_similarity": top_sim,
            "expected_similarity": sims.get(expected),
            "expected_rank": rank,
            "correct": bool(expected) and top_name == expected,
            "above_min_similarity": top_sim is not None and top_sim >= config.MIN_SIMILARITY,
        }
        row.update({f"sim: {n}": s for n, s in sims.items()})
        rows.append(row)

    with_expected = [r for r in rows if r["expected"]]
    right = [r["expected_similarity"] for r in with_expected if r["expected_similarity"] is not None]
    wrong = [s for r in with_expected for n, s in _sim_columns(r) if n != r["expected"] and s is not None]
    summary = [{
        "questions": len(rows),
        "images": len(names),
        "top1_correct": sum(1 for r in with_expected if r["correct"]),
        "top1_accuracy_pct": _pct(sum(1 for r in with_expected if r["correct"]), len(with_expected)),
        "would_say_not_sure": sum(1 for r in rows if not r["above_min_similarity"]),
        "min_similarity": config.MIN_SIMILARITY,
        "avg_similarity_expected_image": _mean(right, 3),
        "avg_similarity_other_images": _mean(wrong, 3),
    }]
    info = {"language": language, "note": "Embedding search only (route 'past'). The 'text' route "
            "first tries an OCR keyword match, which this test does not include."}
    return _result("retrieval", info, {"Summary": summary, "Questions": rows,
                                       "Images": image_rows, "Errors": errors})


OCR_VARIANTS = [("easyocr", "frame"), ("rapidocr", "frame"), ("easyocr", "crops"), ("rapidocr", "crops")]


def ocr_variant(frame, boxes, language, engine, area):
    """One OCR variant on one frame: engine (easyocr/rapidocr) × area (whole frame / sign crops).
    Returns {"text", "conf", "ms", "error"}."""
    started = time.monotonic()
    try:
        if area == "crops":
            text, conf = vision.run_ocr_on_crops(frame, boxes, language, engine) if boxes else ("", None)
        else:
            text, conf = vision.run_ocr(frame, language, engine)
    except ImportError:
        return {"text": "", "conf": None, "ms": None, "error": "rapidocr_onnxruntime is not installed"}
    return {"text": text, "conf": conf, "ms": int((time.monotonic() - started) * 1000), "error": ""}


def ocr_row(image, frame, language, expected):
    """One row of the OCR comparison: every variant on the same image."""
    objects = vision.detect_objects(frame)
    boxes = vision.sign_boxes(objects)
    row = {"image": image["name"], "sign_boxes": len(boxes), "objects": vision.build_caption(objects)}
    for engine, area in OCR_VARIANTS:
        result = ocr_variant(frame, boxes, language, engine, area)
        prefix = f"{engine}_{area}"
        row[f"{prefix}_text"] = result["error"] or result["text"]
        row[f"{prefix}_words"] = len(result["text"].split())
        row[f"{prefix}_conf"] = result["conf"]
        row[f"{prefix}_ms"] = result["ms"]
        if expected:
            row[f"{prefix}_found"] = bool(result["text"]) and find_expected(result["text"], expected) is not None
    return row


def summarize_ocr(rows, expected):
    """One summary row per OCR variant: speed, how often it read something, words, accuracy."""
    summary = []
    for engine, area in OCR_VARIANTS:
        prefix = f"{engine}_{area}"
        timed = [r for r in rows if r[f"{prefix}_ms"] is not None
                 and (area == "frame" or r["sign_boxes"])]  # crops: only images with a sign box
        avg_ms = _mean((r[f"{prefix}_ms"] for r in timed), 0)
        item = {
            "engine": engine, "area": area, "images": len(timed),
            "images_with_text": sum(1 for r in timed if r[f"{prefix}_words"]),
            "avg_words": _mean(r[f"{prefix}_words"] for r in timed),
            "avg_conf": _mean((r[f"{prefix}_conf"] for r in timed if r[f"{prefix}_conf"]), 3),
            "avg_ms": avg_ms,
            # how many frames per minute this variant could read, one after the other
            "frames_per_minute": round(60000 / avg_ms, 1) if avg_ms else None,
        }
        if expected:
            item["expected_found"] = sum(1 for r in timed if r[f"{prefix}_found"])
            item["accuracy_pct"] = _pct(item["expected_found"], len(timed))
        summary.append(item)
    return summary


def run_ocr_engines(images, language, expected, use_enhancement):
    """EasyOCR vs RapidOCR (ONNX), on the whole frame vs only the YOLO sign crops."""
    rows, errors = [], []
    for image in images:
        if image["error"]:
            errors.append(_error_row(image))
            continue
        frame = enhanced_version(image["frame"], "auto")[0] if use_enhancement else image["frame"]
        rows.append(ocr_row(image, frame, language, expected))
    info = {"language": language, "expected": ", ".join(expected),
            "enhancement": "auto" if use_enhancement else "off",
            "note": "RapidOCR is only used for the Latin reader (en/fr); for Arabic both engines "
                    "are EasyOCR. Crops = only images where YOLO saw a sign/door box."}
    return _result("ocr", info, {"Summary": summarize_ocr(rows, expected), "OCR": rows,
                                 "Errors": errors})


def run_frame_selection(images):
    """Would the ingest pipeline keep each image? Images are checked in upload order, like a
    stream: the 'same scene' check compares with the last KEPT image."""
    rows, errors, last_hash = [], [], None
    for image in images:
        if image["error"]:
            errors.append(_error_row(image))
            continue
        frame = image["frame"]
        checked = check_and_enhance(frame)  # exactly the ingest decision
        height, width = frame.shape[:2]
        row = {
            "image": image["name"], "size": f"{width}x{height}",
            "brightness": round(checked["brightness"], 1),
            "dark": enhance.is_dark(checked["brightness"]),
            "sharpness": round(checked["sharpness"], 1),
            "slightly_blurry": enhance.is_slightly_blurry(checked["sharpness"]),
            "enhancement": " + ".join(checked["steps"]) or "none",
            "hash_distance": None, "faces": 0,
        }
        reason = checked["drop_reason"]
        if not reason:
            frame_hash = compute_phash(checked["frame"])
            if last_hash is not None:
                row["hash_distance"] = int(frame_hash - last_hash)  # number of different bits
                if row["hash_distance"] < config.HASH_MIN:
                    reason = f"same scene (hash distance {row['hash_distance']} < {config.HASH_MIN})"
        if not reason:
            try:  # ingest blurs faces at this point (only kept frames)
                row["faces"] = privacy.blur_faces(checked["frame"].copy())
            except Exception:
                reason = "face blurring failed"
        if not reason:
            last_hash = frame_hash  # the next image is compared with this one
        row["decision"] = "dropped" if reason else "kept"
        row["reason"] = reason or ""
        rows.append(row)
    summary = [{
        "images": len(rows),
        "kept": sum(1 for r in rows if r["decision"] == "kept"),
        "dropped_blurry": sum(1 for r in rows if r["reason"].startswith("blurry")),
        "dropped_same_scene": sum(1 for r in rows if r["reason"].startswith("same scene")),
        "enhanced": sum(1 for r in rows if r["enhancement"] != "none"),
        "sharpness_min": config.SHARPNESS_MIN, "hash_min": config.HASH_MIN,
        "dark_max": config.DARK_MAX, "slightly_blurry_max": config.SLIGHTLY_BLURRY_MAX,
    }]
    return _result("frame-selection", {}, {"Summary": summary, "Frames": rows, "Errors": errors})


# ---------- Small helpers ----------

def _compare_answers(image_name, model, enhancement, a, b):
    """One row: the same model's answer on the original vs the enhanced image."""
    row = {"image": image_name, "model": model, "enhancement": enhancement,
           "answer_original": a["answer"] or a["error"], "answer_enhanced": b["answer"] or b["error"],
           "same_answer": a["answer"] == b["answer"],
           "latency_ms_original": a["latency_ms"], "latency_ms_enhanced": b["latency_ms"]}
    if "correct" in a:
        row["correct_original"], row["correct_enhanced"] = a["correct"], b["correct"]
        row["result"] = change(int(a["correct"]), int(b["correct"]))
    return row


def _sim_columns(row):
    """(image name, similarity) pairs from the 'sim: <image>' columns of a retrieval row."""
    return [(k[5:], v) for k, v in row.items() if k.startswith("sim: ")]


def _error_row(image):
    return {"image": image["name"], "error": image["error"]}


def _mean(values, digits=1):
    values = list(values)
    return round(statistics.mean(values), digits) if values else None


def _pct(part, total):
    return round(100 * part / total, 1) if total else None


def _ratio(part, total):
    """part / total with 3 decimals, None if total is 0 (e.g. precision with no detections)."""
    return round(part / total, 3) if total else None


def _pictures(columns, rows):
    """The "Pictures" sheet: column names + rows of {column: name or JPEG bytes}."""
    rows = list(rows)
    return {"columns": columns, "rows": rows} if rows else None


def _result(kind, info, tables, pictures=None):
    """The common result shape. Empty tables (e.g. no errors) are left out.
    pictures (JPEG thumbnails) only go into the Excel file, not into the JSON answer."""
    info = {"benchmark": kind, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **info}
    result = {"info": info, "tables": {name: rows for name, rows in tables.items() if rows}}
    if pictures:
        result["pictures"] = pictures
    return result
