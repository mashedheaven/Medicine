"""Expiry / manufacturing date extraction from OCR text of medicine packaging.

The extractor is deliberately rule-based and explainable:

1. Normalise each OCR line (accents, unicode punctuation, OCR digit confusions
   such as ``O3/2O27`` → ``03/2027``) and split keywords glued to numbers.
2. Find date-like candidates with a set of patterns: ``MM/YYYY``, ``MM/YY``,
   ``DD/MM/YYYY`` (day/month order resolved by validity, then the household's
   regional setting), ``YYYY-MM(-DD)``, month names in several languages
   (``MAR 2027``, ``31 MAR 27``) and compact digits right after an EXP label
   (``EXP 0327``, ``EXP 270331``).
3. Associate candidates with labels: on the same line (``EXP 03/2027``), in
   label-header tables (``MFG EXP`` above ``03/2025 02/2028``, mapped by order
   or by geometry when OCR boxes are available), or with a label directly above.
   Dates governed by MFG/MFD/PKD labels are kept as the *manufacturing* date.
4. Score with plausibility (expiries are rarely > 6 years out), "latest date on
   the pack" when no label was readable, repeated sightings and OCR confidence.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta

from ..utils import format_expiry, month_end, strip_accents
from .types import TextLine, as_lines, is_vertical

MIN_SCORE = 0.3

MONTHS: dict[str, int] = {}
for _num, _names in enumerate(
    [
        "JAN JANUARY JANV JANVIER JANUAR ENE ENERO GEN GENNAIO JANEIRO JANUARI",
        "FEB FEBRUARY FEV FEVR FEVRIER FEBRUAR FEBRERO FEBBRAIO FEVEREIRO FEBRUARI",
        "MAR MARCH MARS MARZ MAERZ MRZ MARZO MARCO MAC",
        "APR APRIL AVR AVRIL ABR ABRIL APRILE",
        "MAY MAI MAYO MAG MAGGIO MAIO MEI",
        "JUN JUNE JUIN JUNI JUNIO GIU GIUGNO JUNHO",
        "JUL JULY JUIL JUILLET JULI JULIO LUG LUGLIO JULHO JULAI",
        "AUG AUGUST AOU AOUT AGO AGOSTO OGOS AGU AGUSTUS",
        "SEP SEPT SEPTEMBER SEPTEMBRE SEPTIEMBRE SET SETTEMBRE SETEMBRO",
        "OCT OCTOBER OCTOBRE OKT OKTOBER OCTUBRE OTT OTTOBRE OUT OUTUBRO",
        "NOV NOVEMBER NOVEMBRE NOVIEMBRE NOVEMBRO",
        "DEC DECEMBER DECEMBRE DEZ DEZEMBER DIC DICIEMBRE DICEMBRE DEZEMBRO DIS DISEMBER DES DESEMBER",
    ],
    start=1,
):
    for _n in _names.split():
        MONTHS[_n] = _num
_MON = "|".join(sorted(MONTHS, key=len, reverse=True))

# A keyword must not be glued to letters on the left. On the right it may be followed by a
# non-letter, the end, or a digit-confusable letter that is itself followed by a digit
# ("EXPO3/27" = "EXP 03/27"), but never by ordinary letters ("EXPORT", "CADILA").
_KW_TAIL = r"(?=[^A-Z]|[OQDILSZB][0-9]|$)\.?"


def _kw(*alternatives: str) -> re.Pattern:
    return re.compile(r"(?<![A-Z])(?:" + "|".join(alternatives) + r")" + _KW_TAIL)


EXP_RE = _kw(
    r"EXP(?:IRY|IRES|IRATION)?\.?\s?(?:DATE|DTE|DT)",
    r"EXPIRATION", r"EXPIRES", r"EXPIRY", r"EXPIRE",
    r"E\.\s?DATE", r"E\.\s?DT",
    r"USE\s?BEFORE", r"USE\s?BY", r"BEST\s?BEFORE(?:\s?END)?", r"BBE", r"BB",
    r"VERWENDBAR\s?BIS", r"VERW\.?\s?BIS", r"VERFALL(?:SDATUM)?", r"HALTBAR\s?BIS",
    r"CADUCIDAD", r"CAD", r"SCADENZA", r"SCAD", r"VALIDADE", r"VAL", r"VENCIMENTO", r"VENC",
    r"PEREMPTION", r"A\s?UTILISER\s?AVANT", r"DLUO", r"DLU", r"HOUDBAAR\s?TOT", r"TE\s?GEBRUIKEN\s?TOT", r"THT",
    r"EXPY", r"EXPD", r"EXD", r"EXP", r"EKP", r"EXF", r"EXR", r"FXP", r"E\s?X\s?P",
    r"TARIKH\s?LUPUT", r"TAMAT\s?TEMPOH", r"GUNA\s?SEBELUM",          # Malay
    r"有效期至", r"有效日期", r"失效日期", r"有效期限", r"有效期",        # Chinese
    r"使用期限", r"有効期限",                                           # Japanese
)
MFG_RE = _kw(
    r"MFG\.?\s?(?:DATE|DTE|DT)", r"MFD\.?\s?(?:DATE|DT)", r"MFR\.?\s?(?:DATE|DT)", r"MNF\.?\s?(?:DATE|DT)",
    r"DATE\s?OF\s?(?:MANUFACTURE|MFG)", r"MANUFACTURING\s?DATE", r"MANUFACTURED(?:\s?ON)?",
    r"MANUF(?:ACTURE)?\.?\s?DATE", r"MAN\.?\s?DATE", r"M\.\s?DATE", r"M\.\s?DT",
    r"MFG", r"MFD", r"MNF", r"MFR",
    r"PKD", r"PACKED(?:\s?ON)?", r"PKG\.?\s?(?:DATE|DT)", r"PROD(?:UCTION)?\.?\s?(?:DATE|DT)", r"PRODUCED",
    r"HERSTELLDATUM", r"HERGESTELLT", r"FABRICACION", r"FABRICATION", r"FAB", r"DOM",
    r"TARIKH\s?DIBUAT", r"TARIKH\s?PEMBUATAN",
    r"生产日期", r"生產日期", r"制造日期", r"製造日期", r"製造年月日", r"製造年月",
)
LOT_RE = _kw(
    r"LOT\s?NO", r"LOTE", r"LOT", r"BATCH\s?NO", r"BATCH", r"BTCH",
    r"B\.\s?NO", r"BNO", r"B\s?NO", r"BN", r"CH\.?-?B", r"CHARGE", r"L\.\s?NO",
    r"NO\.?\s?KELOMPOK", r"生产批号", r"批号", r"批號", r"製造番号", r"ロット",
)

_PUNCT = str.maketrans({
    "／": "/", "⁄": "/", "∕": "/", "\\": "/", "－": "-", "–": "-", "—": "-", "‐": "-", "‑": "-",
    "．": ".", "·": ".", "•": ".", "：": ":", "，": ",", "’": "'", "‘": "'", "`": "'",
})
_DIGIT_FIX = str.maketrans({"O": "0", "Q": "0", "D": "0", "I": "1", "L": "1", "|": "1", "!": "1",
                            "S": "5", "Z": "2", "B": "8"})
_CONFUSABLE_RUN = re.compile(r"(?<![A-Z0-9])[0-9OQDILSZB|!][0-9OQDILSZB|!./\-]{2,}[0-9OQDILSZB|!]")

# Numbers immediately followed by a unit are doses, not dates.
_NO_UNIT = r"(?!\s?(?:MG|MCG|ML|GM|G(?![A-Z])|KG|%|IU|TAB|CAP))"
_SEP_OPT = r"[\s./\-,']{0,3}"
_SEP_NUM = r"\s?[./\-]\s?|\s"

P_DMONY = re.compile(
    rf"(?<![0-9])(?P<d>[0-3]?[0-9]){_SEP_OPT}(?P<mon>{_MON})(?![A-Z]){_SEP_OPT}(?P<y>(?:20)?[0-9]{{2}})(?![0-9])"
)
P_MONY = re.compile(rf"(?<![A-Z])(?P<mon>{_MON})(?![A-Z]){_SEP_OPT}(?P<y>20[0-9]{{2}}|[0-9]{{2}})(?![0-9])")
P_YMON = re.compile(rf"(?<![0-9])(?P<y>20[0-9]{{2}}){_SEP_OPT}(?P<mon>{_MON})(?![A-Z])")
P_YMD = re.compile(
    rf"(?<![0-9])(?P<y>20[0-9]{{2}})(?P<s1>{_SEP_NUM})(?P<m>[01]?[0-9])(?P<s2>{_SEP_NUM})(?P<d>[0-3]?[0-9])(?![0-9]){_NO_UNIT}"
)
P_XXY = re.compile(
    rf"(?<![0-9./\-])(?P<a>[0-3]?[0-9])(?P<s1>{_SEP_NUM})(?P<b>[0-3]?[0-9])(?P<s2>{_SEP_NUM})"
    rf"(?P<y>20[0-9]{{2}}|[0-9]{{2}})(?![0-9]){_NO_UNIT}"
)
P_MY = re.compile(
    rf"(?<![0-9./\-])(?P<m>0?[1-9]|1[0-2])(?P<s>{_SEP_NUM})(?P<y>20[0-9]{{2}}|[0-9]{{2}})(?![0-9])"
    rf"(?!\s?[./\-]\s?[0-9]){_NO_UNIT}"
)
P_YM = re.compile(
    rf"(?<![0-9./\-])(?P<y>20[0-9]{{2}})(?P<s>{_SEP_NUM})(?P<m>0?[1-9]|1[0-2])(?![0-9])(?!\s?[./\-]\s?[0-9]){_NO_UNIT}"
)
P_COMPACT = re.compile(r"[\s:.\-/]*(?P<n>[0-9]{8}|[0-9]{6}|[0-9]{4})(?![0-9])")
P_CJK = re.compile(r"(?P<y>20[0-9]{2})\s?年\s?(?P<m>[01]?[0-9])\s?月(?:\s?(?P<d>[0-3]?[0-9])\s?日)?")

# A number right after a currency/price label is a price, not a date (M.R.P. Rs. 12.50).
_PRICE_BEFORE = re.compile(r"(?:RS|INR|USD|SGD|S\$|RM|MRP|M\.R\.P|PRICE|₹|\$|€|£)\.?\s?[:.]?\s?$")
# Cues that a pack is US-made, where 03/04/27 means March 4th.
_US_CUES = re.compile(
    r"\bNDC\b|\bRX\s?ONLY\b|℞|\bMADE\sIN\s(?:THE\s)?USA\b|"
    r"\b(?:AL|AZ|AR|CA|CO|CT|DE|FL|GA|IL|IN|IA|KS|KY|LA|MD|MA|MI|MN|MO|NE|NV|NH|NJ|NM|NY|NC|OH|OK|OR|PA|SC|TN|TX|UT|"
    r"VA|WA|WI)\s\d{5}(?:-\d{4})?\b"
)
_SHELF_LIFE = [
    re.compile(r"(?:SHELF[\s-]?LIFE|保质期|保質期|有效期)\s?[:]?\s?(?P<n>\d{1,3})\s?(?P<u>个月|個月|月|年|MONTHS?|MTHS?|YEARS?|YRS?)"),
    re.compile(r"(?P<n>\d{1,3})\s?(?P<u>MONTHS?|YEARS?)\s(?:FROM|AFTER)\s(?:THE\s)?(?:DATE\s?OF\s?)?"
               r"(?:MFG|MANUFACTURE|MANUFACTURING|PRODUCTION|PROD)"),
    re.compile(r"USE\sWITHIN\s(?P<n>\d{1,3})\s?(?P<u>MONTHS?|YEARS?)\sOF\s(?:MFG|MANUFACTURE|PRODUCTION)"),
]


@dataclass
class DateCandidate:
    value: date
    precision: str  # "day" | "month"
    raw: str
    line: int
    start: int
    end: int
    pattern: str
    score: float = 0.0
    role: str = ""  # "expiry" | "mfg" | ""
    notes: list[str] = field(default_factory=list)
    associated: bool = False
    alternate: bool = False  # the other day/month reading of an ambiguous date
    agreement: int = 1  # number of independent readings (passes/crops) that found it
    source: str = "ocr"  # ocr | computed | vlm | gs1

    @property
    def iso(self) -> str:
        return self.value.strftime("%Y-%m") if self.precision == "month" else self.value.isoformat()

    @property
    def label(self) -> str:
        return format_expiry(self.value, self.precision)

    def as_dict(self) -> dict:
        return {
            "date": self.value.isoformat(),
            "precision": self.precision,
            "label": self.label,
            "raw": self.raw,
            "score": round(self.score, 3),
            "role": self.role,
            "notes": self.notes,
            "agreement": self.agreement,
            "source": self.source,
            "alternate": self.alternate,
        }


def tier(c: "DateCandidate | None") -> str:
    """confident → preselect (still one tap to confirm); choose → tappable chips; unsure → ask for help."""
    if c is None:
        return "none"
    if c.source == "gs1" or (c.score >= 0.85 and c.agreement >= 2):
        return "confident"
    if c.score >= 0.5:
        return "choose"
    return "unsure"


@dataclass
class DateExtraction:
    best: DateCandidate | None
    mfg: DateCandidate | None
    candidates: list[DateCandidate]
    lines: list[TextLine] = field(default_factory=list, repr=False)  # candidate.line indexes this

    def line_of(self, c: DateCandidate) -> TextLine | None:
        return self.lines[c.line] if 0 <= c.line < len(self.lines) else None

    def choices(self, n: int = 3) -> list[DateCandidate]:
        """Distinct expiry candidates to offer as tappable chips, best first."""
        out = [self.best] if self.best else []
        for c in self.candidates:
            if len(out) >= n:
                break
            if c.role != "mfg" and c not in out and c.score >= MIN_SCORE / 2:
                out.append(c)
        return out

    @property
    def tier(self) -> str:
        return tier(self.best)

    def as_dict(self) -> dict:
        return {
            "best": self.best.as_dict() if self.best else None,
            "mfg": self.mfg.as_dict() if self.mfg else None,
            "tier": self.tier,
            "choices": [c.as_dict() for c in self.choices()],
            "candidates": [c.as_dict() for c in self.candidates[:8]],
        }


@dataclass
class _Keyword:
    kind: str  # exp | mfg | lot
    start: int
    end: int


# ------------------------------------------------------------------ normalisation


def _separate_keyword(m: re.Match) -> str:
    s, end = m.string, m.end()
    if end < len(s) and s[end] not in " :":
        return m.group(0) + " "
    return m.group(0)


_DATE_LABEL_BEFORE = re.compile(r"[\s:.\-]{0,3}$")


def normalize_line(text: str) -> str:
    t = strip_accents(text).upper().translate(_PUNCT)
    t = re.sub(r"\s+", " ", t).strip()
    for rx in (EXP_RE, MFG_RE, LOT_RE):
        t = rx.sub(_separate_keyword, t)
    label_ends = [m.end() for rx in (EXP_RE, MFG_RE) for m in rx.finditer(t)]

    def fix_run(m: re.Match) -> str:
        # Repair "O3/2O27"-style confusions only in date-shaped runs: ones with a date
        # separator, or digits right after an EXP/MFG label. Batch codes like "DL2401" stay.
        run = m.group(0)
        digits = sum(c.isdigit() for c in run)
        letters = sum(c.isalpha() or c in "|!" for c in run)
        if not letters or digits < 2 or digits < letters:
            return run
        after_label = any(
            end <= m.start() and _DATE_LABEL_BEFORE.fullmatch(m.string[end:m.start()]) for end in label_ends
        )
        if any(sep in run for sep in "./-") or after_label:
            return run.translate(_DIGIT_FIX)
        return run

    return _CONFUSABLE_RUN.sub(fix_run, t)


def find_keywords(t: str) -> list[_Keyword]:
    found: list[_Keyword] = []
    for kind, rx in (("exp", EXP_RE), ("mfg", MFG_RE), ("lot", LOT_RE)):
        for m in rx.finditer(t):
            if kind == "mfg" and re.match(r"\.?\s?BY(?![A-Z])", t[m.end():].lstrip()):
                continue  # "Manufactured by: ACME Ltd" is a company line, not a date label
            found.append(_Keyword(kind, m.start(), m.end()))
    found.sort(key=lambda k: (k.start, -(k.end - k.start)))
    result: list[_Keyword] = []
    for k in found:
        if result and k.start < result[-1].end:
            continue
        result.append(k)
    return result


# ------------------------------------------------------------------ candidates


def _year(raw: str) -> int:
    y = int(raw)
    return 2000 + y if y < 100 else y


def _mk(year: int, month: int, day: int | None = None) -> tuple[date, str] | None:
    if not (2000 <= year <= 2099) or not (1 <= month <= 12):
        return None
    try:
        if not day:
            return month_end(year, month), "month"
        return date(year, month, day), "day"
    except ValueError:
        return None


def _same_sep(a: str, b: str) -> bool:
    return a.strip() == b.strip()


def _line_candidates(t: str, line: int, date_order: str) -> list[DateCandidate]:
    out: list[DateCandidate] = []

    def add(m: re.Match, made, pattern: str, base: float, notes: tuple[str, ...] = (), alternate: bool = False) -> None:
        if made is None:
            return
        if _PRICE_BEFORE.search(t[max(0, m.start() - 8):m.start()]):
            return  # "M.R.P. Rs. 12.50" is a price
        value, precision = made
        out.append(DateCandidate(value, precision, m.group(0).strip(), line, m.start(), m.end(), pattern, base,
                                 notes=list(notes), alternate=alternate))

    for m in P_DMONY.finditer(t):
        add(m, _mk(_year(m["y"]), MONTHS[m["mon"]], int(m["d"])), "d-mon-y", 0.6 if len(m["y"]) == 4 else 0.55)
    for m in P_MONY.finditer(t):
        add(m, _mk(_year(m["y"]), MONTHS[m["mon"]]), "mon-y", 0.58 if len(m["y"]) == 4 else 0.5)
    for m in P_YMON.finditer(t):
        add(m, _mk(int(m["y"]), MONTHS[m["mon"]]), "y-mon", 0.55)
    for m in P_YMD.finditer(t):
        if _same_sep(m["s1"], m["s2"]):
            add(m, _mk(int(m["y"]), int(m["m"]), int(m["d"])), "y-m-d", 0.6)
    for m in P_XXY.finditer(t):
        if not _same_sep(m["s1"], m["s2"]):
            continue
        a, b, year = int(m["a"]), int(m["b"]), _year(m["y"])
        base = 0.55 if len(m["y"]) == 4 else 0.48
        if m["s1"].strip() == "":
            base -= 0.15
        if a > 12 >= b:
            add(m, _mk(year, b, a), "d-m-y", base)
        elif b > 12 >= a:
            add(m, _mk(year, a, b), "m-d-y", base)
        elif a == b:
            add(m, _mk(year, a, b), "d-m-y", base)
        elif a <= 12 and b <= 12:
            # Both readings are valid: offer both, preferring the regional order.
            first, second = ((a, b), (b, a)) if date_order == "MDY" else ((b, a), (a, b))
            order = "month/day" if date_order == "MDY" else "day/month"
            add(m, _mk(year, *first), "d-m-y", base - 0.12, (f"{order} order assumed",))
            add(m, _mk(year, *second), "d-m-y", base - 0.22, ("other day/month reading",), alternate=True)
    for m in P_MY.finditer(t):
        base = 0.52 if len(m["y"]) == 4 else 0.38
        if m["s"].strip() == "":
            base -= 0.15
        add(m, _mk(_year(m["y"]), int(m["m"])), "m-y", base)
    for m in P_YM.finditer(t):
        base = 0.5 - (0.15 if m["s"].strip() == "" else 0.0)
        add(m, _mk(int(m["y"]), int(m["m"])), "y-m", base)
    for m in P_CJK.finditer(t):
        add(m, _mk(int(m["y"]), int(m["m"]), int(m["d"]) if m["d"] else None), "cjk", 0.6)

    # Drop candidates contained in a longer one ("MAR 2027" inside "31 MAR 2027").
    out.sort(key=lambda c: (-(c.end - c.start), c.start))
    kept: list[DateCandidate] = []
    for c in out:
        if any(k.start <= c.start and c.end <= k.end and (k.start, k.end) != (c.start, c.end) for k in kept):
            continue
        if any((k.start, k.end) == (c.start, c.end) and k.value == c.value for k in kept):
            continue
        kept.append(c)
    return kept


def _add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    return date(year, month, min(d.day, month_end(year, month).day))


def _shelf_life_months(texts: list[str]) -> tuple[int, str] | None:
    for t in texts:
        for rx in _SHELF_LIFE:
            m = rx.search(t)
            if m:
                n = int(m["n"])
                unit = m["u"]
                months = n * 12 if unit in ("年",) or unit.startswith(("YEAR", "YR")) else n
                if 3 <= months <= 120:
                    return months, m.group(0)
    return None


def _months_between(a: date, b: date) -> int:
    return (b.year - a.year) * 12 + (b.month - a.month)


def _compact_after(t: str, kw: _Keyword, line: int, date_order: str) -> list[DateCandidate]:
    """Digits right after an EXP label: 0327, 032027, 270331, 20270331..."""
    m = P_COMPACT.match(t, kw.end)
    if not m or m.start("n") - kw.end > 4:
        return []
    n = m["n"]
    options: list[tuple[tuple[date, str] | None, str, float]] = []
    if len(n) == 4:
        options.append((_mk(2000 + int(n[2:]), int(n[:2])), "mmyy", 0.32))
        options.append((_mk(2000 + int(n[:2]), int(n[2:])), "yymm", 0.22))
    elif len(n) == 6:
        options.append((_mk(int(n[2:]), int(n[:2])), "mmyyyy", 0.36))
        options.append((_mk(2000 + int(n[:2]), int(n[2:4]), int(n[4:]) or None), "yymmdd", 0.34))
        if int(n[:2]):
            options.append((_mk(2000 + int(n[4:]), int(n[2:4]), int(n[:2])), "ddmmyy", 0.3))
    else:
        options.append((_mk(int(n[:4]), int(n[4:6]), int(n[6:])), "yyyymmdd", 0.4))
        d, mo = int(n[:2]), int(n[2:4])
        if date_order == "MDY":
            d, mo = mo, d
        options.append((_mk(int(n[4:]), mo, d), "ddmmyyyy", 0.36))
    out = []
    for made, pattern, base in options:
        if made is not None:
            out.append(DateCandidate(made[0], made[1], n, line, m.start("n"), m.end("n"), pattern, base))
    return out


# ------------------------------------------------------------------ association


def _span_box(line: TextLine, text: str, start: int, end: int):
    if line.box is None or not text:
        return None
    if line.vertical:  # reading direction unknown for sideways text: use the whole box
        return line.box
    x0, y0, x1, y1 = line.box
    width = x1 - x0
    n = max(1, len(text))
    return (x0 + width * start / n, y0, x0 + width * end / n, y1)


def _apply(c: DateCandidate, kind: str, gap: int | None, same_line: bool, how: str) -> None:
    if kind == "exp":
        if same_line:
            bonus = 0.45 if gap is not None and gap <= 4 else 0.35 if gap is not None and gap <= 16 else 0.22
        else:
            bonus = 0.3
        c.score += bonus
        c.role = "expiry"
        c.notes.append(f"EXP label {how}")
        c.associated = True
    elif kind == "mfg":
        c.score -= 0.45 if same_line else 0.3
        c.role = "mfg"
        c.notes.append(f"manufacturing-date label {how}")
        c.associated = True
    elif kind == "lot" and same_line and gap is not None and gap <= 4:
        c.score -= 0.35
        c.notes.append("follows a batch/lot label")
        c.associated = True


def _header_groups(kws: list[_Keyword], cands: list[DateCandidate]) -> list[list[_Keyword]]:
    """Runs of labels with no date between them, e.g. 'B.NO. MFG.DT. EXP.DT.'."""
    groups: list[list[_Keyword]] = []
    current: list[_Keyword] = []
    for k in kws:
        if current and any(current[-1].end <= c.start and c.end <= k.start for c in cands):
            groups.append(current)
            current = []
        current.append(k)
    if current:
        groups.append(current)
    return [g for g in groups if sum(k.kind in ("exp", "mfg") for k in g) >= 2]


def _relation(kb, cb) -> float | None:
    """Geometric affinity of a date box to a label box (smaller = closer)."""
    kx0, ky0, kx1, ky1 = kb
    cx0, cy0, cx1, cy1 = cb
    h = max(1.0, ky1 - ky0)
    kcy, ccy = (ky0 + ky1) / 2, (cy0 + cy1) / 2
    if abs(kcy - ccy) < 0.6 * h and cx0 >= kx1 - 0.5 * h and cx0 - kx1 <= 6 * h:
        return max(0.0, cx0 - kx1) / h
    if cy0 >= ky1 - 0.5 * h and cy0 - ky1 <= 3 * h:
        overlap = min(kx1, cx1) - max(kx0, cx0)
        width = max(1.0, min(kx1 - kx0, cx1 - cx0))
        ccx = (cx0 + cx1) / 2
        if overlap > 0.2 * width or kx0 - h <= ccx <= kx1 + h:
            return 1.0 + max(0.0, cy0 - ky1) / h
    return None


def _rotate_box(box, turn: int):
    """Map an image box into the text frame of sideways text (turn 1 = reads top→bottom)."""
    x0, y0, x1, y1 = box
    pts = [(x0, y0), (x1, y1)]
    if turn == 1:
        pts = [(y, -x) for x, y in pts]
    else:
        pts = [(-y, x) for x, y in pts]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _box_relation(kbox, cbox) -> float | None:
    kv, cv = is_vertical(kbox), is_vertical(cbox)
    if kv != cv:
        return None
    if not kv:
        return _relation(kbox, cbox)
    # Sideways text: try both reading directions; in the wrong one the label ends up
    # below/right of the value, which _relation never accepts.
    rels = [_relation(_rotate_box(kbox, t), _rotate_box(cbox, t)) for t in (1, 2)]
    rels = [r for r in rels if r is not None]
    return min(rels) if rels else None


def _associate(lines: list[TextLine], norm: list[str], kws: list[list[_Keyword]], cands: list[DateCandidate]) -> None:
    by_line: dict[int, list[DateCandidate]] = {}
    for c in cands:
        by_line.setdefault(c.line, []).append(c)
    for lst in by_line.values():
        lst.sort(key=lambda c: c.start)

    # 1. Header runs on the same line: "MFG EXP 03/2025 02/2028" → map dates in order.
    for i, line_kws in enumerate(kws):
        line_cands = by_line.get(i, [])
        for group in _header_groups(line_kws, line_cands):
            date_kws = [k for k in group if k.kind in ("exp", "mfg")]
            following = [c for c in line_cands if c.start >= group[-1].end and not c.associated]
            for k, c in zip(date_kws, _distinct_spans(following)):
                for same in following:
                    if (same.start, same.end) == (c.start, c.end):
                        _apply(same, k.kind, None, True, "(table header)")

    # 2. Nearest preceding label on the same line.
    for c in cands:
        if c.associated:
            continue
        line_kws = kws[c.line]
        before = [k for k in line_kws if k.end <= c.start]
        after = [k for k in line_kws if k.start >= c.end]
        if before:
            k = before[-1]
            _apply(c, k.kind, c.start - k.end, True, "on the same line")
        elif after and after[0].kind == "exp" and after[0].start - c.end <= 4:
            c.score += 0.1
            c.role = "expiry"
            c.notes.append("EXP label right after")
            c.associated = True

    # 3. Labels on other lines: geometry when boxes exist, else reading order.
    anchors = []
    for i, line_kws in enumerate(kws):
        line_cands = by_line.get(i, [])
        for idx, k in enumerate(line_kws):
            nxt = line_kws[idx + 1].start if idx + 1 < len(line_kws) else 10**9
            has_value = any(k.end <= c.start < nxt for c in line_cands)
            if not has_value:
                anchors.append((k, i, _span_box(lines[i], norm[i], k.start, k.end)))
    if not anchors:
        return
    for c in cands:
        if c.associated:
            continue
        line = lines[c.line]
        cbox = _span_box(line, norm[c.line], c.start, c.end)
        chosen = None
        if cbox is not None:
            best_rel = None
            for k, i, kbox in anchors:
                if i == c.line or kbox is None or lines[i].view != line.view or k.kind == "lot":
                    continue
                rel = _box_relation(kbox, cbox)
                if rel is not None and (best_rel is None or rel < best_rel):
                    best_rel, chosen = rel, k
        else:
            j = c.line - 1
            if j >= 0 and lines[j].view == line.view:
                date_kws = [k for k, i, _ in anchors if i == j and k.kind in ("exp", "mfg")]
                if len(date_kws) == 1:
                    chosen = date_kws[0]
                elif len(date_kws) > 1:
                    spans = _distinct_spans(by_line.get(c.line, []))
                    pos = next((n for n, s in enumerate(spans) if (s.start, s.end) == (c.start, c.end)), None)
                    if pos is not None and pos < len(date_kws):
                        chosen = date_kws[pos]
        if chosen is not None:
            _apply(c, chosen.kind, None, False, "above/beside it")


def _distinct_spans(cands: list[DateCandidate]) -> list[DateCandidate]:
    seen, out = set(), []
    for c in sorted(cands, key=lambda c: c.start):
        if (c.start, c.end) not in seen:
            seen.add((c.start, c.end))
            out.append(c)
    return out


# ------------------------------------------------------------------ scoring


def _plausibility(d: date, today: date) -> float:
    """Medicine expiries fall roughly between 3 years ago and 6 years ahead."""
    days = (d - today).days
    if days > int(365.25 * 6) or days < -int(365.25 * 3):
        return -0.5
    return 0.1


def us_cues(texts: list[str]) -> bool:
    return any(_US_CUES.search(t) for t in texts)


def extract_dates(
    lines,
    date_order: str = "DMY",
    today: date | None = None,
    require_plausible: bool = True,
    us_origin: bool = False,
) -> DateExtraction:
    """Find the expiry (and manufacturing) date in OCR lines (strings or TextLine).

    ``date_order`` is the household default for ambiguous NN/NN/NN dates; US-origin cues
    (NDC, "Rx only", a US address, a US GTIN via ``us_origin``) switch it to month-first.
    """
    today = today or date.today()
    tl = [line for line in as_lines(lines) if not getattr(line, "redacted", False)]
    norm = [normalize_line(line.text) for line in tl]
    date_order = "MDY" if str(date_order).upper() == "MDY" or us_origin or us_cues(norm) else "DMY"
    kws = [find_keywords(t) for t in norm]

    cands: list[DateCandidate] = []
    for i, t in enumerate(norm):
        line_cands = _line_candidates(t, i, date_order)
        for k in kws[i]:
            if k.kind == "exp":
                for c in _compact_after(t, k, i, date_order):
                    if not any(c.start < o.end and o.start < c.end for o in line_cands):
                        line_cands.append(c)
        cands.extend(line_cands)

    if cands:
        _associate(tl, norm, kws, cands)

    # Shelf life printed instead of an expiry ("MFG 03/2025 · shelf life 36 months", "保质期 36个月").
    strong_exp = any(c.role == "expiry" and c.score >= 0.5 for c in cands)
    mfg_cands = sorted((c for c in cands if c.role == "mfg"), key=lambda c: c.score, reverse=True)
    shelf = _shelf_life_months(norm)
    if shelf and mfg_cands and not strong_exp:
        months, raw = shelf
        mfg = mfg_cands[0]
        if mfg.precision == "month":
            first = date(mfg.value.year, mfg.value.month, 1)
            last = _add_months(first, months - 1)
            value, precision = month_end(last.year, last.month), "month"
        else:
            value, precision = _add_months(mfg.value, months) - timedelta(days=1), "day"
        cands.append(DateCandidate(
            value, precision, raw, mfg.line, mfg.start, mfg.end, "computed", 0.62, role="expiry",
            notes=[f"computed: made {mfg.label} + {months} months shelf life"], associated=True, source="computed",
        ))
    if not cands:
        return DateExtraction(None, None, [])

    labelled_exp = any(c.role == "expiry" for c in cands)
    primaries = [c for c in cands if not c.alternate]
    if labelled_exp:
        for c in cands:
            if not c.associated and c.role == "":
                c.score -= 0.15  # an anchored date beats an unanchored one
                c.notes.append("no EXP label nearby")
    else:
        mfg_dates = [c.value for c in primaries if c.role == "mfg"]
        free = sorted({c.value for c in primaries if c.role != "mfg"})
        if mfg_dates:
            newest_mfg = max(mfg_dates)
            for c in cands:
                if c.role != "mfg" and 150 <= (c.value - newest_mfg).days <= 365 * 6:
                    c.score += 0.15
                    c.notes.append("after the manufacturing date")
        elif len(free) >= 2:
            for c in primaries:
                if c.value == free[-1]:
                    c.score += 0.12
                    c.notes.append("latest date on the pack")
                elif c.value == free[0]:
                    c.score -= 0.08

    # EXP must come after MFG, normally 6–60 months later for medicines.
    if mfg_cands:
        mfg_value = mfg_cands[0].value
        for c in cands:
            if c.role == "mfg" or c.source == "computed":
                continue
            span = _months_between(mfg_value, c.value)
            if c.value <= mfg_value:
                c.score -= 0.4
                c.notes.append("not after the manufacturing date")
            elif span < 6 or span > 60:
                c.score -= 0.15
                c.notes.append(f"unusual shelf life ({span} months)")

    for c in cands:
        if require_plausible:
            c.score += _plausibility(c.value, today)
        conf = max(0.0, min(1.0, tl[c.line].confidence))
        c.score = max(0.0, min(0.99, c.score * (0.75 + 0.25 * conf)))

    # Merge identical dates. Repeats within one view (printed twice) and agreement between
    # independent readings (other orientations, focus crops) both add confidence.
    groups: dict[tuple[date, str], list[DateCandidate]] = {}
    for c in cands:
        groups.setdefault((c.value, c.precision), []).append(c)
    merged: list[DateCandidate] = []
    for group in groups.values():
        group.sort(key=lambda c: c.score, reverse=True)
        top = group[0]
        same_role = [c for c in group if c.role == top.role]
        per_view = Counter(tl[c.line].view for c in same_role)
        repeats = max(per_view.values()) if per_view else 1
        if repeats > 1:
            top.score = min(0.99, top.score + min(0.1, 0.04 * (repeats - 1)))
            top.notes.append(f"printed {repeats}× on the pack")
        top.agreement = len(per_view)
        if top.agreement > 1:
            top.score = min(0.99, top.score + min(0.1, 0.05 * (top.agreement - 1)))
            top.notes.append(f"confirmed by {top.agreement} readings")
        if top.alternate and any(not c.alternate for c in group):
            top.alternate = False
        merged.append(top)
    merged.sort(key=lambda c: c.score, reverse=True)

    best = next((c for c in merged if c.role != "mfg" and c.score >= MIN_SCORE), None)
    mfg = next((c for c in merged if c.role == "mfg"), None)
    return DateExtraction(best, mfg, merged, tl)


def keyword_boxes(lines, kinds=("exp",)) -> list[tuple[int, str, tuple[float, float, float, float]]]:
    """(line index, kind, box) of date labels on horizontal lines — used to crop focus regions."""
    out = []
    for i, line in enumerate(as_lines(lines)):
        if line.box is None or line.vertical:
            continue
        t = normalize_line(line.text)
        for k in find_keywords(t):
            if k.kind in kinds:
                out.append((i, k.kind, _span_box(line, t, k.start, k.end)))
    return out
