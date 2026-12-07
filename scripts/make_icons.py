"""Generate MedPi's PWA / home-screen icons (run once; outputs are committed)."""

from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "medpi" / "web" / "static" / "icons"
TEAL = (15, 118, 110)
WHITE = (255, 255, 255)
MINT = (153, 246, 228)


def icon(size: int, padding: float = 0.0) -> Image.Image:
    scale = 4  # draw large, then downsample for smooth edges
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = int(s * padding)
    d.rounded_rectangle([pad, pad, s - pad, s - pad], radius=int((s - 2 * pad) * 0.22), fill=TEAL)

    # A capsule rotated 45°, drawn as two half-capsules of different colours.
    cap = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    cd = ImageDraw.Draw(cap)
    w, h = int(s * 0.62), int(s * 0.26)
    x0, y0 = (s - w) // 2, (s - h) // 2
    cd.rounded_rectangle([x0, y0, x0 + w, y0 + h], radius=h // 2, fill=WHITE)
    cd.rectangle([x0 + w // 2, y0, x0 + w - h // 2, y0 + h], fill=MINT)
    cd.pieslice([x0 + w - h, y0, x0 + w, y0 + h], -90, 90, fill=MINT)
    cd.line([x0 + w // 2, y0 + 2, x0 + w // 2, y0 + h - 2], fill=TEAL, width=max(2, s // 90))
    cap = cap.rotate(45, resample=Image.Resampling.BICUBIC)
    img.alpha_composite(cap)
    return img.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    icon(192).save(OUT / "icon-192.png")
    icon(512).save(OUT / "icon-512.png")
    # iOS adds its own rounded mask; give it a full-bleed square background.
    apple = Image.new("RGBA", (180, 180), TEAL + (255,))
    apple.alpha_composite(icon(180, padding=0.0))
    apple.convert("RGB").save(OUT / "apple-touch-icon.png")
    print(f"Icons written to {OUT}")


if __name__ == "__main__":
    main()
