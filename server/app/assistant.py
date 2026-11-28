"""The assistant ("Ask" → "Answer").

  question + language
    → 1. ROUTE    which kind of question? ("now", "move", "text" or "past")
    → 2. RETRIEVE the stored frames that can answer it (or decide "I'm not sure")
    → 3. GENERATE a short answer from those frames only (Gemini)
    → 4. CHECK    remove any "safe" claim (in code, not only in the prompt)
    → 5. LOG      save it in qa_log
"""
import logging
import re
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import cv2
import httpx
import numpy as np

from app import config, db, embeddings, storage, vision
from app.ingest import capture_live_frame, resize_to_max_width
from app.languages import (LANGUAGE_NAMES, MOVE_PHRASES, NOT_SURE, ROUTE_EXAMPLES, ROUTE_KEYWORDS,
                           SAFE_PATTERNS, STOPWORDS, normalize_language, not_sure)

log = logging.getLogger("assistant")

last_model_used = "none"  # shown by GET /status
_route_vectors = None  # route -> embeddings of its example questions (computed once)
_route_lock = threading.Lock()
_gemini_clients = {}  # key index -> Gemini client (one per API key)
_key_lock = threading.Lock()
_next_key = 0  # round-robin position in config.GEMINI_API_KEYS
_gemini_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="gemini")  # parallel copies

SYSTEM_PROMPT = """You help a blind or visually impaired person.
Answer ONLY from the provided images, OCR text and detected objects. Do not guess.
Maximum 2 short sentences. Reply in {language_name}.
Never say that anything is safe, and never judge whether something is safe or dangerous.
If the evidence is unclear or missing, reply exactly: "{not_sure}"
Left, center and right tell where an object was in the camera picture when that frame was taken.
For a frame seen earlier, say how long ago it was seen and what was next to it. The user has moved
since then: never say where it is now from where they stand (no "on your left now", no "behind you").
Do not identify or describe who a person is (no names, no faces, no identity)."""

# Route "move" ("Can I go forward?"): the model checks the walking path in the live picture.
# It never says "yes, go": either a warning (what + how far) or "no obstacle seen, go slowly".
MOVE_SYSTEM_PROMPT = """You help a blind or visually impaired person who asks if they can move forward.
Look ONLY at the provided image and detected objects: the path straight in front of the camera.
Reply in {language_name}, in 1 or 2 short sentences.
- If something is in the way (furniture such as a table or chair, a wall, stairs going up or down,
  a step, a closed door, a person, a bag, a pole...), start with "{careful}", say what it is and
  roughly how far: very close (about one step), a few steps away, or further ahead.
- If there is a door in the path, say whether it looks open or closed.
- If you see nothing in the way, reply exactly: "{no_obstacle}"
Never say that the way is safe, free of danger or risk-free, and never just say "yes, go".
If the question is about crossing a street or traffic, or the image is too dark, blurry or does
not show the path ahead, reply exactly: "{not_sure}"
Do not identify or describe who a person is (no names, no faces, no identity)."""


# ---------- 1. Route ----------

def _is_arabic(text):
    """True if the text contains Arabic letters (Unicode block U+0600-U+06FF)."""
    return any("؀" <= ch <= "ۿ" for ch in text)


def _contains_keyword(question, keyword):
    """Whole-word match for English/French (so "now" doesn't match "know").
    Plain match for Arabic, where small words are glued to the next word (e.g. "و" = "and")."""
    if _is_arabic(keyword):
        return keyword in question
    return re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)", question) is not None


def has_keyword(question, route, language):
    """True if the question contains a keyword of this route (user's language + English)."""
    q = question.lower()
    words = ROUTE_KEYWORDS[route][language] + ROUTE_KEYWORDS[route]["en"]
    return any(_contains_keyword(q, w) for w in words)


def has_past_cue(question, language):
    """True if the question talks about the past ("passed", "earlier", "did I", "ago"...).
    Only such questions may search older frames; everything else looks at the camera."""
    return has_keyword(question, "past", language)


