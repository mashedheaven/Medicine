"""Photo → suggestions: the capture cascade.

1. Barcodes: GS1 DataMatrix / Digital Link carry the exact expiry; other QR codes may
   carry free text (India's Schedule H2 codes) that the text parsers read.
2. OCR the whole photo; retry sideways orientations when no date is found confidently.
3. Focus pass: crop around the EXP label (or the best date), upscale it and read it again
   raw, with CLAHE and with dot-joining. Independent readings that agree raise confidence.
4. Parse with the date/field rules and return *ranked choices* — the person confirms.

Personal data on dispensing labels (patient name, NRIC) is detected before any parsing,
excluded from all text, and returned as boxes so the stored photo can be blurred.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from PIL import Image

from ..utils import format_expiry
from . import barcodes as bc
from .dates import DateExtraction, extract_dates, keyword_boxes
from .engines import OcrEngine
from .fields import UNIT_FOR_FORM, Guess, extract_fields
from .preprocess import clahe, fit, join_dots, upscale
from .quality import MESSAGES, assess
from .redact import find_personal_lines
from .types import TextLine

log = logging.getLogger(__name__)

Box = tuple[float, float, float, float]

# OCR is CPU/RAM heavy on a Pi: run one job at a time (configurable).
_semaphore = threading.BoundedSemaphore(1)


def set_concurrency(n: int) -> None:
    global _semaphore
    _semaphore = threading.BoundedSemaphore(max(1, n))


@dataclass
class View:
    """An image the OCR engine read, and how to map its boxes back to the source photo."""

    image: Image.Image
    to_source: Callable[[Box], Box]
    label: str


def _rotation_transform(angle: int, w: int, h: int, scale: float) -> Callable[[Box], Box]:
    """Inverse of PIL's counter-clockwise rotate(angle, expand=True) on a w×h image, then scale."""

    def point(x: float, y: float) -> tuple[float, float]:
        if angle == 90:
            return w - y, x
        if angle == 270:
            return y, h - x
        if angle == 180:
            return w - x, h - y
        return x, y

    def to_source(box: Box) -> Box:
        (ax, ay), (bx, by) = point(box[0], box[1]), point(box[2], box[3])
        return (min(ax, bx) * scale, min(ay, by) * scale, max(ax, bx) * scale, max(ay, by) * scale)

    return to_source


def _crop_transform(parent: View, ox: float, oy: float, factor: float) -> Callable[[Box], Box]:
    def to_source(box: Box) -> Box:
        return parent.to_source((box[0] / factor + ox, box[1] / factor + oy, box[2] / factor + ox, box[3] / factor + oy))

    return to_source


@dataclass
class Analysis:
    engine: str
    duration_ms: int
    lines: list[TextLine]
    barcodes: list[bc.BarcodeHit]
    dates: DateExtraction
    suggestions: dict[str, Guess]
    tags: list[str] = field(default_factory=list)
    matched_medicine_id: int | None = None
    barcode_code: str | None = None
    views: int = 1
    warnings: list[str] = field(default_factory=list)
    quality: dict = field(default_factory=dict)
    redaction_boxes: list[Box] = field(default_factory=list)  # in source-image pixels

    @property
    def raw_text(self) -> str:
        return "\n".join("[redacted]" if line.redacted else line.text for line in self.lines)

    def as_dict(self) -> dict:
        return {
            "engine": self.engine,
            "duration_ms": self.duration_ms,
            "views": self.views,
            "suggestions": {k: v.as_dict() for k, v in self.suggestions.items()},
            "tags": self.tags,
            "matched_medicine_id": self.matched_medicine_id,
            "barcode": self.barcode_code,
            "barcodes": [b.as_dict() for b in self.barcodes],
            "dates": self.dates.as_dict(),
            "lines": [line.as_dict() for line in self.lines],
            "warnings": self.warnings,
            "quality": self.quality,
            "redacted": bool(self.redaction_boxes),
        }


def _good_enough(dates: DateExtraction) -> bool:
    return dates.best is not None and dates.best.score >= 0.85


def _confident(dates: DateExtraction) -> bool:
    return dates.best is not None and dates.best.score >= 0.85 and dates.best.agreement >= 2


