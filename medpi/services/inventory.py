"""Inventory: medicines, packages, locations, people, tags, search and stock logic."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import (
    PACKAGE_STATUSES,
    Barcode,
    Event,
    Location,
    Medicine,
    OcrFeedback,
    Package,
    Person,
    Photo,
    Scan,
    Tag,
    medicine_tags,
)
from ..schemas import ItemCreate, LocationIn, MedicineIn, MedicineUpdate, PackageIn, PackageUpdate, PersonIn
from ..utils import format_qty, month_end, normalize_name, parse_expiry_input, utcnow
from .prefs import Prefs


class NotFound(LookupError):
    pass


class Invalid(ValueError):
    pass


# Searching for a symptom should find medicines tagged with what treats it.
SYMPTOM_SYNONYMS: dict[str, tuple[str, ...]] = {
    "headache": ("pain", "migraine"),
    "toothache": ("pain",),
    "backache": ("pain", "muscle"),
    "period": ("pain", "women's health"),
    "cramps": ("pain",),
    "temperature": ("fever",),
    "flu": ("cold & flu", "fever"),
    "cold": ("cold & flu",),
    "runny": ("allergy", "cold & flu"),
    "sneezing": ("allergy",),
    "hayfever": ("allergy",),
    "itch": ("allergy", "skin"),
    "itching": ("allergy", "skin"),
    "rash": ("skin", "allergy"),
    "heartburn": ("acidity",),
    "acid": ("acidity",),
    "gas": ("acidity",),
    "indigestion": ("acidity",),
    "stomach": ("acidity", "nausea", "diarrhea"),
    "vomiting": ("nausea",),
    "loose": ("diarrhea",),
    "motions": ("diarrhea",),
    "dehydration": ("dehydration",),
    "burn": ("first aid", "skin"),
    "cut": ("first aid", "antiseptic"),
    "wound": ("first aid", "antiseptic"),
    "insomnia": ("sleep",),
    "bp": ("blood pressure",),
    "hypertension": ("blood pressure",),
    "sugar": ("diabetes",),
    "travel": ("motion sickness",),
    "wheeze": ("asthma",),
    "breathing": ("asthma",),
}


# ---------------------------------------------------------------- locations


def list_locations(db: Session) -> list[Location]:
    return list(db.scalars(select(Location).order_by(Location.sort_order, func.lower(Location.name))))


def list_people(db: Session) -> list[Person]:
    return list(db.scalars(select(Person).order_by(func.lower(Person.name))))


def active_counts(db: Session, column) -> dict[int, int]:
    rows = db.execute(select(column, func.count()).where(Package.status == "active").group_by(column))
    return {key: n for key, n in rows if key is not None}


def _ensure_unique(db: Session, model, name: str, exclude_id: int | None = None) -> None:
    existing = db.scalars(select(model).where(func.lower(model.name) == name.lower())).first()
    if existing is not None and existing.id != exclude_id:
        raise Invalid(f"“{name}” already exists")


def get_location(db: Session, location_id: int) -> Location:
    loc = db.get(Location, location_id)
    if loc is None:
        raise NotFound(f"Location {location_id} not found")
    return loc


def create_location(db: Session, data: LocationIn) -> Location:
    _ensure_unique(db, Location, data.name)
    max_order = db.scalar(select(func.max(Location.sort_order))) or 0
    loc = Location(name=data.name, icon=data.icon, notes=data.notes, sort_order=max_order + 1)
    db.add(loc)
    db.flush()
    return loc


def update_location(db: Session, loc: Location, data: LocationIn) -> Location:
    _ensure_unique(db, Location, data.name, exclude_id=loc.id)
    loc.name, loc.icon, loc.notes = data.name, data.icon, data.notes
    db.flush()
    return loc


def delete_location(db: Session, loc: Location, move_to_id: int | None = None) -> None:
    if move_to_id == loc.id:
        move_to_id = None
    if move_to_id is not None:
        get_location(db, move_to_id)
    db.query(Package).filter(Package.location_id == loc.id).update(
        {Package.location_id: move_to_id}, synchronize_session=False
    )
    db.delete(loc)
    db.flush()


# ---------------------------------------------------------------- people


def get_person(db: Session, person_id: int) -> Person:
    person = db.get(Person, person_id)
    if person is None:
        raise NotFound(f"Person {person_id} not found")
    return person


def create_person(db: Session, data: PersonIn) -> Person:
    _ensure_unique(db, Person, data.name)
    person = Person(name=data.name, kind=data.kind, color=data.color, notes=data.notes)
    db.add(person)
    db.flush()
    return person


def update_person(db: Session, person: Person, data: PersonIn) -> Person:
    _ensure_unique(db, Person, data.name, exclude_id=person.id)
    person.name, person.kind, person.color, person.notes = data.name, data.kind, data.color, data.notes
    db.flush()
    return person


def delete_person(db: Session, person: Person) -> None:
    db.query(Package).filter(Package.person_id == person.id).update(
        {Package.person_id: None}, synchronize_session=False
    )
    db.delete(person)
    db.flush()


# ---------------------------------------------------------------- tags


def normalize_tag(raw: str) -> str:
    return " ".join(str(raw).replace("#", " ").split()).strip().lower()[:32]


def clean_tags(values) -> list[str]:
    seen: list[str] = []
    for value in values or []:
        tag = normalize_tag(value)
        if tag and tag not in seen:
            seen.append(tag)
    return seen


def ensure_tags(db: Session, names) -> list[Tag]:
    tags = []
    for name in clean_tags(names):
        tag = db.scalars(select(Tag).where(func.lower(Tag.name) == name)).first()
        if tag is None:
            tag = Tag(name=name)
            db.add(tag)
            db.flush()
        tags.append(tag)
    return tags


def tag_counts(db: Session) -> list[tuple[str, int]]:
    """Tags with the number of medicines that currently have an active package."""
    rows = db.execute(
        select(Tag.name, func.count(func.distinct(Medicine.id)))
        .join(medicine_tags, medicine_tags.c.tag_id == Tag.id)
        .join(Medicine, Medicine.id == medicine_tags.c.medicine_id)
        .join(Package, Package.medicine_id == Medicine.id)
        .where(Package.status == "active")
        .group_by(Tag.name)
        .order_by(Tag.name)
    )
    return [(name, n) for name, n in rows]


def prune_tags(db: Session) -> None:
    used = select(medicine_tags.c.tag_id)
    db.query(Tag).filter(Tag.id.not_in(used)).delete(synchronize_session=False)


# ---------------------------------------------------------------- medicines


def get_medicine(db: Session, medicine_id: int) -> Medicine:
    med = db.get(Medicine, medicine_id)
    if med is None:
        raise NotFound(f"Medicine {medicine_id} not found")
    return med


def list_medicines(db: Session) -> list[Medicine]:
    return list(db.scalars(select(Medicine).order_by(func.lower(Medicine.name))))


def find_medicine_match(db: Session, name: str, strength: str = "") -> Medicine | None:
    """Exact (normalised) name match, also matching strength when both have one."""
    key, skey = normalize_name(name), normalize_name(strength)
    if not key:
        return None
    for med in db.scalars(select(Medicine)):
        if normalize_name(med.name) != key:
            continue
        if skey and med.strength and normalize_name(med.strength) != skey:
            continue
        return med
    return None


def create_medicine(db: Session, data: MedicineIn) -> Medicine:
    med = Medicine(
        name=data.name,
        active_ingredient=data.active_ingredient,
        brand=data.brand,
        form=data.form.lower(),
        strength=data.strength,
        low_stock_threshold=data.low_stock_threshold,
        default_pao_days=data.default_pao_days,
        storage=data.storage,
        notes=data.notes,
    )
    med.tags = ensure_tags(db, data.tags)
    db.add(med)
    db.flush()
    return med


def update_medicine(db: Session, med: Medicine, data: MedicineUpdate) -> Medicine:
    fields = data.model_fields_set
    for name in ("name", "active_ingredient", "brand", "form", "strength", "notes"):
        if name in fields and getattr(data, name) is not None:
            value = getattr(data, name)
            setattr(med, name, value.lower() if name == "form" else value)
    if "low_stock_threshold" in fields:
        med.low_stock_threshold = data.low_stock_threshold
    if "default_pao_days" in fields:
        med.default_pao_days = data.default_pao_days
    if "storage" in fields and data.storage is not None:
        med.storage = data.storage
    if "tags" in fields and data.tags is not None:
        med.tags = ensure_tags(db, data.tags)
        db.flush()
        prune_tags(db)
    med.updated_at = utcnow()
    db.flush()
    return med


def delete_medicine(db: Session, med: Medicine, photos_dir: Path) -> None:
    from .photos import delete_photo

    for pkg in list(med.packages):
        for photo in list(pkg.photos):
            delete_photo(db, photo, photos_dir)
    db.delete(med)
    db.flush()
    prune_tags(db)


def medicine_choices(db: Session) -> list[dict]:
    """Lightweight list used by the scan matcher and the add form."""
    return [
        {
            "id": m.id,
            "name": m.name,
            "strength": m.strength,
            "form": m.form,
            "active_ingredient": m.active_ingredient,
        }
        for m in list_medicines(db)
    ]


# ---------------------------------------------------------------- packages


def get_package(db: Session, package_id: int) -> Package:
    pkg = db.get(Package, package_id)
    if pkg is None:
        raise NotFound(f"Package {package_id} not found")
    return pkg


def resolve_expiry(data: PackageIn | PackageUpdate, date_order: str) -> tuple[date | None, str]:
    precision = data.expiry_precision or "day"
    if data.expiry is not None and data.expiry.strip():
        parsed = parse_expiry_input(data.expiry, date_order)
        if parsed is None:
            raise Invalid(f"Couldn't understand the expiry date “{data.expiry}”. Try 2027-03 or 31/03/2027.")
        return parsed
    if data.expiry_date is not None:
        d = data.expiry_date
        if precision == "month":
            return month_end(d.year, d.month), "month"
        return d, "day"
    return None, precision


def _check_refs(db: Session, location_id: int | None, person_id: int | None) -> None:
    if location_id is not None:
        get_location(db, location_id)
    if person_id is not None:
        get_person(db, person_id)


def _check_quantities(total: float | None, remaining: float | None) -> None:
    if total is not None and remaining is not None and remaining > total:
        raise Invalid("Remaining quantity can't be more than the pack size.")


def create_item(db: Session, item: ItemCreate, prefs: Prefs, actor: str = "") -> Package:
    """Add a package (and its medicine if new). Links scan photos and logs OCR feedback."""
    # Validate everything before touching the database.
    expiry, precision = resolve_expiry(item, prefs.date_order)
    total = item.quantity_total
    remaining = item.quantity_remaining if item.quantity_remaining is not None else total
    _check_quantities(total, remaining)
    _check_refs(db, item.location_id, item.person_id)

    if item.medicine_id is not None:
        med = get_medicine(db, item.medicine_id)
    else:
        assert item.medicine is not None
        med = find_medicine_match(db, item.medicine.name, item.medicine.strength)
        if med is None:
            med = create_medicine(db, item.medicine)
        else:
            # Fill gaps on the existing medicine from what was scanned/typed.
            for name in ("active_ingredient", "brand", "form", "strength", "storage"):
                if not getattr(med, name) and getattr(item.medicine, name):
                    setattr(med, name, getattr(item.medicine, name))
            if med.default_pao_days is None and item.medicine.default_pao_days:
                med.default_pao_days = item.medicine.default_pao_days
            if item.medicine.tags:
                merged = med.tag_names + [t for t in clean_tags(item.medicine.tags) if t not in med.tag_names]
                med.tags = ensure_tags(db, merged)

    pkg = Package(
        medicine=med,
        location_id=item.location_id,
        person_id=item.person_id,
        quantity_total=total,
        quantity_remaining=remaining,
        unit=item.unit,
        expiry_date=expiry,
        expiry_precision=precision,
        expiry_source=item.expiry_source if expiry is not None else "unknown",
        mfg_date=item.mfg_date,
        batch_number=item.batch_number,
        opened_on=item.opened_on,
        pao_days=item.pao_days or (med.default_pao_days if item.opened_on else None),
        price=item.price,
        notes=item.notes,
    )
    db.add(pkg)
    db.flush()

    if item.photo_ids:
        for photo in db.scalars(select(Photo).where(Photo.id.in_(item.photo_ids))):
            if photo.package_id is None:
                photo.package_id = pkg.id
    if item.barcode:
        learn_barcode(db, item.barcode, med, total, item.unit)
    if item.scan_ids:
        record_feedback(db, pkg, item.scan_ids)

    bits = [b for b in (pkg.quantity_label, f"exp {pkg.expiry_label}" if pkg.expiry_label else "") if b]
    log_event(
        db,
        "added",
        package=pkg,
        detail="Added" + (f" ({', '.join(bits)})" if bits else ""),
        data={"via": "scan" if item.scan_ids else "manual"},
        actor=actor,
    )
    db.flush()
    return pkg


def update_package(db: Session, pkg: Package, data: PackageUpdate, prefs: Prefs, actor: str = "") -> Package:
    fields = data.model_fields_set
    changed: list[str] = []
    old_location = pkg.location

    if fields & {"expiry", "expiry_date", "expiry_precision"}:
        if "expiry" in fields and (data.expiry is None or not data.expiry.strip()) and "expiry_date" not in fields:
            new_expiry, new_precision = None, "day"
        elif "expiry" in fields or "expiry_date" in fields:
            new_expiry, new_precision = resolve_expiry(data, prefs.date_order)
        else:  # only the precision changed
            new_precision = data.expiry_precision or pkg.expiry_precision
            new_expiry = pkg.expiry_date
            if new_expiry is not None and new_precision == "month":
                new_expiry = month_end(new_expiry.year, new_expiry.month)
        if (new_expiry, new_precision) != (pkg.expiry_date, pkg.expiry_precision):
            pkg.expiry_date, pkg.expiry_precision = new_expiry, new_precision
            pkg.expiry_source = (data.expiry_source or "manual") if new_expiry is not None else "unknown"
            changed.append("expiry")

    if "location_id" in fields or "person_id" in fields:
        _check_refs(
            db,
            data.location_id if "location_id" in fields else None,
            data.person_id if "person_id" in fields else None,
        )

    simple = ("location_id", "person_id", "quantity_total", "quantity_remaining", "unit",
              "batch_number", "opened_on", "pao_days", "mfg_date", "price", "notes")
    for name in simple:
        if name not in fields:
            continue
        value = getattr(data, name)
        if name in ("unit", "batch_number", "notes") and value is None:
            value = ""
        if getattr(pkg, name) != value:
            setattr(pkg, name, value)
            changed.append(name)
    _check_quantities(pkg.quantity_total, pkg.quantity_remaining)

    if not changed:
        return pkg
    db.flush()
    db.refresh(pkg)
    if "location_id" in changed:
        before = old_location.name if old_location else "no location"
        after = pkg.location.name if pkg.location else "no location"
        log_event(db, "moved", package=pkg, detail=f"Moved from {before} to {after}", actor=actor)
        changed.remove("location_id")
    if changed:
        nice = ", ".join(c.replace("_id", "").replace("_", " ") for c in changed)
        log_event(db, "edited", package=pkg, detail=f"Edited {nice}", data={"fields": changed}, actor=actor)
    pkg.updated_at = utcnow()
    db.flush()
    return pkg


def consume(db: Session, pkg: Package, amount: float, actor: str = "") -> Package:
    if pkg.status != "active":
        raise Invalid("Only active packages can be used.")
    if pkg.quantity_remaining is None:
        if pkg.quantity_total is None:
            raise Invalid("Set how many are in the pack first.")
        pkg.quantity_remaining = pkg.quantity_total
    before = pkg.quantity_remaining
    after = max(0.0, before - amount)
    pkg.quantity_remaining = after
    if pkg.opened_on is None:
        pkg.opened_on = date.today()
        if pkg.pao_days is None and pkg.medicine.default_pao_days:
            pkg.pao_days = pkg.medicine.default_pao_days
    unit = f" {pkg.unit}" if pkg.unit else ""
    log_event(
        db,
        "consumed",
        package=pkg,
        detail=f"Used {format_qty(amount)}{unit} ({format_qty(before)} → {format_qty(after)})",
        data={"amount": amount, "before": before, "after": after},
        actor=actor,
    )
    if after <= 0:
        set_status(db, pkg, "used_up", "Finished", actor=actor)
    db.flush()
    return pkg


def set_status(db: Session, pkg: Package, status: str, reason: str = "", actor: str = "") -> Package:
    if status not in PACKAGE_STATUSES:
        raise Invalid(f"Unknown status {status!r}")
    if status == pkg.status:
        return pkg
    pkg.status = status
    pkg.status_reason = reason.strip() if status != "active" else ""
    pkg.status_changed_at = utcnow()
    kind = {"active": "restored", "used_up": "used_up", "discarded": "discarded"}[status]
    detail = {"active": "Back in the cabinet", "used_up": "Marked as used up", "discarded": "Discarded"}[status]
    if pkg.status_reason:
        detail += f" — {pkg.status_reason}"
    log_event(db, kind, package=pkg, detail=detail, actor=actor)
    db.flush()
    return pkg


def suggest_pao_days(med: Medicine) -> int | None:
    """A typical leaflet value to pre-fill — always shown as 'check your leaflet', never advice."""
    if med.default_pao_days:
        return med.default_pao_days
    form = (med.form or "").lower()
    if form in ("eye drops", "ear drops") or "insulin" in (med.active_ingredient or "").lower():
        return 28
    return None


def mark_opened(db: Session, pkg: Package, opened_on: date | None = None, pao_days: int | None = None,
                actor: str = "") -> Package:
    """Record opening; with a period-after-opening the effective expiry may move earlier."""
    pkg.opened_on = opened_on or date.today()
    pkg.pao_days = pao_days if pao_days else (pkg.pao_days or pkg.medicine.default_pao_days)
    detail = f"Opened {pkg.opened_on.strftime('%d %b %Y')}"
    if pkg.pao_days:
        detail += f" — use within {pkg.pao_days} days"
    log_event(db, "opened", package=pkg, detail=detail, data={"pao_days": pkg.pao_days}, actor=actor)
    db.flush()
    return pkg


def delete_package(db: Session, pkg: Package, photos_dir: Path) -> None:
    from .photos import delete_photo

    for photo in list(pkg.photos):
        delete_photo(db, photo, photos_dir)
    db.delete(pkg)
    db.flush()


def learn_barcode(db: Session, code: str, med: Medicine, quantity: float | None, unit: str) -> None:
    code = code.strip()
    if not code:
        return
    row = db.get(Barcode, code)
    if row is None:
        db.add(Barcode(code=code, medicine_id=med.id, pack_quantity=quantity, unit=unit or ""))
    else:
        row.medicine_id = med.id
        row.last_seen_at = utcnow()
        if quantity:
            row.pack_quantity = quantity
        if unit:
            row.unit = unit
    db.flush()


def record_feedback(db: Session, pkg: Package, scan_ids: list[int]) -> int:
    """Compare what OCR predicted with what was saved. Returns rows written."""
    med = pkg.medicine
    written = 0
    for scan in db.scalars(select(Scan).where(Scan.id.in_(scan_ids))):
        suggestions = scan.result.get("suggestions", {})
        rows: list[tuple[str, str, str, float | None, bool]] = []
        if scan.expiry_guess is not None:
            month_level = "month" in (scan.expiry_precision, pkg.expiry_precision)
            fmt = "%Y-%m" if month_level else "%Y-%m-%d"
            predicted = scan.expiry_guess.strftime(fmt)
            final = pkg.expiry_date.strftime(fmt) if pkg.expiry_date else ""
            rows.append(("expiry", predicted, final, scan.expiry_confidence, predicted == final))
        if scan.name_guess:
            accepted = normalize_name(scan.name_guess) == normalize_name(med.name)
            rows.append(("name", scan.name_guess, med.name, scan.name_confidence, accepted))
        for field, final in (
            ("strength", med.strength),
            ("form", med.form),
            ("active_ingredient", med.active_ingredient),
            ("batch", pkg.batch_number),
        ):
            sugg = suggestions.get(field) or {}
            value = str(sugg.get("value") or "")
            if value:
                accepted = normalize_name(value) == normalize_name(final or "")
                rows.append((field, value, final or "", sugg.get("confidence"), accepted))
        for field, predicted, final, confidence, accepted in rows:
            db.add(
                OcrFeedback(
                    scan_id=scan.id,
                    package_id=pkg.id,
                    field=field,
                    predicted=predicted,
                    final=final,
                    confidence=confidence,
                    accepted=accepted,
                )
            )
            written += 1
    db.flush()
    return written


# ---------------------------------------------------------------- events


def log_event(
    db: Session,
    kind: str,
    *,
    package: Package | None = None,
    medicine: Medicine | None = None,
    detail: str = "",
    data: dict | None = None,
    actor: str = "",
) -> Event:
    medicine_id = medicine.id if medicine is not None else (package.medicine_id if package is not None else None)
    event = Event(
        kind=kind,
        package_id=package.id if package is not None else None,
        medicine_id=medicine_id,
        detail=detail,
        data=json.dumps(data or {}),
        actor=actor or "",
    )
    db.add(event)
    return event


def package_events(db: Session, package_id: int, limit: int = 50) -> list[Event]:
    return list(
        db.scalars(
            select(Event).where(Event.package_id == package_id).order_by(Event.created_at.desc(), Event.id.desc()).limit(limit)
        )
    )


def recent_events(db: Session, limit: int = 10) -> list[Event]:
    return list(db.scalars(select(Event).order_by(Event.created_at.desc(), Event.id.desc()).limit(limit)))


# ---------------------------------------------------------------- stock & search


def is_low_stock(med: Medicine, active_packages: list[Package], default_pct: int) -> bool:
    threshold = med.low_stock_threshold
    if threshold is not None and threshold <= 0:
        return False
    remaining = total = 0.0
    known = False
    for p in active_packages:
        if p.quantity_total is None and p.quantity_remaining is None:
            continue
        known = True
        rem = p.quantity_remaining if p.quantity_remaining is not None else p.quantity_total
        remaining += rem or 0.0
        total += p.quantity_total if p.quantity_total is not None else (rem or 0.0)
    if not known:
        return False
    if threshold is not None:
        return remaining <= threshold
    if default_pct <= 0 or total <= 0:
        return False
    return remaining <= total * default_pct / 100.0


def active_packages(db: Session) -> list[Package]:
    return list(db.scalars(select(Package).where(Package.status == "active")))


def low_stock_ids(db: Session, today: date, prefs: Prefs, packages: list[Package] | None = None) -> set[int]:
    by_med: dict[int, list[Package]] = defaultdict(list)
    for p in packages if packages is not None else active_packages(db):
        if p.status == "active" and p.expiry_state(today, prefs.warn_days) != "expired":
            by_med[p.medicine_id].append(p)
    return {mid for mid, pkgs in by_med.items() if is_low_stock(pkgs[0].medicine, pkgs, prefs.low_stock_pct)}


@dataclass
class InventoryQuery:
    q: str = ""
    location_id: int | None = None
    person_id: int | None = None  # -1 = shared / unassigned
    tag: str = ""
    state: str = "active"  # active|expired|expiring|ok|unknown|low|used_up|discarded|all
    sort: str = "expiry"  # expiry|name|location|added


@dataclass
class PackageRow:
    pkg: Package
    state: str
    days_left: int | None
    low: bool
    reason: str = ""


def _search_blob(p: Package) -> str:
    m = p.medicine
    parts = [
        m.name, m.active_ingredient, m.brand, m.form, m.strength, m.notes, p.notes, p.batch_number,
        " ".join(m.tag_names), p.location.name if p.location else "", p.person.name if p.person else "",
    ]
    return normalize_name(" ".join(parts))


def _match(p: Package, tokens: list[str], symptom_tags: set[str]) -> str:
    blob = _search_blob(p)
    if all(tok in blob for tok in tokens):
        return "match"
    tags = {normalize_name(t) for t in p.medicine.tag_names}
    hit = symptom_tags & tags
    if hit:
        return "for " + ", ".join(sorted(hit))
    words = blob.split()
    for tok in tokens:
        if len(tok) < 4:
            return ""
        if not any(SequenceMatcher(None, tok, w).ratio() >= 0.8 for w in words):
            return ""
    return "similar spelling"


def query_packages(db: Session, query: InventoryQuery, today: date, prefs: Prefs) -> list[PackageRow]:
    stmt = select(Package)
    if query.state in ("used_up", "discarded"):
        stmt = stmt.where(Package.status == query.state)
    elif query.state != "all":
        stmt = stmt.where(Package.status == "active")
    if query.location_id:
        stmt = stmt.where(Package.location_id == query.location_id)
    if query.person_id == -1:
        stmt = stmt.where(Package.person_id.is_(None))
    elif query.person_id:
        stmt = stmt.where(Package.person_id == query.person_id)
    if query.tag:
        stmt = (
            stmt.join(medicine_tags, medicine_tags.c.medicine_id == Package.medicine_id)
            .join(Tag, Tag.id == medicine_tags.c.tag_id)
            .where(func.lower(Tag.name) == query.tag.lower())
        )
    packages = list(db.scalars(stmt).unique())
    low_ids = low_stock_ids(db, today, prefs)

    tokens = normalize_name(query.q).split()
    symptom_tags: set[str] = set()
    for tok in tokens:
        symptom_tags.update(normalize_name(t) for t in SYMPTOM_SYNONYMS.get(tok, ()))
    if tokens:
        symptom_tags.add(" ".join(tokens))  # e.g. "fever" is itself a tag

    rows: list[PackageRow] = []
    for p in packages:
        state = p.state(today, prefs.warn_days)
        if query.state in ("expired", "expiring", "ok", "unknown") and state != query.state:
            continue
        if query.state == "low" and p.medicine_id not in low_ids:
            continue
        reason = ""
        if tokens:
            reason = _match(p, tokens, symptom_tags)
            if not reason:
                continue
        rows.append(PackageRow(p, state, p.days_left(today), p.medicine_id in low_ids, reason))

    far = date.max
    if query.sort == "name":
        rows.sort(key=lambda r: (normalize_name(r.pkg.medicine.name), r.pkg.effective_expiry or far))
    elif query.sort == "location":
        rows.sort(key=lambda r: (
            r.pkg.location.sort_order if r.pkg.location else 1_000_000,
            normalize_name(r.pkg.location.name) if r.pkg.location else "",
            r.pkg.effective_expiry or far,
        ))
    elif query.sort == "added":
        rows.sort(key=lambda r: r.pkg.created_at, reverse=True)
    else:
        rows.sort(key=lambda r: (r.pkg.effective_expiry or far, normalize_name(r.pkg.medicine.name)))
    return rows


def summary(db: Session, today: date, prefs: Prefs) -> dict:
    packages = active_packages(db)
    counts = {"expired": 0, "expiring": 0, "ok": 0, "unknown": 0}
    next_expiring: Package | None = None
    for p in packages:
        state = p.expiry_state(today, prefs.warn_days)
        counts[state] += 1
        if state in ("expiring", "ok") and (
            next_expiring is None or p.effective_expiry < next_expiring.effective_expiry
        ):
            next_expiring = p
    low = low_stock_ids(db, today, prefs, packages)
    return {
        "active_packages": len(packages),
        "medicines": len({p.medicine_id for p in packages}),
        **counts,
        "low_stock": len(low),
        "warn_days": prefs.warn_days,
        "next_expiry": (
            {
                "package_id": next_expiring.id,
                "medicine": next_expiring.medicine.name,
                "expiry_date": next_expiring.effective_expiry.isoformat(),
                "days_left": next_expiring.days_left(today),
            }
            if next_expiring
            else None
        ),
    }


def ensure_seed(db: Session) -> None:
    """First run: create a default location so the first add has somewhere to go."""
    from .prefs import get_value, set_value

    if get_value(db, "seeded") == "1":
        return
    if not db.scalar(select(func.count()).select_from(Location)):
        db.add(Location(name="Medicine cabinet", icon="🏠", sort_order=1))
    set_value(db, "seeded", "1")
    db.flush()
