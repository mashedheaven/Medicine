"""Server-rendered pages. Forms post back here; JavaScript only enhances (scan flow)."""

from __future__ import annotations

from datetime import date
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy import func, select
from starlette.concurrency import run_in_threadpool

from ..models import FORMS, UNITS, Package
from ..ocr.drugs import TAG_VOCABULARY
from ..schemas import ItemCreate, LocationIn, MedicineUpdate, PackageUpdate, PersonIn
from ..services import alerts, backup, calendar, insights, inventory, notify, prefs, reference, scanning
from ..utils import expiry_input_value, parse_float
from . import auth
from .qr import qr_svg
from .app import (
    ACTOR_COOKIE,
    actor_id,
    actor_name,
    get_database,
    get_settings,
    redirect,
    render,
    safe_next,
)

router = APIRouter(include_in_schema=False)

DISCARD_REASONS = ("Expired", "Past use-by after opening", "Damaged or contaminated", "No longer needed",
                   "Recalled", "Other")
FIELD_LABELS = {
    "name": "Name", "quantity_total": "Pack size", "quantity_remaining": "Remaining", "price": "Price",
    "expiry": "Expiry", "medicine": "Medicine", "low_stock_threshold": "Low-stock threshold",
}


def _int(value) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _friendly(exc: ValidationError) -> str:
    messages = []
    for err in exc.errors():
        loc = [str(x) for x in err.get("loc", ()) if not str(x).isdigit()]
        field = loc[-1] if loc else ""
        label = FIELD_LABELS.get(field, field.replace("_", " ").capitalize())
        msg = err.get("msg", "is invalid")
        if field == "name" and "at least 1" in msg:
            messages.append("Please enter the medicine's name.")
        elif "greater than or equal" in msg:
            messages.append(f"{label} can't be negative.")
        else:
            messages.append(f"{label}: {msg.lower()}" if label else msg)
    return " ".join(dict.fromkeys(messages)) or "Please check the form."


def _expiry_from_form(form) -> tuple[str | None, str]:
    precision = form.get("expiry_precision") or "month"
    precision = precision if precision in ("day", "month") else "month"
    value = form.get("expiry_month") if precision == "month" else form.get("expiry_day")
    return (value or "").strip() or None, precision


def item_data_from_form(form) -> dict:
    expiry, precision = _expiry_from_form(form)
    data: dict = {
        "location_id": _int(form.get("location_id")),
        "person_id": _int(form.get("person_id")),
        "quantity_total": parse_float(form.get("quantity_total")),
        "quantity_remaining": parse_float(form.get("quantity_remaining")),
        "unit": form.get("unit", ""),
        "expiry": expiry,
        "expiry_precision": precision,
        "batch_number": form.get("batch_number", ""),
        "opened_on": form.get("opened_on") or None,
        "pao_days": _int(form.get("pao_days")),
        "mfg_date": form.get("mfg_date") or None,
        "expiry_source": form.get("expiry_source") or "manual",
        "price": parse_float(form.get("price")),
        "notes": form.get("notes", ""),
        "barcode": form.get("barcode", ""),
        "photo_ids": [int(x) for x in form.getlist("photo_ids") if str(x).isdigit()],
        "scan_ids": [int(x) for x in form.getlist("scan_ids") if str(x).isdigit()],
    }
    medicine_id = _int(form.get("medicine_id"))
    if medicine_id:
        data["medicine_id"] = medicine_id
    else:
        data["medicine"] = {
            "name": form.get("name", ""),
            "active_ingredient": form.get("active_ingredient", ""),
            "brand": form.get("brand", ""),
            "form": form.get("form", ""),
            "strength": form.get("strength", ""),
            "tags": form.get("tags", ""),
            "storage": form.get("storage", ""),
            "default_pao_days": _int(form.get("pao_days")),
        }
    return data