def route_by_keywords(question, language):
    """Fallback routing: the first route whose keyword is in the question, else "now".
    Order: text (a sign, now or earlier), past (needs a past cue), move, else "now"."""
    for route in ("text", "past", "move"):
        if has_keyword(question, route, language):
            return route
    return "now"  # no cue about the past: the user is asking about what is in front of them


def route_example_vectors():
    """Embeddings of the example questions of each route (languages.ROUTE_EXAMPLES), computed once."""
    global _route_vectors
    with _route_lock:
        if _route_vectors is None:
            _route_vectors = {route: embeddings.embed_texts(examples)
                              for route, examples in ROUTE_EXAMPLES.items()}
        return _route_vectors


def route_scores(question_vec):
    """For each route, the similarity of the question to its CLOSEST example. Best route first."""
    # Vectors are normalized, so a dot product is the cosine similarity.
    scores = [(float(np.max(vectors @ question_vec)), route)
              for route, vectors in route_example_vectors().items()]
    return sorted(scores, reverse=True)


def route_by_embedding(question_vec):
    """The route whose examples are closest in meaning, or None if it is not clear enough
    (best similarity < ROUTE_MIN_SIMILARITY, or too close to the second route)."""
    if question_vec is None:
        return None
    (best, route), (second, _) = route_scores(question_vec)[:2]
    if best < config.ROUTE_MIN_SIMILARITY or best - second < config.ROUTE_MIN_MARGIN:
        return None
    return route


def route_question(question, language, question_vec=None):
    """Decide what kind of question this is: "text" (a sign), "now" (in front of me),
    "move" (can I go forward?) or "past".
    Embedding similarity to example questions first; keywords when that is unclear.
    "past" is only allowed when the question has a past cue; otherwise it becomes "now"."""
    if question_vec is None:
        question_vec = embeddings.embed_text(question)
    route = route_by_embedding(question_vec)
    if route == "past" and not has_past_cue(question, language):
        log.info("Route now (meaning said past, but no past cue in the question)")
        return "now"
    if route:
        log.info("Route %s (by meaning)", route)
        return route
    route = route_by_keywords(question, language)
    log.info("Route %s (by keywords: meaning unclear)", route)
    return route


def keywords_for_ocr(question, language):
    """Meaningful words of the question, to look for inside OCR text (e.g. "pharmacy", "exit")."""
    words = re.findall(r"[\w'-]+", question.lower())
    stop = STOPWORDS[language] | STOPWORDS["en"]
    min_len = 3 if language == "ar" else 4
    keywords = [w for w in words if len(w) >= min_len and w not in stop]
    # Arabic glues the article "ال" (the) to the word: the question says "الصيدلية", the sign
    # often just "صيدلية". Search both forms (measured: 0.23 with the article, 0.56 without).
    keywords += [w[2:] for w in keywords if _is_arabic(w) and w.startswith("ال") and len(w) - 2 >= min_len]
    return keywords


# ---------- 2. Retrieve ----------
# Each function returns (frames, confidence, reason). reason is None when the evidence is good
# enough to answer, or a key of NOT_SURE_REASONS when we must say "I'm not sure".

def detect_objects_now(frame):
    """Run YOLO on the "now" frame right away (~0.15 s), before the model call, so the model
    gets the objects as evidence (the vision lanes may not have reached this frame yet).
    Fills frame["objects"] / frame["caption"]. Returns the objects ([] if none or on error)."""
    try:
        image = storage.load_image(frame["image_path"])  # may raise if MinIO is down
        if image is None:
            return []
        objects = vision.detect_objects(image)
    except Exception:
        log.exception("Could not load or run YOLO on the 'now' frame %d", frame["id"])
        return []
    frame["objects"], frame["caption"] = objects, vision.build_caption(objects)
    return objects


def fresh_live_frame():
    """The current LIVE picture (stored right now, so it is a normal frame with an id).
    If the stream gives none, the newest stored frame, and only if it is fresh. Else None."""
    frame = capture_live_frame()
    if frame is not None:
        frame["ocr_pending"] = True  # stored a moment ago: OCR has not run on it yet
    else:
        frame = db.newest_frame()
    if frame is None or frame["age_seconds"] > config.NOW_MAX_AGE_SECONDS:
        return None
    return frame


