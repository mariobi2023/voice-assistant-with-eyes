# Benchmarks

These tests produce the numbers for the results deliverable. They live outside `server/` so
the live backend only holds what the app needs. They import the server's code (`app` package),
so they measure exactly what runs live. **Nothing is stored**: no database rows, no frame files.
Faces are blurred right after each image is decoded.

Current live choices (in `server/app/config.py`), which the benchmarks compare against:

| | Live model | Compared with |
|---|---|---|
| Answer model | `gemini-3.5-flash-lite` (fallback: same model, second API key) | `gemini-3.5-flash` |
| Object detector | `yoloe-11s-seg.pt` (YOLOE-11s, segmentation; boxes only) | YOLO-World v2 s / m |

## Setup (once)

```powershell
cd server
.venv\Scripts\activate
pip install -r ..\benchmarks\requirements.txt
cd ..
```

## Folder runner (no upload limit)

Put the test pictures in `benchmarks/images/` (gitignored: they may show people). Then run
from the **repository root**:

```powershell
python -m benchmarks.cli objects        # detectors (+ images/labels.json: {"a.jpg": ["door"]})
python -m benchmarks.cli enhancement    # OCR + objects before vs after enhancement
python -m benchmarks.cli ocr --expected exit,sortie
python -m benchmarks.cli frames         # would ingest keep or drop each picture?
python -m benchmarks.cli models --question "What does the sign say?" --expected exit
python -m benchmarks.cli full   --question "What is in front of me?"
python -m benchmarks.cli retrieval --questions questions.json
python -m benchmarks.cli keys           # does every Gemini key work? (no pictures)
```

Results are saved as `benchmarks/results/<benchmark>_<date>.xlsx`.

## Swagger (upload pictures in the browser)

```powershell
python -m uvicorn benchmarks.api:app --port 8001
```

Then open http://localhost:8001/docs. This server is separate from the live backend (port 8000):
it needs no database and no stream. Add `?format=xlsx` to download the Excel file.

## Files

| File | What it does |
|---|---|
| `__init__.py` | puts `server/` on the import path, so `from app import vision` works |
| `settings.py` | models compared, rate limits, folders (live settings stay in `server/app/config.py`) |
| `core.py` | the benchmark logic (one `run_*` function per benchmark) |
| `api.py` | `/benchmark/*` routes + their own FastAPI app |
| `cli.py` | runs a benchmark on a folder of pictures, writes the `.xlsx` |
| `excel.py` | turns a result into a formatted Excel file (+ "Pictures" sheet) |
