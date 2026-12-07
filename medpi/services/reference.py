"""Reference product dictionary (e.g. Singapore HSA's register of therapeutic products).

Import a CSV once (``medpi import-products listing.csv --source HSA``); scans then match
OCR text against product names with a token index + token-set similarity, suggesting the
registered name, active ingredients, strength, form and manufacturer. Column names are
detected loosely, so other listings (openFDA NDC exports, ARTG, ...) work too.
"""

from __future__ import annotations

import csv
import re
import threading
from difflib import SequenceMatcher
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import ReferenceProduct
from ..ocr.types import TextLine
from ..utils import normalize_name

try:  # optional, much faster
    from rapidfuzz import fuzz as _rf_fuzz  # type: ignore
except Exception:  # pragma: no cover
    _rf_fuzz = None

FIELDS: dict[str, list[tuple[str, ...]]] = {
    "name": [("product", "name"), ("proprietary", "name"), ("brand", "name"), ("name",)],
    "licence_no": [("licen",), ("registration",), ("artg",), ("ndc",)],
    "active_ingredients": [("active",), ("ingredient",), ("generic",)],
    "strength": [("strength",)],
    "dosage_form": [("dosage", "form"), ("form",)],
    "manufacturer": [("manufacturer",), ("licence", "holder"), ("license", "holder"), ("labeler",), ("company",)],
    "country": [("country",)],
    "atc_code": [("atc",)],
}
_STOP = set(
    "TABLET TABLETS TAB CAPSULE CAPSULES CAP SYRUP SUSPENSION SOLUTION INJECTION CREAM OINTMENT GEL DROPS "
    "SPRAY ORAL FOR AND WITH THE FILM COATED MG MCG ML IU USP BP EP IP EXTENDED RELEASE MODIFIED".split()
)


def detect_columns(headers: list[str]) -> dict[str, str]:
    """Map our field names to CSV headers by keyword (first match wins, most specific first)."""
    lowered = {h: re.sub(r"[^a-z]+", " ", h.lower()) for h in headers}
    mapping: dict[str, str] = {}
    for field, patterns in FIELDS.items():
        for words in patterns:
            match = next((h for h, low in lowered.items() if all(w in low for w in words) and h not in mapping.values()),
                         None)
            if match:
                mapping[field] = match
                break
    return mapping


def import_csv(db: Session, path: Path, source: str) -> int:
    with path.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        mapping = detect_columns(reader.fieldnames or [])
        if "name" not in mapping:
            raise ValueError(f"Couldn't find a product-name column in {path.name}: {reader.fieldnames}")
        db.query(ReferenceProduct).filter(ReferenceProduct.source == source).delete()
        count = 0
        for row in reader:
            values = {field: " ".join((row.get(col) or "").split())[:300] for field, col in mapping.items()}
            if not values.get("name"):
                continue
            db.add(ReferenceProduct(source=source, name_key=normalize_name(values["name"]), **values))
            count += 1
            if count % 2000 == 0:
                db.flush()
    db.flush()
    _index.invalidate()
    return count


def counts(db: Session) -> list[tuple[str, int]]:
    return list(db.execute(select(ReferenceProduct.source, func.count()).group_by(ReferenceProduct.source)))


def _tokens(text: str) -> list[str]:
    return [t for t in normalize_name(text).upper().split() if len(t) >= 3 and t not in _STOP and not t.isdigit()]


def token_set_ratio(a: str, b: str) -> float:
    if _rf_fuzz is not None:
        return float(_rf_fuzz.token_set_ratio(a, b))
    ta, tb = set(a.split()), set(b.split())
    inter = " ".join(sorted(ta & tb))
    s2 = " ".join(sorted(ta & tb) + sorted(ta - tb)).strip()
    s3 = " ".join(sorted(ta & tb) + sorted(tb - ta)).strip()
    ratio = lambda x, y: SequenceMatcher(None, x, y).ratio() * 100  # noqa: E731
    return max(ratio(inter, s2), ratio(inter, s3), ratio(s2, s3)) if inter else ratio(s2, s3) * 0.6


class _Index:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._built_for: tuple | None = None
        self.products: list[dict] = []
        self.by_token: dict[str, list[int]] = {}

    def invalidate(self) -> None:
        with self._lock:
            self._built_for = None

    def ensure(self, db: Session) -> None:
        stamp = tuple(db.execute(select(func.count(ReferenceProduct.id), func.max(ReferenceProduct.id))).one())
        with self._lock:
            if self._built_for == stamp:
                return
            self.products, self.by_token = [], {}
            for row in db.scalars(select(ReferenceProduct)):
                idx = len(self.products)
                self.products.append({
                    "name": row.name, "key": " ".join(_tokens(row.name)), "active_ingredient": row.active_ingredients,
                    "strength": row.strength, "form": row.dosage_form.lower(), "brand": row.manufacturer,
                    "licence_no": row.licence_no, "source": row.source,
                })
                for tok in set(_tokens(row.name)):
                    self.by_token.setdefault(tok, []).append(idx)
            self._built_for = stamp

    def match(self, lines: list[TextLine], min_score: float = 85.0) -> dict | None:
        if not self.products:
            return None
        # Bigger text first: product names are usually the most prominent line.
        ordered = sorted(lines, key=lambda line: line.size, reverse=True)[:12]
        best: tuple[float, float, dict, str] | None = None
        for line in ordered:
            toks = _tokens(line.text)
            if not toks or max(len(t) for t in toks) < 4:
                continue
            key = " ".join(toks)
            candidates: set[int] = set()
            for tok in toks:
                hits = self.by_token.get(tok, [])
                if len(hits) <= 400:  # skip ultra-common tokens
                    candidates.update(hits)
            for idx in candidates:
                product = self.products[idx]
                score = token_set_ratio(key, product["key"])
                if score < min_score:
                    continue
                tie_break = SequenceMatcher(None, key, product["key"]).ratio()
                if best is None or (score, tie_break) > (best[0], best[1]):
                    best = (score, tie_break, product, line.text)
        if best is None:
            return None
        score, _tie, product, raw = best
        return {**product, "confidence": round(0.55 + 0.35 * (score - min_score) / (100 - min_score), 3),
                "score": score, "raw": raw}


_index = _Index()


def lookup_factory(db: Session):
    """Build the index (once per data change) and return a lookup usable without the session."""
    _index.ensure(db)
    if not _index.products:
        return None
    return _index.match
