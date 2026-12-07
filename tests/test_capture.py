"""Capture cascade, privacy, region re-scan, VLM fallback, PAO, calendar and product list."""

import io
import json
from datetime import date, timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from medpi.ocr import barcodes as bc
from medpi.ocr import vlm
from medpi.ocr.engines import OcrEngine, available_engines, get_engine
from medpi.ocr.pipeline import analyze
from medpi.ocr.quality import assess
from medpi.ocr.types import TextLine
from medpi.schemas import ItemCreate
from medpi.services import alerts, calendar, inventory, notify, prefs, reference

from .conftest import TODAY, label_image

ENGINES = [name for name, ok in available_engines().items() if ok]
needs_ocr = pytest.mark.skipif(not ENGINES, reason="no OCR engine installed")


def jpeg(img: Image.Image, **kw) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=92, **kw)
    return buf.getvalue()


class FakeEngine(OcrEngine):
    """Returns fixed lines (in view coordinates) — lets us test the cascade without OCR."""

    name = "fake"

    def __init__(self, lines):
        self._lines = lines

    def recognize(self, image):
        return [TextLine(t, c, b) for t, c, b in self._lines]


# ------------------------------------------------------------------ cascade


@needs_ocr
@pytest.mark.parametrize("engine_name", ENGINES)
def test_focus_pass_confirms_the_date(engine_name):
    data = label_image([("NOVAFEN 400", 110), ("Ibuprofen Tablets 400 mg", 52), ("MFG 05/2025   EXP 04/2028", 40)])
    analysis = analyze(Image.open(io.BytesIO(data)).convert("RGB"), get_engine(engine_name), today=TODAY,
                       try_rotations=False)
    expiry = analysis.suggestions["expiry"]
    assert expiry.value == "2028-04-30"
    assert expiry.extra["tier"] == "confident"  # second, independent reading agreed
    assert analysis.views >= 2


def test_cascade_offers_choices_not_decisions():
    engine = FakeEngine([("EXP 03/04/2027", 0.95, (10, 10, 300, 40))])
    expiry = analyze(Image.new("RGB", (400, 200), "white"), engine, today=TODAY, try_rotations=False,
                     focus=False).suggestions["expiry"]
    labels = [c["label"] for c in expiry.extra["choices"]]
    assert labels == ["3 Apr 2027", "4 Mar 2027"] and expiry.extra["tier"] == "choose"


def test_personal_data_is_never_parsed_and_gets_boxes():
    engine = FakeEngine([
        ("POLYCLINIC PHARMACY", 0.99, (10, 10, 300, 40)),
        ("Name: TAN AH KOW", 0.99, (10, 50, 300, 80)),
        ("NRIC: SXXXX567D", 0.99, (10, 90, 300, 120)),
        ("PARACETAMOL 500MG", 0.99, (10, 130, 300, 160)),
    ])
    analysis = analyze(Image.new("RGB", (400, 200), "white"), engine, today=TODAY, try_rotations=False, focus=False)
    assert "TAN AH KOW" not in json.dumps(analysis.as_dict())
    assert "TAN" not in str(analysis.suggestions.get("name").value).upper()
    assert len(analysis.redaction_boxes) == 2
    assert any("blurred" in w for w in analysis.warnings)


def test_rotation_boxes_map_back_to_the_photo():
    from medpi.ocr.pipeline import _rotation_transform

    to_source = _rotation_transform(90, 400, 200, 1.0)  # rotated view is 200×400
    # A box near the rotated view's top-left came from the original's top-right.
    x0, y0, x1, y1 = to_source((0, 0, 20, 40))
    assert x0 >= 350 and y1 <= 25


def test_quality_explains_failures():
    sharp = Image.open(io.BytesIO(label_image([("EXP 04/2028", 60)])))
    assert "blurry" not in assess(sharp)["issues"]
    assert "blurry" in assess(sharp.filter(ImageFilter.GaussianBlur(6)))["issues"]
    dark = assess(sharp.point(lambda v: v * 0.1))
    assert "dark" in dark["issues"]


def test_qr_free_text_and_digital_link():
    india = bc.interpret("QR Code", "Brand: Dolo 650; Batch No: DOBS3975; Mfg: 03/2025; Exp: 02/2028")
    assert india.text_lines()[1] == "Batch No: DOBS3975"
    original = bc.decode
    bc.decode = lambda image: [india]
    try:
        analysis = analyze(Image.new("RGB", (50, 50)), OcrEngine(), today=TODAY)
    finally:
        bc.decode = original
    assert analysis.suggestions["expiry"].value == "2028-02-29"
    assert analysis.suggestions["batch"].value == "DOBS3975"

    link = bc.interpret("QR Code", "https://id.gs1.org/01/09506000134352/10/ABC1?17=280229")
    assert (link.gtin, link.expiry, link.batch) == ("09506000134352", date(2028, 2, 29), "ABC1")
    assert bc.is_us_gtin("00312345678906") and not bc.is_us_gtin("08901234567890")


