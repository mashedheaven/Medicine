import io
from datetime import date

import pytest
from PIL import Image

from medpi.ocr import barcodes as bc
from medpi.ocr.drugs import find_generics, suggested_tags
from medpi.ocr.engines import OcrEngine, available_engines, get_engine, respace
from medpi.ocr.fields import _batch, extract_fields
from medpi.ocr.pipeline import analyze
from medpi.ocr.types import TextLine

from .conftest import label_image

TODAY = date(2026, 12, 7)


def lines(*items):
    """(text, box-height) pairs laid out top to bottom."""
    out, y = [], 0
    for text, h in items:
        out.append(TextLine(text, 0.98, (50, y, 50 + 0.6 * h * len(text), y + h)))
        y += h + 10
    return out


def test_fields_from_a_typical_box():
    f = extract_fields(lines(
        ("Medicore Pharma", 50),
        ("FEBRINIL 650", 120),
        ("Paracetamol Tablets IP 650 mg", 55),
        ("15 Tablets", 48),
        ("Mfd. by: Medicore Pharma Ltd, Plot 7, Baddi", 30),
    ))
    assert f.name.value == "Febrinil 650"
    assert f.active_ingredient.value == "Paracetamol"
    assert f.strength.value == "650 mg"
    assert f.form.value == "tablet"
    assert f.quantity.value == 15 and f.quantity.extra["unit"] == "tablets"
    assert f.brand.value == "Medicore Pharma Ltd"
    assert "fever" in f.tags


def test_known_medicine_match_wins():
    f = extract_fields(lines(("DOLO 650", 100), ("Paracetamol 650 mg", 40)),
                       known_medicines=[{"id": 7, "name": "Dolo 650"}])
    assert f.name.value == "Dolo 650" and f.matched_medicine_id == 7


def test_liquid_pack_size_and_compound_strength():
    f = extract_fields(lines(("Kofex Syrup", 90), ("Each 5 ml contains Dextromethorphan 10 mg", 30), ("100 ml", 40)))
    assert f.form.value == "syrup"
    assert f.quantity.value == 100 and f.quantity.extra["unit"] == "ml"
    assert f.active_ingredient.value == "Dextromethorphan"


@pytest.mark.parametrize("text, expected", [
    ("Amoxicillin 250 mg/5 ml", "250 mg/5 ml"),
    ("Hydrocortisone 1% w/w", "1% w/w"),
    ("Vitamin D3 1000 IU", "1000 IU"),
])
def test_strength_formats(text, expected):
    assert extract_fields(lines((text, 40))).strength.value == expected


@pytest.mark.parametrize("texts, expected", [
    (["B.No. MFG.DT. EXP.DT.", "MP24117 03/2025 02/2028"], "MP24117"),
    (["LOT 4471A EXP 2027 MAR"], "4471A"),
    (["Batch No: B2301X Mfg 01/2025"], "B2301X"),
    (["EXP 03/2027"], None),
])
def test_batch_numbers(texts, expected):
    got = _batch(texts)
    assert (got.value if got else None) == expected


def test_generic_dictionary_and_fuzzy_ocr_errors():
    names = [g.name for g in find_generics(["IBUPROFFN 400 MG", "with Levocetirizine"])]
    assert names == ["Ibuprofen", "Levocetirizine"]  # fuzzy match; no false 'Cetirizine'
    assert suggested_tags("Oral rehydration salts") == ["dehydration", "diarrhea"]


def test_respace_restores_dropped_spaces():
    assert respace("FEBRINIL650") == "FEBRINIL 650"
    assert respace("Mfd.by:MedicorePharmaLtd,Plot7") == "Mfd.by: Medicore Pharma Ltd, Plot7"
    assert respace("MP24117") == "MP24117"
    assert respace("100mL") == "100mL"


# ------------------------------------------------------------------ GS1 / barcodes


def test_gtin_check_digit():
    assert bc.gtin_check_digit_ok("4006381333931")
    assert not bc.gtin_check_digit_ok("4006381333932")
    assert bc.normalize_gtin("4006381333931") == "04006381333931"


@pytest.mark.parametrize("text", [
    "(01)05012345678900(17)270331(10)AB12C(21)SER123",
    "]d20105012345678900172703311" + "0AB12C\x1d21SER123",
])
def test_gs1_hri_and_raw(text):
    hit = bc.interpret("Data Matrix", text)
    assert hit.gtin == "05012345678900"
    assert hit.expiry == date(2027, 3, 31) and hit.expiry_precision == "day"
    assert hit.batch == "AB12C" and hit.serial == "SER123"


def test_gs1_day_zero_means_end_of_month():
    assert bc.gs1_date("270200") == (date(2027, 2, 28), "month")


def test_iso15434_ppn_code():
    hit = bc.interpret("Data Matrix", "[)>\x1e06\x1d9N110375286414\x1d1TBATCH1\x1dD280630\x1dS12345\x1e\x04")
    assert hit.expiry == date(2028, 6, 30) and hit.batch == "BATCH1"


@pytest.mark.skipif(not bc.HAVE_ZXING, reason="zxing-cpp not installed")
def test_decode_datamatrix_image_end_to_end():
    import numpy as np
    import zxingcpp

    code = zxingcpp.create_barcode("(01)05012345678900(17)280229(10)LOT77", zxingcpp.BarcodeFormat.DataMatrix)
    symbol = Image.fromarray(np.array(zxingcpp.write_barcode_to_image(code, scale=6))).convert("RGB")
    canvas = Image.new("RGB", (700, 500), "white")
    canvas.paste(symbol, (200, 120))
    analysis = analyze(canvas, OcrEngine(), today=TODAY)
    assert analysis.suggestions["expiry"].value == "2028-02-29"
    assert analysis.suggestions["expiry"].source == "barcode"
    assert analysis.suggestions["batch"].value == "LOT77"
    assert analysis.barcode_code == "05012345678900"


def test_known_barcode_prefills_product():
    hit_text = "(01)05012345678900(17)280229"
    lookup = {"05012345678900": {"medicine_id": 3, "name": "Dolo 650", "strength": "650 mg", "quantity": 15,
                                 "unit": "tablets"}}
    hits = [bc.interpret("Data Matrix", hit_text)]
    original = bc.decode
    bc.decode = lambda image: hits
    try:
        analysis = analyze(Image.new("RGB", (10, 10)), OcrEngine(), today=TODAY, barcode_lookup=lookup.get)
    finally:
        bc.decode = original
    assert analysis.matched_medicine_id == 3
    assert analysis.suggestions["name"].value == "Dolo 650"
    assert analysis.suggestions["quantity"].value == 15


# ------------------------------------------------------------------ real OCR (skipped without an engine)

ENGINES = [name for name, ok in available_engines().items() if ok]


@pytest.mark.skipif(not ENGINES, reason="no OCR engine installed")
@pytest.mark.parametrize("engine_name", ENGINES)
def test_ocr_reads_synthetic_label(engine_name):
    data = label_image([
        ("NOVAFEN 400", 110),
        ("Ibuprofen Tablets 400 mg", 52),
        ("20 Tablets", 48),
        ("MFG 05/2025   EXP 04/2028", 46),
    ])
    image = Image.open(io.BytesIO(data)).convert("RGB")
    analysis = analyze(image, get_engine(engine_name), today=TODAY)
    s = analysis.suggestions
    assert s["expiry"].value == "2028-04-30"
    assert s["active_ingredient"].value == "Ibuprofen"
    assert s["strength"].value == "400 mg"
    assert "NOVAFEN" in str(s["name"].value).upper()
