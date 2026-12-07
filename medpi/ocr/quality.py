"""Cheap photo-quality checks, used to explain *why* a scan found nothing."""

from __future__ import annotations

import numpy as np
from PIL import Image, ImageOps

from .preprocess import fit

MESSAGES = {
    "blurry": "The photo looks blurry — hold still, move a little further away and tap the screen to focus.",
    "dark": "The photo is too dark — add light (but no flash on shiny packs).",
    "overexposed": "The photo is washed out — move away from direct light.",
    "glare": "There's glare on the pack — tilt it away from the light; shiny foil reads best at an angle.",
}


def assess(image: Image.Image) -> dict:
    gray = np.asarray(ImageOps.grayscale(fit(image, 1000)), dtype=np.float32)
    if gray.shape[0] < 3 or gray.shape[1] < 3:
        return {"sharpness": 0.0, "brightness": 0.0, "glare": 0.0, "issues": []}
    lap = gray[1:-1, :-2] + gray[1:-1, 2:] + gray[:-2, 1:-1] + gray[2:, 1:-1] - 4 * gray[1:-1, 1:-1]
    sharpness = float(lap.var())
    brightness = float(gray.mean())
    glare = float((gray >= 254).mean())
    issues = []
    if sharpness < 20:
        issues.append("blurry")
    if brightness < 45:
        issues.append("dark")
    elif brightness > 235:
        issues.append("overexposed")
    if glare > 0.04 and brightness <= 235:
        issues.append("glare")
    return {"sharpness": round(sharpness, 1), "brightness": round(brightness, 1), "glare": round(glare, 3),
            "issues": issues}
