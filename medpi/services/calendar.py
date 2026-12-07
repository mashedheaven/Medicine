"""iCalendar feed: subscribe once on each phone and get native expiry reminders, no app needed.

The feed lives at ``/cal/<secret-token>.ics``. Each active pack with a date gets an all-day
event on its (effective) expiry date and one ``warn_days`` before it.
"""

from __future__ import annotations

import secrets
from datetime import date, timedelta

from sqlalchemy.orm import Session

from ..utils import utcnow
from . import inventory, prefs

TOKEN_KEY = "calendar_token"


def get_token(db: Session) -> str:
    token = prefs.get_value(db, TOKEN_KEY, "") or ""
    if not token:
        token = reset_token(db)
    return token


def reset_token(db: Session) -> str:
    token = secrets.token_urlsafe(24)
    prefs.set_value(db, TOKEN_KEY, token)
    return token


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(line: str) -> list[str]:
    """RFC 5545: lines longer than 75 octets continue on the next line after a space."""
    out, current, limit = [], "", 75
    for ch in line:
        if len((current + ch).encode()) > limit:
            out.append(current)
            current, limit = " " + ch, 75
        else:
            current += ch
    out.append(current)
    return out


def _event(uid: str, day: date, summary: str, description: str, url: str, stamp: str) -> list[str]:
    return [
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{stamp}",
        f"DTSTART;VALUE=DATE:{day:%Y%m%d}",
        f"DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}",
        f"SUMMARY:{_escape(summary)}",
        f"DESCRIPTION:{_escape(description)}",
        f"URL:{url}",
        "TRANSP:TRANSPARENT",
        "BEGIN:VALARM",
        "ACTION:DISPLAY",
        f"DESCRIPTION:{_escape(summary)}",
        "TRIGGER;RELATED=START:PT9H",
        "END:VALARM",
        "END:VEVENT",
    ]


def build_ics(db: Session, today: date, base_url: str) -> str:
    p = prefs.load(db)
    stamp = utcnow().strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//MedPi//Home medicine cabinet//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_escape('Medicines · ' + p.household_name)}",
        "REFRESH-INTERVAL;VALUE=DURATION:PT6H",
        "X-PUBLISHED-TTL:PT6H",
    ]
    for pkg in sorted(inventory.active_packages(db), key=lambda x: (x.effective_expiry or date.max, x.id)):
        expiry = pkg.effective_expiry
        if expiry is None:
            continue
        med = pkg.medicine
        name = f"{med.name} {med.strength}".strip()
        where = " · ".join(b for b in (pkg.location.name if pkg.location else "",
                                       pkg.person.name if pkg.person else "") if b)
        url = f"{base_url}/packages/{pkg.id}"
        what = "Use-by after opening" if pkg.pao_governs else "Expires"
        description = "\n".join(b for b in (where, f"Printed expiry: {pkg.expiry_label}" if pkg.expiry_label else "",
                                            url) if b)
        lines += _event(f"medpi-{pkg.id}-exp-{expiry:%Y%m%d}@medpi", expiry, f"{what}: {name}", description, url, stamp)
        warn = expiry - timedelta(days=p.warn_days)
        if warn > today - timedelta(days=1):
            lines += _event(f"medpi-{pkg.id}-warn-{expiry:%Y%m%d}@medpi", warn,
                            f"{name} expires in {p.warn_days} days", description, url, stamp)
    lines.append("END:VCALENDAR")
    return "\r\n".join(folded for line in lines for folded in _fold(line)) + "\r\n"
