"""Offline barcode decoding and GS1 parsing.

Many medicine packs carry a GS1 DataMatrix (EU FMD, US DSCSA, India export
packs, ...) encoding GTIN (01), expiry (17), batch (10) and serial (21). Reading
it gives an *exact* expiry date with no OCR guesswork. Linear EAN/UPC codes give
a GTIN, which MedPi maps to medicines the household has saved before.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date
from urllib.parse import parse_qs, unquote, urlsplit

from ..utils import month_end

log = logging.getLogger(__name__)

try:  # optional dependency
    import zxingcpp  # type: ignore

    HAVE_ZXING = True
except Exception:  # pragma: no cover - depends on install
    zxingcpp = None
    HAVE_ZXING = False

GS = "\x1d"

# AI -> fixed data length (None = variable length, terminated by GS or end of data).
_AI_FIXED = {
    "00": 18, "01": 14, "02": 14, "03": 14, "04": 16,
    "11": 6, "12": 6, "13": 6, "15": 6, "16": 6, "17": 6, "20": 2,
}
_AI_VARIABLE_2 = {"10", "21", "22", "30", "37", "90", "91", "92", "93", "94", "95", "96", "97", "98", "99"}
_AI_VARIABLE_3 = {"240", "241", "242", "250", "251", "253", "254", "400", "401", "403",
                  "710", "711", "712", "713", "714", "715", "716"}


@dataclass
class BarcodeHit:
    format: str
    text: str
    gtin: str | None = None
    expiry: date | None = None
    expiry_precision: str = ""
    batch: str | None = None
    serial: str | None = None
    elements: dict[str, str] = field(default_factory=dict)

    @property
    def code(self) -> str:
        """Key used to remember this product: GTIN-14 if we have one."""
        return self.gtin or f"{self.format}:{self.text}"

    def text_lines(self) -> list[str]:
        """Free-text payload split into lines (e.g. India's Schedule H2 QR codes:
        'Brand: X; Batch: B123; Mfg: 03/2025; Exp: 02/2028') for the text parsers."""
        if self.elements or self.text.lower().startswith(("http://", "https://")):
            return []
        parts = re.split(r"[\r\n;|]+", self.text)
        out = []
        for part in parts:
            # "Batch:B1, Exp:02/2028" — split on commas only when they separate key:value pairs
            pieces = re.split(r",\s*(?=[A-Za-z .]{2,20}[:=])", part)
            out.extend(p.strip() for p in pieces if p.strip())
        return out[:40]

    def as_dict(self) -> dict:
        return {
            "format": self.format,
            "text": self.text,
            "code": self.code,
            "gtin": self.gtin,
            "expiry": self.expiry.isoformat() if self.expiry else None,
            "expiry_precision": self.expiry_precision,
            "batch": self.batch,
            "serial": self.serial,
        }


def gtin_check_digit_ok(digits: str) -> bool:
    if not digits.isdigit() or len(digits) not in (8, 12, 13, 14):
        return False
    body, check = digits[:-1], int(digits[-1])
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == check


def normalize_gtin(code: str) -> str | None:
    code = code.strip()
    if gtin_check_digit_ok(code):
        return code.zfill(14)
    return None


def is_us_gtin(gtin14: str) -> bool:
    """GS1 US prefixes (000–019, 030–039 incl. NDC-based drug codes, 060–139)."""
    if not gtin14 or len(gtin14) != 14 or not gtin14.isdigit():
        return False
    prefix = int(gtin14[1:4])
    return prefix <= 19 or 30 <= prefix <= 39 or 60 <= prefix <= 139


def parse_digital_link(url: str) -> dict[str, str]:
    """GS1 Digital Link URI → AI elements: https://id.gs1.org/01/{gtin}/10/{lot}?17=YYMMDD"""
    parts = urlsplit(url.strip())
    segments = [unquote(s) for s in parts.path.split("/") if s]
    elements: dict[str, str] = {}
    for i, seg in enumerate(segments[:-1]):
        if seg in ("01", "00", "414", "8004") and segments[i + 1].isdigit():
            elements[seg] = segments[i + 1]
            rest = segments[i + 2:]
            for ai, value in zip(rest[::2], rest[1::2]):
                if ai.isdigit():
                    elements[ai] = value
            break
    for ai, values in parse_qs(parts.query).items():
        if ai.isdigit() and values:
            elements[ai] = values[0]
    if "01" in elements:
        elements["01"] = elements["01"].zfill(14)
    return elements


def gs1_date(yymmdd: str) -> tuple[date, str] | None:
    """GS1 dates are YYMMDD; DD=00 means 'end of that month'."""
    if not re.fullmatch(r"\d{6}", yymmdd):
        return None
    yy, mm, dd = int(yymmdd[:2]), int(yymmdd[2:4]), int(yymmdd[4:])
    year = 2000 + yy if yy < 70 else 1900 + yy
    try:
        if dd == 0:
            return month_end(year, mm), "month"
        return date(year, mm, dd), "day"
    except ValueError:
        return None


