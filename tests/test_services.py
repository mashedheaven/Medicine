import json
import sqlite3
import zipfile
from datetime import date, datetime, timedelta

import pytest

from medpi import scheduler
from medpi.db import Base, migrate, schema_version
from medpi.models import Alert, OcrFeedback, Package, Photo, Scan
from medpi.schemas import ItemCreate, LocationIn, MedicineUpdate, PackageUpdate, PersonIn
from medpi.services import alerts, backup, demo, insights, inventory, prefs
from medpi.utils import utcnow

from .conftest import TODAY


def add(db, p, name="Paracetamol 500", expiry="2027-06", total=10, remaining=None, **extra):
    data = {"medicine": {"name": name, "strength": extra.pop("strength", "500 mg"), "tags": extra.pop("tags", "")},
            "expiry": expiry, "quantity_total": total, "quantity_remaining": remaining, "unit": "tablets", **extra}
    return inventory.create_item(db, ItemCreate.model_validate(data), p)


# ------------------------------------------------------------------ schema


def test_upgrade_from_v1_keeps_data_and_snapshots(settings):
    from medpi.db import MIGRATIONS_DIR

    con = sqlite3.connect(settings.db_path)
    sql = (MIGRATIONS_DIR / "0001_initial.sql").read_text()
    con.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = 1;\nCOMMIT;")
    now = "2026-01-01 00:00:00"
    con.execute("INSERT INTO medicines (id, name, created_at, updated_at) VALUES (1, 'Old med', ?, ?)", (now, now))
    con.execute("INSERT INTO packages (medicine_id, expiry_date, created_at, updated_at) VALUES (1, '2027-01-31', ?, ?)", (now, now))
    con.execute("INSERT INTO packages (medicine_id, created_at, updated_at) VALUES (1, ?, ?)", (now, now))
    con.commit()
    con.close()
    assert migrate(settings.db_path, settings.backups_dir) >= 2
    con = sqlite3.connect(settings.db_path)
    try:
        sources = [r[0] for r in con.execute("SELECT expiry_source FROM packages ORDER BY id")]
    finally:
        con.close()
    assert sources == ["manual", "unknown"]
    assert list(settings.backups_dir.glob("pre-migration-v1-*.db"))


def test_migrations_are_idempotent_and_match_models(settings):
    from medpi.db import available_migrations

    latest = available_migrations()[-1][0]
    migrate(settings.db_path)
    assert schema_version(settings.db_path) == latest
    assert migrate(settings.db_path) == latest
    con = sqlite3.connect(settings.db_path)
    try:
        for table in Base.metadata.sorted_tables:
            cols = {row[1] for row in con.execute(f"PRAGMA table_info({table.name})")}
            missing = {c.name for c in table.columns} - cols
            assert not missing, f"{table.name} missing {missing}"
    finally:
        con.close()


# ------------------------------------------------------------------ inventory


def test_create_item_reuses_matching_medicine_and_merges_tags(db, p):
    a = add(db, p, tags="fever")
    b = add(db, p, name="paracetamol 500", tags="pain")
    assert a.medicine_id == b.medicine_id
    assert sorted(b.medicine.tag_names) == ["fever", "pain"]
    assert a.quantity_remaining == 10  # defaults to the pack size
    assert a.expiry_date == date(2027, 6, 30) and a.expiry_precision == "month"


def test_validation_happens_before_writes(db, p):
    with pytest.raises(inventory.Invalid):
        add(db, p, name="Broken", total=5, remaining=9)
    with pytest.raises(inventory.Invalid):
        add(db, p, name="Broken", expiry="not a date")
    assert inventory.find_medicine_match(db, "Broken") is None


def test_consume_down_to_zero_marks_used_up(db, p):
    pkg = add(db, p, total=2)
    inventory.consume(db, pkg, 1)
    assert pkg.quantity_remaining == 1 and pkg.opened_on is not None
    inventory.consume(db, pkg, 5)
    assert pkg.quantity_remaining == 0 and pkg.status == "used_up"
    kinds = [e.kind for e in inventory.package_events(db, pkg.id)]
    assert kinds[:3] == ["used_up", "consumed", "consumed"]
    with pytest.raises(inventory.Invalid):
        inventory.consume(db, pkg, 1)


def test_update_package_logs_moves_and_edits(db, p):
    car = inventory.create_location(db, LocationIn(name="Car kit", icon="🚗"))
    pkg = add(db, p)
    inventory.update_package(db, pkg, PackageUpdate(location_id=car.id, notes="glovebox"), p)
    details = [e.detail for e in inventory.package_events(db, pkg.id)]
    assert any(d.startswith("Moved from") and "Car kit" in d for d in details)
    assert any("notes" in d for d in details)
    inventory.update_package(db, pkg, PackageUpdate(expiry=""), p)
    assert pkg.expiry_date is None


