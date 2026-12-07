"""Pluggable OCR engines: RapidOCR (PaddleOCR models on ONNX Runtime), Tesseract, or none."""

from __future__ import annotations

import csv
import io
import logging
import re
import shutil
import subprocess
import threading
from collections import defaultdict

import numpy as np
from PIL import Image

from .preprocess import enhance_for_tesseract
from .types import TextLine

log = logging.getLogger(__name__)


class OcrEngine:
    name = "none"
    label = "No OCR engine (manual entry)"

    def recognize(self, image: Image.Image) -> list[TextLine]:
        return []


_CAMEL = re.compile(r"(?<=[a-z]{2})(?=[A-Z])")
_WORD_NUMBER = re.compile(r"(?<=[A-Za-z]{4})(?=\d{2,4}(?:[^0-9]|$))")
_AFTER_PUNCT = re.compile(r"(?<=[:,;])(?=[A-Za-z])")


def respace(text: str) -> str:
    """Restore spaces the PP-OCR models tend to drop on Latin text.

    'FEBRINIL650' -> 'FEBRINIL 650', 'MedicorePharmaLtd' -> 'Medicore Pharma Ltd',
    'by:Acme' -> 'by: Acme'. Batch codes like 'MP24117' and units like '100mL' are kept.
    """
    text = _CAMEL.sub(" ", text)
    text = _WORD_NUMBER.sub(" ", text)
    return _AFTER_PUNCT.sub(" ", text)


class RapidOcrEngine(OcrEngine):
    name = "rapidocr"
    label = "RapidOCR (PP-OCRv4 on ONNX Runtime)"

    def __init__(self) -> None:
        from rapidocr_onnxruntime import RapidOCR  # noqa: WPS433 - optional dependency

        self._ocr = RapidOCR()

    def recognize(self, image: Image.Image) -> list[TextLine]:
        arr = np.ascontiguousarray(np.asarray(image.convert("RGB"))[:, :, ::-1])  # RGB -> BGR
        result, _elapsed = self._ocr(arr, text_score=0.4)
        lines: list[TextLine] = []
        for box, text, score in result or []:
            text = respace(str(text).strip())
            if not text:
                continue
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
            lines.append(TextLine(text=text, confidence=float(score), box=(min(xs), min(ys), max(xs), max(ys))))
        return lines


class TesseractEngine(OcrEngine):
    name = "tesseract"

    def __init__(self, cmd: str = "tesseract", lang: str = "eng") -> None:
        path = shutil.which(cmd)
        if not path:
            raise FileNotFoundError(cmd)
        self.cmd, self.lang = path, lang
        self.label = f"Tesseract ({lang})"

    def recognize(self, image: Image.Image) -> list[TextLine]:
        prepared = enhance_for_tesseract(image)
        scale_x = image.width / prepared.width
        scale_y = image.height / prepared.height
        buf = io.BytesIO()
        prepared.save(buf, format="PNG")
        proc = subprocess.run(
            [self.cmd, "stdin", "stdout", "-l", self.lang, "--psm", "11", "tsv"],
            input=buf.getvalue(),
            capture_output=True,
            timeout=90,
            check=False,
        )
        if proc.returncode != 0:
            log.warning("tesseract failed: %s", proc.stderr.decode(errors="replace")[:300])
            return []
        groups: dict[tuple, list[dict]] = defaultdict(list)
        reader = csv.DictReader(io.StringIO(proc.stdout.decode("utf-8", errors="replace")), delimiter="\t",
                                quoting=csv.QUOTE_NONE)
        for row in reader:
            text = (row.get("text") or "").strip()
            try:
                conf = float(row.get("conf") or -1)
            except ValueError:
                conf = -1
            if not text or conf < 0:
                continue
            key = (row["page_num"], row["block_num"], row["par_num"], row["line_num"])
            groups[key].append({**row, "text": text, "conf": conf})
        lines: list[TextLine] = []
        for words in groups.values():
            x0 = min(int(w["left"]) for w in words)
            y0 = min(int(w["top"]) for w in words)
            x1 = max(int(w["left"]) + int(w["width"]) for w in words)
            y1 = max(int(w["top"]) + int(w["height"]) for w in words)
            text = " ".join(w["text"] for w in words)
            conf = sum(w["conf"] for w in words) / len(words) / 100.0
            lines.append(TextLine(text, conf, (x0 * scale_x, y0 * scale_y, x1 * scale_x, y1 * scale_y)))
        lines.sort(key=lambda line: (round(line.box[1] / 20), line.box[0]))
        return lines


_lock = threading.Lock()
_cache: dict[tuple, OcrEngine] = {}


def available_engines(tesseract_cmd: str = "tesseract") -> dict[str, bool]:
    try:
        import rapidocr_onnxruntime  # noqa: F401

        rapid = True
    except Exception:
        rapid = False
    return {"rapidocr": rapid, "tesseract": shutil.which(tesseract_cmd) is not None}


def get_engine(choice: str = "auto", tesseract_cmd: str = "tesseract", tesseract_lang: str = "eng") -> OcrEngine:
    """Return a (cached) engine. 'auto' prefers RapidOCR, then Tesseract, then none."""
    key = (choice, tesseract_cmd, tesseract_lang)
    with _lock:
        if key in _cache:
            return _cache[key]
        engine: OcrEngine | None = None
        if choice in ("auto", "rapidocr"):
            try:
                engine = RapidOcrEngine()
            except Exception as exc:
                if choice == "rapidocr":
                    log.warning("RapidOCR unavailable (%s); falling back", exc)
        if engine is None and choice in ("auto", "tesseract", "rapidocr"):
            try:
                engine = TesseractEngine(tesseract_cmd, tesseract_lang)
            except Exception as exc:
                if choice == "tesseract":
                    log.warning("Tesseract unavailable (%s)", exc)
        if engine is None:
            engine = OcrEngine()
        log.info("OCR engine: %s", engine.label)
        _cache[key] = engine
        return engine
