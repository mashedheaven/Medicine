"""SQLAlchemy ORM models. The schema itself is defined by the SQL migrations."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from sqlalchemy import Column, ForeignKey, Table
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base
from .utils import format_expiry, format_qty, humanize_days, utcnow

medicine_tags = Table(
    "medicine_tags",
    Base.metadata,
    Column("medicine_id", ForeignKey("medicines.id", ondelete="CASCADE"), primary_key=True),
    Column("tag_id", ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True),
)

PACKAGE_STATUSES = ("active", "used_up", "discarded")
FORMS = (
    "tablet", "capsule", "syrup", "suspension", "solution", "drops", "eye drops", "ear drops",
    "nasal spray", "spray", "inhaler", "cream", "ointment", "gel", "lotion", "powder",
    "sachet", "granules", "lozenge", "patch", "suppository", "injection", "bandage", "device", "other",
)
UNITS = ("tablets", "capsules", "ml", "g", "doses", "sachets", "pieces", "drops", "patches")
EXPIRY_SOURCES = {
    "gs1": "from the 2D barcode",
    "ocr": "read from photo, confirmed",
    "vlm": "read by the Mac model, confirmed",
    "manual": "entered by hand",
    "computed": "manufacturing date + shelf life",
    "assumed": "assumed (household rule)",
    "unknown": "no date on the pack",
}


class Location(Base):
    __tablename__ = "locations"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    icon: Mapped[str] = mapped_column(default="")
    notes: Mapped[str] = mapped_column(default="")
    sort_order: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    @property
    def label(self) -> str:
        return f"{self.icon} {self.name}".strip()


class Person(Base):
    __tablename__ = "people"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    kind: Mapped[str] = mapped_column(default="adult")
    color: Mapped[str] = mapped_column(default="#0f766e")
    notes: Mapped[str] = mapped_column(default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    @property
    def initials(self) -> str:
        parts = self.name.split()
        if not parts:
            return "?"
        if len(parts) == 1:
            return parts[0][:2].upper()
        return (parts[0][0] + parts[-1][0]).upper()

    @property
    def icon(self) -> str:
        return {"child": "🧒", "pet": "🐾"}.get(self.kind, "🧑")


class Tag(Base):
    __tablename__ = "tags"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]


class Medicine(Base):
    __tablename__ = "medicines"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    active_ingredient: Mapped[str] = mapped_column(default="")
    brand: Mapped[str] = mapped_column(default="")
    form: Mapped[str] = mapped_column(default="")
    strength: Mapped[str] = mapped_column(default="")
    low_stock_threshold: Mapped[float | None] = mapped_column(default=None)
    default_pao_days: Mapped[int | None] = mapped_column(default=None)
    storage: Mapped[str] = mapped_column(default="")  # '' | room | fridge
    notes: Mapped[str] = mapped_column(default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    tags: Mapped[list[Tag]] = relationship(secondary=medicine_tags, lazy="selectin", order_by=Tag.name)
    packages: Mapped[list["Package"]] = relationship(
        back_populates="medicine",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="Package.id",
    )
    barcodes: Mapped[list["Barcode"]] = relationship(
        back_populates="medicine", cascade="all, delete-orphan", passive_deletes=True
    )

    @property
    def tag_names(self) -> list[str]:
        return [t.name for t in self.tags]

    @property
    def subtitle(self) -> str:
        bits = [self.strength, self.form]
        if self.active_ingredient and self.active_ingredient.casefold() not in self.name.casefold():
            bits.append(self.active_ingredient)
        return " · ".join(b for b in bits if b)


class Package(Base):
    __tablename__ = "packages"

    id: Mapped[int] = mapped_column(primary_key=True)
    medicine_id: Mapped[int] = mapped_column(ForeignKey("medicines.id", ondelete="CASCADE"))
    location_id: Mapped[int | None] = mapped_column(ForeignKey("locations.id", ondelete="SET NULL"))
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id", ondelete="SET NULL"))
    quantity_total: Mapped[float | None] = mapped_column(default=None)
    quantity_remaining: Mapped[float | None] = mapped_column(default=None)
    unit: Mapped[str] = mapped_column(default="")
    expiry_date: Mapped[date | None] = mapped_column(default=None)
    expiry_precision: Mapped[str] = mapped_column(default="day")
    expiry_source: Mapped[str] = mapped_column(default="manual")
    mfg_date: Mapped[date | None] = mapped_column(default=None)
    batch_number: Mapped[str] = mapped_column(default="")
    opened_on: Mapped[date | None] = mapped_column(default=None)
    pao_days: Mapped[int | None] = mapped_column(default=None)
    price: Mapped[float | None] = mapped_column(default=None)
    status: Mapped[str] = mapped_column(default="active")
    status_reason: Mapped[str] = mapped_column(default="")
    status_changed_at: Mapped[datetime | None] = mapped_column(default=None)
    notes: Mapped[str] = mapped_column(default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    medicine: Mapped[Medicine] = relationship(back_populates="packages", lazy="joined")
    location: Mapped[Location | None] = relationship(lazy="joined")
    person: Mapped[Person | None] = relationship(lazy="joined")
    photos: Mapped[list["Photo"]] = relationship(back_populates="package", order_by="Photo.id")

    # --- computed helpers (pure functions of the row) ---
    @property
    def pao_expiry(self) -> date | None:
        """Last day of use once opened (opened_on + period-after-opening)."""
        if self.opened_on is None or not self.pao_days:
            return None
        return self.opened_on + timedelta(days=self.pao_days)

    @property
    def effective_expiry(self) -> date | None:
        """min(printed expiry, opened + PAO): the date that actually matters."""
        dates = [d for d in (self.expiry_date, self.pao_expiry) if d is not None]
        return min(dates) if dates else None

    @property
    def pao_governs(self) -> bool:
        pao = self.pao_expiry
        return pao is not None and (self.expiry_date is None or pao < self.expiry_date)

    def days_left(self, today: date) -> int | None:
        effective = self.effective_expiry
        if effective is None:
            return None
        return (effective - today).days

    def expiry_state(self, today: date, warn_days: int) -> str:
        """expired | expiring | ok | unknown (ignores used-up/discarded status)."""
        days = self.days_left(today)
        if days is None:
            return "unknown"
        if days < 0:
            return "expired"
        if days <= warn_days:
            return "expiring"
        return "ok"

    def state(self, today: date, warn_days: int) -> str:
        if self.status != "active":
            return self.status
        return self.expiry_state(today, warn_days)

    def expiry_phrase(self, today: date) -> str:
        days = self.days_left(today)
        if days is None:
            return "No expiry date"
        if self.pao_governs:
            if days < 0:
                return f"Use-by after opening passed {humanize_days(days)}"
            return f"Use within {humanize_days(days).removeprefix('in ')} (opened)" if days else "Last day after opening"
        if days < 0:
            return f"Expired {humanize_days(days)}"
        if days == 0:
            return "Expires today"
        return f"Expires {humanize_days(days)}"

    @property
    def expiry_label(self) -> str:
        return format_expiry(self.expiry_date, self.expiry_precision)

    @property
    def effective_label(self) -> str:
        """Label of the date that matters (the PAO date when it comes first)."""
        if self.pao_governs:
            return format_expiry(self.pao_expiry, "day")
        return self.expiry_label

    @property
    def source_label(self) -> str:
        return EXPIRY_SOURCES.get(self.expiry_source, "")

    @property
    def quantity_label(self) -> str:
        unit = f" {self.unit}" if self.unit else ""
        if self.quantity_remaining is not None and self.quantity_total:
            return f"{format_qty(self.quantity_remaining)} / {format_qty(self.quantity_total)}{unit}"
        if self.quantity_remaining is not None:
            return f"{format_qty(self.quantity_remaining)}{unit}"
        if self.quantity_total:
            return f"{format_qty(self.quantity_total)}{unit}"
        return ""

    @property
    def fraction_left(self) -> float | None:
        if self.quantity_total and self.quantity_remaining is not None:
            return max(0.0, min(1.0, self.quantity_remaining / self.quantity_total))
        return None


class Barcode(Base):
    __tablename__ = "barcodes"

    code: Mapped[str] = mapped_column(primary_key=True)
    medicine_id: Mapped[int] = mapped_column(ForeignKey("medicines.id", ondelete="CASCADE"))
    pack_quantity: Mapped[float | None] = mapped_column(default=None)
    unit: Mapped[str] = mapped_column(default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(default=utcnow)

    medicine: Mapped[Medicine] = relationship(back_populates="barcodes")


class Photo(Base):
    __tablename__ = "photos"

    id: Mapped[int] = mapped_column(primary_key=True)
    package_id: Mapped[int | None] = mapped_column(ForeignKey("packages.id", ondelete="SET NULL"))
    kind: Mapped[str] = mapped_column(default="other")
    filename: Mapped[str]
    thumb: Mapped[str] = mapped_column(default="")
    width: Mapped[int | None] = mapped_column(default=None)
    height: Mapped[int | None] = mapped_column(default=None)
    size_bytes: Mapped[int | None] = mapped_column(default=None)
    sha256: Mapped[str] = mapped_column(default="")
    redacted: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    package: Mapped[Package | None] = relationship(back_populates="photos")
    scans: Mapped[list["Scan"]] = relationship(
        back_populates="photo", cascade="all, delete-orphan", passive_deletes=True
    )


class Scan(Base):
    __tablename__ = "scans"

    id: Mapped[int] = mapped_column(primary_key=True)
    photo_id: Mapped[int] = mapped_column(ForeignKey("photos.id", ondelete="CASCADE"))
    engine: Mapped[str] = mapped_column(default="")
    duration_ms: Mapped[int] = mapped_column(default=0)
    raw_text: Mapped[str] = mapped_column(default="")
    result_json: Mapped[str] = mapped_column(default="{}")
    expiry_guess: Mapped[date | None] = mapped_column(default=None)
    expiry_precision: Mapped[str] = mapped_column(default="")
    expiry_confidence: Mapped[float | None] = mapped_column(default=None)
    name_guess: Mapped[str] = mapped_column(default="")
    name_confidence: Mapped[float | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    photo: Mapped[Photo] = relationship(back_populates="scans")

    @property
    def result(self) -> dict:
        try:
            return json.loads(self.result_json or "{}")
        except ValueError:
            return {}


class OcrFeedback(Base):
    __tablename__ = "ocr_feedback"

    id: Mapped[int] = mapped_column(primary_key=True)
    scan_id: Mapped[int | None] = mapped_column(ForeignKey("scans.id", ondelete="SET NULL"))
    package_id: Mapped[int | None] = mapped_column(ForeignKey("packages.id", ondelete="SET NULL"))
    field: Mapped[str]
    predicted: Mapped[str] = mapped_column(default="")
    confidence: Mapped[float | None] = mapped_column(default=None)
    final: Mapped[str] = mapped_column(default="")
    accepted: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    package_id: Mapped[int | None] = mapped_column(ForeignKey("packages.id", ondelete="CASCADE"))
    medicine_id: Mapped[int | None] = mapped_column(ForeignKey("medicines.id", ondelete="CASCADE"))
    kind: Mapped[str]
    detail: Mapped[str] = mapped_column(default="")
    data: Mapped[str] = mapped_column(default="{}")
    actor: Mapped[str] = mapped_column(default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    package: Mapped[Package | None] = relationship(lazy="joined")
    medicine: Mapped[Medicine | None] = relationship(lazy="joined")

    @property
    def payload(self) -> dict:
        try:
            return json.loads(self.data or "{}")
        except ValueError:
            return {}


class Alert(Base):
    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str]
    key: Mapped[str]
    package_id: Mapped[int | None] = mapped_column(ForeignKey("packages.id", ondelete="CASCADE"))
    medicine_id: Mapped[int | None] = mapped_column(ForeignKey("medicines.id", ondelete="CASCADE"))
    message: Mapped[str] = mapped_column(default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    notified_at: Mapped[datetime | None] = mapped_column(default=None)
    dismissed_at: Mapped[datetime | None] = mapped_column(default=None)
    resolved_at: Mapped[datetime | None] = mapped_column(default=None)

    package: Mapped[Package | None] = relationship(lazy="joined")
    medicine: Mapped[Medicine | None] = relationship(lazy="joined")


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str]


class ReferenceProduct(Base):
    __tablename__ = "reference_products"

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(default="")
    licence_no: Mapped[str] = mapped_column(default="")
    name: Mapped[str]
    name_key: Mapped[str] = mapped_column(default="")
    active_ingredients: Mapped[str] = mapped_column(default="")
    strength: Mapped[str] = mapped_column(default="")
    dosage_form: Mapped[str] = mapped_column(default="")
    manufacturer: Mapped[str] = mapped_column(default="")
    country: Mapped[str] = mapped_column(default="")
    atc_code: Mapped[str] = mapped_column(default="")