# ------------------------------------------------------------------ storage & privacy of stored photos


def test_stored_photos_have_no_exif(database, settings):
    from medpi.services.photos import store_photo

    img = Image.new("RGB", (300, 200), "white")
    exif = Image.Exif()
    exif[0x010F] = "PhoneMaker"  # Make
    with database.session() as db:
        photo, _ = store_photo(db, settings.photos_dir, jpeg(img, exif=exif.tobytes()))
        path = settings.photos_dir / photo.filename
    with Image.open(path) as stored:
        assert not stored.getexif()


def test_dispensing_label_is_blurred_in_saved_photo(client, settings, monkeypatch):
    img = Image.new("RGB", (900, 500), "white")
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=40)
    draw.text((40, 60), "Name: TAN AH KOW", fill="black", font=font)
    draw.text((40, 200), "Paracetamol 500mg", fill="black", font=font)
    lines = [("Name: TAN AH KOW", 0.99, (40, 60, 420, 100)), ("Paracetamol 500mg", 0.99, (40, 200, 420, 240))]
    from medpi.services import scanning

    monkeypatch.setattr(scanning, "_engine", lambda s: FakeEngine(lines))
    r = client.post("/api/v1/scans", files={"file": ("label.jpg", jpeg(img), "image/jpeg")})
    assert r.status_code == 200
    result = r.json()
    assert result["photo"]["redacted"] and result["redacted"]
    stored = np.asarray(Image.open(settings.photos_dir / result["photo"]["url"].removeprefix("/photos/")).convert("L"))
    original = np.asarray(img.convert("L"))
    name_area = (slice(60, 100), slice(40, 420))
    other_area = (slice(200, 240), slice(40, 420))
    assert np.abs(stored[name_area].astype(int) - original[name_area]).mean() > 10  # changed (blurred)
    assert np.abs(stored[other_area].astype(int) - original[other_area]).mean() < 10  # untouched


# ------------------------------------------------------------------ region re-scan & VLM


@needs_ocr
def test_region_rescan(client):
    data = label_image([("Medicine Box", 90), ("", 30), ("EXP 04/2028", 26)], size=(1400, 900))
    scan = client.post("/api/v1/scans", files={"file": ("box.jpg", data, "image/jpeg")}).json()
    r = client.post(f"/api/v1/scans/{scan['scan_id']}/region", json={"box": [0.0, 0.25, 0.6, 0.45]})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["expiry"]["value"] == "2028-04-30" and res["scan_id"] != scan["scan_id"]
    assert client.post(f"/api/v1/scans/{scan['scan_id']}/region", json={"box": [0.1, 0.1, 0.11, 0.11]}).status_code == 422


def test_vlm_fallback_transcribes_then_parses(app, client, monkeypatch):
    app.state.settings.vlm_url = "http://mac.local:11434"
    seen = {}

    class FakeResp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"message": {"content": json.dumps({"exp_text": "EXP 08/2027", "mfg_text": "MFG 09/2025",
                                                       "lot_text": "B.No. X12", "name_text": "ZYRTEX"})}}

    def fake_post(url, json=None, timeout=None):
        seen.update(url=url, body=json)
        return FakeResp()

    monkeypatch.setattr(vlm.httpx, "post", fake_post)
    img = jpeg(Image.new("RGB", (400, 300), "white"))
    scan = client.post("/api/v1/scans", files={"file": ("x.jpg", img, "image/jpeg")}).json()
    r = client.post(f"/api/v1/scans/{scan['scan_id']}/vlm")
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["expiry"]["value"] == "2027-08-31" and res["expiry"]["choices"][0]["source"] == "vlm"
    assert res["expiry"]["tier"] != "confident"  # a single model reading is never preselected
    assert seen["url"].endswith("/api/chat") and seen["body"]["format"]["required"]
    assert seen["body"]["options"]["temperature"] == 0


def test_vlm_disabled_returns_400(client):
    scan = client.post("/api/v1/scans", files={"file": ("x.jpg", jpeg(Image.new("RGB", (60, 60))), "image/jpeg")})
    assert client.post(f"/api/v1/scans/{scan.json()['scan_id']}/vlm").status_code == 400


# ------------------------------------------------------------------ PAO / opened


def test_period_after_opening_moves_effective_expiry(db, p):
    pkg = inventory.create_item(db, ItemCreate.model_validate({
        "medicine": {"name": "Eye drops", "form": "eye drops"}, "expiry": "2028-05", "quantity_total": 10,
    }), p)
    assert inventory.suggest_pao_days(pkg.medicine) == 28
    opened = TODAY - timedelta(days=20)
    inventory.mark_opened(db, pkg, opened, 28)
    assert pkg.effective_expiry == opened + timedelta(days=28) and pkg.pao_governs
    assert pkg.expiry_state(TODAY, p.warn_days) == "expiring"
    assert "opened" in pkg.expiry_phrase(TODAY)
    created = alerts.refresh(db, TODAY)
    assert created and "use by (opened)" in created[0].message