def _recognize(engine: OcrEngine, image: Image.Image, view: int, warnings: list[str]) -> list[TextLine]:
    try:
        found = engine.recognize(image)
    except Exception as exc:  # pragma: no cover - engine failures
        log.exception("OCR failed")
        warnings.append(f"OCR failed: {exc}")
        return []
    for line in found:
        line.view = view
    return found


def _iou(a: Box, b: Box) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def _focus_regions(lines: list[TextLine], views: list[View], dates: DateExtraction) -> list[tuple[int, Box, float]]:
    """Crops worth re-reading: around EXP labels, else around the best date found."""
    anchors: list[tuple[int, Box]] = []
    for idx, _kind, kbox in keyword_boxes(lines):
        line = lines[idx]
        if not line.redacted and 0 <= line.view < len(views):
            anchors.append((line.view, kbox))
    if not anchors and dates.best is not None:
        line = dates.line_of(dates.best)
        if line is not None and line.box is not None and not line.vertical and 0 <= line.view < len(views):
            anchors.append((line.view, line.box))
    regions: list[tuple[int, Box, float]] = []
    for v, (x0, y0, x1, y1) in anchors:
        h = max(4.0, y1 - y0)
        w_img, h_img = views[v].image.size
        box = (max(0.0, x0 - 0.6 * h), max(0.0, y0 - 1.5 * h), min(w_img, x1 + 14 * h), min(h_img, y1 + 3 * h))
        if any(rv == v and _iou(box, rb) > 0.5 for rv, rb, _ in regions):
            continue
        regions.append((v, box, h))
    return regions[:2]


def read_region(engine: OcrEngine, parent: View, box: Box, text_height: float | None, views: list[View],
                lines: list[TextLine], warnings: list[str], stop: Callable[[], bool]) -> None:
    """Crop, upscale and read a region with raw / CLAHE / dot-joined variants."""
    x0, y0, x1, y1 = (int(round(v)) for v in box)
    crop = parent.image.crop((x0, y0, x1, y1))
    if crop.width < 8 or crop.height < 8:
        return
    target = 56.0  # pixels of text height the recogniser likes
    factor = target / text_height if text_height else max(1.0, 900 / max(crop.size))
    factor = max(1.0, min(4.0, factor))
    big = upscale(crop, factor)
    f = big.width / crop.width
    for label, variant in (("crop", big), ("clahe", clahe(big)), ("dots", join_dots(big))):
        views.append(View(variant, _crop_transform(parent, x0, y0, f), f"{parent.label}+{label}"))
        lines.extend(_recognize(engine, variant, len(views) - 1, warnings))
        if stop():
            return


