"""Run a benchmark on a FOLDER of pictures and save the Excel file (no Swagger, no upload limit).

Put your test pictures in a folder (default: benchmarks/images/), then from the REPOSITORY ROOT
with the server's virtual environment (python = server\\.venv\\Scripts\\python):

    python -m benchmarks.cli objects                 # YOLO models compared (labels.json, see below)
    python -m benchmarks.cli enhancement             # OCR + objects before vs after enhancement
    python -m benchmarks.cli ocr --expected exit,sortie
    python -m benchmarks.cli frames                  # would ingest keep or drop each picture?
    python -m benchmarks.cli models --question "What does the sign say?" --expected exit
    python -m benchmarks.cli full   --question "What is in front of me?"
    python -m benchmarks.cli retrieval --questions questions.json
    python -m benchmarks.cli keys                    # does every Gemini key work? (no pictures)

Options: --folder <path>  --language en|fr|ar  --models a,b  --out <file.xlsx>
For "objects", the folder may contain labels.json: {"stairs1.jpg": ["stairs"], "hall.jpg": ["door"]}.
Results go to benchmarks/results/<benchmark>_<date>.xlsx. Same code as the /benchmark API.
"""
import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path

from benchmarks import core, excel, settings  # first: puts server/ on the import path for "app"
from app import config
from app.languages import normalize_language

IMAGE_TYPES = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
DEFAULT_FOLDER = settings.IMAGES_DIR
RESULTS_DIR = settings.RESULTS_DIR


def load_folder(folder, blur=True):
    """Every picture in the folder (sorted by name), decoded like an upload (faces blurred)."""
    paths = sorted(p for p in Path(folder).iterdir() if p.suffix.lower() in IMAGE_TYPES)
    if not paths:
        sys.exit(f"No pictures (.jpg/.png) in {folder}")
    print(f"{len(paths)} picture(s) from {folder}")
    return [core.decode_image(p.name, p.read_bytes(), blur=blur) for p in paths]


def read_json(path, what):
    """Read a JSON file given on the command line (labels / questions)."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        sys.exit(f"Could not read {what} from {path}: {error}")


def split(text):
    return [part.strip() for part in (text or "").split(",") if part.strip()]


def run(args):
    """Call the benchmark function chosen on the command line. Returns its result dict."""
    language = normalize_language(args.language)
    gemini_models = split(args.models) or settings.GEMINI_MODELS
    if args.benchmark == "keys":
        return core.run_keys(split(args.models) or list(dict.fromkeys([config.GEMINI_MODEL, config.GEMINI_FALLBACK_MODEL])))
    if args.benchmark in ("models", "full") and not args.question:
        sys.exit(f'"{args.benchmark}" needs --question "..."')
    images = load_folder(args.folder, blur=args.benchmark != "frames")
    if args.benchmark == "objects":
        labels_file = Path(args.labels or Path(args.folder) / "labels.json")
        labels = read_json(labels_file, "labels") if labels_file.exists() else {}
        print(f"labels: {len(labels)} picture(s) labelled" + ("" if labels else " (none: nothing judged)"))
        return core.run_objects(images, labels, split(args.models) or settings.YOLO_MODELS,
                                     not args.no_enhance)
    if args.benchmark == "enhancement":
        return core.run_enhancement(images, language, args.mode)
    if args.benchmark == "ocr":
        return core.run_ocr_engines(images, language, split(args.expected), not args.no_enhance)
    if args.benchmark == "frames":
        return core.run_frame_selection(images)
    if args.benchmark == "models":
        return core.run_models(images, args.question, language, gemini_models,
                                    split(args.expected), not args.no_enhance)
    if args.benchmark == "full":
        return core.run_full(images, args.question, language, gemini_models,
                                  split(args.expected), args.mode)
    if args.benchmark == "retrieval":
        if not args.questions:
            sys.exit('"retrieval" needs --questions questions.json ([{"question": ..., "expected": "a.jpg"}])')
        return core.run_retrieval(images, read_json(args.questions, "questions"), language)
    sys.exit(f"Unknown benchmark {args.benchmark}")


def main():
    sys.stdout.reconfigure(encoding="utf-8")  # Arabic OCR text and "→" in the Windows console
    parser =argparse.ArgumentParser(description="Run a benchmark on a folder of pictures → Excel file.")
    parser.add_argument("benchmark", choices=["objects", "enhancement", "ocr", "frames", "models",
                                              "full", "retrieval", "keys"])
    parser.add_argument("--folder", default=str(DEFAULT_FOLDER), help="folder with the test pictures")
    parser.add_argument("--language", default="en", help="en, fr or ar")
    parser.add_argument("--models", help="comma-separated: YOLO .pt files (objects) or Gemini models")
    parser.add_argument("--labels", help="objects: labels JSON file (default: <folder>/labels.json)")
    parser.add_argument("--question", help="models / full: the question asked about every picture")
    parser.add_argument("--questions", help="retrieval: JSON file with the questions")
    parser.add_argument("--expected", help="comma-separated words a correct answer / OCR text contains")
    parser.add_argument("--mode", default="auto", choices=["auto", "force"], help="enhancement mode")
    parser.add_argument("--no-enhance", action="store_true", help="don't enhance pictures first")
    parser.add_argument("--out", help="Excel file to write (default: benchmarks/results/<name>_<date>.xlsx)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    result = run(args)
    out = Path(args.out) if args.out else RESULTS_DIR / f"{args.benchmark}_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(excel.build_workbook(result))
    for row in result["tables"].get("Summary", []):
        print(row)
    print(f"Saved {out}")


if __name__ == "__main__":
    main()
