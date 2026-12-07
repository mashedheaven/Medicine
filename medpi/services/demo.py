"""Sample household data for trying MedPi out (``medpi demo``)."""

from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import Location, Package, Person
from ..schemas import ItemCreate, LocationIn, PersonIn
from ..utils import month_end, utcnow
from . import inventory, prefs


def _months(today: date, n: int) -> date:
    y, m = today.year, today.month + n
    while m > 12:
        y, m = y + 1, m - 12
    while m < 1:
        y, m = y - 1, m + 12
    return month_end(y, m)


def load_demo(db: Session, today: date | None = None) -> int:
    today = today or date.today()
    p = prefs.load(db)

    def location(name: str, icon: str) -> int:
        existing = db.scalars(select(Location).where(func.lower(Location.name) == name.lower())).first()
        return existing.id if existing else inventory.create_location(db, LocationIn(name=name, icon=icon)).id

    def person(name: str, kind: str, color: str) -> int:
        existing = db.scalars(select(Person).where(func.lower(Person.name) == name.lower())).first()
        return existing.id if existing else inventory.create_person(db, PersonIn(name=name, kind=kind, color=color)).id

    cabinet = location("Medicine cabinet", "🏠")
    car = location("Car kit", "🚗")
    travel = location("Travel bag", "🧳")
    fridge = location("Fridge", "🧊")
    alex = person("Alex", "adult", "#2563eb")
    sam = person("Sam", "adult", "#db2777")
    mia = person("Mia", "child", "#d97706")
    rex = person("Rex", "pet", "#7c3aed")

    items = [
        # name, ingredient, strength, form, tags, loc, person, total, remaining, unit, months, precision, batch, price
        ("Febrinil 650", "Paracetamol", "650 mg", "tablet", "fever, pain", cabinet, None, 15, 9, "tablets", 14, "month", "MP24117", 1.8),
        ("Ibuprofen 400", "Ibuprofen", "400 mg", "tablet", "pain, fever, inflammation", cabinet, None, 20, 20, "tablets", 1, "month", "IB2291", 2.5),
        ("Cetirizine 10", "Cetirizine", "10 mg", "tablet", "allergy", cabinet, sam, 10, 2, "tablets", 20, "month", "CZ0912", 1.2),
        ("Kids' Paracetamol Syrup", "Paracetamol", "120 mg/5 ml", "syrup", "fever, pain, children", cabinet, mia, 100, 60, "ml", -1, "month", "PS7781", 3.9),
        ("Omeprazole 20", "Omeprazole", "20 mg", "capsule", "acidity", cabinet, alex, 14, 10, "capsules", 10, "month", "OM5521", 4.2),
        ("ORS Sachets", "Oral rehydration salts", "", "sachet", "dehydration, diarrhea, travel", travel, None, 6, 6, "sachets", 30, "month", "", 0.9),
        ("Loperamide 2 mg", "Loperamide", "2 mg", "capsule", "diarrhea, travel", travel, None, 6, 6, "capsules", 3, "month", "LP3310", 2.1),
        ("Antiseptic cream", "Povidone-iodine", "5% w/w", "cream", "antiseptic, first aid", car, None, 15, 15, "g", 8, "month", "PV8812", 2.4),
        ("Adhesive bandages", "", "", "bandage", "first aid", car, None, 20, 12, "pieces", None, "month", "", 1.5),
        ("Insulin pen", "Insulin", "100 IU/ml", "injection", "diabetes", fridge, alex, 3, 3, "pieces", 2, "day", "IN4410", 30.0),
        ("Flea & tick drops", "", "", "drops", "pet", cabinet, rex, 3, 1, "doses", 5, "month", "", 12.0),
    ]
    created = 0
    for (name, ingredient, strength, form, tags, loc, who, total, remaining, unit, months, precision, batch,
         price) in items:
        expiry = None
        if months is not None:
            d = _months(today, months)
            expiry = d.isoformat() if precision == "day" else d.strftime("%Y-%m")
        item = ItemCreate(
            medicine={"name": name, "active_ingredient": ingredient, "strength": strength, "form": form, "tags": tags},
            location_id=loc, person_id=who, quantity_total=total, quantity_remaining=remaining, unit=unit,
            expiry=expiry, expiry_precision=precision, batch_number=batch, price=price,
        )
        inventory.create_item(db, item, p, actor="Demo")
        created += 1

    # Some history for the insights page.
    history = [
        ("Cough syrup", "Dextromethorphan", "15 mg/5 ml", "syrup", "cough", "discarded", "Expired", -3, 5.5),
        ("Antacid tablets", "Calcium carbonate", "500 mg", "tablet", "acidity", "used_up", "Finished", 9, 2.0),
        ("Hydrocortisone cream", "Hydrocortisone", "1% w/w", "cream", "skin, allergy", "discarded", "Expired", -1, 3.2),
    ]
    for name, ingredient, strength, form, tags, status, reason, months, price in history:
        item = ItemCreate(
            medicine={"name": name, "active_ingredient": ingredient, "strength": strength, "form": form, "tags": tags},
            location_id=cabinet, quantity_total=1, unit="pieces", expiry=_months(today, months).strftime("%Y-%m"),
            expiry_precision="month", price=price,
        )
        pkg = inventory.create_item(db, item, p, actor="Demo")
        inventory.set_status(db, pkg, status, reason, actor="Demo")
        pkg.status_changed_at = utcnow() - timedelta(days=20)
        created += 1
    db.flush()
    return created


def is_empty(db: Session) -> bool:
    return not db.scalar(select(func.count()).select_from(Package))