def test_unique_location_and_person_names(db):
    inventory.create_location(db, LocationIn(name="Fridge"))
    with pytest.raises(inventory.Invalid):
        inventory.create_location(db, LocationIn(name="fridge"))
    inventory.create_person(db, PersonIn(name="Sam"))
    with pytest.raises(inventory.Invalid):
        inventory.create_person(db, PersonIn(name="SAM"))


def test_deleting_location_moves_packages(db, p):
    a = inventory.create_location(db, LocationIn(name="Bag"))
    b = inventory.create_location(db, LocationIn(name="Box"))
    pkg = add(db, p, location_id=a.id)
    inventory.delete_location(db, a, move_to_id=b.id)
    db.refresh(pkg)
    assert pkg.location_id == b.id


def test_low_stock_rules(db, p):
    pkg = add(db, p, name="Cetirizine", total=10, remaining=2)
    assert pkg.medicine_id in inventory.low_stock_ids(db, TODAY, p)  # 20% default
    add(db, p, name="Cetirizine", total=10)  # a fresh pack: 12 of 20 left
    assert pkg.medicine_id not in inventory.low_stock_ids(db, TODAY, p)
    inventory.update_medicine(db, pkg.medicine, MedicineUpdate(low_stock_threshold=12))
    assert pkg.medicine_id in inventory.low_stock_ids(db, TODAY, p)
    inventory.update_medicine(db, pkg.medicine, MedicineUpdate(low_stock_threshold=0))
    assert pkg.medicine_id not in inventory.low_stock_ids(db, TODAY, p)


def test_search_by_text_symptom_and_typo(db, p):
    add(db, p, name="Febrinil 650", tags="fever, pain")
    add(db, p, name="Cetirizine 10", tags="allergy")
    names = lambda q: [r.pkg.medicine.name for r in inventory.query_packages(db, inventory.InventoryQuery(q=q), TODAY, p)]
    assert names("febrinil") == ["Febrinil 650"]
    assert names("headache") == ["Febrinil 650"]  # symptom → 'pain' tag
    assert names("allergy") == ["Cetirizine 10"]
    assert names("cetrizine") == ["Cetirizine 10"]  # typo
    assert names("zzz") == []


def test_state_filters_and_sorting(db, p):
    add(db, p, name="Old", expiry="2026-10")
    add(db, p, name="Soon", expiry="2027-01")
    add(db, p, name="Later", expiry="2029-01")
    add(db, p, name="Undated", expiry=None)
    q = lambda **kw: [r.pkg.medicine.name for r in inventory.query_packages(db, inventory.InventoryQuery(**kw), TODAY, p)]
    assert q() == ["Old", "Soon", "Later", "Undated"]
    assert q(state="expired") == ["Old"]
    assert q(state="expiring") == ["Soon"]
    assert q(state="unknown") == ["Undated"]
    assert q(sort="name") == ["Later", "Old", "Soon", "Undated"]
    s = inventory.summary(db, TODAY, p)
    assert (s["expired"], s["expiring"], s["ok"], s["unknown"]) == (1, 1, 1, 1)


def test_feedback_records_predictions_vs_saved_values(db, p, settings):
    photo = Photo(filename="x.jpg")
    db.add(photo)
    db.flush()
    scan = Scan(photo_id=photo.id, engine="test", expiry_guess=date(2027, 6, 30), expiry_precision="month",
                expiry_confidence=0.9, name_guess="PARACETAMOL 500", name_confidence=0.7,
                result_json=json.dumps({"suggestions": {"strength": {"value": "250 mg", "confidence": 0.6}}}))
    db.add(scan)
    db.flush()
    pkg = add(db, p, photo_ids=[photo.id], scan_ids=[scan.id])
    rows = {fb.field: fb for fb in db.query(OcrFeedback).all()}
    assert rows["expiry"].accepted and rows["name"].accepted
    assert not rows["strength"].accepted and rows["strength"].final == "500 mg"
    assert db.get(Photo, photo.id).package_id == pkg.id


# ------------------------------------------------------------------ alerts & digests


def test_alert_lifecycle(db, p):
    pkg = add(db, p, expiry="2026-11")
    created = alerts.refresh(db, TODAY)
    assert [a.kind for a in created] == ["expired"]
    assert alerts.refresh(db, TODAY) == []  # idempotent
    alert = alerts.open_alerts(db)[0]
    alerts.set_dismissed(db, alert.id, True)
    assert alerts.open_alerts(db) == [] and alerts.dismissed_count(db) == 1
    inventory.set_status(db, pkg, "discarded", "Expired")
    alerts.refresh(db, TODAY)
    assert db.get(Alert, alert.id).resolved_at is not None


