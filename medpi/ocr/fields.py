"""Name, strength, form, pack size, batch and manufacturer from OCR lines."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from statistics import median

from ..utils import normalize_name, smart_title, strip_accents
from .dates import EXP_RE, LOT_RE, MFG_RE, P_MONY, P_MY
from .drugs import find_generics
from .types import TextLine, as_lines


@dataclass
class Guess:
    value: object
    confidence: float
    source: str = "ocr"
    raw: str = ""
    alternatives: list = field(default_factory=list)
    extra: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "value": self.value,
            "confidence": round(self.confidence, 3),
            "source": self.source,
            "raw": self.raw,
            "alternatives": self.alternatives[:5],
            **self.extra,
        }


def _upper(text: str) -> str:
    return " ".join(strip_accents(text).upper().split())


# ------------------------------------------------------------------ strength

_STRENGTH_RE = re.compile(
    r"(?<![A-Z0-9.,])(?P<n>\d+(?:[.,]\d+)?)\s?(?P<u>MCG|µG|ΜG|UG|MG|IU|I\.U\.|%|MMOL|MEQ)"
    r"(?:\s?(?:/|PER)\s?(?P<n2>\d+(?:[.,]\d+)?)?\s?(?P<u2>ML|G|TAB(?:LET)?|DOSE|ACTUATION|SPRAY|PUFF|DROP|SACHET))?"
    r"(?:\s?(?P<ww>W/W|W/V|V/V))?"
    r"(?![A-Z])"
)
_UNIT_NAMES = {"MCG": "mcg", "µG": "mcg", "ΜG": "mcg", "UG": "mcg", "MG": "mg", "IU": "IU", "I.U.": "IU",
               "%": "%", "MMOL": "mmol", "MEQ": "mEq"}


def _fmt_num(raw: str) -> str:
    raw = raw.replace(",", ".")
    if "." in raw:
        raw = raw.rstrip("0").rstrip(".")
    return raw


def _strengths(text: str) -> list[str]:
    out = []
    for m in _STRENGTH_RE.finditer(_upper(text)):
        unit = _UNIT_NAMES[m["u"]]
        value = f"{_fmt_num(m['n'])}{'' if unit == '%' else ' '}{unit}"
        if m["u2"]:
            per = _fmt_num(m["n2"]) + " " if m["n2"] else ""
            u2 = m["u2"].lower().replace("tablet", "tab")
            value += f"/{per}{u2}"
        if m["ww"]:
            value += f" {m['ww'].lower()}"
        out.append(value)
    return out


# ------------------------------------------------------------------ form

_FORMS: list[tuple[re.Pattern, str, str]] = [
    (re.compile(p), form, unit)
    for p, form, unit in [
        (r"\bEYE\s?DROPS?\b", "eye drops", "ml"),
        (r"\bEAR\s?DROPS?\b", "ear drops", "ml"),
        (r"\bNASAL\s?SPRAY\b", "nasal spray", "ml"),
        (r"\b(?:ORAL\s)?DROPS\b", "drops", "ml"),
        (r"\b(?:EFFERVESCENT|CHEWABLE|DISPERSIBLE|FILM[\s-]?COATED)?\s?TAB(?:LET)?S?\b|\bTABLETTEN\b|\bCOMPRIM[EI]S?\b", "tablet", "tablets"),
        (r"\bCAPS\b|\bCAPSULES?\b|\bKAPSELN\b|\bCAPSULAS\b|\bGELULES?\b|\bSOFTGELS?\b", "capsule", "capsules"),
        (r"\bSYRUP\b|\bSIRUP\b|\bSIROP\b|\bJARABE\b|\bLINCTUS\b", "syrup", "ml"),
        (r"\bSUSPENSION\b", "suspension", "ml"),
        (r"\b(?:ORAL\s)?SOLUTION\b|\bLOSUNG\b", "solution", "ml"),
        (r"\bINHALER\b|\bINHALATION\s?AEROSOL\b|\bROTACAPS?\b|\bMDI\b", "inhaler", "doses"),
        (r"\bSPRAY\b", "spray", "ml"),
        (r"\bCREAM\b|\bCREME\b", "cream", "g"),
        (r"\bOINTMENT\b|\bSALBE\b|\bPOMMADE\b", "ointment", "g"),
        (r"\bGEL\b", "gel", "g"),
        (r"\bLOTION\b", "lotion", "ml"),
        (r"\bSACHETS?\b", "sachet", "sachets"),
        (r"\bGRANULES\b", "granules", "g"),
        (r"\bPOWDER\b", "powder", "g"),
        (r"\bLOZENGES?\b|\bPASTILLES?\b", "lozenge", "pieces"),
        (r"\bPATCH(?:ES)?\b", "patch", "patches"),
        (r"\bSUPPOSITOR(?:Y|IES)\b", "suppository", "pieces"),
        (r"\bINJECTION\b|\bAMPOULES?\b", "injection", "ml"),
    ]
]

UNIT_FOR_FORM = {form: unit for _, form, unit in _FORMS}


# ------------------------------------------------------------------ quantity

_COUNT_UNITS = r"TABLETS?|TABS?|TABLETTEN|CAPSULES?|CAPS|KAPSELN|SACHETS?|LOZENGES?|PASTILLES?|PATCHES|SUPPOSITORIES|DOSES|PUFFS|METERED\s?DOSES|STRIPS"
_QTY_MULT = re.compile(rf"(?<![0-9])(?P<a>\d{{1,3}})\s?[X×]\s?(?P<b>\d{{1,3}})(?:\s?(?P<u>{_COUNT_UNITS}))?(?![0-9])")
_QTY_OF = re.compile(rf"(?:STRIP|BLISTER|PACK|BOTTLE|BOX|CARTON)\s?OF\s?(?P<n>\d{{1,4}})\s?(?P<u>{_COUNT_UNITS})?")
_QTY_COUNT = re.compile(rf"(?<![0-9.,/])(?P<n>\d{{1,4}})\s?(?P<u>{_COUNT_UNITS})(?![A-Z])")
_QTY_VOLUME = re.compile(r"(?<![0-9.,/])(?P<n>\d{1,4}(?:[.,]\d+)?)\s?(?P<u>ML|L|G|GM|GMS|GRAMS?)(?![A-Z/])")
_DOSE_CONTEXT = re.compile(r"\b(EACH|PER|EVERY|TAKE|DOSE|DAILY|TIMES|HOURS?|CONTAINS?)\b")


def _count_unit(raw: str | None) -> str:
    raw = (raw or "").upper()
    if raw.startswith("CAP") or raw.startswith("KAP"):
        return "capsules"
    if raw.startswith("SACHET"):
        return "sachets"
    if raw.startswith(("LOZ", "PAST")):
        return "pieces"
    if raw.startswith("PATCH"):
        return "patches"
    if raw.startswith("SUPP"):
        return "pieces"
    if raw.startswith(("DOSE", "PUFF", "METERED")):
        return "doses"
    return "tablets"


@dataclass
class _Qty:
    value: float
    unit: str
    score: float
    raw: str


def _quantities(text: str, weight: float) -> list[_Qty]:
    t = _upper(text)
    out: list[_Qty] = []
    dose_context = bool(_DOSE_CONTEXT.search(t))
    for m in _QTY_MULT.finditer(t):
        a, b = int(m["a"]), int(m["b"])
        if 1 <= a <= 50 and 1 <= b <= 100:
            out.append(_Qty(a * b, _count_unit(m["u"]), 0.7 * weight + (0.1 if m["u"] else 0), m.group(0)))
    for m in _QTY_OF.finditer(t):
        out.append(_Qty(int(m["n"]), _count_unit(m["u"]), 0.75 * weight, m.group(0)))
    for m in _QTY_COUNT.finditer(t):
        n = int(m["n"])
        if 1 <= n <= 1000:
            out.append(_Qty(n, _count_unit(m["u"]), (0.35 if dose_context else 0.6) * weight, m.group(0)))
    for m in _QTY_VOLUME.finditer(t):
        n = float(m["n"].replace(",", "."))
        unit = m["u"]
        if unit == "L":
            n, unit = n * 1000, "ML"
        if n <= 0 or n > 5000:
            continue
        u = "ml" if unit == "ML" else "g"
        base = 0.55 if n >= 10 else 0.25
        if dose_context:
            base -= 0.25
        out.append(_Qty(n, u, base * weight, m.group(0)))
    return out


# ------------------------------------------------------------------ batch & manufacturer

_BATCH_VALUE = re.compile(r"[\s:.#\-]*(?P<v>[A-Z0-9][A-Z0-9\-/]{2,19})")
_COMPANY = re.compile(
    r"\b(LTD|LIMITED|PVT|PRIVATE|INC|LLC|GMBH|AG|PLC|S\.?A\.?|S\.?P\.?A\.?|CORP(?:ORATION)?|"
    r"PHARMA(?:CEUTICALS?)?|LAB(?:ORATORIE)?S|LABORATORIES|HEALTHCARE|LIFESCIENCES?|REMEDIES|BIOTECH)\b"
)
_COMPANY_PREFIX = re.compile(
    r"^.*?\b(?:MFD|MFG|MANUFACTURED|MKTD|MARKETED|DISTRIBUTED|IMPORTED|PACKED)\.?\s?(?:AND\s\w+\s)?BY\s?[:.]?\s?",
)


_DATEISH = re.compile(r"^\d{1,4}[./\-]\d{1,4}(?:[./\-]\d{2,4})?$")


def _batch_token(value: str) -> bool:
    value = value.strip("-/.")
    if not (3 <= len(value) <= 20) or not any(c.isdigit() for c in value):
        return False
    if EXP_RE.match(value) or MFG_RE.match(value) or LOT_RE.match(value):
        return False
    return not (_DATEISH.match(value) or P_MY.fullmatch(value) or P_MONY.fullmatch(value))


_GLUED_DATE = re.compile(r"^(?P<code>[A-Z0-9][A-Z0-9\-]{2,19}?)(?P<date>\d{1,2}[./\-]\d{2,4})$")
_NOT_A_BATCH_LINE = re.compile(r"\b(LTD|LIMITED|PVT|INC|PLOT|ROAD|STREET|DIST|BY|MKTD|MARKETED|MANUFACTURED|PHARMA)\b")


def _clean_batch(token: str) -> str | None:
    token = token.strip(",;:()[]").strip("-/.")
    m = _GLUED_DATE.match(token)
    if m:  # "MP2411703/2025": OCR glued the batch to the MFG date
        token = m["code"]
    return token if _batch_token(token) and re.fullmatch(r"[A-Z0-9][A-Z0-9\-/]{2,19}", token) else None


def _batch(lines) -> Guess | None:
    tl = as_lines(lines)
    for idx, line in enumerate(tl):
        t = _upper(line.text)
        for m in LOT_RE.finditer(t):
            v = _BATCH_VALUE.match(t, m.end())
            if v and (value := _clean_batch(v["v"])):
                return Guess(value, 0.8, raw=m.group(0) + v.group(0))
            # Table layout: "B.No.  MFG.DT.  EXP.DT." with the values on the next line(s).
            if any(c.isdigit() for c in t[m.end():]) or line.vertical:
                continue
            for follow in tl[idx + 1: idx + 5]:
                ft = _upper(follow.text)
                tokens = ft.split()
                if tokens and all(not any(c.isdigit() for c in tok) for tok in tokens):
                    continue  # another label-only line
                if follow.view != line.view or len(tokens) > 4 or _NOT_A_BATCH_LINE.search(ft):
                    break
                for tok in tokens:
                    if value := _clean_batch(tok):
                        return Guess(value, 0.6, raw=f"{line.text} / {follow.text}")
                break
    return None


def _manufacturer(lines: list[str]) -> Guess | None:
    best: tuple[float, str, str] | None = None
    for i, text in enumerate(lines):
        t = _upper(text)
        if not _COMPANY.search(t):
            continue
        has_by = bool(_COMPANY_PREFIX.match(t))
        cleaned = _COMPANY_PREFIX.sub("", t)
        cleaned = re.split(r",|\bPLOT\b|\bNO\.|\bROAD\b|\bDIST\b|\bIND(?:USTRIAL)?\s?AREA\b", cleaned)[0]
        cleaned = re.sub(r"[^A-Z0-9&.\- ]", " ", cleaned)
        words: list[str] = []
        for w in cleaned.split():
            if not words or words[-1] != w:  # OCR sometimes repeats a word
                words.append(w)
        cleaned = " ".join(words).strip(" .:-")
        if len(cleaned) < 4 or sum(c.isalpha() for c in cleaned) < 4:
            continue
        score = 0.55 + (0.1 if has_by else 0) + (0.1 if re.search(r"\b(MKTD|MARKETED)\b", t) else 0)
        if re.search(r"\b(LTD|LIMITED|INC|LLC|GMBH|AG|PLC|CORP)\b", cleaned):
            score += 0.05
        if best is None or score > best[0]:
            best = (score, smart_title(cleaned), text)
    if best:
        return Guess(best[1], best[0], raw=best[2])
    return None


# ------------------------------------------------------------------ name

_NOISE = set(
    """
    TABLET TABLETS TAB TABS CAPSULE CAPSULES CAPS SYRUP SUSPENSION SOLUTION CREAM OINTMENT GEL DROPS SPRAY
    INHALER INJECTION SACHET SACHETS POWDER LOZENGES LOTION ORAL USP BP IP EP PH EUR NF RX ONLY PRESCRIPTION
    SCHEDULE DRUG WARNING KEEP OUT OF REACH CHILDREN STORE BELOW ABOVE DRY PLACE PROTECT FROM LIGHT MOISTURE
    DOSAGE DOSE AS DIRECTED BY THE PHYSICIAN DOCTOR EACH FILM COATED CONTAINS CONTAINING MANUFACTURED MARKETED
    MFD MFG MKTD EXP LOT BATCH NO PRICE MRP RS INCL ALL TAXES FOR USE EXTERNAL INTERNAL COLOUR COLOR EXCIPIENTS
    QS Q S SUGAR FREE READ LEAFLET PACKAGE INSERT DO NOT EXCEED RECOMMENDED STRIP BLISTER PACK MADE IN INDIA
    LTD LIMITED PVT INC PHARMA PHARMACEUTICALS LABORATORIES HEALTHCARE AND WITH TO A AN OR IS ARE BE
    PER ML MG MCG G GM IU W V TEMPERATURE C F DIRECTIONS INDICATIONS SIDE EFFECTS PLEASE SEE ENCLOSED
    RELIEF FAST ACTION EXTRA STRENGTH ADULTS ONLY TABLETTEN KAPSELN NET QTY QUANTITY CONTENTS
    """.split()
)
_HAS_KEYWORD = re.compile(
    r"\b(EXP|MFG|MFD|LOT|BATCH|MRP|PRICE|RS|LIC|REG|WWW|HTTP|TEL|PHONE|EMAIL|PLOT|ROAD)\b"
    r"|\bSTORE|\bKEEP\s?(?:OUT|AWAY|IN|BELOW|DRY|COOL)|°\s?C|TEMPERATURE|REFRIGERAT"
)


def _clean_name(text: str) -> str:
    t = _STRENGTH_RE.sub(" ", _upper(text))
    t = re.sub(r"[^A-Z0-9&+\-' ]", " ", t)
    words = [w for w in t.split() if w.strip("-'")]
    while words and (words[0] in _NOISE or words[0].isdigit() and len(words) > 1 and words[0] != words[-1]):
        words.pop(0)
    while words and words[-1] in _NOISE:
        words.pop()
    return " ".join(words)


@dataclass
class _NameCand:
    text: str
    score: float
    raw: str
    medicine_id: int | None = None


def _name_candidates(
    lines: list[TextLine], generic_lines: set[int], known: list[dict]
) -> list[_NameCand]:
    by_view: dict[int, list[float]] = {}
    for line in lines:
        if line.box:
            by_view.setdefault(line.view, []).append(line.size)
    cands: list[_NameCand] = []
    known_keys = [(normalize_name(k["name"]), k) for k in known if k.get("name")]
    for idx, line in enumerate(lines):
        raw = line.text.strip()
        upper = _upper(raw)
        if len(upper) < 3 or _HAS_KEYWORD.search(upper):
            continue
        name = _clean_name(raw)
        letters = sum(c.isalpha() for c in name)
        if letters < 3 or len(name) > 40 or len(name.split()) > 5:
            continue
        noise_ratio = sum(w in _NOISE for w in upper.split()) / max(1, len(upper.split()))
        if noise_ratio > 0.7:
            continue
        sizes = by_view.get(line.view)
        if sizes and line.box:
            size = line.size / max(sizes)
            rel_median = line.size / max(1.0, median(sizes))
        else:
            size, rel_median = 0.5, 1.0
        score = 0.15 + 0.45 * size + min(0.15, 0.05 * (rel_median - 1)) + 0.1 * line.confidence
        if letters / max(1, len(name.replace(" ", ""))) < 0.6:
            score -= 0.15
        if idx in generic_lines:
            score -= 0.05
        if _COMPANY.search(upper):  # "Medicore Pharma Ltd" is the maker, not the medicine
            score -= 0.35
        if line.vertical:
            score -= 0.1
        # A name we already have in the cabinet is a very strong signal.
        key = normalize_name(name)
        match = None
        for kkey, k in known_keys:
            if not kkey:
                continue
            if kkey == key or (len(kkey) >= 4 and (kkey in key.split() or SequenceMatcher(None, kkey, key).ratio() >= 0.85)):
                match = k
                break
        if match:
            # A small generic line ("Cetirizine Tablets 10 mg") shouldn't attach a different brand's
            # pack to an existing medicine: only the prominent name counts as a strong match.
            prominent = size >= 0.7 or not sizes
            cands.append(_NameCand(match["name"], 0.95 if prominent else 0.5, raw, match["id"] if prominent else None))
            continue
        cands.append(_NameCand(smart_title(name), max(0.05, min(0.85, score)), raw))
    # Merge duplicates, keep best score.
    best: dict[str, _NameCand] = {}
    for c in cands:
        key = normalize_name(c.text)
        if key not in best or c.score > best[key].score:
            best[key] = c
    return sorted(best.values(), key=lambda c: c.score, reverse=True)


# ------------------------------------------------------------------ storage

# Spaces are optional: PP-OCR models often drop them ("Storebelow30°C").
_FRIDGE = re.compile(
    r"(?<![0-9])2\s?°?\s?C?\s?(?:-|–|TO|AND)\s?8\s?°?\s?C(?![A-Z])|REFRIGERAT|IN\s?(?:A|THE)\s?FRIDGE|"
    r"DO\s?NOT\s?FREEZE|冷藏|冷蔵"
)
_ROOM = re.compile(
    r"STORE\s?(?:BELOW|UNDER|AT\s?OR\s?BELOW|NOT\s?ABOVE)\s?(?:2[5-9]|30)\s?°?\s?C(?![A-Z])|ROOM\s?TEMPERATURE"
)


def _storage(lines: list[str]) -> Guess | None:
    for text in lines:
        t = _upper(text)
        if _FRIDGE.search(t):
            return Guess("fridge", 0.8, raw=text)
    for text in lines:
        t = _upper(text)
        if _ROOM.search(t):
            return Guess("room", 0.7, raw=text)
    return None


# ------------------------------------------------------------------ public API


@dataclass
class FieldExtraction:
    name: Guess | None = None
    active_ingredient: Guess | None = None
    strength: Guess | None = None
    form: Guess | None = None
    quantity: Guess | None = None
    batch: Guess | None = None
    brand: Guess | None = None
    storage: Guess | None = None
    tags: list[str] = field(default_factory=list)
    matched_medicine_id: int | None = None


def extract_fields(lines: list[TextLine], known_medicines: list[dict] | None = None) -> FieldExtraction:
    known_medicines = known_medicines or []
    texts = [line.text for line in lines]
    out = FieldExtraction()

    max_size: dict[int, float] = {}
    for line in lines:
        if line.box:
            max_size[line.view] = max(max_size.get(line.view, 0.0), line.size)

    def weight(line: TextLine) -> float:
        if not line.box or not max_size.get(line.view):
            return 1.0
        return 0.7 + 0.3 * (line.size / max_size[line.view])

    # Active ingredient(s) from the generic-name dictionary.
    generics = find_generics(texts)
    if generics:
        names = [g.name for g in generics[:3]]
        conf = 0.85 if generics[0].exact else 0.6
        out.active_ingredient = Guess(" + ".join(names), conf, source="dictionary", raw=generics[0].matched,
                                      alternatives=[g.name for g in generics[3:6]])
        for g in generics[:3]:
            for tag in g.tags:
                if tag not in out.tags:
                    out.tags.append(tag)

    # Strength: prefer the most prominent line.
    strengths: list[tuple[float, str, str]] = []
    for line in lines:
        for s in _strengths(line.text):
            strengths.append((weight(line), s, line.text))
    if strengths:
        tally: dict[str, float] = {}
        for w, s, _ in strengths:
            tally[s] = tally.get(s, 0.0) + w
        ranked = sorted(tally, key=lambda s: tally[s], reverse=True)
        top = ranked[0]
        raw = next(r for _, s, r in strengths if s == top)
        out.strength = Guess(top, min(0.9, 0.55 + 0.1 * tally[top]), raw=raw, alternatives=ranked[1:])

    # Form.
    form_votes: dict[str, float] = {}
    for line in lines:
        t = _upper(line.text)
        for rx, form, _unit in _FORMS:
            if rx.search(t):
                form_votes[form] = form_votes.get(form, 0.0) + weight(line)
                break
    if form_votes:
        ranked = sorted(form_votes, key=lambda f: form_votes[f], reverse=True)
        out.form = Guess(ranked[0], min(0.9, 0.5 + 0.15 * form_votes[ranked[0]]), alternatives=ranked[1:])

    # Pack size.
    qtys: list[_Qty] = []
    for line in lines:
        qtys.extend(_quantities(line.text, weight(line)))
    if qtys:
        form = out.form.value if out.form else ""
        liquid = form in ("syrup", "suspension", "solution", "drops", "eye drops", "ear drops", "lotion", "spray", "nasal spray")
        semi = form in ("cream", "ointment", "gel", "powder", "granules")
        for q in qtys:
            if liquid and q.unit == "ml" or semi and q.unit == "g":
                q.score += 0.15
            elif (liquid or semi) and q.unit in ("tablets", "capsules"):
                q.score -= 0.2
            elif form in ("tablet", "capsule") and q.unit in ("ml", "g"):
                q.score -= 0.25
        qtys.sort(key=lambda q: q.score, reverse=True)
        top = qtys[0]
        if top.score >= 0.3:
            out.quantity = Guess(top.value, min(0.85, top.score), raw=top.raw, extra={"unit": top.unit},
                                 alternatives=[f"{q.value:g} {q.unit}" for q in qtys[1:4]])

    out.batch = _batch(lines)
    out.brand = _manufacturer(texts)
    out.storage = _storage(texts)

    # Name.
    generic_lines = {g.line for g in generics}
    cands = _name_candidates(lines, generic_lines, known_medicines)
    if cands:
        top = cands[0]
        out.name = Guess(top.text, top.score, source="known" if top.medicine_id else "ocr", raw=top.raw,
                         alternatives=[c.text for c in cands[1:6]])
        if top.medicine_id:
            out.matched_medicine_id = top.medicine_id
    elif out.active_ingredient:
        out.name = Guess(out.active_ingredient.value, 0.45, source="dictionary")
    return out