def analyze(
    image: Image.Image,
    engine: OcrEngine,
    *,
    date_order: str = "DMY",
    today: date | None = None,
    known_medicines: list[dict] | None = None,
    barcode_lookup: Callable[[str], dict | None] | None = None,
    reference_lookup: Callable[[list[TextLine]], dict | None] | None = None,
    try_rotations: bool = True,
    focus: bool = True,
    max_side: int = 1600,
    time_budget_s: float = 60.0,
) -> Analysis:
    started = time.monotonic()
    today = today or date.today()
    warnings: list[str] = []
    quality = assess(image)

    hits = bc.decode(image)
    gs1 = next((h for h in hits if h.expiry), None)
    us_origin = any(h.gtin and bc.is_us_gtin(h.gtin) for h in hits)
    code_lines = [TextLine(t, 0.99, None, view=-1) for h in hits for t in h.text_lines()]

    lines: list[TextLine] = []
    views: list[View] = []

    def parse() -> DateExtraction:
        return extract_dates(code_lines + lines, date_order=date_order, today=today, us_origin=us_origin)

    def out_of_time() -> bool:
        return time.monotonic() - started > time_budget_s

    dates = parse()
    if engine.name == "none":
        warnings.append("No OCR engine is installed on the server, so text could not be read automatically.")
    else:
        base = fit(image, max_side)
        scale = image.width / base.width
        with _semaphore:
            angles = [0]
            # Side panels are often printed sideways; skip when a 2D code already gave the date.
            if try_rotations and gs1 is None:
                angles += [90, 270, 180]
            for angle in angles:
                if views and (out_of_time() or _good_enough(dates)):
                    break
                img = base if angle == 0 else base.rotate(angle, expand=True)
                views.append(View(img, _rotation_transform(angle, base.width, base.height, scale), f"rot{angle}"))
                lines.extend(_recognize(engine, img, len(views) - 1, warnings))
                dates = parse()
            if focus and gs1 is None and not out_of_time():
                for v, box, h in _focus_regions(lines, views, dates):
                    def stop() -> bool:
                        nonlocal dates
                        dates = parse()
                        return _confident(dates) or out_of_time()

                    read_region(engine, views[v], box, h, views, lines, warnings, stop)
                    if _confident(dates) or out_of_time():
                        break
        if not lines:
            warnings.append("No text was found.")

    # Privacy first: personal lines are excluded from every parser and blurred later.
    personal = find_personal_lines(lines)
    for i in personal:
        lines[i].redacted = True
    if personal:
        dates = parse()
    redaction_boxes = [
        views[line.view].to_source(line.box)
        for line in lines
        if line.redacted and line.box is not None and 0 <= line.view < len(views)
    ]

    visible = [line for line in lines if not line.redacted] + code_lines
    fields = extract_fields(visible, known_medicines)
    suggestions: dict[str, Guess] = {}
    for key in ("name", "active_ingredient", "strength", "form", "batch", "brand", "storage"):
        guess = getattr(fields, key)
        if guess is not None:
            suggestions[key] = guess
    if fields.quantity is not None:
        suggestions["quantity"] = fields.quantity
        suggestions["unit"] = Guess(fields.quantity.extra.get("unit", ""), fields.quantity.confidence)
    elif fields.form is not None and fields.form.value in UNIT_FOR_FORM:
        suggestions["unit"] = Guess(UNIT_FOR_FORM[fields.form.value], 0.4)

    matched_medicine_id = fields.matched_medicine_id
    if reference_lookup and not matched_medicine_id:
        ref = reference_lookup(visible)
        if ref:
            name = suggestions.get("name")
            if name is None or name.source == "ocr":
                suggestions["name"] = Guess(ref["name"], ref["confidence"], source="reference", raw=ref.get("raw", ""),
                                            alternatives=[name.value] if name else [])
            for key in ("active_ingredient", "strength", "form", "brand"):
                if ref.get(key) and (key not in suggestions or suggestions[key].confidence < ref["confidence"]):
                    suggestions[key] = Guess(ref[key], ref["confidence"], source="reference")

    expiry = expiry_guess(dates, gs1)
    if expiry is not None:
        suggestions["expiry"] = expiry
    if dates.mfg is not None:
        suggestions["mfg_date"] = Guess(
            dates.mfg.value.isoformat(), 0.6, raw=dates.mfg.raw,
            extra={"precision": dates.mfg.precision, "label": dates.mfg.label},
        )

    barcode_code = None
    for hit in hits:
        if hit.batch and (suggestions.get("batch") is None or suggestions["batch"].source != "barcode"):
            suggestions["batch"] = Guess(hit.batch, 0.98, source="barcode", raw=hit.text)
        # Remember products by GTIN, or by linear codes (PZN, Code 128...). 2D codes without a
        # GTIN are usually serialised per pack, so they can't identify the product.
        linear = not any(k in hit.format for k in ("Matrix", "QR", "Aztec", "PDF417", "MaxiCode"))
        if barcode_code is None and (hit.gtin or linear):
            barcode_code = hit.code
        if barcode_lookup and hit.code:
            known = barcode_lookup(hit.code)
            if known:
                matched_medicine_id = known["medicine_id"]
                suggestions["name"] = Guess(known["name"], 0.97, source="barcode", raw=hit.text)
                for key in ("strength", "form", "active_ingredient", "brand"):
                    if known.get(key):
                        suggestions[key] = Guess(known[key], 0.95, source="barcode")
                if known.get("quantity"):
                    suggestions["quantity"] = Guess(known["quantity"], 0.9, source="barcode",
                                                    extra={"unit": known.get("unit", "")})
                    if known.get("unit"):
                        suggestions["unit"] = Guess(known["unit"], 0.9, source="barcode")
                barcode_code = hit.code

    if "expiry" not in suggestions and engine.name != "none":
        reasons = [MESSAGES[i] for i in ("dark", "overexposed", "glare", "blurry") if i in quality["issues"]]
        if "dark" in quality["issues"] and "blurry" in quality["issues"]:
            reasons = [r for r in reasons if r != MESSAGES["blurry"]]
        if reasons:
            warnings.extend(reasons[:2])
        elif lines:
            warnings.append("Text was read, but no expiry date in it. Photograph the side with “EXP” close up, "
                            "or draw a box around the date.")
    if personal:
        warnings.append("Personal details (patient name / NRIC) were found and will be blurred in the saved photo.")

    return Analysis(
        engine=engine.name,
        duration_ms=int((time.monotonic() - started) * 1000),
        lines=lines,
        barcodes=hits,
        dates=dates,
        suggestions=suggestions,
        tags=fields.tags,
        matched_medicine_id=matched_medicine_id,
        barcode_code=barcode_code,
        views=len(views),
        warnings=warnings,
        quality=quality,
        redaction_boxes=redaction_boxes,
    )