def _form_context(db, request: Request) -> dict:
    tags = [name for name, _ in inventory.tag_counts(db)]
    return {
        "locations": inventory.list_locations(db),
        "people": inventory.list_people(db),
        "forms": FORMS,
        "units": UNITS,
        "tag_suggestions": sorted(set(tags) | set(TAG_VOCABULARY)),
        "medicine_names": [m.name for m in inventory.list_medicines(db)],
        "default_person_id": None,
        "actor_id": actor_id(request),
    }


# ------------------------------------------------------------------ dashboard


@router.get("/")
async def dashboard(request: Request):
    today = date.today()
    with get_database(request).session() as db:
        p = prefs.load(db)
        alerts.refresh(db, today)
        open_alerts = alerts.open_alerts(db)
        missing_expiry = db.scalar(
            select(func.count()).select_from(Package).where(Package.status == "active", Package.expiry_date.is_(None))
        )
        counts = inventory.active_counts(db, Package.location_id)
        return render(
            request,
            "dashboard.html",
            nav="home",
            prefs=p,
            summary=inventory.summary(db, today, p),
            alerts_by_kind={k: [a for a in open_alerts if a.kind == k] for k in ("expired", "expiring", "low_stock")},
            dismissed=alerts.dismissed_count(db),
            missing_expiry=missing_expiry,
            events=inventory.recent_events(db, 8),
            locations=[(loc, counts.get(loc.id, 0)) for loc in inventory.list_locations(db)],
        )


@router.post("/alerts/{alert_id}/dismiss")
async def dismiss_alert(request: Request, alert_id: int):
    form = await request.form()
    with get_database(request).session() as db:
        alerts.set_dismissed(db, alert_id, True)
    return redirect(safe_next(form.get("next"), "/"), "Hidden from the dashboard. It will stay marked in the inventory.")


@router.post("/alerts/restore-dismissed")
async def restore_dismissed(request: Request):
    with get_database(request).session() as db:
        for a in alerts.open_alerts(db, include_dismissed=True):
            a.dismissed_at = None
    return redirect("/", "Dismissed alerts are back on the dashboard.")


# ------------------------------------------------------------------ add & scan


@router.get("/scan")
async def scan_page(request: Request):
    settings = get_settings(request)
    with get_database(request).session() as db:
        p = prefs.load(db)
        ctx = _form_context(db, request)
        return render(
            request,
            "scan.html",
            nav="scan",
            prefs=p,
            v={"expiry_precision": "month", "location_id": ctx["locations"][0].id if ctx["locations"] else None},
            engine=scanning.engine_status(settings),
            require_confirm=True,
            **ctx,
        )


@router.get("/add")
async def add_page(request: Request, medicine_id: int | None = None):
    with get_database(request).session() as db:
        p = prefs.load(db)
        ctx = _form_context(db, request)
        v: dict = {"expiry_precision": "month", "location_id": ctx["locations"][0].id if ctx["locations"] else None}
        medicine = None
        if medicine_id:
            medicine = inventory.get_medicine(db, medicine_id)
            v.update(medicine_id=medicine.id, name=medicine.name, strength=medicine.strength, form=medicine.form,
                     active_ingredient=medicine.active_ingredient, brand=medicine.brand,
                     tags=", ".join(medicine.tag_names))
            last = medicine.packages[-1] if medicine.packages else None
            if last is not None:
                v.update(unit=last.unit, quantity_total=last.quantity_total, location_id=last.location_id,
                         person_id=last.person_id)
        return render(request, "add.html", nav="add", prefs=p, v=v, medicine=medicine, **ctx)