def test_first_use_applies_medicine_default_pao(db, p):
    pkg = inventory.create_item(db, ItemCreate.model_validate({
        "medicine": {"name": "Insulin pen", "default_pao_days": 28}, "expiry": "2028-05", "quantity_total": 3,
    }), p)
    inventory.consume(db, pkg, 1)
    assert pkg.opened_on is not None and pkg.pao_days == 28


def test_open_endpoint(client):
    pid = client.post("/api/v1/packages", json={"medicine": {"name": "Drops"}, "expiry": "2028-01",
                                                "quantity_total": 5}).json()["id"]
    r = client.post(f"/api/v1/packages/{pid}/open", json={"opened_on": TODAY.isoformat(), "pao_days": 14})
    data = r.json()
    assert data["pao_days"] == 14 and data["effective_expiry"] == (TODAY + timedelta(days=14)).isoformat()


# ------------------------------------------------------------------ calendar feed


def test_calendar_feed(app, client):
    client.post("/api/v1/packages", json={"medicine": {"name": "Ibuprofen; 400, mg"}, "expiry": "2028-04"})
    with app.state.db.session() as db:
        token = calendar.get_token(db)
    r = client.get(f"/cal/{token}.ics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/calendar")
    body = r.text
    assert body.startswith("BEGIN:VCALENDAR") and "\r\n" in body
    assert "DTSTART;VALUE=DATE:20280430" in body and "Ibuprofen\\; 400\\, mg" in body
    assert all(len(line.encode()) <= 75 for line in body.split("\r\n"))
    assert client.get("/cal/wrong-token.ics").status_code == 404


def test_calendar_works_without_login_but_needs_token(settings):
    from medpi.web.app import create_app

    settings.access_code = "9999"
    app = create_app(settings)
    with app.state.db.session() as db:
        token = calendar.get_token(db)
    with TestClient(app) as c:
        assert c.get(f"/cal/{token}.ics").status_code == 200
        assert c.get("/settings", follow_redirects=False).status_code == 303
    with app.state.db.session() as db:
        calendar.reset_token(db)
    with TestClient(app) as c:
        assert c.get(f"/cal/{token}.ics").status_code == 404


def test_sticker_and_qr_pages(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert "<svg" in client.get("/sticker").text or "medpi" in client.get("/sticker").text.lower()
    if bc.HAVE_ZXING:
        r = client.get("/calendar-qr")
        assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg")


# ------------------------------------------------------------------ product dictionary


def test_reference_import_and_match(db, tmp_path):
    csv_path = tmp_path / "listing.csv"
    csv_path.write_text(
        "licence_no,product_name,active_ingredients,dosage_form,strength,manufacturer\n"
        "SIN1234P,PANADOL ACTIFAST TABLET 500 mg,PARACETAMOL,TABLET,500 mg,GSK\n"
        "SIN5678P,ZYRTEC TABLET 10 mg,CETIRIZINE DIHYDROCHLORIDE,TABLET,10 mg,UCB\n"
    )
    assert reference.import_csv(db, csv_path, "HSA") == 2
    assert reference.counts(db) == [("HSA", 2)]
    lookup = reference.lookup_factory(db)
    match = lookup([TextLine("ZYRTEC", 0.99, (0, 0, 300, 80)), TextLine("10 tablets", 0.9, (0, 90, 200, 110))])
    assert match["name"] == "ZYRTEC TABLET 10 mg" and match["active_ingredient"].startswith("CETIRIZINE")
    assert lookup([TextLine("UNRELATED WORDS", 0.9, (0, 0, 100, 20))]) is None


# ------------------------------------------------------------------ notifications


def test_apprise_channel(settings, monkeypatch):
    pytest.importorskip("apprise")
    import apprise

    sent = {}

    class FakeApprise:
        def __init__(self):
            self.urls = []

        def add(self, url):
            self.urls.append(url)

        def notify(self, title, body):
            sent.update(urls=self.urls, title=title, body=body)
            return True

    monkeypatch.setattr(apprise, "Apprise", FakeApprise)
    settings.apprise_urls = "tgram://token/chat, mailto://user:pw@example.com"
    assert "apprise" in notify.configured_channels(settings)
    assert notify.send_all(settings, "Subject", "Body") == {"apprise": "ok"}
    assert sent["urls"] == ["tgram://token/chat", "mailto://user:pw@example.com"]


def test_weekly_digest_has_links_and_undated_nudge(database, settings):
    with database.session() as db:
        p = prefs.load(db)
        inventory.create_item(db, ItemCreate.model_validate({"medicine": {"name": "Old"}, "expiry": "2026-10"}), p)
        inventory.create_item(db, ItemCreate.model_validate({"medicine": {"name": "Undated"}}), p)
        alerts.refresh(db, TODAY)
        digest = alerts.build_digest(db, "http://medpi.local", only_new=False)
    assert "http://medpi.local/packages/" in digest.text
    assert "no expiry date" in digest.text
