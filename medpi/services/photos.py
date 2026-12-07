"""Photo storage: normalise uploads, write a JPEG + thumbnail, clean up orphans."""

from __future__ import annotations

import hashlib
import io
import logging
import uuid
from datetime import timedelta
from pathlib import Path

from PIL import Image, ImageOps
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Photo
from ..utils import utcnow

log = logging.getLogger(__name__)

MAX_SIDE = 2400
THUMB_SIDE = 480

try:  # optional: accept HEIC straight from iPhones
    from pillow_heif import register_heif_opener  # type: ignore

    register_heif_opener()
except Exception:  # pragma: no cover - optional dependency
    pass


class BadImage(ValueError):
    pass


def decode_image(data: bytes) -> Image.Image:
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Image.DecompressionBombError as exc:
        raise BadImage("That image is too large.") from exc
    except Exception as exc:
        raise BadImage("That file isn't an image MedPi can read (JPEG, PNG or WebP work best).") from exc
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        background = Image.new("RGB", rgba.size, "white")
        background.paste(rgba, mask=rgba.getchannel("A"))
        img = background
    elif img.mode != "RGB":
        img = img.convert("RGB")
    return img


def store_photo(db: Session, photos_dir: Path, data: bytes, kind: str = "other") -> tuple[Photo, Image.Image]:
    """Save an upload. Returns the Photo row and the decoded, upright image (for OCR)."""
    img = decode_image(data)
    now = utcnow()
    sub = Path(f"{now:%Y}") / f"{now:%m}"
    (photos_dir / sub).mkdir(parents=True, exist_ok=True)
    stem = uuid.uuid4().hex
    rel, rel_thumb = sub / f"{stem}.jpg", sub / f"{stem}_t.jpg"

    full = img.copy()
    full.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
    full.save(photos_dir / rel, "JPEG", quality=88, optimize=True)
    thumb = img.copy()
    thumb.thumbnail((THUMB_SIDE, THUMB_SIDE), Image.Resampling.LANCZOS)
    thumb.save(photos_dir / rel_thumb, "JPEG", quality=80, optimize=True)

    photo = Photo(
        kind=kind if kind in ("front", "expiry", "other") else "other",
        filename=rel.as_posix(),
        thumb=rel_thumb.as_posix(),
        width=full.width,
        height=full.height,
        size_bytes=(photos_dir / rel).stat().st_size,
        sha256=hashlib.sha256(data).hexdigest(),
    )
    db.add(photo)
    db.flush()
    return photo, img


def photo_url(photo: Photo, thumb: bool = False) -> str:
    return "/photos/" + (photo.thumb if thumb and photo.thumb else photo.filename)


def delete_photo(db: Session, photo: Photo, photos_dir: Path) -> None:
    for rel in (photo.filename, photo.thumb):
        if rel:
            try:
                (photos_dir / rel).unlink(missing_ok=True)
            except OSError as exc:  # pragma: no cover
                log.warning("Could not delete %s: %s", rel, exc)
    db.delete(photo)


def cleanup_orphans(db: Session, photos_dir: Path, older_than: timedelta = timedelta(hours=48)) -> int:
    """Delete photos from scans that were never saved as a package."""
    cutoff = utcnow() - older_than
    orphans = list(db.scalars(select(Photo).where(Photo.package_id.is_(None), Photo.created_at < cutoff)))
    for photo in orphans:
        delete_photo(db, photo, photos_dir)
    db.flush()
    return len(orphans)
