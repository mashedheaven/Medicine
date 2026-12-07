"""ORM objects → JSON-friendly dicts for the API."""

from __future__ import annotations

from datetime import date

from ..models import Location, Medicine, Package, Person
from ..services.photos import photo_url
from ..services.prefs import Prefs


def location_dict(loc: Location | None, count: int | None = None) -> dict | None:
    if loc is None:
        return None
    out = {"id": loc.id, "name": loc.name, "icon": loc.icon, "notes": loc.notes}
    if count is not None:
        out["active_packages"] = count
    return out


def person_dict(person: Person | None, count: int | None = None) -> dict | None:
    if person is None:
        return None
    out = {"id": person.id, "name": person.name, "kind": person.kind, "color": person.color, "notes": person.notes}
    if count is not None:
        out["active_packages"] = count
    return out


def medicine_summary(med: Medicine) -> dict:
    return {
        "id": med.id,
        "name": med.name,
        "active_ingredient": med.active_ingredient,
        "brand": med.brand,
        "form": med.form,
        "strength": med.strength,
        "tags": med.tag_names,
        "default_pao_days": med.default_pao_days,
        "storage": med.storage,
    }


def package_dict(pkg: Package, today: date, p: Prefs, low: bool | None = None) -> dict:
    out = {
        "id": pkg.id,
        "medicine": medicine_summary(pkg.medicine),
        "location": location_dict(pkg.location),
        "person": person_dict(pkg.person),
        "quantity_total": pkg.quantity_total,
        "quantity_remaining": pkg.quantity_remaining,
        "unit": pkg.unit,
        "expiry_date": pkg.expiry_date.isoformat() if pkg.expiry_date else None,
        "expiry_precision": pkg.expiry_precision,
        "expiry_label": pkg.expiry_label,
        "expiry_source": pkg.expiry_source,
        "effective_expiry": pkg.effective_expiry.isoformat() if pkg.effective_expiry else None,
        "pao_days": pkg.pao_days,
        "mfg_date": pkg.mfg_date.isoformat() if pkg.mfg_date else None,
        "days_left": pkg.days_left(today),
        "state": pkg.state(today, p.warn_days),
        "batch_number": pkg.batch_number,
        "opened_on": pkg.opened_on.isoformat() if pkg.opened_on else None,
        "price": pkg.price,
        "status": pkg.status,
        "status_reason": pkg.status_reason,
        "notes": pkg.notes,
        "photos": [
            {"id": ph.id, "kind": ph.kind, "url": photo_url(ph), "thumb_url": photo_url(ph, thumb=True)}
            for ph in pkg.photos
        ],
        "created_at": pkg.created_at.isoformat() + "Z",
        "updated_at": pkg.updated_at.isoformat() + "Z",
    }
    if low is not None:
        out["low_stock"] = low
    return out


def medicine_dict(med: Medicine, today: date, p: Prefs) -> dict:
    out = medicine_summary(med)
    out.update(
        notes=med.notes,
        low_stock_threshold=med.low_stock_threshold,
        packages=[package_dict(pkg, today, p) for pkg in med.packages],
    )
    return out
