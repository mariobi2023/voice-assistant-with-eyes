# Multimedia database — Voice Assistant With Eyes

How the server **remembers** what the camera saw, and how it finds it again when the user asks.
The SQL lives in `server/setup_database.sql`, `server/migrations/*.sql` and `server/app/db.py`
(every query of the project is in that one file). Tunable values are in `server/app/config.py`.

## 1. What is stored, and where

One kept camera frame = **five kinds of data** about the same moment:

| Data | Type | Where | Made by |
|---|---|---|---|
| Image (faces blurred) | JPEG, 960 px wide | **MinIO** bucket `voice-assistant-frames` (or `server/frames/` with `STORAGE=disk`) | `ingest.py` + `privacy.py` + `storage.py` |
| Text seen in the image | text + confidence | PostgreSQL `frames.ocr_text`, `ocr_conf` | EasyOCR (`vision.py`) |
| Objects seen | JSON list | PostgreSQL `frames.objects`, `caption` | YOLOE-11s-seg (`vision.py`) |
| Time | timestamp | PostgreSQL `frames.captured_at` | `ingest.py` |
| Meaning | vector of 384 numbers | PostgreSQL `frames.embedding` (pgvector) | MiniLM (`embeddings.py`) |

The database keeps only the **path** of the image (`image_path`); the bytes are in object storage.
This keeps the table small and fast, and lets the retention thread delete images and rows
separately.

```
            ┌──────────────── PostgreSQL 18 (database "voice_assistant") ───────────────┐
            │                                                                            │
 ingest ──► │  frames ──────────────────────────────┐        qa_log                      │ ◄── /ask
 vision     │  id, captured_at, image_path ─────┐   │        id, asked_at, language,     │     dashboard
            │  ocr_text, ocr_conf, objects,     │   │        question, answer,           │
            │  caption, sharpness, brightness,  │   │        frame_ids[] ─ ─ ─ ─ ─ ─ ─ ─ ┼─ ─ (refers to frames.id,
            │  enhanced, embedding vector(384)  │   │        confidence, latency_ms      │     no foreign key)
            │                                   │   │                                    │
            │  schema_migrations (version, applied_at)                                   │
            └───────────────────────────────────┼────────────────────────────────────────┘
                                                ▼
                                MinIO object  frames/20261129_153012_123.jpg
```

Editable diagram of the schema (tables, columns, types, relations, MinIO, indexes):
**[database-schema.drawio](database-schema.drawio)**. Open it at <https://app.diagrams.net> or
with the VS Code "Draw.io Integration" extension.

## 2. Tables

### `frames` — one row per kept frame

| Column | Type | Meaning |
|---|---|---|
| `id` | `SERIAL` PK | frame number |
| `captured_at` | `TIMESTAMPTZ` | when the frame was taken (default `now()`) |
| `image_path` | `TEXT` | object name in MinIO, e.g. `frames/20261129_153012_123.jpg` |
| `ocr_text` | `TEXT` | all text read in the frame (`''` until OCR ran or when nothing was read) |
| `ocr_conf` | `REAL` | mean OCR confidence (NULL when there is no text) |
| `objects` | `JSONB` | `[{"label":"door","conf":0.91,"box":[x,y,w,h],"position":"center"}]` |
| `caption` | `TEXT` | short text built from the labels: `"door, 2 chairs, exit sign"` |
| `sharpness` | `REAL` | Laplacian variance (why the frame was kept) |
| `brightness` | `REAL` | mean grey level 0-255 |
| `enhanced` | `BOOLEAN` | `true` if the frame was brightened / sharpened (`enhance.py`) |
| `embedding` | `vector(384)` | meaning of `"Objects: <caption>. Text: <ocr_text>"` |

A row is written in **three steps**, so a slow OCR never delays the rest:

1. `insert_frame` — right after the image is saved: time, path, sharpness, brightness.
2. `update_frame_objects` — fast lane (~0.15 s): YOLO objects + caption, then the embedding.
3. `update_frame_ocr` — slow lane (1-10 s): OCR text, then the embedding again.

### `qa_log` — one row per question

| Column | Type | Meaning |
|---|---|---|
| `id` | `SERIAL` PK | |
| `asked_at` | `TIMESTAMPTZ` | when the question arrived |
| `language` | `TEXT` | `en`, `fr` or `ar` (sent by the phone) |
| `question`, `answer` | `TEXT` | what was asked and what was spoken back |
| `frame_ids` | `INT[]` | frames used as evidence (they may already be deleted by retention) |
| `confidence` | `REAL` | 0..1 (see ARCHITECTURE.md §8) |
| `latency_ms` | `INT` | server time to answer |

