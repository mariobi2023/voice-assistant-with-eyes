# Architecture — Voice Assistant With Eyes

Multimedia Database & Image Processing — Project Fall 2026/2027
"An AI That Describes the World Out Loud"

This document describes the system **as it is implemented**. Tunable values quoted here
live in `server/app/config.py`; if they change there, update them here too.

## 1. Goal

A phone camera streams live video to a server. The user asks a question by voice
("What's in front of me?", "What did that sign say?", "What was written on the door
I just passed?") and hears a short spoken answer. The server remembers recent frames
in a multimedia database (image + OCR text + objects + time + embedding).

Workflow: **Stream → Remember → Ask → Answer**

## 2. Hard rules (from the project brief)

| Rule | How the code enforces it |
|---|---|
| **No face recognition** | No identification library. Faces are only *detected* (OpenCV YuNet) and **blurred before the frame is written** to disk or the database (`privacy.py`). If blurring fails, the frame is still saved (unblurred, logged as a warning) and deleted by retention like any other. YOLO "person" is a label only. |
| **Never say "safe"** | The model prompt forbids it **and** `remove_safe_claims()` (server) / `removeSafeClaims()` (app) delete any sentence with a "safe" word in EN/FR/AR. |
| **Say "I'm not sure"** | Weak retrieval → "I'm not sure" + short reason in the user's language, without calling the model. The model is told to reply exactly "I'm not sure" when unsure. |
| **Answer only from the camera** | The model only receives the retrieved frames, their OCR text and detected objects. |
| **At least two languages** | English, French, Arabic everywhere (STT, TTS, OCR, prompts, messages). |
| **Delete old frames** | Retention thread deletes rows **and** JPEG images (MinIO objects or files) older than 30 min (`retention.py`). |
| **Test only with people who agree** | Organisational rule for the test sessions. |

## 3. System diagram

```
┌──────────────────────┐   WebRTC (WHIP)   ┌───────────────────┐
│ MOBILE APP (Flutter) │ ────────────────► │ MediaMTX          │
│ camera, mic, TTS     │                   │ streaming server  │
└──┬────────────────▲──┘                   └──┬─────────────┬──┘
   │ HTTP POST /ask │ GET /events (SSE)       │ RTSP        │ WebRTC (WHEP)
   │ (question+lang)│ warnings                ▼             ▼
   │                │              ┌──────────────────┐  ┌────────────────┐
   └────────────────┴────────────► │ BACKEND FastAPI  │◄─┤ DASHBOARD      │
      answer text ◄─────────────── │ ingest pipeline  │  │ React + Vite   │
                                   │ retrieval + VLM  │  │ polls every 5 s│
                                   └────────┬─────────┘  └────────────────┘
                                            ▼
                               PostgreSQL + pgvector
                               + MinIO bucket of frame JPEGs (faces blurred)
                                            │
                               VLM: Gemini API (main model)
                                    fallback: same model + second key
```

Editable, more detailed version (backend modules, ports, protocols): **[architecture.drawio](architecture.drawio)**
(open it at <https://app.diagrams.net> or with the VS Code "Draw.io Integration" extension).

## 4. Tech stack — what we used and why

Everything is free and runs on a normal laptop **CPU** (no GPU, no Docker, no paid cloud
except the Gemini free tier).

| Layer | Implemented with | Why this one |
|---|---|---|
| Mobile app | Flutter (Android) + `flutter_webrtc`, `speech_to_text`, `flutter_tts`, `http`, `shared_preferences` | one code base, real WebRTC camera stream, the phone's own speech engines work offline-ish and know EN/FR/AR. Warnings (SSE) use Dart's built-in `HttpClient` |
| Streaming | MediaMTX (WHIP in, RTSP/WHEP out) | one small `.exe`: takes WebRTC from the phone and gives RTSP to OpenCV and WebRTC to the browser, sub-second delay |
| Backend | Python 3.12, FastAPI, Uvicorn | all the AI libraries are Python; FastAPI gives validation and a `/docs` page for free |
| Frame selection | OpenCV (Laplacian variance), `imagehash` (pHash) | cheap tests (~1 ms) that drop blurry and duplicate frames before any AI runs |
| Image enhancement | OpenCV CLAHE + gamma, unsharp mask (`enhance.py`) | dark / slightly blurry frames become readable for OCR instead of being dropped |
| Privacy | OpenCV `FaceDetectorYN` (YuNet, 2023mar) | face **detection** only (no recognition), 0.3 MB model, built into OpenCV |
| OCR (EN/FR/AR) | EasyOCR, two readers: `["en","fr"]` and `["ar","en"]` | reads Arabic **and** Latin scripts, CPU, free |
| Object detection | Ultralytics **YOLOE-11s-seg** with our own class list (boxes only) | open vocabulary: COCO YOLO has no "door" or "stairs". Beat YOLO-World v2 s/m in our benchmark (F1 0.78 vs 0.50 / 0.41, §9) |
| Embeddings | `paraphrase-multilingual-MiniLM-L12-v2` (384 dims) | small (~120 MB), fast on CPU, multilingual: an Arabic question matches English text |
| Database | PostgreSQL + pgvector (HNSW, cosine) + pg_trgm | time, text, JSON and vectors in one SQL query ([DATABASE.md](DATABASE.md)) |
| Image storage | MinIO (S3-compatible object storage, `minio.exe`, no Docker) + `minio` Python client | images out of the tables; `STORAGE=disk` keeps JPEGs in `server/frames/` instead |
| Vision-language model | Gemini `gemini-3.5-flash-lite` (fallback: same model, second API key) | fastest model in our benchmark: 100 % answered, 3.3 s average (§9) |
| Speech-to-text / TTS | Phone built-in (`speech_to_text`, `flutter_tts`) | no audio upload, no extra cost, works in the 3 languages |
| Dashboard | React 18 + Vite 5, WHEP player | quick to build, live video in the browser without plugins; REST polling every 5 s |

## 5. Streaming

```
Phone ──WHIP──► http://<server-ip>:8889/cam/whip       (publish)
MediaMTX ─────► rtsp://localhost:8554/cam               (backend reads with OpenCV, over TCP)
MediaMTX ─────► http://<server-ip>:8889/cam/whep        (dashboard live view)
```

- Ports: 8554 (RTSP), 8889 (WebRTC HTTP: WHIP/WHEP), 8189/udp (WebRTC media), 8000 (backend).
- The phone sends **video only** (the microphone stays free for speech recognition).
- The phone uses **one server IP** (from Settings) for MediaMTX and the backend.
- OpenCV can read H264, VP8 and VP9, **not AV1**. The backend logs the real codec if it cannot open the stream.
- If the decoded picture is pixel-identical for 2 s (decoder stuck after the sender changed
  resolution), the backend reconnects.
- Quick test without the app: open `http://localhost:8889/cam/publish` in a browser.

## 6. Ingest pipeline ("Remember")

Two background threads, so slow OCR never blocks the stream or `/ask`:

```
Ingest thread (ingest.py), ~2 frames checked per second (SAMPLE_FPS = 2):
1. Resize   to at most 960 px wide
2. Sharp?   Laplacian variance >= SHARPNESS_MIN (10)            else drop
3. New?     pHash distance to last kept frame >= HASH_MIN (5)  else drop
4. Privacy  detect faces (YuNet, score >= 0.7) and blur them    if this fails → saved unblurred
5. Save     JPEG as frames/<timestamp>.jpg in MinIO (or on disk) + row in "frames" (no OCR yet)
6. Submit   frame → both vision lanes (each holds only the NEWEST waiting frame)

VisionWorker, two threads ("lanes"), so slow OCR never delays an alert:
Fast lane (vision-fast), ~0.15 s per frame:
7. Objects  YOLOE-11s-seg, our classes + aliases ("glass door" → door, "staircase" → stairs);
            confidence >= 0.25 (door 0.20, stairs 0.10); overlapping boxes of one class → one
8. Alerts   stairs >= 0.25, door >= 0.30 → "Stairs ahead." / "Door ahead." (alerts.py)
9. Caption  built from the labels, e.g. "door, 2 chairs, exit sign" (no AI call per frame)
10. Signs   YOLO saw sign / exit sign / stop sign / door → frame goes to the OCR lane as URGENT
Slow lane (vision-ocr), 1-10 s per frame on a CPU, takes the urgent frame first, else the newest:
11. Crops   sign / exit sign / stop sign: OCR only those boxes (+15 % padding, from the 960 px
            frame); nothing read → the other language's reader tries the crops
12. OCR     else (doors, no sign, or crops read < 3 letters): whole frame on a 640 px copy
            (confidence >= 0.3), reader of the user's language; every 3rd frame the OTHER reader
            (Arabic ↔ Latin). A whole frame already read without text is never read again.
After each lane: embedding of "Objects: <caption>. Text: <ocr>" → UPDATE the row
```

OCR engine: EasyOCR with two readers (`["en","fr"]`, `["ar","en"]`), because one EasyOCR reader
cannot mix Arabic with French. On a test frame, it read a sign crop in 0.30 s against 1.05 s for
the whole frame (same text): that is why signs are read as crops first.

Measured on a CPU laptop (frames replayed at 1/s, OCR ~2 s at 960 px):
single lane → 18 of 60 frames/min analyzed, alert delay ~4.7 s; two lanes → objects on
56/min, OCR on 22/min, alert delay ~0.7 s. On a slower CPU (OCR ~9.5 s) the single lane
dropped every alert as older than 8 s.

Detector classes (YOLO_CLASSES): door, stairs, person, chair, table, exit sign, car, bicycle, bus,
traffic light, stop sign, bench, trash can, window, sign, pole, escalator, toilet, sink, laptop,
bottle, cup, bag.

**Live frame for "now", "move" and "text":** when the user asks about what is in front of them
(or what a sign in front of them says), the latest frame
read from the stream (at most 2 s old) is stored on demand, even if it looks like the last kept
frame, so the answer is about the current picture. YOLO runs on it **synchronously** (~0.15 s)
before the model call, so the model gets the objects as evidence; when nothing is detected the
confidence drops to 0.5 (or "I'm not sure" if `NOW_REQUIRE_OBJECTS = True`).

**Image storage** (`storage.py`): frame JPEGs go to a local **MinIO** server (object storage
with the S3 API), bucket `voice-assistant-frames`, object name = `image_path`
(`frames/<timestamp>.jpg`). `STORAGE=disk` in `.env` keeps them in `server/frames/` instead; the
rest of the code only calls `storage.save_frame / load_image / load_bytes / delete_frames`.
MinIO runs without Docker as one program (`minio.exe`, an older community release or built with
`go install github.com/minio/minio@latest`):

```powershell
$env:MINIO_ROOT_USER = "<user>"; $env:MINIO_ROOT_PASSWORD = "<password>"
.\minio.exe server C:\minio-data --console-address ":9001"   # S3 API :9000, web console :9001
```

The same user/password go in `server/.env` as `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY`. The bucket
is created at first use. If MinIO is down, frames are dropped (logged) and the stream keeps running.

**Retention** (`retention.py`): every 60 s, delete rows older than `RETENTION_MINUTES` (30),
then their images, then any leftover image older than that in the bucket (or `frames/`).
MinIO's lifecycle rules only count whole days, so our thread does the 30-min deletion; a 1-day
expiry rule is set on the bucket as a safety net for when the server was off.

**Image enhancement (bonus, `enhance.py`):** dark frames (brightness < `DARK_MAX`) are brightened
before the sharpness check, and slightly blurry frames get a mild unsharp mask so OCR reads
better. Such frames are saved with `enhanced = true` (shown as a tag on the dashboard timeline).

Thresholds are starting values and must be tuned on real footage.

## 7. Database schema

Full explanation (what is stored where, indexes, the three kinds of search, retention, why
these choices): **[DATABASE.md](DATABASE.md)**.

Created by `server/setup_database.sql` (role, database, pgvector) and
`server/migrations/0001_create_frames_and_qa_log.sql` (tables) and
`0002_ocr_trigram_search.sql` (pg_trgm), applied automatically at startup. (0002 also added a GIN
trigram index; `0003` drops it: the time window leaves only a few hundred rows, so it was never used.)

```sql
CREATE TABLE frames (
    id           SERIAL PRIMARY KEY,
    captured_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    image_path   TEXT NOT NULL,                -- "frames/20261116_153012_123.jpg"
    ocr_text     TEXT NOT NULL DEFAULT '',
    ocr_conf     REAL,
    objects      JSONB NOT NULL DEFAULT '[]',  -- [{"label":"door","conf":0.91,"box":[x,y,w,h],"position":"center"}]
    caption      TEXT NOT NULL DEFAULT '',
    sharpness    REAL,
    brightness   REAL,
    enhanced     BOOLEAN NOT NULL DEFAULT FALSE,
    embedding    vector(384)
);
CREATE INDEX frames_captured_at_idx ON frames (captured_at);
CREATE INDEX frames_embedding_idx ON frames USING hnsw (embedding vector_cosine_ops);

CREATE TABLE qa_log (
    id           SERIAL PRIMARY KEY,
    asked_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    language     TEXT NOT NULL,
    question     TEXT NOT NULL,
    answer       TEXT NOT NULL,
    frame_ids    INT[] NOT NULL DEFAULT '{}',
    confidence   REAL NOT NULL DEFAULT 0,
    latency_ms   INT NOT NULL DEFAULT 0
);
CREATE INDEX qa_log_asked_at_idx ON qa_log (asked_at);
```

Search by time **and** meaning (`db.search_similar`):

```sql
SELECT ..., 1 - (embedding <=> :qvec) AS similarity
FROM frames
WHERE captured_at > now() - :seconds * interval '1 second' AND embedding IS NOT NULL
ORDER BY embedding <=> :qvec
LIMIT 3;
```

**Hybrid text search** (`db.search_text_hybrid`, route "text"): OCR often misreads a letter
("PHARMACV"), so `ILIKE '%pharmacy%'` finds nothing. pg_trgm compares 3-letter pieces instead.
`strict_word_similarity` compares whole words only: real matches scored 0.56-1.00 (PHARMACV,
صيدليه, SORTIË), while "open" in "OPERA" scored 0.38 (plain `word_similarity` gave 0.60, a false
match). A keyword match needs >= 0.55. The ranking combines both kinds of match:

```sql
score = 0.6 * max(strict_word_similarity(keyword, ocr_text))   -- text match, typo-tolerant
      + 0.4 * (1 - (embedding <=> :qvec))                      -- meaning match
```

## 8. Answer flow ("Ask" → "Answer")

```
question + language ("en" | "fr" | "ar", sent by the phone — never guessed)
  → 1. ROUTE     embedding similarity to example questions of each type (languages.ROUTE_EXAMPLES);
                 if unclear (best < 0.40 or margin < 0.05): keywords — "text", else "past", else "move", else "now"
                 "past" ONLY with a past cue in the question (passed, earlier, did I, ago…), else "now"
  → 2. RETRIEVE  frames for that type (or decide "I'm not sure" without calling the model)
  → 3. GENERATE  Gemini main key, then the same model with a second key, all within a 25 s deadline
  → 4. CHECK     remove any "safe" sentence (code, not only prompt)
  → 5. LOG       save in qa_log → return {answer, confidence, frame_ids} → phone speaks it
```

### Question types

"What's written here?" → text (0.97) and "What's here?" → now (1.00). **The default is "now"**:
when nothing in the question points to the past, look at the camera. A question goes to "past"
only if it contains a past cue (`ROUTE_KEYWORDS["past"]`: passed, earlier, ago, was, did I ·
passé, viens de, tout à l'heure, était · مررت, قبل قليل, للتو, هل كان) — even when its meaning
is closest to the "past" examples ("Is the door open?" used to go to "past"). Measured
2026-11-28 on 34 EN/FR/AR questions (including unseen ones like "Is the window closed?",
"أين الاستقبال؟"): 34/34 routed right.

| Type | Fallback keywords (EN/FR/AR) | Retrieval | Not sure when |
|---|---|---|---|
| **text** | sign, say, written, read · panneau, écrit · لافتة, مكتوب | The live frame (the model reads it: OCR has not run yet) + frames with text, or where YOLO saw a sign (`OCR_CROP_LABELS`: a pictogram exit sign has no text), from the last 180 s, by hybrid score (trigram + embedding). Live frame first ("what does this sign say?"), or last if the question has a past cue ("what did that sign say?"). Confidence 0.85 if a keyword matches a stored sign (strict trigram >= 0.55), else 0.6 | no live frame and no frame with text in the window |
| **now** (default) | anything without a past cue: now, in front of me, is the door open, what is that · maintenant, devant moi · الآن, أمامي | The live frame (stored on demand) + YOLO run right away; else the newest stored frame | no frame newer than 5 s (or nothing detected, if `NOW_REQUIRE_OBJECTS`) |
| **move** | go forward, obstacle, in my way · avancer, tout droit, obstacle · أتقدم, أمشي, عائق | Same live frame as "now" (an empty path is a valid answer, never "nothing detected"), sent with `MOVE_SYSTEM_PROMPT` | no frame newer than 5 s; the model says "I'm not sure" for street crossing / traffic or an unclear image |
| **past** | a past cue is required: passed, earlier, ago, did I · passé, tout à l'heure · مررت, للتو | Top 3 frames of the last 180 s by embedding similarity | best similarity < `MIN_SIMILARITY` (0.20) |

### Model call and timing

- Phone timeout 28 s → server deadline **`ANSWER_DEADLINE_SECONDS` = 25 s**.
- The main model gets at most 8 s (`GEMINI_BUDGET_SECONDS`). The 2 most relevant frames go as images (384 px wide, JPEG 70),
  the others as text only (OCR + objects). An image that cannot be loaded (e.g. MinIO down)
  is sent as text only too, instead of failing the question. Minimal "thinking", temperature 0.2.
- Each request opens a new connection. If no answer after 5 s, the same request is sent again
  (max 2 copies) and the first good answer wins.
- If the main model fails (error, HTTP 429 rate limit, 503 overloaded, no answer) → the
  fallback `GEMINI_FALLBACK_MODEL` (the same `gemini-3.5-flash-lite`) with its own key
  `GEMINI_FALLBACK_API_KEY` (own free-tier quota; without it, the main keys) and the time left
  (same images, same prompt, same resend rule; needs at least 2 s left).
- If both fail → "I'm not sure. I can't analyse the image right now."
- Confidence: 0.85 (OCR keyword match), 0.8 (now / move; 0.5 when YOLO found nothing), similarity (past), 0.6 (text fallback);
  capped at 0.3 if the model says "I'm not sure", 0.2 when we answer "I'm not sure" ourselves.

System prompt:

> You help a blind or visually impaired person.
> Answer ONLY from the provided images, OCR text and detected objects. Do not guess.
> Maximum 2 short sentences. Reply in {language}.
> Never say that anything is safe, and never judge whether something is safe or dangerous.
> If the evidence is unclear or missing, reply exactly: "{I'm not sure in that language}"
> Left, center and right tell where an object was in the camera picture when that frame was taken.
> For a frame seen earlier, say how long ago it was seen and what was next to it. The user has moved
> since then: never say where it is now from where they stand (no "on your left now", no "behind you").
> Do not identify or describe who a person is (no names, no faces, no identity).

The evidence lists each frame's objects with their position in the picture (thirds of the
frame's real width, stored as `position` on each object by `vision.detect_objects`), e.g. `objects detected: exit sign (left), door (center)`
(`vision.build_caption_with_positions`). The stored `caption` stays plain: it is what we embed.

"Can I move forward?" (route **move**, e.g. "Est-ce que je peux avancer ?") uses
`MOVE_SYSTEM_PROMPT` instead: the model checks the path in front of the camera and either
warns — `"Be careful:"` + what is in the way (table, chair, wall, stairs, step, person…) + how far
(about one step / a few steps / further ahead), and whether a door looks open or closed — or says
exactly `"I don't see any obstacle in front of you, but go slowly."` It never answers a plain
"yes" or says the way is safe (the "safe" filter still runs). The fixed phrases are in
`languages.MOVE_PHRASES` (EN/FR/AR).

## 9. API endpoints

| Method | Path | Purpose | Status |
|---|---|---|---|
| POST | `/ask` | `{question (1-500 chars), language}` → `{answer, confidence, frame_ids}` | done |
| GET | `/status` | `{stream_connected, fps, frames_stored, model}` | done |
| GET | `/frames?from=&to=&limit=` | Stored frames, oldest first (newest `limit`, default 200) | done |
| GET | `/frames/{id}/image` | Frame JPEG (404 once deleted by retention) | done |
| GET | `/qa?limit=` | Past questions and answers, newest first | done |
| GET | `/events?after_id=&language=` | Proactive warnings pushed to the phone (Server-Sent Events) | done |
| GET | `/alerts?after_id=&language=` | Same warnings by polling (fallback) | done |

Errors use FastAPI's format `{"detail": ...}`: 422 for an invalid request (e.g. empty or too
long question), 404 for a missing frame, 500 for a server error. CORS allows the dashboard at
`http://localhost:5173` and `http://127.0.0.1:5173` only.

### Warnings (`/events`)

One alert as sent by the server over Server-Sent Events (the text is already in the
language given by `?language=`):

```
id: 1795000012
event: alert
data: {"id": 1795000012, "type": "stairs", "text": "Stairs ahead.", "conf": 0.8, ...}
```

- **Server side (done, `alerts.py`):** an alert when YOLOE sees stairs or a door with
  confidence >= `ALERT_MIN_CONF` in a new frame; same type at most once every 10 s; only alerts
  younger than 8 s are sent; a `: ping` comment every 15 s keeps the line open.
- **App side (done, `warning_client.dart`):** opens `GET /events?after_id=<last id>&language=<lang>`,
  reconnects every 3 s (also after 30 s of silence), and sends the last spoken id so nothing is
  spoken twice. It vibrates 3 times and speaks the text; a warning that arrives during an answer
  is spoken right after it; never spoken while the microphone listens. Sentences with "safe" are
  removed. Mock mode simulates a warning every 30 s. The app shows "not available on this server
  yet" if the backend answers 404 on `/events`.

### Benchmarks (`benchmarks/` folder, not part of the live server)

Test code for the results deliverable lives in its own top-level folder, `benchmarks/`
(details and commands: [benchmarks/README.md](../benchmarks/README.md)). It imports the server's
`app` package, so it measures exactly the live code, but the live backend has no `/benchmark`
routes. Two ways to run it, both from the repository root with the server's venv:

- **Folder runner:** pictures in `benchmarks/images/` (gitignored), then
  `python -m benchmarks.cli <objects|enhancement|frames|models|full|retrieval|keys>`
  → `benchmarks/results/<name>_<date>.xlsx`.
- **Swagger:** `python -m uvicorn benchmarks.api:app --port 8001` → `http://localhost:8001/docs`
  (own process: no database, no stream; upload up to 25 images, 40 for `objects`).

Faces are blurred right after decoding, **nothing is stored**, answers use the same prompt and
"safe" filter as `/ask`, one benchmark at a time. Settings (models compared, 5 images/min for the
Gemini free tier, retries) are in `benchmarks/settings.py`; live settings stay in `config.py`.

| Benchmark | Compares |
|---|---|
| `objects` | detectors: **YOLOE-11s-seg (live)** vs YOLO-World v2 s / m — labels found/missed, precision, recall, F1, stairs/door alerts, speed (`labels.json` = expected labels) |
| `models` / `full` | Gemini models: **gemini-3.5-flash-lite (live)** vs 3.5-flash, 3.1-flash-lite — answer, latency, correct, "not sure" (`full`: original AND enhanced image) |
| `keys` | every Gemini API key × model: works or not, status, latency |
| `enhancement` | OCR + objects before vs after enhancement |
| `retrieval` | questions × images: embedding similarity, top-1 accuracy |
| `frames` | would ingest keep or drop each image, and why |

Measured results (2026-11-28, laptop CPU, files in `benchmarks/results/`):

| Answer model (15 questions, "What is in front of me?") | Answered | Avg latency | Median |
|---|---|---|---|
| **gemini-3.5-flash-lite (live)** | **15 / 15** | **3.3 s** | 3.2 s |
| gemini-3.1-flash-lite | 14 / 15 | 8.3 s | 3.3 s |
| gemini-3.5-flash | 2 / 15 (timeouts, 503) | 27.1 s | 27.1 s |

| Detector (23 labelled images: door, stairs, chair, table) | Precision | Recall | F1 | Stairs/door alerts right | ms / frame |
|---|---|---|---|---|---|
| **YOLOE-11s-seg + aliases (live)** | 0.76 | **0.80** | **0.78** | **11** (1 false) | 182 |
| YOLOE-11s-seg, plain class words (first run) | 0.75 | 0.45 | 0.56 | 4 | 210 |
| YOLO-World v2 s | 0.88 | 0.35 | 0.50 | 1 | 153 |
| YOLO-World v2 m | 0.67 | 0.30 | 0.41 | 1 | 347 |

Adding the aliases ("glass door", "staircase"…) and lower door/stairs thresholds raised door
recall from 4/10 to 9/10 and stairs from 2/6 to 4/6.

Each detector gets its own class file `server/models/<base>-custom-<hash of classes>.pt`. YOLOE
needs its text encoder `mobileclip_blt.ts` (572 MB) in `server/` only to (re)build that file,
i.e. once, and again if `YOLO_CLASSES` changes.

### Front-end configuration

- Dashboard: `dashboard/.env` → `VITE_BACKEND_URL`, `VITE_WHEP_URL`, `VITE_USE_MOCK`.
- App: Settings screen → server IP, language, mock mode (off by default).

## 10. Repository structure

```
voice-assistant-with-eyes/
├── README.md               # overview + how to run on Windows
├── docs/
│   ├── ARCHITECTURE.md     # this file
│   ├── architecture.drawio # system diagram (draw.io)
│   ├── DATABASE.md         # the multimedia database explained
│   ├── database-schema.drawio  # schema diagram (draw.io)
│   ├── presentation.pptx   # the slides (speaker notes inside)
│   └── project-brief.pdf
├── mobile/                 # Flutter app (lib/, test/, android/)
├── mediamtx/
│   └── mediamtx.yml        # (mediamtx.exe goes here, git-ignored)
├── server/
│   ├── app/
│   │   ├── main.py         # FastAPI routes, starts the pipeline
│   │   ├── config.py       # all thresholds, model names, keys from .env
│   │   ├── ingest.py       # RTSP reading, frame selection, two vision lanes
│   │   ├── enhance.py      # brighten dark / sharpen slightly blurry frames
│   │   ├── privacy.py      # face detection + blur (no recognition)
│   │   ├── vision.py       # EasyOCR + YOLOE + caption
│   │   ├── alerts.py       # "Stairs ahead." / "Door ahead." for /events and /alerts
│   │   ├── embeddings.py   # multilingual sentence embeddings
│   │   ├── db.py           # every SQL query (Postgres + pgvector)
│   │   ├── migrate.py      # applies migrations/*.sql once each
│   │   ├── assistant.py    # route → retrieve → Gemini (+ fallback key) → "safe" check → log
│   │   ├── languages.py    # EN/FR/AR texts, keywords, "safe" patterns
│   │   ├── storage.py      # frame JPEGs in MinIO (or frames/ on disk): save, load, delete
│   │   └── retention.py    # delete old frames (rows + images)
│   ├── migrations/         # 0001 tables, 0002 pg_trgm, 0003 drop unused index
│   ├── setup_database.sql  # one-time: role, database, extensions
│   ├── requirements.txt
│   └── .env.example
├── benchmarks/             # tests only, imports server/app (see benchmarks/README.md)
│   ├── settings.py         # models compared, rate limits, folders
│   ├── core.py             # benchmark logic (models, detectors, enhancement, retrieval)
│   ├── api.py              # /benchmark/* routes, own FastAPI app (port 8001)
│   ├── cli.py              # run a benchmark on a folder of pictures → .xlsx
│   ├── excel.py            # result → formatted .xlsx (+ Pictures sheet)
│   ├── images/             # test pictures (gitignored)
│   └── results/            # Excel results
├── tests/                  # latency / accuracy scripts against the running server (TEST_PLAN.md, results.md)
└── dashboard/              # React + Vite (src/, .env.example)
```

## 11. Build order and status

1. ✅ MediaMTX running; publish from a browser/phone to `/cam`; view it.
2. ✅ `ingest.py` reads RTSP and saves selected frames (with faces blurred).
3. ✅ OCR + YOLOE + embeddings → PostgreSQL.
4. ✅ `/ask` endpoint (routing, retrieval, Gemini + fallback key, "not sure", "safe" filter).
5. ✅ Flutter app: stream + voice question + spoken answer (EN/FR/AR).
6. ✅ Dashboard: live view, status, timeline with images, Q&A history.
7. Bonuses: ✅ warnings in the app · ✅ `/events` warnings on the server · ✅ image enhancement.
8. ✅ `benchmarks/`: answer model and detector comparisons (§9) · ⬜ live test session
   (latency, answer accuracy, user feedback: scripts in `tests/`, results in `tests/results.md`).

## 12. Deliverables checklist

- [x] Code in Git with README
- [x] Short presentation ([presentation.pptx](presentation.pptx), speaker notes inside)
- [ ] Test results: speed, search quality, answer accuracy, feedback
- [ ] Live demo + questions for each member