@router.post("/add")
async def add_submit(request: Request):
    form = await request.form()
    data = item_data_from_form(form)
    error = None
    if form.get("source") == "scan" and form.get("expiry_confirmed") != "1":
        error = "Please confirm the expiry date first: tap the correct date, type it, or choose “No date on the pack”."
    with get_database(request).session() as db:
        p = prefs.load(db)
        try:
            if error:
                raise inventory.Invalid(error)
            item = ItemCreate.model_validate(data)
            pkg = inventory.create_item(db, item, p, actor=actor_name(request))
            pkg_id, name = pkg.id, pkg.medicine.name
        except ValidationError as exc:
            error = _friendly(exc)
        except (inventory.Invalid, inventory.NotFound) as exc:
            error = str(exc)
        if error:
            db.rollback()
            ctx = _form_context(db, request)
            v = {k: form.get(k) for k in form.keys()}
            template = "scan.html" if form.get("source") == "scan" else "add.html"
            extra = ({"engine": scanning.engine_status(get_settings(request)), "require_confirm": True}
                     if template == "scan.html" else {})
            return render(request, template, status_code=400, nav="scan" if template == "scan.html" else "add",
                          prefs=p, v=v, error=error, photo_ids=data["photo_ids"], scan_ids=data["scan_ids"],
                          medicine=None, **extra, **ctx)
    if form.get("next") == "scan":
        return redirect("/scan", f"Saved {name}. Ready for the next one.")
    return redirect(f"/packages/{pkg_id}", f"Saved {name}.")


# ------------------------------------------------------------------ inventory


@router.get("/inventory")
async def inventory_page(
    request: Request,
    q: str = "",
    location: str = "",
    person: str = "",
    tag: str = "",
    state: str = "active",
    sort: str = "expiry",
    group: str = "",
):
    today = date.today()
    with get_database(request).session() as db:
        p = prefs.load(db)
        query = inventory.InventoryQuery(q=q.strip(), location_id=_int(location), person_id=_int(person),
                                         tag=tag.strip(), state=state, sort=sort)
        rows = inventory.query_packages(db, query, today, p)
        groups: list[tuple[str, list]] = []
        if group in ("location", "person", "medicine"):
            buckets: dict[str, list] = {}
            for r in rows:
                if group == "location":
                    key = r.pkg.location.label if r.pkg.location else "No location"
                elif group == "person":
                    key = r.pkg.person.name if r.pkg.person else "Shared"
                else:
                    key = r.pkg.medicine.name
                buckets.setdefault(key, []).append(r)
            groups = list(buckets.items())
        else:
            groups = [("", rows)]
        params = {k: v for k, v in dict(q=q, location=location, person=person, tag=tag, sort=sort, group=group).items() if v}
        return render(
            request,
            "inventory.html",
            nav="inventory",
            prefs=p,
            rows=rows,
            groups=groups,
            f={"q": q, "location": location, "person": person, "tag": tag, "state": state, "sort": sort, "group": group},
            base_params=params,
            urlencode=urlencode,
            locations=inventory.list_locations(db),
            people=inventory.list_people(db),
            tags=inventory.tag_counts(db),
            filtered=bool(q or location or person or tag or state != "active"),
        )


# ------------------------------------------------------------------ medicine


@router.get("/medicines/{medicine_id}")
async def medicine_page(request: Request, medicine_id: int):
    today = date.today()
    with get_database(request).session() as db:
        p = prefs.load(db)
        med = inventory.get_medicine(db, medicine_id)
        active = [pkg for pkg in med.packages if pkg.status == "active"]
        history = [pkg for pkg in med.packages if pkg.status != "active"]
        low = med.id in inventory.low_stock_ids(db, today, p)
        return render(request, "medicine.html", nav="inventory", prefs=p, med=med, active=active,
                      history=history, low=low)


@router.get("/medicines/{medicine_id}/edit")
async def medicine_edit_page(request: Request, medicine_id: int):
    with get_database(request).session() as db:
        p = prefs.load(db)
        med = inventory.get_medicine(db, medicine_id)
        v = {"name": med.name, "active_ingredient": med.active_ingredient, "brand": med.brand, "form": med.form,
             "strength": med.strength, "tags": ", ".join(med.tag_names), "notes": med.notes,
             "low_stock_threshold": "" if med.low_stock_threshold is None else med.low_stock_threshold,
             "default_pao_days": med.default_pao_days or "", "storage": med.storage}
        return render(request, "medicine_edit.html", nav="inventory", prefs=p, med=med, v=v,
                      **_form_context(db, request))


