"""Optional fallback: ask a vision-language model on another machine to *transcribe* a label.

Runs only when someone taps "Ask the Mac" on a hard photo. The model copies text exactly as
printed (JSON-constrained output); MedPi's own parser turns that text into dates, so the
model never normalises or invents a date. Works with Ollama (``/api/chat``), e.g.:

    OLLAMA_HOST=0.0.0.0 ollama serve        # on the Mac
    ollama pull qwen2.5vl:7b
    MEDPI_VLM_URL=http://<mac>.local:11434   # on the Pi
"""

from __future__ import annotations

import base64
import io
import json
from datetime import date

import httpx
from PIL import Image

from .dates import DateExtraction, extract_dates
from .preprocess import fit

PROMPT = (
    "This is a photo of a medicine package label. Copy text exactly as it is printed. "
    "Do not interpret, convert, complete or invent anything — if you cannot read something, use an empty string. "
    "exp_text: the expiry date text including its label (e.g. 'EXP 03/2027'). "
    "mfg_text: the manufacturing date text including its label. "
    "lot_text: the batch or lot number text including its label. "
    "name_text: the most prominent product name."
)
SCHEMA = {
    "type": "object",
    "properties": {
        "exp_text": {"type": "string"},
        "mfg_text": {"type": "string"},
        "lot_text": {"type": "string"},
        "name_text": {"type": "string"},
    },
    "required": ["exp_text", "mfg_text", "lot_text", "name_text"],
}


class VlmError(RuntimeError):
    pass


def transcribe(image: Image.Image, url: str, model: str, timeout: float = 25.0) -> dict[str, str]:
    buf = io.BytesIO()
    fit(image.convert("RGB"), 1280).save(buf, "JPEG", quality=90)
    payload = {
        "model": model,
        "stream": False,
        "format": SCHEMA,
        "options": {"temperature": 0},
        "messages": [{"role": "user", "content": PROMPT, "images": [base64.b64encode(buf.getvalue()).decode()]}],
    }
    try:
        resp = httpx.post(f"{url.rstrip('/')}/api/chat", json=payload, timeout=timeout)
        resp.raise_for_status()
        content = resp.json()["message"]["content"]
        data = json.loads(content)
    except httpx.TimeoutException as exc:
        raise VlmError(f"The model at {url} took longer than {timeout:.0f} s.") from exc
    except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
        raise VlmError(f"Couldn't get an answer from the model at {url}: {exc}") from exc
    if not isinstance(data, dict):
        raise VlmError("The model returned an unexpected answer.")
    return {key: " ".join(str(data.get(key) or "").split())[:200] for key in SCHEMA["properties"]}


def parse_transcript(t: dict[str, str], date_order: str = "DMY", today: date | None = None) -> DateExtraction:
    """Run MedPi's own date rules over the transcribed strings."""
    lines = []
    if t.get("exp_text"):
        text = t["exp_text"]
        lines.append(text if any(k in text.upper() for k in ("EXP", "USE", "BB", "有效", "LUPUT")) else f"EXP {text}")
    if t.get("mfg_text"):
        text = t["mfg_text"]
        lines.append(text if any(k in text.upper() for k in ("MFG", "MFD", "MANUF", "生产")) else f"MFG {text}")
    result = extract_dates(lines, date_order=date_order, today=today)
    for c in result.candidates:
        c.source = "vlm"
        c.agreement = 1
        c.notes.append("transcribed by the vision model")
    return result