def parse_gs1(text: str) -> dict[str, str]:
    """Parse GS1 element strings in HRI '(01)…(17)…' or raw FNC1/GS-separated form."""
    text = text.strip()
    if text.startswith("]") and len(text) > 3:  # symbology identifier, e.g. ]d2 / ]C1 / ]Q3
        text = text[3:]
    elements: dict[str, str] = {}
    if text.startswith("("):
        for ai, value in re.findall(r"\((\d{2,4})\)([^()]*)", text):
            elements[ai] = value.strip()
        return elements
    i = 0
    while i < len(text):
        if text[i] == GS:
            i += 1
            continue
        ai = text[i:i + 2]
        if ai in _AI_FIXED:
            n = _AI_FIXED[ai]
            elements[ai] = text[i + 2:i + 2 + n]
            i += 2 + n
            continue
        if ai in _AI_VARIABLE_2:
            start = i + 2
        elif text[i:i + 3] in _AI_VARIABLE_3:
            ai, start = text[i:i + 3], i + 3
        elif re.fullmatch(r"3[1-6]\d\d", text[i:i + 4]):  # measures: 4-digit AI + 6 digits
            elements[text[i:i + 4]] = text[i + 4:i + 10]
            i += 10
            continue
        else:
            break  # unknown AI: stop rather than guess
        end = text.find(GS, start)
        end = len(text) if end == -1 else end
        elements[ai] = text[start:end]
        i = end
    return elements


def _parse_iso15434(text: str) -> dict[str, str]:
    """ASC MH10 data identifiers (German PPN/IFA DataMatrix: 9N, 1T, D, S)."""
    out: dict[str, str] = {}
    for part in re.split(r"[\x1d\x1e]", text):
        if part.startswith("9N"):
            out["ppn"] = part[2:]
        elif part.startswith("1T"):
            out["batch"] = part[2:]
        elif part.startswith("D") and re.fullmatch(r"D\d{6}", part):
            out["expiry"] = part[1:]
        elif part.startswith("S"):
            out["serial"] = part[1:]
        elif part.startswith("8P"):
            out["gtin"] = part[2:]
    return out


def interpret(fmt: str, text: str) -> BarcodeHit:
    hit = BarcodeHit(format=fmt, text=text)
    looks_gs1 = text.startswith("(01)") or text.startswith("]d2") or text.startswith("]C1") or (
        GS in text and text[:2] in _AI_FIXED
    ) or bool(re.match(r"^01\d{14}(?:17\d{6}|10|21)", text))
    if text.startswith("[)>"):
        data = _parse_iso15434(text)
        if "expiry" in data and (made := gs1_date(data["expiry"])):
            hit.expiry, hit.expiry_precision = made
        hit.batch = data.get("batch")
        hit.serial = data.get("serial")
        if data.get("gtin"):
            hit.gtin = normalize_gtin(data["gtin"])
        hit.elements = data
        return hit
    if text.lower().startswith(("http://", "https://")) and re.search(r"/01/\d{8,14}", text):
        el = parse_digital_link(text)
        hit.elements = el
        hit.gtin = normalize_gtin(el.get("01", ""))
        if "17" in el and (made := gs1_date(el["17"])):
            hit.expiry, hit.expiry_precision = made
        hit.batch = el.get("10") or None
        hit.serial = el.get("21") or None
        return hit
    if looks_gs1:
        el = parse_gs1(text)
        hit.elements = el
        if "01" in el:
            hit.gtin = normalize_gtin(el["01"])
        if "17" in el and (made := gs1_date(el["17"])):
            hit.expiry, hit.expiry_precision = made
        hit.batch = el.get("10") or None
        hit.serial = el.get("21") or None
        return hit
    digits = re.sub(r"\D", "", text)
    if digits == text and len(digits) in (8, 12, 13, 14):
        hit.gtin = normalize_gtin(digits)
    return hit


def decode(image) -> list[BarcodeHit]:
    """Decode all barcodes in a PIL image. Returns [] when zxing-cpp is unavailable."""
    if not HAVE_ZXING:
        return []
    hits: list[BarcodeHit] = []
    seen: set[str] = set()
    try:
        results = zxingcpp.read_barcodes(image, try_rotate=True, try_downscale=True, try_invert=True)
        if not results:
            results = zxingcpp.read_barcodes(image.convert("L"), try_denoise=True)
    except Exception as exc:  # pragma: no cover - library errors
        log.warning("Barcode decoding failed: %s", exc)
        return []
    for r in results:
        if not getattr(r, "valid", True) or not r.text or r.text in seen:
            continue
        seen.add(r.text)
        hits.append(interpret(str(r.format), r.text))
    # GS1 codes first (they carry expiry), then anything with a GTIN.
    hits.sort(key=lambda h: (h.expiry is None, h.gtin is None))
    return hits