def retrieve_now(require_objects=config.NOW_REQUIRE_OBJECTS):
    """The live picture (fresh_live_frame). YOLO runs on it now if it has no objects yet;
    nothing detected = weaker evidence.
    require_objects=False for "move": an empty corridor is a real answer, not missing evidence."""
    frame = fresh_live_frame()
    if frame is None:
        return [], 0.1, "no_recent"
    objects = frame["objects"] or detect_objects_now(frame)
    if objects:
        return [frame], 0.8, None
    if require_objects:
        return [frame], 0.1, "nothing_detected"
    return [frame], config.NOW_NO_OBJECTS_CONFIDENCE, None  # the model may still read the image


def retrieve_past(question_vec):
    """Recent frames closest in meaning to the question."""
    frames = db.search_similar(question_vec, config.SEARCH_WINDOW_SECONDS, config.TOP_K_FRAMES)
    if not frames:
        return [], 0.0, "no_match"
    best = frames[0]["similarity"]
    if best < config.MIN_SIMILARITY:
        return frames, best, "no_match"
    return frames, best, None


def add_live_frame(stored, live, past_question):
    """Put the live frame together with the stored frames (without a duplicate).
    "What does THIS sign say?" → live frame first (it is the sign in front of you).
    "What did that sign say?" (past cue) → stored frames first, live frame last."""
    if live is None:
        return stored
    stored = [f for f in stored if f["id"] != live["id"]]
    return stored + [live] if past_question else [live] + stored


def retrieve_text(question, language, question_vec):
    """Signs/text: the LIVE picture (the model reads the sign in front of you, OCR has not run
    on it yet) + recent frames WITH text, ranked by the hybrid score (trigram match of the
    question's keywords in the OCR text + embedding similarity, see db.search_text_hybrid).
    A trigram match (even with an OCR typo) gives a higher confidence than meaning alone."""
    words = keywords_for_ocr(question, language)
    # Also frames where YOLO saw a sign but OCR read nothing (pictogram exit sign, far away)
    stored = db.search_text_hybrid(words, question_vec, config.SEARCH_WINDOW_SECONDS,
                                   config.TOP_K_FRAMES, config.HYBRID_TEXT_WEIGHT,
                                   sign_labels=config.OCR_CROP_LABELS)
    frames = add_live_frame(stored, fresh_live_frame(), has_past_cue(question, language))
    if not frames:
        return [], 0.0, "no_text"
    if stored and max(f["text_score"] for f in stored) >= config.TRGM_MIN_SIMILARITY:
        return frames, 0.85, None  # a keyword of the question is written on a recent sign
    return frames, 0.6, None  # meaning match only, or only the live picture to read


def retrieve(route, question, language, question_vec):
    """Call the retrieval function that matches the route."""
    if route == "now":
        return retrieve_now()
    if route == "move":
        return retrieve_now(require_objects=False)
    if route == "text":
        return retrieve_text(question, language, question_vec)
    return retrieve_past(question_vec)


# ---------- 3. Generate ----------

def describe_frames(frames):
    """Text evidence for the model: when each frame was seen, its OCR text and objects.
    Only the first MAX_IMAGES_PER_QUESTION frames are sent as images; the others as text only."""
    lines = []
    for i, f in enumerate(frames):
        attached = i < config.MAX_IMAGES_PER_QUESTION and not f.get("image_missing")
        has_image = "image attached" if attached else "text only, no image"
        start = f'Frame {f["id"]} ({has_image}, seen {f["age_seconds"]:.0f} seconds ago): '
        # A live frame was stored a moment ago: OCR has not run yet, so an empty ocr_text does
        # NOT mean "no text". Let the model read the image itself. (YOLO did run: see retrieve_now.)
        if f.get("ocr_pending"):
            text = "not read yet (read it from the image if needed)"
        else:
            text = f'"{f["ocr_text"]}"' if f["ocr_text"] else "none"
        # With left/center/right, so the model can say where something was in that picture.
        objects = (vision.build_caption_with_positions(f["objects"]) if f.get("objects")
                   else f["caption"] or "none")
        lines.append(start + f"text read: {text}; objects detected: {objects}.")
    return "\n".join(lines)


