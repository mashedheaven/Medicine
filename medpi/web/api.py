"""JSON REST API (``/api/v1``). Interactive docs at ``/api/docs``."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import PlainTextResponse, Response
from starlette.concurrency import run_in_threadpool

from .. import __version__
from ..schemas import (
    ConsumeIn,
    ItemCreate,
    LocationIn,
    MedicineIn,
    MedicineUpdate,
    OpenIn,
    PackageUpdate,
    PersonIn,
    RegionIn,
    StatusIn,
)
from ..services import alerts, backup, inventory, prefs, scanning
from ..services.photos import BadImage
from .app import actor_name, get_database, get_settings
from .serializers import location_dict, medicine_dict, package_dict, person_dict

router = APIRouter(tags=["MedPi"])


def _today() -> date:
    return date.today()


@router.get("/health")
def health():
    return {"status": "ok", "version": __version__}


@router.get("/status")
def status(request: Request):
    """OCR engine availability and inventory counts."""
    settings = get_settings(request)
    with get_database(request).session() as db:
        p = prefs.load(db)
        summary = inventory.summary(db, _today(), p)
    return {"version": __version__, "ocr": scanning.engine_status(settings), "summary": summary}


@router.get("/summary")
def summary(request: Request):
    """Counts for dashboards and Home Assistant REST sensors."""
    with get_database(request).session() as db:
        p = prefs.load(db)
        alerts.refresh(db)
        data = inventory.summary(db, _today(), p)
        data["open_alerts"] = len(alerts.open_alerts(db))
        return data


# ------------------------------------------------------------------ alerts


@router.get("/alerts")
def list_alerts(request: Request, include_dismissed: bool = False):
    with get_database(request).session() as db:
        alerts.refresh(db)
        return [
            {
                "id": a.id,
                "kind": a.kind,
                "message": a.message,
                "package_id": a.package_id,
                "medicine_id": a.medicine_id,
                "created_at": a.created_at.isoformat() + "Z",
                "notified": a.notified_at is not None,
                "dismissed": a.dismissed_at is not None,
            }
            for a in alerts.open_alerts(db, include_dismissed=include_dismissed)
        ]


@router.post("/alerts/{alert_id}/dismiss")
def dismiss_alert(request: Request, alert_id: int):
    with get_database(request).session() as db:
        alerts.set_dismissed(db, alert_id, True)
    return {"ok": True}


# ------------------------------------------------------------------ packages


@router.get("/packages")
def list_packages(
    request: Request,
    q: str = "",
    location_id: int | None = None,
    person_id: int | None = Query(None, description="-1 = shared / unassigned"),
    tag: str = "",
    state: str = Query("active", description="active|expired|expiring|ok|unknown|low|used_up|discarded|all"),
    sort: str = Query("expiry", description="expiry|name|location|added"),
):
    with get_database(request).session() as db:
        p = prefs.load(db)
        query = inventory.InventoryQuery(q=q, location_id=location_id, person_id=person_id, tag=tag, state=state, sort=sort)
        rows = inventory.query_packages(db, query, _today(), p)
        return [package_dict(r.pkg, _today(), p, low=r.low) for r in rows]


@router.post("/packages", status_code=201)
def create_package(request: Request, item: ItemCreate):
    with get_database(request).session() as db:
        p = prefs.load(db)
        pkg = inventory.create_item(db, item, p, actor=actor_name(request))
        db.flush()
        db.refresh(pkg)
        return package_dict(pkg, _today(), p)


@router.get("/packages/{package_id}")
def get_package(request: Request, package_id: int):
    with get_database(request).session() as db:
        p = prefs.load(db)
        return package_dict(inventory.get_package(db, package_id), _today(), p)


@router.patch("/packages/{package_id}")
def update_package(request: Request, package_id: int, data: PackageUpdate):
    with get_database(request).session() as db:
        p = prefs.load(db)
        pkg = inventory.update_package(db, inventory.get_package(db, package_id), data, p, actor=actor_name(request))
        return package_dict(pkg, _today(), p)


@router.delete("/packages/{package_id}", status_code=204)
def delete_package(request: Request, package_id: int):
    settings = get_settings(request)
    with get_database(request).session() as db:
        inventory.delete_package(db, inventory.get_package(db, package_id), settings.photos_dir)
    return Response(status_code=204)


@router.post("/packages/{package_id}/consume")
def consume(request: Request, package_id: int, data: ConsumeIn):
    with get_database(request).session() as db:
        p = prefs.load(db)
        pkg = inventory.consume(db, inventory.get_package(db, package_id), data.amount, actor=actor_name(request))
        return package_dict(pkg, _today(), p)


@router.post("/packages/{package_id}/open")
def open_package(request: Request, package_id: int, data: OpenIn):
    """Mark a pack opened; with a period-after-opening its effective expiry may move earlier."""
    with get_database(request).session() as db:
        p = prefs.load(db)
        pkg = inventory.mark_opened(db, inventory.get_package(db, package_id), data.opened_on, data.pao_days,
                                    actor=actor_name(request))
        return package_dict(pkg, _today(), p)


@router.post("/packages/{package_id}/status")
def set_status(request: Request, package_id: int, data: StatusIn):
    with get_database(request).session() as db:
        p = prefs.load(db)
        pkg = inventory.set_status(db, inventory.get_package(db, package_id), data.status, data.reason,
                                   actor=actor_name(request))
        return package_dict(pkg, _today(), p)


# ------------------------------------------------------------------ medicines


@router.get("/medicines")
def list_medicines(request: Request):
    with get_database(request).session() as db:
        p = prefs.load(db)
        return [medicine_dict(m, _today(), p) for m in inventory.list_medicines(db)]


@router.post("/medicines", status_code=201)
def create_medicine(request: Request, data: MedicineIn):
    with get_database(request).session() as db:
        p = prefs.load(db)
        return medicine_dict(inventory.create_medicine(db, data), _today(), p)


@router.get("/medicines/{medicine_id}")
def get_medicine(request: Request, medicine_id: int):
    with get_database(request).session() as db:
        p = prefs.load(db)
        return medicine_dict(inventory.get_medicine(db, medicine_id), _today(), p)


@router.patch("/medicines/{medicine_id}")
def update_medicine(request: Request, medicine_id: int, data: MedicineUpdate):
    with get_database(request).session() as db:
        p = prefs.load(db)
        med = inventory.update_medicine(db, inventory.get_medicine(db, medicine_id), data)
        return medicine_dict(med, _today(), p)


@router.delete("/medicines/{medicine_id}", status_code=204)
def delete_medicine(request: Request, medicine_id: int):
    settings = get_settings(request)
    with get_database(request).session() as db:
        inventory.delete_medicine(db, inventory.get_medicine(db, medicine_id), settings.photos_dir)
    return Response(status_code=204)


# ------------------------------------------------------------------ locations, people, tags


@router.get("/locations")
def list_locations(request: Request):
    with get_database(request).session() as db:
        counts = inventory.active_counts(db, inventory.Package.location_id)
        return [location_dict(loc, counts.get(loc.id, 0)) for loc in inventory.list_locations(db)]


@router.post("/locations", status_code=201)
def create_location(request: Request, data: LocationIn):
    with get_database(request).session() as db:
        return location_dict(inventory.create_location(db, data))


@router.patch("/locations/{location_id}")
def update_location(request: Request, location_id: int, data: LocationIn):
    with get_database(request).session() as db:
        return location_dict(inventory.update_location(db, inventory.get_location(db, location_id), data))


@router.delete("/locations/{location_id}", status_code=204)
def delete_location(request: Request, location_id: int, move_to: int | None = None):
    with get_database(request).session() as db:
        inventory.delete_location(db, inventory.get_location(db, location_id), move_to)
    return Response(status_code=204)


@router.get("/people")
def list_people(request: Request):
    with get_database(request).session() as db:
        counts = inventory.active_counts(db, inventory.Package.person_id)
        return [person_dict(person, counts.get(person.id, 0)) for person in inventory.list_people(db)]


@router.post("/people", status_code=201)
def create_person(request: Request, data: PersonIn):
    with get_database(request).session() as db:
        return person_dict(inventory.create_person(db, data))


@router.patch("/people/{person_id}")
def update_person(request: Request, person_id: int, data: PersonIn):
    with get_database(request).session() as db:
        return person_dict(inventory.update_person(db, inventory.get_person(db, person_id), data))


@router.delete("/people/{person_id}", status_code=204)
def delete_person(request: Request, person_id: int):
    with get_database(request).session() as db:
        inventory.delete_person(db, inventory.get_person(db, person_id))
    return Response(status_code=204)


@router.get("/tags")
def list_tags(request: Request):
    with get_database(request).session() as db:
        return [{"name": name, "medicines": n} for name, n in inventory.tag_counts(db)]


# ------------------------------------------------------------------ scans & export


@router.post("/scans")
async def create_scan(request: Request, file: UploadFile = File(...), kind: str = Form("other")):
    """Upload a photo of a pack; returns OCR/barcode suggestions to pre-fill the add form."""
    settings = get_settings(request)
    limit = settings.max_upload_mb * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(status_code=413, detail=f"Photo is larger than {settings.max_upload_mb} MB")
    if not data:
        raise HTTPException(status_code=400, detail="Empty upload")
    try:
        return await run_in_threadpool(scanning.scan_photo, get_database(request), settings, data, kind)
    except BadImage as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/scans/{scan_id}/region")
async def scan_region(request: Request, scan_id: int, data: RegionIn):
    """Re-read the area drawn around the date (box as fractions of the photo)."""
    try:
        return await run_in_threadpool(scanning.scan_region, get_database(request), get_settings(request),
                                       scan_id, data.box)
    except scanning.ScanError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/scans/{scan_id}/vlm")
async def scan_vlm(request: Request, scan_id: int, data: RegionIn | None = None):
    """Ask the configured vision model (e.g. Ollama on a Mac) to transcribe the label."""
    try:
        return await run_in_threadpool(scanning.ask_vlm, get_database(request), get_settings(request),
                                       scan_id, data.box if data else None)
    except scanning.ScanError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/export/inventory.csv", response_class=PlainTextResponse)
def export_inventory(request: Request, include_inactive: bool = True):
    with get_database(request).session() as db:
        p = prefs.load(db)
        text = backup.export_csv(db, _today(), p, include_inactive=include_inactive)
    return Response(
        text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="medpi-inventory-{_today().isoformat()}.csv"'},
    )