@router.post("/medicines/{medicine_id}/edit")
async def medicine_edit_submit(request: Request, medicine_id: int):
    form = await request.form()
    raw_threshold = (form.get("low_stock_threshold") or "").strip()
    data = {k: form.get(k, "") for k in ("name", "active_ingredient", "brand", "form", "strength", "tags", "notes",
                                         "storage")}
    data["low_stock_threshold"] = parse_float(raw_threshold) if raw_threshold else None
    data["default_pao_days"] = _int(form.get("default_pao_days"))
    with get_database(request).session() as db:
        p = prefs.load(db)
        med = inventory.get_medicine(db, medicine_id)
        try:
            inventory.update_medicine(db, med, MedicineUpdate.model_validate(data))
        except ValidationError as exc:
            db.rollback()
            return render(request, "medicine_edit.html", status_code=400, nav="inventory", prefs=p, med=med,
                          v=dict(form), error=_friendly(exc), **_form_context(db, request))
    return redirect(f"/medicines/{medicine_id}", "Medicine updated.")


@router.post("/medicines/{medicine_id}/delete")
async def medicine_delete(request: Request, medicine_id: int):
    settings = get_settings(request)
    with get_database(request).session() as db:
        med = inventory.get_medicine(db, medicine_id)
        name = med.name
        inventory.delete_medicine(db, med, settings.photos_dir)
    return redirect("/inventory", f"Deleted {name} and its packages.")


# ------------------------------------------------------------------ package


@router.get("/packages/{package_id}")
async def package_page(request: Request, package_id: int):
    today = date.today()
    with get_database(request).session() as db:
        p = prefs.load(db)
        pkg = inventory.get_package(db, package_id)
        scans = [s for ph in pkg.photos for s in ph.scans]
        siblings = [x for x in pkg.medicine.packages if x.id != pkg.id and x.status == "active"]
        return render(
            request,
            "package.html",
            nav="inventory",
            prefs=p,
            pkg=pkg,
            state=pkg.state(today, p.warn_days),
            events=inventory.package_events(db, pkg.id),
            scans=scans,
            siblings=siblings,
            locations=inventory.list_locations(db),
            reasons=DISCARD_REASONS,
            low=pkg.medicine_id in inventory.low_stock_ids(db, today, p),
            pao_suggestion=inventory.suggest_pao_days(pkg.medicine),
        )


@router.get("/packages/{package_id}/edit")
async def package_edit_page(request: Request, package_id: int):
    with get_database(request).session() as db:
        p = prefs.load(db)
        pkg = inventory.get_package(db, package_id)
        precision = pkg.expiry_precision if pkg.expiry_date else "month"
        v = {
            "location_id": pkg.location_id, "person_id": pkg.person_id,
            "quantity_total": pkg.quantity_total, "quantity_remaining": pkg.quantity_remaining, "unit": pkg.unit,
            "expiry_precision": precision,
            "expiry_month": expiry_input_value(pkg.expiry_date, "month"),
            "expiry_day": expiry_input_value(pkg.expiry_date, "day") if pkg.expiry_date else "",
            "batch_number": pkg.batch_number, "opened_on": pkg.opened_on.isoformat() if pkg.opened_on else "",
            "pao_days": pkg.pao_days or "", "mfg_date": pkg.mfg_date.isoformat() if pkg.mfg_date else "",
            "price": pkg.price, "notes": pkg.notes,
        }
        return render(request, "package_edit.html", nav="inventory", prefs=p, pkg=pkg, v=v,
                      **_form_context(db, request))