def encode_jpeg(image, max_width):
    """Image (OpenCV array) → JPEG bytes, at most `max_width` pixels wide.
    Smaller uploads = faster answers, and fewer requests lost on a weak connection."""
    image = resize_to_max_width(image, max_width)
    return cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, config.MODEL_JPEG_QUALITY])[1].tobytes()


def load_jpeg(image_path, max_width):
    """Read a stored frame as JPEG bytes, made at most `max_width` pixels wide.
    Returns None if the image is gone or storage (MinIO) is down: the caller then sends
    that frame as text only, instead of failing the whole question."""
    try:
        image = storage.load_image(image_path)
    except Exception as error:
        log.warning("Could not load image %s (%s): sending it as text only", image_path, error)
        return None
    return encode_jpeg(image, max_width) if image is not None else None


def load_images(frames):
    """JPEGs of the first MAX_IMAGES_PER_QUESTION frames (most relevant first).
    A frame whose image cannot be loaded is marked image_missing (describe_frames then says
    "text only") and skipped."""
    images = []
    for f in frames[:config.MAX_IMAGES_PER_QUESTION]:
        jpeg = load_jpeg(f["image_path"], config.GEMINI_IMAGE_WIDTH)
        if jpeg is None:
            f["image_missing"] = True
        else:
            images.append(jpeg)
    return images


def next_key_index():
    """Round-robin over the API keys: each request uses the next key, so the free-tier
    rate limit of one key is reached later (and a resend copy goes out with another key)."""
    global _next_key
    with _key_lock:
        index = _next_key % max(1, len(config.GEMINI_API_KEYS))
        _next_key += 1
        return index


def get_gemini_client(key_index=0, timeout_seconds=None, api_key=None):
    """Create one Gemini client per (API key, timeout) the first time, then reuse it.
    The key is `api_key` if given (the fallback key), else GEMINI_API_KEYS[key_index].
    - max_keepalive_connections=0: a NEW connection for every request. Reused connections
      were silently dropped by the network and the request never got an answer.
    - no automatic SDK retries: the caller decides when to send again."""
    timeout_seconds = timeout_seconds or config.GEMINI_REQUEST_TIMEOUT_SECONDS
    api_key = api_key or config.GEMINI_API_KEYS[key_index]
    cache_key = (api_key, timeout_seconds)
    with _key_lock:
        if cache_key not in _gemini_clients:
            from google import genai
            from google.genai import types
            _gemini_clients[cache_key] = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(
                    timeout=int(timeout_seconds * 1000),
                    retry_options=types.HttpRetryOptions(attempts=1),
                    client_args={"limits": httpx.Limits(max_keepalive_connections=0)},
                ),
            )
        return _gemini_clients[cache_key]


def ask_gemini(system_prompt, user_text, images, model=None, key_index=None,
               thinking_level=config.GEMINI_THINKING_LEVEL, timeout_seconds=None, api_key=None):
    """Send the images + evidence to Gemini and return its answer text.
    model/key/thinking/timeout default to the /ask settings; the benchmark and the
    fallback change them (api_key = a specific key instead of the round-robin ones)."""
    from google.genai import types
    if key_index is None and api_key is None:
        key_index = next_key_index()
    parts = [types.Part.from_bytes(data=img, mime_type="image/jpeg") for img in images]
    thinking = types.ThinkingConfig(thinking_level=thinking_level) if thinking_level else None
    response = get_gemini_client(key_index or 0, timeout_seconds, api_key).models.generate_content(
        model=model or config.GEMINI_MODEL,
        contents=parts + [user_text],
        config=types.GenerateContentConfig(system_instruction=system_prompt, temperature=0.2,
                                           max_output_tokens=config.ANSWER_MAX_TOKENS,
                                           thinking_config=thinking),
    )
    return response.text


