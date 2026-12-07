"""Backups (DB snapshot ± photos), restore, CSV export and the OCR training-data export."""

from __future__ import annotations

import csv
import io
import json
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import date, datetime
from pathlib import Path, PurePosixPath

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import __version__
from ..config import Settings
from ..db import copy_db_file, schema_version
from ..models import OcrFeedback, Package, Photo, Scan
from ..utils import format_qty
from .prefs import Prefs

BACKUP_PREFIX = "medpi-"


def create_backup(settings: Settings, with_photos: bool = False, label: str = "manual") -> Path:
    settings.backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = settings.backups_dir / f"{BACKUP_PREFIX}{label}-{stamp}.zip"
    partial = target.with_suffix(".zip.part")
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp) / "medpi.db"
        copy_db_file(settings.db_path, snapshot)
        with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(snapshot, "medpi.db")
            manifest = {
                "app": "medpi",
                "version": __version__,
                "created": datetime.now().isoformat(timespec="seconds"),
                "schema_version": schema_version(snapshot),
                "photos": with_photos,
            }
            zf.writestr("manifest.json", json.dumps(manifest, indent=2))
            if with_photos and settings.photos_dir.exists():
                for f in sorted(settings.photos_dir.rglob("*")):
                    if f.is_file():
                        arc = "photos/" + f.relative_to(settings.photos_dir).as_posix()
                        zf.write(f, arc, compress_type=zipfile.ZIP_STORED)  # JPEGs don't compress
    partial.replace(target)
    return target


def list_backups(settings: Settings) -> list[dict]:
    if not settings.backups_dir.exists():
        return []
    files = sorted(settings.backups_dir.glob(f"{BACKUP_PREFIX}*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
    return [
        {"name": f.name, "size": f.stat().st_size, "created": datetime.fromtimestamp(f.stat().st_mtime)}
        for f in files
    ]


def prune_backups(settings: Settings, keep: int, label: str = "nightly") -> int:
    files = sorted(settings.backups_dir.glob(f"{BACKUP_PREFIX}{label}-*.zip"), key=lambda p: p.stat().st_mtime,
                   reverse=True)
    removed = 0
    for f in files[max(0, keep):]:
        f.unlink(missing_ok=True)
        removed += 1
    return removed


def backup_path(settings: Settings, name: str) -> Path | None:
    """Resolve a backup file name safely (no path traversal)."""
    if "/" in name or "\\" in name or not name.startswith(BACKUP_PREFIX) or not name.endswith(".zip"):
        return None
    path = settings.backups_dir / name
    return path if path.is_file() else None


def restore_backup(settings: Settings, archive: Path) -> dict:
    """Replace the database (and photos, if included) with a backup. Stop the server first."""
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
        if "medpi.db" not in names:
            raise ValueError("Not a MedPi backup: medpi.db missing")
        for name in names:
            p = PurePosixPath(name)
            if p.is_absolute() or ".." in p.parts:
                raise ValueError(f"Unsafe path in archive: {name}")
        with tempfile.TemporaryDirectory() as tmp:
            zf.extract("medpi.db", tmp)
            candidate = Path(tmp) / "medpi.db"
            con = sqlite3.connect(candidate)
            try:
                ok = con.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                con.close()
            if ok != "ok":
                raise ValueError(f"Backup database failed integrity check: {ok}")
            settings.ensure_dirs()
            if settings.db_path.exists():
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                copy_db_file(settings.db_path, settings.backups_dir / f"pre-restore-{stamp}.db")
            # Write through SQLite's backup API rather than copying files: it takes the right
            # locks and handles the WAL, so the live database is never left half-replaced.
            src = sqlite3.connect(candidate)
            dest = sqlite3.connect(settings.db_path, timeout=30)
            try:
                src.backup(dest)
            finally:
                dest.close()
                src.close()
        photos = [n for n in names if n.startswith("photos/") and not n.endswith("/")]
        for name in photos:
            dest = settings.photos_dir / PurePosixPath(name).relative_to("photos")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(name) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
    return {"database": True, "photos": len(photos)}


# ------------------------------------------------------------------ exports

CSV_COLUMNS = [
    "medicine", "active_ingredient", "strength", "form", "brand", "tags", "location", "person",
    "quantity_remaining", "quantity_total", "unit", "expiry", "expiry_precision", "expiry_source",
    "effective_expiry", "status", "state", "days_left", "batch_number", "mfg_date", "opened_on", "pao_days",
    "price", "notes", "package_id",
]


def export_csv(db: Session, today: date, p: Prefs, include_inactive: bool = True) -> str:
    stmt = select(Package)
    if not include_inactive:
        stmt = stmt.where(Package.status == "active")
    rows = sorted(db.scalars(stmt), key=lambda pkg: (pkg.medicine.name.lower(), pkg.expiry_date or date.max))
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(CSV_COLUMNS)
    for pkg in rows:
        m = pkg.medicine
        writer.writerow([
            m.name, m.active_ingredient, m.strength, m.form, m.brand, ", ".join(m.tag_names),
            pkg.location.name if pkg.location else "", pkg.person.name if pkg.person else "",
            format_qty(pkg.quantity_remaining), format_qty(pkg.quantity_total), pkg.unit,
            pkg.expiry_date.isoformat() if pkg.expiry_date else "", pkg.expiry_precision, pkg.expiry_source,
            pkg.effective_expiry.isoformat() if pkg.effective_expiry else "", pkg.status,
            pkg.state(today, p.warn_days), "" if pkg.days_left(today) is None else pkg.days_left(today),
            pkg.batch_number, pkg.mfg_date.isoformat() if pkg.mfg_date else "",
            pkg.opened_on.isoformat() if pkg.opened_on else "", pkg.pao_days or "",
            "" if pkg.price is None else f"{pkg.price:.2f}", pkg.notes, pkg.id,
        ])
    return buf.getvalue()


def training_data_zip(db: Session, settings: Settings) -> Path:
    """Photos + OCR output + what people actually saved, as labels.jsonl (for fine-tuning)."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = settings.backups_dir / f"training-data-{stamp}.zip"
    settings.backups_dir.mkdir(parents=True, exist_ok=True)
    feedback: dict[int, list[OcrFeedback]] = {}
    for fb in db.scalars(select(OcrFeedback).where(OcrFeedback.scan_id.is_not(None))):
        feedback.setdefault(fb.scan_id, []).append(fb)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        lines = []
        for scan in db.scalars(select(Scan).where(Scan.id.in_(feedback.keys()))):
            photo: Photo = scan.photo
            src = settings.photos_dir / photo.filename
            if not src.is_file():
                continue
            arc = f"images/{photo.id}.jpg"
            zf.write(src, arc, compress_type=zipfile.ZIP_STORED)
            labels = {fb.field: {"predicted": fb.predicted, "final": fb.final, "accepted": fb.accepted,
                                 "confidence": fb.confidence} for fb in feedback[scan.id]}
            lines.append(json.dumps({
                "image": arc, "photo_kind": photo.kind, "engine": scan.engine, "ocr_lines": scan.result.get("lines", []),
                "labels": labels,
            }))
        zf.writestr("labels.jsonl", "\n".join(lines) + ("\n" if lines else ""))
        zf.writestr("README.txt", (
            "MedPi OCR training data\n\n"
            "labels.jsonl: one JSON object per photo with the OCR lines (text, confidence, box)\n"
            "and, per field, what the pipeline predicted vs. what the person saved.\n"
            "Use it to evaluate the parser (medpi eval) or fine-tune a date-region detector.\n"
        ))
    return target
