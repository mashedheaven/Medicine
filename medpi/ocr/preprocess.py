"""Image preparation for OCR."""

from __future__ import annotations

import numpy as np
from PIL import Image, ImageFilter, ImageOps


def fit(image: Image.Image, max_side: int) -> Image.Image:
    """Downscale (never upscale) so the longest side is at most *max_side*."""
    w, h = image.size
    scale = max_side / max(w, h)
    if scale >= 1:
        return image.copy()
    return image.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.Resampling.LANCZOS)


def normalize_illumination(gray: Image.Image, radius: int | None = None) -> Image.Image:
    """Flatten uneven lighting / glare gradients by dividing by a blurred background."""
    radius = radius or max(8, min(gray.size) // 30)
    background = gray.filter(ImageFilter.GaussianBlur(radius))
    g = np.asarray(gray, dtype=np.float32)
    b = np.asarray(background, dtype=np.float32) + 1.0
    flat = np.clip(g / b * 220.0, 0, 255).astype(np.uint8)
    return Image.fromarray(flat)  # 2-D uint8 -> mode "L"


def enhance_for_tesseract(image: Image.Image) -> Image.Image:
    """Grayscale, upscale small photos, flatten lighting, stretch contrast, sharpen."""
    gray = ImageOps.grayscale(image)
    w, h = gray.size
    if max(w, h) < 1400:
        factor = 1400 / max(w, h)
        gray = gray.resize((round(w * factor), round(h * factor)), Image.Resampling.LANCZOS)
    gray = normalize_illumination(gray)
    gray = ImageOps.autocontrast(gray, cutoff=1)
    return gray.filter(ImageFilter.UnsharpMask(radius=2, percent=120, threshold=3))


def upscale(image: Image.Image, factor: float, max_side: int = 1800) -> Image.Image:
    """Enlarge a crop so small print reaches a size the recogniser reads well."""
    w, h = image.size
    factor = min(factor, max_side / max(w, h))
    if factor <= 1.05:
        return image.copy()
    return image.resize((max(1, round(w * factor)), max(1, round(h * factor))), Image.Resampling.LANCZOS)


def clahe(image: Image.Image) -> Image.Image:
    """Local contrast boost (CLAHE on lightness) for faint or foil-printed dates."""
    try:
        import cv2  # comes with RapidOCR

        bgr = np.ascontiguousarray(np.asarray(image.convert("RGB"))[:, :, ::-1])
        lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
        lightness, a, b = cv2.split(lab)
        lightness = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8)).apply(lightness)
        rgb = cv2.cvtColor(cv2.merge((lightness, a, b)), cv2.COLOR_LAB2BGR)[:, :, ::-1]
        return Image.fromarray(np.ascontiguousarray(rgb))
    except Exception:
        return ImageOps.equalize(ImageOps.grayscale(image)).convert("RGB")


def join_dots(image: Image.Image) -> Image.Image:
    """Merge the dots of dot-matrix / inkjet print (grayscale min then max filter)."""
    gray = ImageOps.autocontrast(ImageOps.grayscale(image), cutoff=1)
    return gray.filter(ImageFilter.MinFilter(3)).filter(ImageFilter.MaxFilter(3)).convert("RGB")