@router.post("/packages/{package_id}/edit")
async def package_edit_submit(request: Request, package_id: int):
    form = await request.form()
    expiry, precision = _expiry_from_form(form)
    data = {
        "location_id": _int(form.get("location_id")),
        "person_id": _int(form.get("person_id")),
        "quantity_total": parse_float(form.get("quantity_total")),
        "quantity_remaining": parse_float(form.get("quantity_remaining")),
        "unit": form.get("unit", ""),
        "expiry": expiry or "",
        "expiry_precision": precision,
        "batch_number": form.get("batch_number", ""),
        "opened_on": form.get("opened_on") or None,
        "pao_days": _int(form.get("pao_days")),
        "mfg_date": form.get("mfg_date") or None,
        "price": parse_float(form.get("price")),
        "notes": form.get("notes", ""),
    }
    with get_database(request).session() as db:
        p = prefs.load(db)
        pkg = inventory.get_package(db, package_id)
        try:
            inventory.update_package(db, pkg, PackageUpdate.model_validate(data), p, actor=actor_name(request))
        except (ValidationError, inventory.Invalid) as exc:
            db.rollback()
            message = _friendly(exc) if isinstance(exc, ValidationError) else str(exc)
            return render(request, "package_edit.html", status_code=400, nav="inventory", prefs=p,
                          pkg=inventory.get_package(db, package_id), v=dict(form), error=message,
                          **_form_context(db, request))
    return redirect(f"/packages/{package_id}", "Changes saved.")


@router.post("/packages/{package_id}/use")
async def package_use(request: Request, package_id: int):
    form = await request.form()
    amount = parse_float(form.get("amount")) or 1.0
    with get_database(request).session() as db:
        pkg = inventory.get_package(db, package_id)
        try:
            inventory.consume(db, pkg, amount, actor=actor_name(request))
        except inventory.Invalid as exc:
            db.rollback()
            return redirect(f"/packages/{package_id}", str(exc), "error")
        msg = f"Logged {amount:g} {pkg.unit}".strip() + "."
        if pkg.status == "used_up":
            msg += " That was the last one — marked as used up."
    return redirect(safe_next(form.get("next"), f"/packages/{package_id}"), msg)


@router.post("/packages/{package_id}/status")
async def package_status(request: Request, package_id: int):
    form = await request.form()
    status = form.get("status", "")
    reason = (form.get("reason_other") or "").strip() if form.get("reason") == "Other" else form.get("reason", "")
    with get_database(request).session() as db:
        pkg = inventory.get_package(db, package_id)
        inventory.set_status(db, pkg, status, reason or "", actor=actor_name(request))
        name = pkg.medicine.name
    messages = {"discarded": f"{name} marked as discarded.", "used_up": f"{name} marked as used up.",
                "active": f"{name} is back in the cabinet."}
    return redirect(safe_next(form.get("next"), f"/packages/{package_id}"), messages.get(status, "Updated."))


@router.post("/packages/{package_id}/open")
async def package_open(request: Request, package_id: int):
    form = await request.form()
    opened_on = form.get("opened_on") or None
    with get_database(request).session() as db:
        pkg = inventory.get_package(db, package_id)
        try:
            from datetime import date as _date

            when = _date.fromisoformat(opened_on) if opened_on else None
        except ValueError:
            return redirect(f"/packages/{package_id}", "That opening date isn't valid.", "error")
        inventory.mark_opened(db, pkg, when, _int(form.get("pao_days")), actor=actor_name(request))
        msg = f"Marked as opened{' — use within ' + str(pkg.pao_days) + ' days' if pkg.pao_days else ''}."
    return redirect(f"/packages/{package_id}", msg)


@router.post("/packages/{package_id}/move")
async def package_move(request: Request, package_id: int):
    form = await request.form()
    with get_database(request).session() as db:
        p = prefs.load(db)
        pkg = inventory.get_package(db, package_id)
        inventory.update_package(db, pkg, PackageUpdate(location_id=_int(form.get("location_id"))), p,
                                 actor=actor_name(request))
    return redirect(f"/packages/{package_id}", "Moved.")


