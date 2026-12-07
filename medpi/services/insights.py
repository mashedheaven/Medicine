"""Household analytics: upcoming expiries, waste, and how well the OCR is doing."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import OcrFeedback, Package, Scan
from ..utils import MONTH_ABBR
from . import inventory
from .prefs import Prefs

FIELD_LABELS = {
    "expiry": "Expiry date",
    "name": "Name",
    "strength": "Strength",
    "form": "Form",
    "active_ingredient": "Active ingredient",
    "batch": "Batch number",
}


def nice_ceiling(n: int) -> int:
    """Round a count up to a clean axis maximum (1, 2, 4, 6, 8, 10, 20, 40...)."""
    if n <= 1:
        return 1
    magnitude = 1
    while magnitude * 10 < n:
        magnitude *= 10
    for m in (1, 2, 4, 6, 8, 10):
        if m * magnitude >= n:
            return m * magnitude
    return 10 * magnitude


def _expired_when_discarded(pkg: Package) -> bool:
    if "expir" in (pkg.status_reason or "").lower():
        return True
    if pkg.expiry_date and pkg.status_changed_at:
        return pkg.expiry_date < pkg.status_changed_at.date()
    return False


def compute(db: Session, today: date, p: Prefs) -> dict:
    active = inventory.active_packages(db)
    year_ago = today - timedelta(days=365)

    # Upcoming expiries: overdue + the next 12 months.
    timeline = []
    overdue = sum(1 for pkg in active if pkg.effective_expiry and pkg.effective_expiry < today)
    timeline.append({"label": "Exp.", "full": "Already expired", "count": overdue, "kind": "expired"})
    y, m = today.year, today.month
    for _ in range(12):
        count = sum(1 for pkg in active if pkg.effective_expiry and pkg.effective_expiry >= today
                    and (pkg.effective_expiry.year, pkg.effective_expiry.month) == (y, m))
        timeline.append({"label": MONTH_ABBR[m], "full": f"{MONTH_ABBR[m]} {y}", "count": count,
                         "kind": "month", "year": y, "month": m})
        m += 1
        if m > 12:
            y, m = y + 1, 1

    # What happened to packages that left the cabinet in the last year.
    finished = list(db.scalars(
        select(Package).where(Package.status.in_(("used_up", "discarded")), Package.status_changed_at.is_not(None))
    ))
    finished = [pkg for pkg in finished if pkg.status_changed_at.date() >= year_ago]
    used_up = [pkg for pkg in finished if pkg.status == "used_up"]
    discarded = [pkg for pkg in finished if pkg.status == "discarded"]
    wasted = [pkg for pkg in discarded if _expired_when_discarded(pkg)]
    waste_rate = (len(wasted) / len(finished)) if finished else None
    value_wasted = sum(pkg.price for pkg in wasted if pkg.price)
    wasted_by_tag = Counter(tag for pkg in wasted for tag in (pkg.medicine.tag_names or ["untagged"]))
    wasted_by_medicine = Counter(pkg.medicine.name for pkg in wasted)
    reasons = Counter((pkg.status_reason or "No reason").strip() or "No reason" for pkg in discarded)

    # Unopened packs that will expire soon: candidates to give away or use first.
    unopened_soon = [
        pkg for pkg in active
        if pkg.expiry_state(today, p.warn_days) in ("expiring", "expired")
        and pkg.quantity_total and pkg.quantity_remaining == pkg.quantity_total
    ]

    by_location = Counter(pkg.location.label if pkg.location else "No location" for pkg in active)
    by_person = Counter(pkg.person.name if pkg.person else "Shared" for pkg in active)
    by_tag = Counter(tag for pkg in active for tag in pkg.medicine.tag_names)

    # OCR accuracy from the feedback loop.
    stats: dict[str, dict] = defaultdict(lambda: {"total": 0, "accepted": 0})
    for field, accepted, n in db.execute(
        select(OcrFeedback.field, OcrFeedback.accepted, func.count()).group_by(OcrFeedback.field, OcrFeedback.accepted)
    ):
        stats[field]["total"] += n
        if accepted:
            stats[field]["accepted"] += n
    ocr_fields = [
        {"field": f, "label": FIELD_LABELS.get(f, f), "total": s["total"], "accepted": s["accepted"],
         "rate": s["accepted"] / s["total"] if s["total"] else None}
        for f, s in sorted(stats.items(), key=lambda kv: list(FIELD_LABELS).index(kv[0]) if kv[0] in FIELD_LABELS else 99)
    ]
    scan_count, avg_ms = db.execute(select(func.count(Scan.id), func.avg(Scan.duration_ms))).one()
    engines = Counter(dict(db.execute(select(Scan.engine, func.count()).group_by(Scan.engine)).all()))

    peak = max(t["count"] for t in timeline)
    axis_max = nice_ceiling(peak)
    busiest = next((t for t in timeline[1:] if t["count"] == peak and peak > 0), None)
    for t in timeline:
        t["pct"] = round(100 * t["count"] / axis_max, 1)
        # Label selectively: the expired bucket and the (first) busiest month only.
        t["labelled"] = t["count"] > 0 and (t["kind"] == "expired" or t is busiest)
    return {
        "active_count": len(active),
        "timeline": timeline,
        "timeline_max": axis_max,
        "timeline_ticks": [axis_max, axis_max // 2] if axis_max >= 2 else [axis_max],
        "finished_count": len(finished),
        "used_up_count": len(used_up),
        "discarded_count": len(discarded),
        "wasted_count": len(wasted),
        "waste_rate": waste_rate,
        "value_wasted": value_wasted,
        "wasted_by_tag": wasted_by_tag.most_common(6),
        "wasted_by_medicine": wasted_by_medicine.most_common(5),
        "discard_reasons": reasons.most_common(5),
        "unopened_soon": unopened_soon,
        "by_location": by_location.most_common(),
        "by_person": by_person.most_common(),
        "by_tag": by_tag.most_common(8),
        "ocr_fields": ocr_fields,
        "scan_count": scan_count or 0,
        "scan_avg_ms": int(avg_ms) if avg_ms else None,
        "engines": engines.most_common(),
    }
