from __future__ import annotations

import io
from datetime import date

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont

from medpi.config import Settings
from medpi.db import Database
from medpi.services import inventory, prefs

TODAY = date(2026, 12, 7)


@pytest.fixture
def settings(tmp_path) -> Settings:
    s = Settings(data_dir=tmp_path / "data", scheduler=False, ocr_try_rotations=False)
    s.ensure_dirs()
    return s


@pytest.fixture
def database(settings) -> Database:
    db = Database(settings.db_path, settings.backups_dir)
    with db.session() as s:
        inventory.ensure_seed(s)
    yield db
    db.dispose()


@pytest.fixture
def db(database):
    with database.session() as s:
        yield s


@pytest.fixture
def p(db) -> prefs.Prefs:
    return prefs.load(db)


@pytest.fixture
def app(settings):
    from medpi.web.app import create_app

    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def label_image(lines: list[tuple[str, int]], size=(1400, 900), rotate: int = 0) -> bytes:
    """Render a fake medicine label with Pillow's bundled font (portable across machines)."""
    img = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(img)
    y = 60
    for text, font_size in lines:
        font = ImageFont.load_default(size=font_size)
        draw.text((60, y), text, fill="black", font=font)
        y += int(font_size * 1.6)
    if rotate:
        img = img.rotate(rotate, expand=True, fillcolor="white")
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=92)
    return buf.getvalue()