@router.post("/packages/{package_id}/delete")
async def package_delete(request: Request, package_id: int):
    settings = get_settings(request)
    with get_database(request).session() as db:
        pkg = inventory.get_package(db, package_id)
        medicine_id, name = pkg.medicine_id, pkg.medicine.name
        inventory.delete_package(db, pkg, settings.photos_dir)
    return redirect(f"/medicines/{medicine_id}", f"Deleted a package of {name}.")


# ------------------------------------------------------------------ insights & report


@router.get("/insights")
async def insights_page(request: Request):
    with get_database(request).session() as db:
        p = prefs.load(db)
        data = insights.compute(db, date.today(), p)
        return render(request, "insights.html", nav="insights", prefs=p, d=data)


@router.get("/report")
async def report_page(request: Request, include: str = "active"):
    today = date.today()
    with get_database(request).session() as db:
        p = prefs.load(db)
        rows = inventory.query_packages(db, inventory.InventoryQuery(state="all" if include == "all" else "active",
                                                                     sort="location"), today, p)
        by_location: dict[str, list] = {}
        for r in rows:
            by_location.setdefault(r.pkg.location.label if r.pkg.location else "No location", []).append(r)
        return render(request, "report.html", prefs=p, by_location=by_location, rows=rows,
                      summary=inventory.summary(db, today, p))


# ------------------------------------------------------------------ settings


@router.get("/settings")
async def settings_page(request: Request):
    settings = get_settings(request)
    with get_database(request).session() as db:
        p = prefs.load(db)
        loc_counts = inventory.active_counts(db, Package.location_id)
        person_counts = inventory.active_counts(db, Package.person_id)
        return render(
            request,
            "settings.html",
            nav="settings",
            prefs=p,
            locations=[(loc, loc_counts.get(loc.id, 0)) for loc in inventory.list_locations(db)],
            people=[(person, person_counts.get(person.id, 0)) for person in inventory.list_people(db)],
            channels=notify.configured_channels(settings),
            engine=scanning.engine_status(settings),
            backups=backup.list_backups(settings)[:8],
            weekdays=prefs.WEEKDAYS,
            actor_id=actor_id(request),
            last_digest=prefs.get_value(db, "last_digest_at"),
            settings=settings,
            calendar_url=f"{_base(request)}/cal/{calendar.get_token(db)}.ics",
            reference_counts=reference.counts(db),
        )


@router.post("/settings/prefs")
async def settings_prefs(request: Request):
    form = await request.form()
    with get_database(request).session() as db:
        prefs.save(db, {k: form.get(k) for k in prefs.DEFAULTS if k in form})
    return redirect("/settings#household", "Settings saved.")


@router.post("/settings/locations")
async def location_create(request: Request):
    form = await request.form()
    try:
        data = LocationIn(name=form.get("name", ""), icon=form.get("icon", ""), notes=form.get("notes", ""))
    except ValidationError:
        return redirect("/settings#locations", "Give the location a name.", "error")
    with get_database(request).session() as db:
        try:
            inventory.create_location(db, data)
        except inventory.Invalid as exc:
            db.rollback()
            return redirect("/settings#locations", str(exc), "error")
    return redirect("/settings#locations", f"Added {data.name}.")


@router.post("/settings/locations/{location_id}")
async def location_update(request: Request, location_id: int):
    form = await request.form()
    try:
        data = LocationIn(name=form.get("name", ""), icon=form.get("icon", ""), notes=form.get("notes", ""))
    except ValidationError:
        return redirect("/settings#locations", "Give the location a name.", "error")
    with get_database(request).session() as db:
        try:
            inventory.update_location(db, inventory.get_location(db, location_id), data)
        except inventory.Invalid as exc:
            db.rollback()
            return redirect("/settings#locations", str(exc), "error")
    return redirect("/settings#locations", "Location updated.")


