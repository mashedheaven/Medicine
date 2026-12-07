"""Small date/format helpers shared by services, templates and the OCR pipeline."""

from __future__ import annotations

import calendar
import re
import unicodedata
from datetime import date, datetime, timezone

MONTH_ABBR = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def utcnow() -> datetime:
    """Naive UTC timestamp (what we store in the database)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_local(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone()


def month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def format_expiry(d: date | None, precision: str = "day") -> str:
    if d is None:
        return ""
    if precision == "month":
        return f"{MONTH_ABBR[d.month]} {d.year}"
    return f"{d.day} {MONTH_ABBR[d.month]} {d.year}"


def expiry_input_value(d: date | None, precision: str = "day") -> str:
    """Value for an <input type=month|date>."""
    if d is None:
        return ""
    return d.strftime("%Y-%m") if precision == "month" else d.isoformat()


def humanize_days(days: int) -> str:
    """'in 3 weeks', '2 months ago', 'today'..."""
    if days == 0:
        return "today"
    if days == 1:
        return "tomorrow"
    if days == -1:
        return "yesterday"
    n = abs(days)
    if n < 14:
        span = f"{n} days"
    elif n < 60:
        weeks = round(n / 7)
        span = f"{weeks} weeks"
    elif n < 730:
        months = round(n / 30.44)
        span = f"{months} months"
    else:
        years = n / 365.25
        txt = f"{years:.1f}".rstrip("0").rstrip(".")
        span = f"{txt} years"
    return f"in {span}" if days > 0 else f"{span} ago"


def format_qty(value: float | None) -> str:
    if value is None:
        return ""
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.2f}".rstrip("0").rstrip(".")


def strip_accents(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def normalize_name(text: str) -> str:
    """Case/accent/punctuation-insensitive key used for matching names."""
    text = strip_accents(text).casefold()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def smart_title(text: str) -> str:
    """Title-case SHOUTED label text but leave mixed-case text alone."""
    text = " ".join(text.split())
    letters = [c for c in text if c.isalpha()]
    if letters and all(c.isupper() for c in letters) and len(letters) > 3:
        return " ".join(w if any(ch.isdigit() for ch in w) and len(w) <= 4 else w.capitalize() for w in text.split())
    return text


_ISO_MONTH = re.compile(r"^(\d{4})[-/.](\d{1,2})$")
_ISO_DAY = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
_MY = re.compile(r"^(\d{1,2})[-/.\s](\d{4}|\d{2})$")
_DMY = re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4}|\d{2})$")


def _year(raw: str) -> int:
    y = int(raw)
    return 2000 + y if y < 100 else y


def parse_expiry_input(text: str | None, date_order: str = "DMY") -> tuple[date, str] | None:
    """Parse what a person typed (or a native month/date input) into (date, precision).

    Month precision is stored as the last day of that month — medicines labelled
    "EXP 03/2027" may be used until the end of March 2027.
    """
    if not text:
        return None
    text = text.strip()
    if not text:
        return None
    try:
        if m := _ISO_DAY.match(text):
            return date(int(m[1]), int(m[2]), int(m[3])), "day"
        if m := _ISO_MONTH.match(text):
            return month_end(int(m[1]), int(m[2])), "month"
        if m := _MY.match(text):
            return month_end(_year(m[2]), int(m[1])), "month"
        if m := _DMY.match(text):
            a, b, y = int(m[1]), int(m[2]), _year(m[3])
            day, month = (b, a) if date_order.upper() == "MDY" else (a, b)
            if month > 12 and day <= 12:
                day, month = month, day
            return date(y, month, day), "day"
    except ValueError:
        return None
    # Fall back to the OCR date grammar for things like "Mar 2027" or "31 MAR 27".
    from .ocr.dates import extract_dates

    found = extract_dates([text], date_order=date_order, require_plausible=False)
    if found.best is not None:
        return found.best.value, found.best.precision
    return None


def parse_float(text: str | None) -> float | None:
    if text is None:
        return None
    text = str(text).strip().replace(",", ".")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None