def ask_gemini_first_answer(system_prompt, user_text, images, stop_at, model=None, api_key=None):
    """Send the request; if no answer after GEMINI_RESEND_AFTER_SECONDS, send a copy (up to
    GEMINI_MAX_COPIES) and return the FIRST good answer. Some requests get lost and never
    answer, and waiting for them would make the phone time out. Returns None if nothing
    arrived before `stop_at`. Requests still running finish on their own in the background.
    model/api_key: None = the main model with the round-robin keys."""
    waiting = set()
    for copy in range(1, config.GEMINI_MAX_COPIES + 1):
        waiting.add(_gemini_pool.submit(ask_gemini, system_prompt, user_text, images,
                                        model=model, api_key=api_key))
        is_last = copy == config.GEMINI_MAX_COPIES
        wait_until = stop_at if is_last else min(stop_at, time.monotonic() + config.GEMINI_RESEND_AFTER_SECONDS)
        while waiting and time.monotonic() < wait_until:
            done, waiting = wait(waiting, timeout=wait_until - time.monotonic(), return_when=FIRST_COMPLETED)
            for request in done:
                try:
                    answer = request.result()
                except Exception as error:  # e.g. 429 rate limit: this copy failed
                    log.warning("%s request %d failed (%s)", model or config.GEMINI_MODEL, copy,
                                str(error)[:200])
                    continue
                if answer and answer.strip():
                    if copy > 1:
                        log.info("Gemini answered after sending %d copies", copy)
                    return answer.strip()
        if time.monotonic() >= stop_at:
            break
        if not is_last:
            log.info("No answer from %s yet, sending copy %d", model or config.GEMINI_MODEL, copy + 1)
    return None


def build_system_prompt(language, route=None):
    """The rules for the model: the "move" prompt for "can I go forward?", else the normal one."""
    if route == "move":
        return MOVE_SYSTEM_PROMPT.format(language_name=LANGUAGE_NAMES[language],
                                         careful=MOVE_PHRASES["careful"][language],
                                         no_obstacle=MOVE_PHRASES["no_obstacle"][language],
                                         not_sure=NOT_SURE[language])
    return SYSTEM_PROMPT.format(language_name=LANGUAGE_NAMES[language], not_sure=NOT_SURE[language])


def build_prompts(question, language, frames, route=None):
    """The system prompt (rules) and the user text (evidence + question) sent to the model.
    Shared with the benchmark, so it tests exactly the same prompt as /ask."""
    system_prompt = build_system_prompt(language, route)
    user_text = (f"Evidence from the camera:\n{describe_frames(frames)}\n\n"
                 f"Question (answer in {LANGUAGE_NAMES[language]}): {question}")
    return system_prompt, user_text


def generate_answer(question, language, frames, deadline, route=None):
    """1) Main model (GEMINI_MODEL, round-robin keys) for at most GEMINI_BUDGET_SECONDS.
    2) If it fails (error, 429 rate limit, 503 overloaded, no answer): the fallback model
       (GEMINI_FALLBACK_MODEL) with its own key (GEMINI_FALLBACK_API_KEY) and the time left.
    Returns (answer text, model name), or (None, "none") if both failed: the caller then
    says "I'm not sure"."""
    global last_model_used
    images = load_images(frames)  # first: it marks frames whose image is missing
    system_prompt, user_text = build_prompts(question, language, frames, route)

    if config.GEMINI_API_KEY:
        stop_at = min(deadline, time.monotonic() + config.GEMINI_BUDGET_SECONDS)
        answer = ask_gemini_first_answer(system_prompt, user_text, images, stop_at)
        if answer:
            last_model_used = config.GEMINI_MODEL
            return answer, config.GEMINI_MODEL
        log.warning("%s did not answer, trying fallback %s", config.GEMINI_MODEL,
                    config.GEMINI_FALLBACK_MODEL)
    else:
        log.warning("GEMINI_API_KEY is not set, trying fallback %s", config.GEMINI_FALLBACK_MODEL)

    # Fallback key, or the main keys if no fallback key is set (another model still helps
    # when the main model is overloaded).
    fallback_key = config.GEMINI_FALLBACK_API_KEY or None
    if not fallback_key and not config.GEMINI_API_KEY:
        log.warning("No Gemini key at all: cannot answer")
        return None, "none"
    if deadline - time.monotonic() < config.FALLBACK_MIN_SECONDS:
        log.warning("No time left for the fallback model")
        return None, "none"
    answer = ask_gemini_first_answer(system_prompt, user_text, images, deadline,
                                     model=config.GEMINI_FALLBACK_MODEL, api_key=fallback_key)
    if not answer:
        log.warning("Fallback %s did not answer either", config.GEMINI_FALLBACK_MODEL)
        return None, "none"
    last_model_used = config.GEMINI_FALLBACK_MODEL
    return answer, config.GEMINI_FALLBACK_MODEL


