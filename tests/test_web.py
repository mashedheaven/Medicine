import re

import pytest
from fastapi.testclient import TestClient

from medpi.ocr.engines import available_engines
from medpi.services import demo
from medpi.web import auth

from .conftest import label_image

PAGES = ["/", "/inventory", "/inventory?q=fever&group=location", "/inventory?state=all&sort=name", "/scan", "/add",
         "/add?medicine_id=1", "/medicines/1", "/medicines/1/edit", "/packages/1", "/packages/1/edit", "/insights",
         "/report", "/settings", "/manifest.webmanifest", "/api/docs"]


@pytest.fixture
def demo_client(app):
    with app.state.db.session() as db:
        demo.load_demo(db)
    with TestClient(app) as c:
        yield c


@pytest.mark.parametrize("url", PAGES)
def test_pages_render(demo_client, url):
    r = demo_client.get(url)
    assert r.status_code == 200, r.text[:500]


def test_security_headers_and_no_inline_scripts(demo_client):
    r = demo_client.get("/")
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", r.text), "inline scripts would be blocked by the CSP"


def test_cross_site_posts_are_blocked(demo_client):
    r = demo_client.post("/packages/1/status", data={"status": "discarded"}, headers={"Origin": "http://evil.example"},
                         follow_redirects=False)
    assert r.status_code == 403
    ok = demo_client.post("/packages/1/status", data={"status": "discarded"},
                          headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert ok.status_code == 303


def test_add_form_flow_and_errors(client):
    r = client.post("/add", data={"name": "Ibuprofen 400", "strength": "400 mg", "expiry_precision": "month",
                                  "expiry_month": "2028-04", "quantity_total": "20", "unit": "tablets",
                                  "tags": "pain, fever", "next": "view"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/packages/")
    page = client.get(r.headers["location"])
    assert "Apr 2028" in page.text and "Saved Ibuprofen 400." in page.text
    bad = client.post("/add", data={"name": "X", "expiry_precision": "day", "expiry_day": "31/31/2031"})
    assert bad.status_code == 400 and "Couldn" in bad.text
    again = client.post("/add", data={"name": "Y", "next": "scan", "expiry_precision": "month"},
                        follow_redirects=False)
    assert again.headers["location"] == "/scan"


def test_package_actions(demo_client):
    assert demo_client.post("/packages/1/use", data={"amount": "2"}, follow_redirects=False).status_code == 303
    pkg = demo_client.get("/api/v1/packages/1").json()
    assert pkg["quantity_remaining"] == 7
    demo_client.post("/packages/1/status", data={"status": "discarded", "reason": "Other", "reason_other": "Spilled"})
    pkg = demo_client.get("/api/v1/packages/1").json()
    assert pkg["status"] == "discarded" and pkg["status_reason"] == "Spilled"


def test_api_crud(client):
    created = client.post("/api/v1/packages", json={"medicine": {"name": "ORS", "tags": ["dehydration"]},
                                                    "expiry": "03/2028", "quantity_total": 6, "unit": "sachets"})
    assert created.status_code == 201
    pkg = created.json()
    assert pkg["expiry_date"] == "2028-03-31" and pkg["medicine"]["tags"] == ["dehydration"]
    pid = pkg["id"]
    assert client.patch(f"/api/v1/packages/{pid}", json={"notes": "travel"}).json()["notes"] == "travel"
    assert client.post(f"/api/v1/packages/{pid}/consume", json={"amount": 2}).json()["quantity_remaining"] == 4
    assert client.get("/api/v1/summary").json()["active_packages"] == 1
    assert client.get("/api/v1/packages?q=dehydration").json()[0]["id"] == pid
    assert client.delete(f"/api/v1/packages/{pid}").status_code == 204
    assert client.get(f"/api/v1/packages/{pid}").status_code == 404
    assert client.post("/api/v1/packages", json={"expiry": "2027-01"}).status_code == 422


def test_csv_download(demo_client):
    r = demo_client.get("/api/v1/export/inventory.csv")
    assert r.headers["content-type"].startswith("text/csv")
    assert "Febrinil 650" in r.text


def test_scan_upload_rejects_non_images(client):
    r = client.post("/api/v1/scans", files={"file": ("x.jpg", b"nope", "image/jpeg")})
    assert r.status_code == 400


@pytest.mark.skipif(not any(available_engines().values()), reason="no OCR engine installed")
def test_scan_then_save_records_feedback(client):
    data = label_image([("NOVAFEN 400", 110), ("Ibuprofen Tablets 400 mg", 52), ("EXP 04/2028", 46)])
    r = client.post("/api/v1/scans", files={"file": ("box.jpg", data, "image/jpeg")}, data={"kind": "front"})
    assert r.status_code == 200, r.text
    scan = r.json()
    assert scan["suggestions"]["expiry"]["value"] == "2028-04-30"
    form = {
        "name": scan["suggestions"]["name"]["value"], "expiry_precision": "month", "expiry_month": "2028-04",
        "photo_ids": str(scan["photo"]["id"]), "scan_ids": str(scan["scan_id"]), "source": "scan",
        "expiry_source": "ocr",
    }
    # Confirm-first: a scanned expiry must be confirmed before saving.
    assert client.post("/add", data=form).status_code == 400
    saved = client.post("/add", data={**form, "expiry_confirmed": "1"}, follow_redirects=False)
    assert saved.status_code == 303
    pkg_id = int(saved.headers["location"].rsplit("/", 1)[1])
    assert client.get(f"/api/v1/packages/{pkg_id}").json()["expiry_source"] == "ocr"
    page = client.get(saved.headers["location"])
    assert scan["photo"]["thumb_url"] in page.text
    assert "100%" in client.get("/insights").text


def test_access_code(settings):
    from medpi.web.app import create_app

    settings.access_code = "4321"
    with TestClient(create_app(settings)) as c:
        r = c.get("/inventory", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/login")
        assert c.get("/api/v1/summary").status_code == 401
        assert c.get("/api/v1/health").status_code == 200
        assert c.get("/static/css/app.css").status_code == 200
        assert c.post("/login", data={"code": "nope", "next": "/inventory"}).status_code == 401
        r = c.post("/login", data={"code": "4321", "next": "/inventory"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/inventory"
        assert c.get("/inventory").status_code == 200
        assert c.get("/api/v1/summary").status_code == 200  # cookie works for the API too
    with TestClient(create_app(settings)) as c2:
        assert c2.get("/api/v1/summary", headers={"X-Access-Code": "4321"}).status_code == 200
        assert c2.get("/api/v1/summary", headers={"Authorization": "Bearer 4321"}).status_code == 200
        assert c2.post("/login", data={"code": "4321", "next": "//evil.example"},
                       follow_redirects=False).headers["location"] == "/"


def test_auth_tokens_expire_and_follow_the_code(settings):
    settings.access_code = "1111"
    token = auth.make_token(settings, now=1_000_000)
    assert auth.check_token(settings, token, now=1_000_100)
    assert not auth.check_token(settings, token, now=1_000_000 + auth.MAX_AGE + 1)
    settings.access_code = "2222"
    assert not auth.check_token(settings, token, now=1_000_100)
    assert not auth.check_token(settings, token[:-1] + "0", now=1_000_100)


def test_login_throttle():
    t = auth.LoginThrottle()
    for _ in range(auth.LoginThrottle.FREE_ATTEMPTS):
        assert t.wait_seconds("1.2.3.4") == 0
        t.failed("1.2.3.4")
    assert t.wait_seconds("1.2.3.4") > 0
    t.succeeded("1.2.3.4")
    assert t.wait_seconds("1.2.3.4") == 0