@router.post("/settings/locations/{location_id}/delete")
async def location_delete(request: Request, location_id: int):
    form = await request.form()
    with get_database(request).session() as db:
        loc = inventory.get_location(db, location_id)
        name = loc.name
        inventory.delete_location(db, loc, _int(form.get("move_to")))
    return redirect("/settings#locations", f"Removed {name}.")


@router.post("/settings/people")
async def person_create(request: Request):
    form = await request.form()
    try:
        data = PersonIn(name=form.get("name", ""), kind=form.get("kind") or "adult",
                        color=form.get("color") or "#0f766e", notes=form.get("notes", ""))
    except ValidationError:
        return redirect("/settings#people", "Give the person a name.", "error")
    with get_database(request).session() as db:
        try:
            inventory.create_person(db, data)
        except inventory.Invalid as exc:
            db.rollback()
            return redirect("/settings#people", str(exc), "error")
    return redirect("/settings#people", f"Added {data.name}.")


@router.post("/settings/people/{person_id}")
async def person_update(request: Request, person_id: int):
    form = await request.form()
    try:
        data = PersonIn(name=form.get("name", ""), kind=form.get("kind") or "adult",
                        color=form.get("color") or "#0f766e", notes=form.get("notes", ""))
    except ValidationError:
        return redirect("/settings#people", "Give the person a name.", "error")
    with get_database(request).session() as db:
        try:
            inventory.update_person(db, inventory.get_person(db, person_id), data)
        except inventory.Invalid as exc:
            db.rollback()
            return redirect("/settings#people", str(exc), "error")
    return redirect("/settings#people", "Profile updated.")


@router.post("/settings/people/{person_id}/delete")
async def person_delete(request: Request, person_id: int):
    with get_database(request).session() as db:
        person = inventory.get_person(db, person_id)
        name = person.name
        inventory.delete_person(db, person)
    return redirect("/settings#people", f"Removed {name}. Their medicines are now shared.")


@router.post("/settings/device")
async def settings_device(request: Request):
    form = await request.form()
    person_id = _int(form.get("person_id"))
    response = redirect("/settings#device", "This device is now shared." if not person_id else "Saved.")
    if person_id:
        with get_database(request).session() as db:
            person = inventory.get_person(db, person_id)
            response = redirect("/settings#device", f"Hi {person.name}! Changes from this device are logged as you.")
            response.set_cookie(ACTOR_COOKIE, f"{person.id}|{quote(person.name)}", max_age=5 * 365 * 24 * 3600,
                                httponly=True, samesite="lax")
    else:
        response.delete_cookie(ACTOR_COOKIE)
    return response


@router.post("/settings/calendar-reset")
async def settings_calendar_reset(request: Request):
    with get_database(request).session() as db:
        calendar.reset_token(db)
    return redirect("/settings#calendar", "New calendar link created. Re-subscribe on each phone; the old link stopped working.")


@router.post("/settings/notify-test")
async def settings_notify_test(request: Request):
    settings = get_settings(request)
    with get_database(request).session() as db:
        p = prefs.load(db)
    if not notify.configured_channels(settings):
        return redirect("/settings#notifications", "No channels configured yet — see the setup notes below.", "error")
    results = await run_in_threadpool(
        notify.send_all, settings, f"MedPi · {p.household_name}: test",
        "Notifications from your medicine cabinet are working. 💊", {"test": True},
    )
    ok = all(r == "ok" for r in results.values())
    summary = ", ".join(f"{k}: {v}" for k, v in results.items())
    return redirect("/settings#notifications", f"Test sent — {summary}", "ok" if ok else "error")


@router.post("/settings/digest-now")
async def settings_digest_now(request: Request):
    settings = get_settings(request)
    result = await run_in_threadpool(alerts.run_digest, get_database(request), settings, True)
    if result.get("sent"):
        return redirect("/settings#notifications", "Digest sent.")
    return redirect("/settings#notifications", result.get("reason", "Nothing sent."), "info")