def test_digest_only_new_unless_weekly(db, p, database, settings):
    add(db, p, expiry="2026-11")
    db.commit()
    result = alerts.run_digest(database, settings, now=datetime(2026, 12, 7, 9, 0))
    assert result["sent"] is False and "No notification channels" in result["reason"]
    assert "Expired (1)" in result["text"]
    preview = alerts.run_digest(database, settings, dry_run=True)
    assert "Paracetamol 500" in preview["text"]


def test_digest_schedule():
    p = prefs.Prefs("Home", 60, 20, "DMY", "daily", 0, "08:00", "")
    assert not alerts.digest_due(datetime(2026, 12, 7, 7, 59), p, None)
    assert alerts.digest_due(datetime(2026, 12, 7, 8, 0), p, None)
    assert not alerts.digest_due(datetime(2026, 12, 7, 20, 0), p, "2026-12-07T08:00:00")
    weekly = prefs.Prefs("Home", 60, 20, "DMY", "weekly", 2, "08:00", "")
    assert not alerts.digest_due(datetime(2026, 12, 7, 9, 0), weekly, None)  # a Monday
    assert alerts.digest_due(datetime(2026, 12, 9, 9, 0), weekly, None)  # Wednesday


def test_notification_errors_hide_secrets(settings, monkeypatch):
    from medpi.services import notify

    settings.telegram_bot_token, settings.telegram_chat_id = "123:SECRET", "42"

    def boom(*args, **kwargs):
        raise RuntimeError("request to https://api.telegram.org/bot123:SECRET/sendMessage failed")

    monkeypatch.setitem(notify.SENDERS, "telegram", boom)
    result = notify.send_all(settings, "s", "t")
    assert "SECRET" not in result["telegram"] and "***" in result["telegram"]


# ------------------------------------------------------------------ scheduler, backups, exports


def test_scheduler_runs_each_job_once_a_day(database, settings):
    now = datetime(2026, 12, 7, 9, 0)
    assert set(scheduler.tick(database, settings, now)) == {"digest", "backup", "cleanup"}
    assert scheduler.tick(database, settings, now + timedelta(minutes=5)) == []
    assert any(b["name"].startswith("medpi-nightly-") for b in backup.list_backups(settings))


def test_orphan_scan_photos_are_cleaned_up(db, settings):
    from medpi.services.photos import cleanup_orphans

    old = Photo(filename="2026/01/old.jpg", created_at=utcnow() - timedelta(days=3))
    fresh = Photo(filename="2026/01/new.jpg")
    db.add_all([old, fresh])
    db.flush()
    assert cleanup_orphans(db, settings.photos_dir) == 1
    assert db.get(Photo, fresh.id) is not None


def test_backup_and_restore_roundtrip(database, settings):
    with database.session() as db:
        add(db, prefs.load(db), name="Keep me")
    (settings.photos_dir / "2026").mkdir(parents=True, exist_ok=True)
    (settings.photos_dir / "2026" / "a.jpg").write_bytes(b"jpeg")
    archive = backup.create_backup(settings, with_photos=True)
    with zipfile.ZipFile(archive) as zf:
        assert {"medpi.db", "manifest.json", "photos/2026/a.jpg"} <= set(zf.namelist())
    with database.session() as db:
        for pkg in db.query(Package).all():
            inventory.delete_package(db, pkg, settings.photos_dir)
    database.dispose()
    result = backup.restore_backup(settings, archive)
    assert result["photos"] == 1
    con = sqlite3.connect(settings.db_path)
    try:
        assert con.execute("SELECT name FROM medicines").fetchone()[0] == "Keep me"
    finally:
        con.close()
    assert backup.backup_path(settings, "../medpi.db") is None


def test_csv_export(db, p):
    add(db, p, name="Febrinil 650", tags="fever")
    text = backup.export_csv(db, TODAY, p)
    header, row = text.strip().splitlines()[:2]
    assert header.startswith("medicine,active_ingredient,strength")
    assert row.startswith("Febrinil 650,") and "2027-06-30" in row


def test_demo_data_and_insights(db):
    n = demo.load_demo(db, TODAY)
    assert n == 14
    data = insights.compute(db, TODAY, prefs.load(db))
    assert data["timeline"][0]["kind"] == "expired" and data["timeline"][0]["count"] == 1
    assert data["wasted_count"] == 2 and data["used_up_count"] == 1
    assert data["timeline_max"] >= max(t["count"] for t in data["timeline"])
    assert sum(t["labelled"] for t in data["timeline"]) <= 2


def test_nice_axis_ceiling():
    assert [insights.nice_ceiling(n) for n in (0, 1, 3, 5, 7, 9, 12, 35)] == [1, 1, 4, 6, 8, 10, 20, 40]