def expiry_guess(dates: DateExtraction, gs1: bc.BarcodeHit | None = None) -> Guess | None:
    """Ranked expiry choices with a tier; the person always confirms one."""
    choices = [
        {"date": c.value.isoformat(), "precision": c.precision, "label": c.label, "score": round(c.score, 3),
         "source": c.source, "notes": c.notes, "alternate": c.alternate, "raw": c.raw}
        for c in dates.choices()
    ]
    tier = dates.tier
    if gs1 is not None and gs1.expiry is not None:
        gs1_choice = {"date": gs1.expiry.isoformat(), "precision": gs1.expiry_precision,
                      "label": format_expiry(gs1.expiry, gs1.expiry_precision), "score": 0.99, "source": "gs1",
                      "notes": ["read from the 2D barcode"], "alternate": False, "raw": gs1.text}
        choices = [gs1_choice] + [c for c in choices if c["date"] != gs1_choice["date"]][:2]
        tier = "confident"
    if not choices:
        return None
    top = choices[0]
    return Guess(
        top["date"], top["score"], source="barcode" if top["source"] == "gs1" else top["source"], raw=top["raw"],
        alternatives=[c["label"] for c in choices[1:]],
        extra={"precision": top["precision"], "label": top["label"], "notes": top["notes"], "tier": tier,
               "choices": choices},
    )


def analyze_region(image: Image.Image, engine: OcrEngine, *, date_order: str = "DMY",
                   today: date | None = None) -> Analysis:
    """Re-read an area the person drew around the date: upscale + three variants, no rotations."""
    started = time.monotonic()
    warnings: list[str] = []
    hits = bc.decode(image)
    gs1 = next((h for h in hits if h.expiry), None)
    root = View(image, lambda box: box, "region")
    views, lines = [root], []
    if engine.name == "none":
        warnings.append("No OCR engine is installed on the server.")
    else:
        with _semaphore:
            read_region(engine, root, (0, 0, image.width, image.height), None, views, lines, warnings, lambda: False)
    for i in find_personal_lines(lines):
        lines[i].redacted = True
    dates = extract_dates(lines, date_order=date_order, today=today or date.today(),
                          us_origin=any(h.gtin and bc.is_us_gtin(h.gtin) for h in hits))
    suggestions: dict[str, Guess] = {}
    expiry = expiry_guess(dates, gs1)
    if expiry is not None:
        suggestions["expiry"] = expiry
    elif engine.name != "none":
        warnings.append("Still no date in that area. Try a sharper close-up, or type the date.")
    return Analysis(
        engine=engine.name, duration_ms=int((time.monotonic() - started) * 1000), lines=lines, barcodes=hits,
        dates=dates, suggestions=suggestions, views=len(views) - 1, warnings=warnings,
        redaction_boxes=[views[l.view].to_source(l.box) for l in lines if l.redacted and l.box and l.view < len(views)],
    )
