"""Pydantic input models shared by the JSON API and the HTML forms."""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class _In(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")


ExpirySource = Literal["gs1", "ocr", "vlm", "manual", "computed", "assumed", "unknown"]


def _split_tags(value):
    if value is None:
        return []
    if isinstance(value, str):
        value = value.split(",")
    return [str(v) for v in value]


class MedicineIn(_In):
    name: str = Field(min_length=1, max_length=120)
    active_ingredient: str = Field(default="", max_length=200)
    brand: str = Field(default="", max_length=120)
    form: str = Field(default="", max_length=40)
    strength: str = Field(default="", max_length=60)
    tags: list[str] = Field(default_factory=list, description="Comma separated or list, e.g. 'fever, pain'")
    low_stock_threshold: float | None = Field(default=None, ge=0)
    default_pao_days: int | None = Field(default=None, ge=1, le=3650, description="Use within N days of opening")
    storage: Literal["", "room", "fridge"] = ""
    notes: str = Field(default="", max_length=2000)

    @field_validator("tags", mode="before")
    @classmethod
    def _tags(cls, v):
        return _split_tags(v)


class MedicineUpdate(_In):
    """Partial update: only fields that are sent are changed."""

    name: str | None = Field(default=None, min_length=1, max_length=120)
    active_ingredient: str | None = Field(default=None, max_length=200)
    brand: str | None = Field(default=None, max_length=120)
    form: str | None = Field(default=None, max_length=40)
    strength: str | None = Field(default=None, max_length=60)
    tags: list[str] | None = None
    low_stock_threshold: float | None = Field(default=None, ge=0)
    default_pao_days: int | None = Field(default=None, ge=1, le=3650)
    storage: Literal["", "room", "fridge"] | None = None
    notes: str | None = Field(default=None, max_length=2000)

    @field_validator("tags", mode="before")
    @classmethod
    def _tags(cls, v):
        return None if v is None else _split_tags(v)


class PackageIn(_In):
    location_id: int | None = None
    person_id: int | None = None
    quantity_total: float | None = Field(default=None, ge=0)
    quantity_remaining: float | None = Field(default=None, ge=0)
    unit: str = Field(default="", max_length=20)
    expiry: str | None = Field(
        default=None,
        description="Flexible expiry text: '2027-03', '03/2027', '2027-03-31', 'Mar 2027'. "
        "Month-only expiries mean the end of that month.",
    )
    expiry_date: date | None = None
    expiry_precision: Literal["day", "month"] = "day"
    expiry_source: ExpirySource = Field(default="manual", description="Where the expiry came from")
    mfg_date: date | None = None
    batch_number: str = Field(default="", max_length=40)
    opened_on: date | None = None
    pao_days: int | None = Field(default=None, ge=1, le=3650, description="Use within N days of opening")
    price: float | None = Field(default=None, ge=0)
    notes: str = Field(default="", max_length=2000)


class ItemCreate(PackageIn):
    """Add a package, either of an existing medicine or of a new one."""

    medicine_id: int | None = None
    medicine: MedicineIn | None = None
    barcode: str = Field(default="", max_length=64)
    photo_ids: list[int] = Field(default_factory=list)
    scan_ids: list[int] = Field(default_factory=list)

    @model_validator(mode="after")
    def _need_medicine(self):
        if self.medicine_id is None and self.medicine is None:
            raise ValueError("Give either medicine_id or medicine")
        return self


class PackageUpdate(_In):
    """Partial update: only fields that are sent are changed (send null to clear)."""

    location_id: int | None = None
    person_id: int | None = None
    quantity_total: float | None = Field(default=None, ge=0)
    quantity_remaining: float | None = Field(default=None, ge=0)
    unit: str | None = Field(default=None, max_length=20)
    expiry: str | None = None
    expiry_date: date | None = None
    expiry_precision: Literal["day", "month"] | None = None
    expiry_source: ExpirySource | None = None
    mfg_date: date | None = None
    batch_number: str | None = Field(default=None, max_length=40)
    opened_on: date | None = None
    pao_days: int | None = Field(default=None, ge=1, le=3650)
    price: float | None = Field(default=None, ge=0)
    notes: str | None = Field(default=None, max_length=2000)


class OpenIn(_In):
    opened_on: date | None = None
    pao_days: int | None = Field(default=None, ge=1, le=3650)


class RegionIn(_In):
    box: list[float] = Field(min_length=4, max_length=4, description="x0, y0, x1, y1 as fractions (0..1) of the photo")

    @field_validator("box")
    @classmethod
    def _box(cls, v):
        x0, y0, x1, y1 = (max(0.0, min(1.0, float(n))) for n in v)
        if x1 - x0 < 0.02 or y1 - y0 < 0.02:
            raise ValueError("Select a larger area")
        return [x0, y0, x1, y1]


class ConsumeIn(_In):
    amount: float = Field(default=1, gt=0, le=100000)


class StatusIn(_In):
    status: Literal["active", "used_up", "discarded"]
    reason: str = Field(default="", max_length=200)


class LocationIn(_In):
    name: str = Field(min_length=1, max_length=60)
    icon: str = Field(default="", max_length=8)
    notes: str = Field(default="", max_length=500)


class PersonIn(_In):
    name: str = Field(min_length=1, max_length=60)
    kind: Literal["adult", "child", "pet"] = "adult"
    color: str = Field(default="#0f766e", pattern=r"^#[0-9a-fA-F]{6}$")
    notes: str = Field(default="", max_length=1000)
