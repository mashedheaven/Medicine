"""MedPi command line: ``python -m medpi <command>`` (or ``medpi <command>`` when installed)."""

from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
from datetime import date
from pathlib import Path

from . import __version__
from .config import Settings


def _settings(args) -> Settings:
    settings = Settings.from_env(Path(args.env) if getattr(args, "env", None) else None)
    if getattr(args, "data_dir", None):
        settings.data_dir = Path(args.data_dir)
    return settings


def cmd_serve(args) -> int:
    import uvicorn

    settings = _settings(args)
    host = args.host or settings.host
    port = args.port or settings.port
    if args.data_dir:
        import os

        os.environ["MEDPI_DATA_DIR"] = args.data_dir
    print(f"MedPi {__version__} — serving on http://{host}:{port}  (data: {settings.data_dir.resolve()})")
    uvicorn.run("medpi.web.app:create_app", factory=True, host=host, port=port, reload=args.reload,
                proxy_headers=True, log_level="info")
    return 0


def cmd_migrate(args) -> int:
    from .db import migrate

    settings = _settings(args)
    settings.ensure_dirs()
    version = migrate(settings.db_path, settings.backups_dir)
    print(f"Database at schema version {version}: {settings.db_path}")
    return 0


def cmd_scan(args) -> int:
    """Run the OCR pipeline on image files and print what MedPi would pre-fill."""

    from .ocr.engines import get_engine
    from .ocr.pipeline import analyze
    from .services.photos import decode_image

    settings = _settings(args)
    engine = get_engine(args.engine or settings.ocr_engine, settings.tesseract_cmd, settings.tesseract_lang)
    results = []
    for path in args.images:
        image = decode_image(Path(path).read_bytes())
        analysis = analyze(image, engine, date_order=args.date_order, try_rotations=not args.no_rotate)
        if args.json:
            results.append({"image": path, **analysis.as_dict()})
            continue
        print(f"\n{path}  [{analysis.engine}, {analysis.duration_ms} ms, {analysis.views} view(s)]")
        for key, guess in analysis.suggestions.items():
            extra = f" ({guess.extra['label']})" if "label" in guess.extra else ""
            print(f"  {key:18s} {guess.value!s:28s}{extra}  conf={guess.confidence:.2f}  via {guess.source}")
            if key == "expiry":
                print(f"  {'':18s} tier={guess.extra.get('tier')}  choices: "
                      + ", ".join(f"{c['label']} ({c['score']:.2f}, {c['source']})" for c in guess.extra.get("choices", [])))
        if analysis.tags:
            print(f"  {'tags':18s} {', '.join(analysis.tags)}")
        for b in analysis.barcodes:
            print(f"  barcode            {b.format}: {b.text}")
        for w in analysis.warnings:
            print(f"  ! {w}")
        if args.verbose:
            print("  --- text ---")
            for line in analysis.lines:
                print(f"  [{line.view}] {line.confidence:.2f} {line.text}")
    if args.json:
        print(json.dumps(results, indent=2, default=str))
    return 0


def _month(value: str) -> str:
    return (value or "").strip()[:7]


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(q * (len(ordered) - 1))))]


