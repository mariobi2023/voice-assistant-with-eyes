-- Migration 0002: typo-tolerant search in the OCR text (docs/ARCHITECTURE.md, section 7).
-- OCR often misreads one letter ("PHARMACV"), so ILIKE '%pharmacy%' finds nothing.
-- pg_trgm compares strings by their 3-letter pieces ("pha", "har", "arm", ...): most pieces
-- still match, so word_similarity('pharmacy', 'PHARMACV OPEN') is high (case is ignored).

-- pg_trgm is a "trusted" extension (PostgreSQL 13+): the database owner may create it.
-- setup_database.sql also creates it as superuser, so this is a no-op then.
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- GIN trigram index on the OCR text: lets PostgreSQL find similar text with the % / <% operators
-- and ILIKE without reading every row.
CREATE INDEX frames_ocr_trgm_idx ON frames USING gin (ocr_text gin_trgm_ops);