# ---------- 4. Check: never "safe" ----------

def remove_safe_claims(answer):
    """Drop every sentence that says something is safe. Returns the cleaned text (may be empty)."""
    sentences = re.split(r"(?<=[.!?؟])\s+", answer.strip())
    kept = [s for s in sentences
            if not any(re.search(p, s, flags=re.IGNORECASE) for p in SAFE_PATTERNS)]
    if len(kept) < len(sentences):
        log.warning("Removed a 'safe' claim from the answer: %r", answer)
    return " ".join(kept).strip()


# ---------- The whole flow ----------

def answer_question(question, language):
    """Answer one question. Returns {"answer", "confidence", "frame_ids"} (the /ask response)."""
    started = time.monotonic()
    deadline = started + config.ANSWER_DEADLINE_SECONDS
    language = normalize_language(language)
    vision.set_active_language(language)  # new frames use the OCR reader of this language

    question_vec = embeddings.embed_text(question)  # once: used for routing AND retrieval
    route = route_question(question, language, question_vec)
    frames, confidence, reason = retrieve(route, question, language, question_vec)
    model = "none"

    if reason:  # weak evidence: don't even ask the model
        answer = not_sure(language, reason)
        confidence = min(confidence, 0.2)
    else:
        answer, model = generate_answer(question, language, frames, deadline, route)
        answer = remove_safe_claims(answer) if answer else ""
        if not answer:
            answer, confidence = not_sure(language, "no_model" if model == "none" else None), 0.2
        elif NOT_SURE[language].rstrip(".") in answer:  # the model itself said "I'm not sure"
            confidence = min(confidence, 0.3)

    confidence = round(float(confidence), 2)
    frame_ids = [f["id"] for f in frames]
    latency_ms = int((time.monotonic() - started) * 1000)
    try:
        db.insert_qa(language, question, answer, frame_ids, confidence, latency_ms)
    except Exception:
        log.exception("Could not save the question in qa_log")  # still answer the user
    log.info("Answered in %d ms via %s (route=%s, frames=%s, confidence=%.2f): %r",
             latency_ms, model, route, frame_ids, confidence, answer)
    return {"answer": answer, "confidence": confidence, "frame_ids": frame_ids}


def warm_up():
    """Do the slow first-time work at server start, not during the user's first question
    (importing the Gemini SDK, the first embedding)."""
    if config.GEMINI_API_KEY:
        get_gemini_client()
    if config.GEMINI_FALLBACK_API_KEY:
        get_gemini_client(api_key=config.GEMINI_FALLBACK_API_KEY)
    embeddings.embed_text("warm up")
    route_example_vectors()  # embed the routing examples once, now
    log.info("Assistant ready (answer model: %s, fallback: %s with %s)", config.GEMINI_MODEL,
             config.GEMINI_FALLBACK_MODEL,
             "its own key" if config.GEMINI_FALLBACK_API_KEY else "the main keys")


# ---------- Helper command ----------

def list_gemini_models():
    """Print the Gemini models your API key can use to answer (generateContent)."""
    for model in get_gemini_client().models.list():
        if "generateContent" in (model.supported_actions or []):
            print(model.name.removeprefix("models/"))


if __name__ == "__main__":
    if "--list-models" in sys.argv:
        list_gemini_models()
