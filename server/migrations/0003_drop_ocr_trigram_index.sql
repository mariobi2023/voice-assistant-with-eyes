-- Migration 0003: remove the trigram index added in 0002 (the pg_trgm extension stays).
-- The text search always looks at the last few minutes only, so the captured_at index already
-- narrows it to a few hundred rows; scoring those directly is fast. EXPLAIN showed the GIN index
-- was never used, while every OCR update had to maintain it. A trigram index would only pay off
-- for a search over the WHOLE table (e.g. "find every frame that ever showed 'pharmacy'").
DROP INDEX IF EXISTS frames_ocr_trgm_idx;