def cmd_eval(args) -> int:
    """Measure expiry/name accuracy on labelled photos (CSV) or an exported training set (JSONL).

    Reports the research plan's metrics: top-1 and top-3 expiry accuracy at month precision,
    the false-confident rate (wrong answer with score >= 0.85), name accuracy and latency.
    """
    import time

    from .ocr.dates import extract_dates
    from .ocr.engines import get_engine
    from .ocr.fields import extract_fields
    from .ocr.pipeline import analyze
    from .ocr.types import TextLine
    from .services.photos import decode_image
    from .utils import normalize_name

    settings = _settings(args)
    labels = Path(args.labels)
    base = Path(args.images) if args.images else labels.parent
    cases = []
    if labels.suffix == ".jsonl":
        for line in labels.read_text().splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            lab = row.get("labels", {})
            cases.append({
                "image": row["image"],
                "expiry": (lab.get("expiry") or {}).get("final", ""),
                "name": (lab.get("name") or {}).get("final", ""),
                "lines": row.get("ocr_lines"),
            })
    else:
        with labels.open(newline="") as fh:
            for row in csv.DictReader(fh):
                cases.append({"image": row["image"], "expiry": row.get("expiry", ""), "name": row.get("name", "")})
    if not cases:
        print("No labelled cases found.")
        return 1
    engine = None if args.parser_only else get_engine(args.engine or settings.ocr_engine, settings.tesseract_cmd,
                                                       settings.tesseract_lang)
    n_exp = top1 = top3 = false_conf = no_answer = n_name = name_ok = 0
    latencies: list[float] = []
    for case in cases:
        started = time.monotonic()
        if args.parser_only:
            if not case.get("lines"):
                continue
            lines = [TextLine(l["text"], l.get("confidence", 1.0), tuple(l["box"]) if l.get("box") else None,
                              l.get("view", 0)) for l in case["lines"]]
            dates = extract_dates(lines, date_order=args.date_order)
            ranked = [(c.iso[:7], c.score) for c in dates.choices()]
            fields = extract_fields(lines)
            got_name = str(fields.name.value) if fields.name else ""
        else:
            image = decode_image((base / case["image"]).read_bytes())
            analysis = analyze(image, engine, date_order=args.date_order)
            exp = analysis.suggestions.get("expiry")
            ranked = [(c["date"][:7], c["score"]) for c in exp.extra["choices"]] if exp else []
            got_name = str(analysis.suggestions["name"].value) if "name" in analysis.suggestions else ""
        latencies.append(time.monotonic() - started)
        marks = []
        want = _month(case["expiry"])
        if want:
            n_exp += 1
            got = ranked[0][0] if ranked else ""
            hit1 = got == want
            hit3 = want in [r[0] for r in ranked[:3]]
            top1 += hit1
            top3 += hit3
            no_answer += not ranked
            if ranked and not hit1 and ranked[0][1] >= 0.85:
                false_conf += 1
                marks.append("FALSE-CONFIDENT")
            marks.append(f"expiry {'✓' if hit1 else ('top-3' if hit3 else '✗')} want {want} got {got or '—'}")
        if case["name"]:
            n_name += 1
            hit = normalize_name(case["name"]) == normalize_name(got_name)
            name_ok += hit
            marks.append(f"name {'✓' if hit else '✗'} want {case['name']!r} got {got_name!r}")
        print(f"{case['image']}: " + "; ".join(marks))
    print()
    if n_exp:
        print(f"Expiry top-1 (month level):   {top1}/{n_exp} = {top1 / n_exp:.0%}   (gate: ≥80%, then ≥90%)")
        print(f"Expiry in top-3 chips:        {top3}/{n_exp} = {top3 / n_exp:.0%}   (gate: ≥92%)")
        print(f"False-confident (wrong, ≥.85): {false_conf}/{n_exp} = {false_conf / n_exp:.1%}  (gate: ≤1%)")
        print(f"No date offered (manual):     {no_answer}/{n_exp} = {no_answer / n_exp:.0%}")
    if n_name:
        print(f"Name accuracy:                {name_ok}/{n_name} = {name_ok / n_name:.0%}")
    if latencies:
        print(f"Latency p50 / p90:            {_pct(latencies, .5):.2f} s / {_pct(latencies, .9):.2f} s")
    return 0


def cmd_bench(args) -> int:
    """Phase-0 benchmark: per-engine latency and peak memory on *this* machine (run it on the Pi)."""
    import resource
    import time

    from .ocr import barcodes
    from .ocr.engines import OcrEngine, RapidOcrEngine, TesseractEngine
    from .ocr.pipeline import analyze
    from .services.photos import decode_image

    settings = _settings(args)
    images = [decode_image(Path(p).read_bytes()) for p in args.images]
    engines: list[OcrEngine] = []
    wanted = ["rapidocr", "tesseract"] if args.engine == "all" else [args.engine]
    for name in wanted:
        try:
            engines.append(RapidOcrEngine() if name == "rapidocr" else TesseractEngine(settings.tesseract_cmd,
                                                                                         settings.tesseract_lang))
        except Exception as exc:
            print(f"{name}: unavailable ({exc})")

    def rss_mb() -> float:
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024

    if barcodes.HAVE_ZXING:
        t = []
        for img in images:
            started = time.monotonic()
            barcodes.decode(img)
            t.append(time.monotonic() - started)
        print(f"barcodes (zxing-cpp): p50 {_pct(t, .5) * 1000:.0f} ms, p90 {_pct(t, .9) * 1000:.0f} ms")
    for engine in engines:
        times = []
        for _ in range(args.repeat):
            for img in images:
                started = time.monotonic()
                analyze(img, engine, try_rotations=not args.no_rotate, focus=not args.no_focus)
                times.append(time.monotonic() - started)
        print(f"{engine.name:10s} full cascade: p50 {_pct(times, .5):.2f} s, p90 {_pct(times, .9):.2f} s "
              f"over {len(times)} runs · peak RSS so far {rss_mb():.0f} MB")
    return 0


def cmd_import_products(args) -> int:
    from .db import Database
    from .services import reference

    settings = _settings(args)
    settings.ensure_dirs()
    database = Database(settings.db_path, settings.backups_dir)
    with database.session() as db:
        n = reference.import_csv(db, Path(args.csv), args.source)
    print(f"Imported {n} products from {args.csv} as '{args.source}'.")
    return 0