Used by the dashboard (Q&A history) and the tests (`qa_log.latency_ms`).

### `schema_migrations` — which migration files were applied

Filled by `server/app/migrate.py` (our own 60-line migration runner).

## 3. Indexes

| Index | Kind | Used for |
|---|---|---|
| `frames_captured_at_idx` | B-tree on `captured_at` | "last 180 s" window, newest frame, retention delete |
| `frames_embedding_idx` | **HNSW** on `embedding vector_cosine_ops` | nearest-meaning search |
| `qa_log_asked_at_idx` | B-tree on `asked_at` | newest questions first |

A GIN trigram index on `ocr_text` was added in migration 0002 and **dropped** in 0003: `EXPLAIN`
showed it was never used, because the time window already narrows the search to a few hundred rows.

## 4. The three kinds of search

### a) By time — "what is in front of me now?"

```sql
SELECT ... FROM frames ORDER BY captured_at DESC LIMIT 1;   -- newest frame (db.newest_frame)
```

### b) By time **and** meaning — "what was written on the door I just passed?"

The question is turned into a 384-number vector with the same model as the frames.
`<=>` is pgvector's **cosine distance**, so `1 - distance` = similarity (1 = same meaning).

```sql
SELECT ..., 1 - (embedding <=> :question_vector) AS similarity
FROM frames
WHERE captured_at > now() - 180 * interval '1 second'
  AND embedding IS NOT NULL
ORDER BY embedding <=> :question_vector
LIMIT 3;
```

The model is **multilingual**: the Arabic question "ماذا كان مكتوباً على الباب؟" lands near
the English OCR text "ROOM 204", so languages can be mixed. Best similarity below 0.20
(`MIN_SIMILARITY`) → "I'm not sure".

### c) Hybrid text search — "what did the sign say?"

OCR often misreads one letter (`PHARMACV`), so `ILIKE '%pharmacy%'` would find nothing.
**pg_trgm** compares strings by their 3-letter pieces, so most of them still match:

```sql
score = 0.6 * max(strict_word_similarity(keyword, ocr_text))   -- text match, typo tolerant
      + 0.4 * (1 - (embedding <=> :question_vector))           -- meaning match
```

Only frames with text, or where YOLO saw a sign, are scored (`db.search_text_hybrid`). A keyword
match needs at least 0.55: real matches scored 0.56-1.00 (`PHARMACV`, `صيدليه`, `SORTIË`), a false
match ("open" inside "OPERA") 0.38.

## 5. Retention (privacy)

`server/app/retention.py`, every 60 s:

1. `DELETE FROM frames WHERE captured_at < now() - 30 minutes RETURNING image_path`
2. delete those images from MinIO (or disk);
3. delete any leftover image older than 30 min in the bucket (e.g. a crash between 1 and 2).

A 1-day MinIO lifecycle rule is a safety net for when the server was off. `qa_log` keeps only
text (no images).

## 6. Setup

```powershell
# once, as the PostgreSQL superuser: role "assistant", database, pgvector + pg_trgm
& "C:\Program Files\PostgreSQL\18\bin\psql.exe" -U postgres -v db_password=YOUR_PASSWORD -f server\setup_database.sql
```

The tables are created automatically when the server starts (`migrate.apply_migrations()`), or by
hand with `python -m app.migrate` from `server/`.

| Migration | Does |
|---|---|
| `0001_create_frames_and_qa_log.sql` | the two tables + time and HNSW indexes |
| `0002_ocr_trigram_search.sql` | `pg_trgm` extension (+ a GIN index) |
| `0003_drop_ocr_trigram_index.sql` | drops the unused GIN index |

Never edit an applied migration: add a new numbered file instead.

## 7. Why these choices

| Choice | Why |
|---|---|
| PostgreSQL + **pgvector** | one database for text, JSON, time and vectors: a single SQL query filters by time and ranks by meaning |
| **HNSW** index | fast approximate nearest-neighbour search, no training step (unlike IVFFlat) |
| **JSONB** for objects | a variable list of boxes per frame without an extra table |
| **pg_trgm** | typo-tolerant search in OCR text, built into PostgreSQL |
| **MinIO** for JPEGs | S3-style object storage, keeps binary data out of the tables |
| Connection pool (`psycopg-pool`, 5) | ingest, two vision lanes, retention and web requests share connections safely |
