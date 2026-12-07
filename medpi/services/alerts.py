"""Alert lifecycle and notification digests.

Alerts mirror *conditions* computed from the inventory (expired, expiring soon,
running low). ``refresh`` opens an alert when a condition appears and resolves it
when the condition goes away (package discarded, restocked, date edited...).
People can dismiss an alert ("keep it anyway") without changing the package.
Digests notify about alerts that haven't been notified yet (daily) or summarise
everything open (weekly).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..db import Database
from ..models import Alert, Medicine
from ..utils import utcnow
from . import inventory, notify, prefs

KIND_ORDER = {"expired": 0, "expiring": 1, "low_stock": 2}
KIND_TITLES = {"expired": "Expired", "expiring": "Expiring soon", "low_stock": "Running low"}


@dataclass
class Condition:
    kind: str
    key: str
    package_id: int | None
    medicine_id: int
    message: str


def current_conditions(db: Session, today: date, p: prefs.Prefs) -> list[Condition]:
    packages = inventory.active_packages(db)
    out: list[Condition] = []
    for pkg in packages:
        state = pkg.expiry_state(today, p.warn_days)
        if state not in ("expired", "expiring"):
            continue
        med = pkg.medicine
        where = f" · {pkg.location.name}" if pkg.location else ""
        who = f" · {pkg.person.name}" if pkg.person else ""
        if pkg.pao_governs:
            verb = "use-by after opening passed" if state == "expired" else "use by (opened)"
        else:
            verb = "expired" if state == "expired" else "expires"
        out.append(
            Condition(
                state,
                f"{state}:{pkg.id}:{pkg.effective_expiry.isoformat()}",
                pkg.id,
                med.id,
                f"{med.name}{' ' + med.strength if med.strength else ''} {verb} {pkg.effective_label}{where}{who}",
            )
        )
    for med_id in inventory.low_stock_ids(db, today, p, packages):
        med = db.get(Medicine, med_id)
        out.append(Condition("low_stock", f"low_stock:{med_id}", None, med_id, f"{med.name} is running low"))
    return out


def refresh(db: Session, today: date | None = None) -> list[Alert]:
    """Sync the alerts table with current conditions. Returns newly opened alerts."""
    today = today or date.today()
    p = prefs.load(db)
    conditions = {c.key: c for c in current_conditions(db, today, p)}
    now = utcnow()
    still_open: set[str] = set()
    for alert in db.scalars(select(Alert).where(Alert.resolved_at.is_(None))):
        cond = conditions.get(alert.key)
        if cond is None:
            alert.resolved_at = now
        else:
            still_open.add(alert.key)
            if alert.message != cond.message:
                alert.message = cond.message
    created = []
    for key, cond in conditions.items():
        if key in still_open:
            continue
        alert = Alert(kind=cond.kind, key=key, package_id=cond.package_id, medicine_id=cond.medicine_id,
                      message=cond.message)
        db.add(alert)
        created.append(alert)
    db.flush()
    return created


def open_alerts(db: Session, include_dismissed: bool = False) -> list[Alert]:
    stmt = select(Alert).where(Alert.resolved_at.is_(None))
    if not include_dismissed:
        stmt = stmt.where(Alert.dismissed_at.is_(None))
    alerts = list(db.scalars(stmt))
    alerts.sort(key=lambda a: (
        KIND_ORDER.get(a.kind, 9),
        a.package.expiry_date if a.package and a.package.expiry_date else date.max,
        a.message,
    ))
    return alerts


def dismissed_count(db: Session) -> int:
    return len(list(db.scalars(select(Alert.id).where(Alert.resolved_at.is_(None), Alert.dismissed_at.is_not(None)))))


def set_dismissed(db: Session, alert_id: int, dismissed: bool) -> Alert:
    alert = db.get(Alert, alert_id)
    if alert is None:
        raise inventory.NotFound(f"Alert {alert_id} not found")
    alert.dismissed_at = utcnow() if dismissed else None
    db.flush()
    return alert


# ------------------------------------------------------------------ digests


@dataclass
class Digest:
    subject: str
    text: str
    alerts: list[Alert]
    payload: dict


def build_digest(db: Session, base_url: str, only_new: bool) -> Digest | None:
    alerts = open_alerts(db)
    if not alerts:
        return None
    new_ids = {a.id for a in alerts if a.notified_at is None}
    if only_new and not new_ids:
        return None
    p = prefs.load(db)
    groups: dict[str, list[Alert]] = {}
    for a in alerts:
        groups.setdefault(a.kind, []).append(a)
    counts = {k: len(v) for k, v in groups.items()}
    bits = [f"{counts[k]} {KIND_TITLES[k].lower()}" for k in KIND_ORDER if counts.get(k)]
    subject = f"MedPi · {p.household_name}: " + ", ".join(bits)
    lines: list[str] = []
    for kind in KIND_ORDER:
        items = groups.get(kind)
        if not items:
            continue
        lines.append(f"{KIND_TITLES[kind]} ({len(items)})")
        for a in items:
            marker = "🆕 " if a.id in new_ids else "• "
            link = f"{base_url}/packages/{a.package_id}" if a.package_id else f"{base_url}/medicines/{a.medicine_id}"
            lines.append(f"  {marker}{a.message}\n    {link}")
        lines.append("")
    undated = sum(1 for pkg in inventory.active_packages(db) if pkg.effective_expiry is None)
    if undated and not only_new:
        lines.append(f"{undated} pack{'s have' if undated != 1 else ' has'} no expiry date — please check: "
                     f"{base_url}/inventory?state=unknown")
        lines.append("")
    lines.append(f"Open MedPi: {base_url}/")
    payload = {
        "household": p.household_name,
        "counts": {k: counts.get(k, 0) for k in KIND_ORDER},
        "items": [
            {"kind": a.kind, "message": a.message, "new": a.id in new_ids,
             "package_id": a.package_id, "medicine_id": a.medicine_id}
            for a in alerts
        ],
        "url": f"{base_url}/",
    }
    return Digest(subject, "\n".join(lines).strip(), alerts, payload)


def digest_due(now: datetime, p: prefs.Prefs, last_run: str | None) -> bool:
    if p.digest_frequency == "off":
        return False
    hh, mm = (int(x) for x in p.digest_time.split(":"))
    if now < now.replace(hour=hh, minute=mm, second=0, microsecond=0):
        return False
    if p.digest_frequency == "weekly" and now.weekday() != p.digest_weekday:
        return False
    return not (last_run and last_run[:10] == now.date().isoformat())


def run_digest(database: Database, settings: Settings, force: bool = False, dry_run: bool = False,
               now: datetime | None = None) -> dict:
    now = now or datetime.now()
    with database.session() as db:
        refresh(db, now.date())
        p = prefs.load(db)
        only_new = not force and p.digest_frequency != "weekly"
        digest = build_digest(db, settings.base_url, only_new=only_new)
        if not dry_run:
            prefs.set_value(db, "last_digest_at", now.isoformat(timespec="seconds"))
        if digest is None:
            return {"sent": False, "reason": "Nothing new to report."}
        if dry_run:
            return {"sent": False, "reason": "dry run", "subject": digest.subject, "text": digest.text}
        channels = notify.configured_channels(settings)
        if not channels:
            return {"sent": False, "reason": "No notification channels are configured.",
                    "subject": digest.subject, "text": digest.text}
        results = notify.send_all(settings, digest.subject, digest.text, digest.payload)
        if any(r == "ok" for r in results.values()):
            stamp = utcnow()
            for a in digest.alerts:
                if a.notified_at is None:
                    a.notified_at = stamp
        return {"sent": any(r == "ok" for r in results.values()), "results": results,
                "subject": digest.subject, "text": digest.text}
