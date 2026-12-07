"""Run the capture cascade for uploads, region re-scans and the optional Mac VLM fallback.

Every run is stored as a Scan row, so what the scanner proposed can later be compared with
what the person confirmed (the OCR feedback dataset).
"""

from __future__ import annotations

import json
from datetime import date

from PIL import Image

from ..config import Settings
from ..db import Database
from ..models import Barcode, Medicine, Photo, Scan
from ..ocr import pipeline, vlm
from ..ocr.barcodes import HAVE_ZXING
from ..ocr.engines import available_engines, get_engine
from ..ocr.fields import Guess
from ..ocr.redact import blur_boxes
from ..ocr.types import TextLine
from . import inventory, prefs, reference
from .photos import THUMB_SIDE, photo_url, store_photo


class ScanError(ValueError):
    pass


def engine_status(settings: Settings) -> dict:
    engine = get_engine(settings.ocr_engine, settings.tesseract_cmd, settings.tesseract_lang)
    return {
        "engine": engine.name,
        "label": engine.label,
        "available": available_engines(settings.tesseract_cmd),
        "barcodes": HAVE_ZXING,
        "vlm": bool(settings.vlm_url),
        "vlm_model": settings.vlm_model if settings.vlm_url else "",
        "redact": settings.redact,
    }


def _engine(settings: Settings):
    return get_engine(settings.ocr_engine, settings.tesseract_cmd, settings.tesseract_lang)


def _apply_redaction(settings: Settings, photo: Photo, boxes, source_size: tuple[int, int]) -> None:
    """Blur boxes (given in source-image pixels) in the stored photo and regenerate its thumbnail."""
    if not boxes or not settings.redact:
        return
    path = settings.photos_dir / photo.filename
    with Image.open(path) as stored:
        img = stored.convert("RGB")
    sx, sy = img.width / source_size[0], img.height / source_size[1]
    blur_boxes(img, [(x0 * sx, y0 * sy, x1 * sx, y1 * sy) for x0, y0, x1, y1 in boxes])
    img.save(path, "JPEG", quality=88, optimize=True)
    if photo.thumb:
        thumb = img.copy()
        thumb.thumbnail((THUMB_SIDE, THUMB_SIDE), Image.Resampling.LANCZOS)
        thumb.save(settings.photos_dir / photo.thumb, "JPEG", quality=80, optimize=True)
    photo.redacted = True


def _save_scan(db, photo_id: int, analysis: pipeline.Analysis, engine_label: str) -> Scan:
    expiry: Guess | None = analysis.suggestions.get("expiry")
    name: Guess | None = analysis.suggestions.get("name")
    scan = Scan(
        photo_id=photo_id,
        engine=engine_label,
        duration_ms=analysis.duration_ms,
        raw_text=analysis.raw_text,
        result_json=json.dumps(analysis.as_dict()),
        expiry_guess=date.fromisoformat(expiry.value) if expiry else None,
        expiry_precision=expiry.extra.get("precision", "") if expiry else "",
        expiry_confidence=expiry.confidence if expiry else None,
        name_guess=str(name.value) if name else "",
        name_confidence=name.confidence if name else None,
    )
    db.add(scan)
    db.flush()
    return scan


def scan_photo(database: Database, settings: Settings, data: bytes, kind: str = "other") -> dict:
    # 1. Store the photo and read what we need from the DB, then release the write lock
    #    before the (slow) OCR step.
    with database.session() as db:
        photo, image = store_photo(db, settings.photos_dir, data, kind)
        photo_id = photo.id
        p = prefs.load(db)
        known = inventory.medicine_choices(db)
        barcode_map: dict[str, dict] = {}
        for row in db.query(Barcode).all():
            med = row.medicine
            barcode_map[row.code] = {
                "medicine_id": med.id, "name": med.name, "strength": med.strength, "form": med.form,
                "active_ingredient": med.active_ingredient, "brand": med.brand,
                "quantity": row.pack_quantity, "unit": row.unit,
            }
        reference_lookup = reference.lookup_factory(db)

    # 2. Analyse (no DB session held).
    analysis = pipeline.analyze(
        image,
        _engine(settings),
        date_order=p.date_order,
        today=date.today(),
        known_medicines=known,
        barcode_lookup=barcode_map.get,
        reference_lookup=reference_lookup,
        try_rotations=settings.ocr_try_rotations,
    )

    # 3. Blur personal data in the stored photo, persist the scan.
    with database.session() as db:
        photo = db.get(Photo, photo_id)
        _apply_redaction(settings, photo, analysis.redaction_boxes, image.size)
        scan = _save_scan(db, photo_id, analysis, analysis.engine)
        matched = None
        if analysis.matched_medicine_id:
            med = db.get(Medicine, analysis.matched_medicine_id)
            if med is not None:
                matched = {"id": med.id, "name": med.name, "strength": med.strength, "form": med.form}
        return {
            "scan_id": scan.id,
            "photo": {"id": photo.id, "url": photo_url(photo), "thumb_url": photo_url(photo, thumb=True),
                      "kind": photo.kind, "redacted": photo.redacted, "width": photo.width, "height": photo.height},
            "matched_medicine": matched,
            **analysis.as_dict(),
        }


