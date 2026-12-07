"""Household preferences editable from the Settings page (stored in the DB)."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from sqlalchemy.orm import Session

from ..models import Setting

DEFAULTS: dict[str, str] = {
    "household_name": "Our home",
    "warn_days": "60",
    "low_stock_pct": "20",
    "date_order": "DMY",
    "digest_frequency": "weekly",  # off | daily (only when something new) | weekly (full summary)
    "digest_weekday": "0",  # 0 = Monday
    "digest_time": "08:00",
    "currency": "",
}

DIGEST_FREQUENCIES = ("off", "daily", "weekly")
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


@dataclass
class Prefs:
    household_name: str
    warn_days: int
    low_stock_pct: int
    date_order: str
    digest_frequency: str
    digest_weekday: int
    digest_time: str
    currency: str

    def as_dict(self) -> dict:
        return asdict(self)


def get_value(db: Session, key: str, default: str | None = None) -> str | None:
    row = db.get(Setting, key)
    if row is not None:
        return row.value
    return DEFAULTS.get(key, default)


def set_value(db: Session, key: str, value: str) -> None:
    row = db.get(Setting, key)
    if row is None:
        db.add(Setting(key=key, value=value))
    else:
        row.value = value
    db.flush()


def _int(raw: str | None, default: int, lo: int, hi: int) -> int:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, value))


def load(db: Session) -> Prefs:
    stored = {row.key: row.value for row in db.query(Setting).filter(Setting.key.in_(DEFAULTS.keys()))}
    v = {**DEFAULTS, **stored}
    order = v["date_order"].upper()
    freq = v["digest_frequency"].lower()
    time = v["digest_time"].strip()
    return Prefs(
        household_name=v["household_name"].strip() or DEFAULTS["household_name"],
        warn_days=_int(v["warn_days"], 60, 1, 730),
        low_stock_pct=_int(v["low_stock_pct"], 20, 0, 100),
        date_order=order if order in ("DMY", "MDY") else "DMY",
        digest_frequency=freq if freq in DIGEST_FREQUENCIES else "weekly",
        digest_weekday=_int(v["digest_weekday"], 0, 0, 6),
        digest_time=time if _TIME_RE.match(time) else DEFAULTS["digest_time"],
        currency=v["currency"].strip()[:4],
    )


def save(db: Session, changes: dict[str, object]) -> Prefs:
    """Validate and persist a subset of preferences. Unknown keys are ignored."""
    current = load(db).as_dict()
    for key, raw in changes.items():
        if key not in DEFAULTS or raw is None:
            continue
        current[key] = raw
    # Round-trip through load() validation by writing then re-reading.
    for key in DEFAULTS:
        set_value(db, key, str(current[key]))
    cleaned = load(db)
    for key, value in cleaned.as_dict().items():
        set_value(db, key, str(value))
    return cleaned