def cmd_digest(args) -> int:
    from .db import Database
    from .services import alerts

    settings = _settings(args)
    database = Database(settings.db_path, settings.backups_dir)
    result = alerts.run_digest(database, settings, force=args.force, dry_run=args.dry_run)
    if result.get("text"):
        print(result.get("subject", ""))
        print()
        print(result["text"])
        print()
    print(result.get("reason") or result.get("results"))
    return 0


def cmd_backup(args) -> int:
    from .db import migrate
    from .services import backup

    settings = _settings(args)
    migrate(settings.db_path, settings.backups_dir)
    path = backup.create_backup(settings, with_photos=args.with_photos, label="manual")
    print(f"Backup written to {path}")
    return 0


def cmd_restore(args) -> int:
    from .services import backup

    settings = _settings(args)
    if not args.yes:
        answer = input(f"Replace the database in {settings.data_dir} with {args.archive}? Stop the server first. [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Cancelled.")
            return 1
    result = backup.restore_backup(settings, Path(args.archive))
    print(f"Restored database and {result['photos']} photo files. The previous database was saved in backups/.")
    return 0


def cmd_demo(args) -> int:
    from .db import Database
    from .services import demo, inventory

    settings = _settings(args)
    settings.ensure_dirs()
    database = Database(settings.db_path, settings.backups_dir)
    with database.session() as db:
        inventory.ensure_seed(db)
        if not demo.is_empty(db) and not args.force:
            print("The cabinet isn't empty; use --force to add the demo items anyway.")
            return 1
        n = demo.load_demo(db, date.today())
    print(f"Added {n} demo packages.")
    return 0


def cmd_status(args) -> int:
    from .db import Database
    from .services import inventory, notify, prefs, scanning

    settings = _settings(args)
    database = Database(settings.db_path, settings.backups_dir)
    with database.session() as db:
        summary = inventory.summary(db, date.today(), prefs.load(db))
    print(json.dumps({
        "version": __version__,
        "data_dir": str(settings.data_dir.resolve()),
        "ocr": scanning.engine_status(settings),
        "notification_channels": notify.configured_channels(settings),
        "access_code": bool(settings.access_code),
        "summary": summary,
    }, indent=2, default=str))
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="medpi", description="MedPi — photo-first home medicine cabinet")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--data-dir", help="data directory (default: $MEDPI_DATA_DIR or ./data)")
    parser.add_argument("--env", help="path to a .env file")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="run the web app")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--reload", action="store_true", help="auto-reload on code changes (development)")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("migrate", help="create/upgrade the database")
    p.set_defaults(func=cmd_migrate)

    p = sub.add_parser("scan", help="run OCR on photos and print the suggestions")
    p.add_argument("images", nargs="+")
    p.add_argument("--engine", choices=["auto", "rapidocr", "tesseract", "none"])
    p.add_argument("--date-order", default="DMY", choices=["DMY", "MDY"])
    p.add_argument("--no-rotate", action="store_true", help="don't retry rotated orientations")
    p.add_argument("--json", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true", help="print all recognised text")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("eval", help="measure OCR accuracy on labelled photos")
    p.add_argument("labels", help="CSV with image,expiry[,name] columns, or labels.jsonl from a training export")
    p.add_argument("--images", help="directory the image paths are relative to")
    p.add_argument("--engine", choices=["auto", "rapidocr", "tesseract"])
    p.add_argument("--date-order", default="DMY", choices=["DMY", "MDY"])
    p.add_argument("--parser-only", action="store_true",
                   help="re-run only the text parsers on stored OCR lines (JSONL) — fast iteration")
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("bench", help="measure OCR latency and memory on this machine (Phase 0)")
    p.add_argument("images", nargs="+")
    p.add_argument("--engine", default="all", choices=["all", "rapidocr", "tesseract"])
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--no-rotate", action="store_true")
    p.add_argument("--no-focus", action="store_true", help="skip the focus-crop pass")
    p.set_defaults(func=cmd_bench)

    p = sub.add_parser("import-products", help="import a product listing CSV (e.g. Singapore HSA register)")
    p.add_argument("csv")
    p.add_argument("--source", default="HSA", help="label for this listing (re-importing replaces it)")
    p.set_defaults(func=cmd_import_products)

    p = sub.add_parser("digest", help="compute (and send) the alert digest now")
    p.add_argument("--force", action="store_true", help="include alerts already notified")
    p.add_argument("--dry-run", action="store_true", help="print without sending")
    p.set_defaults(func=cmd_digest)

    p = sub.add_parser("backup", help="write a backup zip to data/backups")
    p.add_argument("--with-photos", action="store_true")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("restore", help="restore a backup zip (stop the server first)")
    p.add_argument("archive")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("demo", help="load sample data to try the app")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("status", help="show configuration and inventory counts")
    p.set_defaults(func=cmd_status)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