def _load_photo(database: Database, settings: Settings, scan_id: int) -> tuple[int, Image.Image, str]:
    with database.session() as db:
        scan = db.get(Scan, scan_id)
        if scan is None:
            raise inventory.NotFound(f"Scan {scan_id} not found")
        photo = scan.photo
        path = settings.photos_dir / photo.filename
        p = prefs.load(db)
    if not path.is_file():
        raise ScanError("The photo for this scan is no longer stored.")
    with Image.open(path) as img:
        return photo.id, img.convert("RGB"), p.date_order


def _crop(image: Image.Image, box: list[float] | None) -> tuple[Image.Image, tuple[int, int]]:
    if not box:
        return image, (0, 0)
    x0, y0, x1, y1 = box
    left, top = int(x0 * image.width), int(y0 * image.height)
    return image.crop((left, top, int(x1 * image.width), int(y1 * image.height))), (left, top)


def _result(scan: Scan, analysis: pipeline.Analysis) -> dict:
    expiry = analysis.suggestions.get("expiry")
    return {
        "scan_id": scan.id,
        "expiry": expiry.as_dict() if expiry else None,
        "lines": [line.as_dict() for line in analysis.lines],
        "warnings": analysis.warnings,
        "duration_ms": analysis.duration_ms,
    }


def scan_region(database: Database, settings: Settings, scan_id: int, box: list[float]) -> dict:
    """Re-read the area the person drew around the date (step 6 of the cascade)."""
    photo_id, image, date_order = _load_photo(database, settings, scan_id)
    crop, (left, top) = _crop(image, box)
    analysis = pipeline.analyze_region(crop, _engine(settings), date_order=date_order, today=date.today())
    with database.session() as db:
        photo = db.get(Photo, photo_id)
        boxes = [(x0 + left, y0 + top, x1 + left, y1 + top) for x0, y0, x1, y1 in analysis.redaction_boxes]
        _apply_redaction(settings, photo, boxes, image.size)
        scan = _save_scan(db, photo_id, analysis, f"{analysis.engine}:region")
        return _result(scan, analysis)


def ask_vlm(database: Database, settings: Settings, scan_id: int, box: list[float] | None = None) -> dict:
    """Send the (cropped) photo to the vision model on the Mac, then parse its transcript."""
    if not settings.vlm_url:
        raise ScanError("No vision model is configured (set MEDPI_VLM_URL).")
    photo_id, image, date_order = _load_photo(database, settings, scan_id)
    crop, _offset = _crop(image, box)
    try:
        transcript = vlm.transcribe(crop, settings.vlm_url, settings.vlm_model, settings.vlm_timeout)
    except vlm.VlmError as exc:
        raise ScanError(str(exc)) from exc
    dates = vlm.parse_transcript(transcript, date_order=date_order, today=date.today())
    suggestions: dict[str, Guess] = {}
    expiry = pipeline.expiry_guess(dates)
    if expiry is not None:
        expiry.extra["tier"] = "choose" if expiry.extra.get("tier") == "confident" else expiry.extra.get("tier")
        suggestions["expiry"] = expiry
    lines = [TextLine(f"{k}: {v}", 1.0) for k, v in transcript.items() if v]
    analysis = pipeline.Analysis(engine="vlm", duration_ms=0, lines=lines, barcodes=[], dates=dates,
                                 suggestions=suggestions,
                                 warnings=[] if expiry else ["The model couldn't read an expiry date either."])
    with database.session() as db:
        scan = _save_scan(db, photo_id, analysis, f"vlm:{settings.vlm_model}")
        result = _result(scan, analysis)
        result["transcript"] = transcript
        return result