@router.post("/settings/backup")
async def settings_backup(request: Request):
    settings = get_settings(request)
    path = await run_in_threadpool(backup.create_backup, settings, True, "full")
    return redirect("/settings#data", f"Backup created: {path.name}. Download it below.")


@router.get("/export/backups/{name}")
async def download_backup(request: Request, name: str):
    path = backup.backup_path(get_settings(request), name)
    if path is None:
        raise inventory.NotFound("Backup not found")
    return FileResponse(path, filename=path.name, media_type="application/zip")


@router.get("/export/training-data.zip")
async def download_training_data(request: Request):
    settings = get_settings(request)

    def build():
        with get_database(request).session() as db:
            return backup.training_data_zip(db, settings)

    path = await run_in_threadpool(build)
    return FileResponse(path, filename=path.name, media_type="application/zip")


# ------------------------------------------------------------------ calendar, sticker, health


def _base(request: Request) -> str:
    return str(request.base_url).rstrip("/")


@router.get("/cal/{token}.ics")
async def calendar_feed(request: Request, token: str):
    import hmac

    with get_database(request).session() as db:
        if not hmac.compare_digest(token.encode(), calendar.get_token(db).encode()):
            raise inventory.NotFound("Unknown calendar")
        body = calendar.build_ics(db, date.today(), _base(request))
    return Response(body, media_type="text/calendar; charset=utf-8",
                    headers={"Content-Disposition": 'inline; filename="medicines.ics"', "Cache-Control": "no-store"})


@router.get("/calendar-qr")
async def calendar_qr(request: Request):
    with get_database(request).session() as db:
        url = f"{_base(request)}/cal/{calendar.get_token(db)}.ics"
    svg = qr_svg(url.replace("http://", "webcal://", 1).replace("https://", "webcal://", 1))
    if svg is None:
        raise inventory.NotFound("QR codes need zxing-cpp")
    return Response(str(svg), media_type="image/svg+xml")


@router.get("/sticker")
async def sticker(request: Request):
    """A printable QR sticker for the cabinet door."""
    url = _base(request) + "/"
    return render(request, "sticker.html", url=url, qr=qr_svg(url))


@router.get("/healthz")
async def healthz():
    return {"status": "ok"}


# ------------------------------------------------------------------ login & misc


@router.get("/login")
async def login_page(request: Request, next: str = "/"):
    settings = get_settings(request)
    if not settings.access_code:
        return RedirectResponse("/", status_code=303)
    return render(request, "login.html", next=safe_next(next), error=None)


@router.post("/login")
async def login_submit(request: Request):
    settings = get_settings(request)
    form = await request.form()
    target = safe_next(form.get("next"))
    client = request.client.host if request.client else "unknown"
    wait = auth.throttle.wait_seconds(client)
    if wait:
        return render(request, "login.html", status_code=429, next=target,
                      error=f"Too many attempts. Try again in {wait} seconds.")
    if not auth.code_matches(settings, form.get("code", "")):
        auth.throttle.failed(client)
        return render(request, "login.html", status_code=401, next=target, error="That code isn't right.")
    auth.throttle.succeeded(client)
    response = RedirectResponse(target, status_code=303)
    response.set_cookie(auth.COOKIE_NAME, auth.make_token(settings), max_age=auth.MAX_AGE, httponly=True,
                        samesite="lax")
    return response


@router.post("/logout")
async def logout(request: Request):
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(auth.COOKIE_NAME)
    return response


@router.get("/manifest.webmanifest")
async def manifest(request: Request):
    with get_database(request).session() as db:
        p = prefs.load(db)
    return JSONResponse(
        {
            "name": f"MedPi · {p.household_name}",
            "short_name": "MedPi",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#f4f6f8",
            "theme_color": "#0f766e",
            "icons": [
                {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
                {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
            ],
        },
        media_type="application/manifest+json",
    )


@router.get("/favicon.ico")
async def favicon():
    return RedirectResponse("/static/icons/icon-192.png", status_code=301)
