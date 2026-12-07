"""Find personal data on clinic/pharmacy dispensing labels so it can be blurred.

Dispensing labels carry the patient's name and NRIC/FIN (often masked, e.g. SXXXX567D).
Those lines are never parsed or stored as text, and are blurred in the saved photo.
"""

from __future__ import annotations

import re

from PIL import Image, ImageFilter

from .types import TextLine

# Singapore NRIC/FIN, full or masked (S1234567D, SXXXX567D, S****567D).
NRIC = re.compile(r"(?<![A-Z0-9])[STFGM][0-9X*•#]{4}[0-9]{3}[A-Z](?![A-Z0-9])")
_LABEL = re.compile(
    r"(?<![A-Z])(?:PATIENT(?:'?S)?(?:\s?NAME)?|PT\.?\s?NAME|(?<!PRODUCT )(?<!BRAND )(?<!GENERIC )(?<!DRUG )"
    r"(?<!MEDICINE )NAME|NRIC(?:/FIN)?|FIN\s?NO|IC\s?NO|D\.?O\.?B|DATE\sOF\sBIRTH)(?![A-Z])\s?[:.]?"
)


def find_personal_lines(lines: list[TextLine]) -> list[int]:
    """Indices of lines holding a patient name or ID."""
    marked: set[int] = set()
    for i, line in enumerate(lines):
        text = " ".join(line.text.upper().split())
        if NRIC.search(text):
            marked.add(i)
            continue
        m = _LABEL.search(text)
        if not m:
            continue
        marked.add(i)
        if len(text[m.end():].strip(" :.-")) < 2:
            # Label alone ("Name:") — the value is the next line in the same view.
            for j in range(i + 1, min(i + 3, len(lines))):
                if lines[j].view == line.view:
                    marked.add(j)
                    break
    return sorted(marked)


def blur_boxes(image: Image.Image, boxes: list[tuple[float, float, float, float]]) -> Image.Image:
    """Pixelate + blur rectangles (with padding) in place; returns the image."""
    w, h = image.size
    for x0, y0, x1, y1 in boxes:
        pad = max(4.0, (y1 - y0) * 0.35)
        box = (max(0, int(x0 - pad)), max(0, int(y0 - pad)), min(w, int(x1 + pad)), min(h, int(y1 + pad)))
        if box[2] - box[0] < 2 or box[3] - box[1] < 2:
            continue
        region = image.crop(box)
        block = max(4, (box[3] - box[1]) // 4)
        small = region.resize((max(1, region.width // block), max(1, region.height // block)), Image.Resampling.BILINEAR)
        region = small.resize(region.size, Image.Resampling.NEAREST).filter(ImageFilter.GaussianBlur(block))
        image.paste(region, box)
    return image
