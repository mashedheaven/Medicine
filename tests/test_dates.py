from datetime import date

import pytest

from medpi.ocr.dates import extract_dates, normalize_line
from medpi.ocr.types import TextLine
from medpi.utils import parse_expiry_input

TODAY = date(2026, 12, 7)


@pytest.mark.parametrize(
    "lines, expected",
    [
        (["EXP 03/2027"], "2027-03"),
        (["Exp.Date: 03/27"], "2027-03"),
        (["MFG 03/2025 EXP 02/2028"], "2028-02"),
        (["MFD. NOV.2024  EXP. OCT.2026  B.NO. DL2401"], "2026-10"),
        (["B.No. MFG.DT. EXP.DT.", "AB1234 03/2025 02/2028"], "2028-02"),
        (["EXP", "02/2028"], "2028-02"),
        (["Use before 31.03.2027"], "2027-03-31"),
        (["Verw. bis: 03.2027"], "2027-03"),
        (["EXP 2027-03"], "2027-03"),
        (["EXP 270331"], "2027-03-31"),
        (["EXPO3/2O27"], "2027-03"),
        (["LOT 4471A EXP 2027 MAR"], "2027-03"),
        (["M.R.P. Rs. 12.50 incl of all taxes", "EXP 05/2028"], "2028-05"),
        (["31 MAR 27"], "2027-03-31"),
        (["13/04/2027"], "2027-04-13"),
        (["Mfg: 01/2025", "06/2027"], "2027-06"),
        (["MFG.DATE 12/2024", "EXP.DATE 11/2026"], "2026-11"),
        (["CAD 08/2028"], "2028-08"),
        (["Exp 3/27 Lot B12"], "2027-03"),
        (["EXP. 2026-11-30"], "2026-11-30"),
        (["BEST BEFORE END 09/2027"], "2027-09"),
        (["MFG 2025 06 EXP 2028 05"], "2028-05"),
        (["Mfg.Date: NOV.2024 Exp.Date: OCT.2026"], "2026-10"),
        (["EXPIRY: JANVIER 2028"], "2028-01"),
        (["Manufactured by: ACME Pharma Ltd", "06/2027"], "2027-06"),
    ],
)
def test_expiry_found(lines, expected):
    result = extract_dates(lines, today=TODAY)
    assert result.best is not None, lines
    assert result.best.iso == expected


@pytest.mark.parametrize(
    "lines",
    [
        ["Each 5 ml contains 250 mg"],
        ["Rs.35.00", "10 x 10 tablets"],
        ["Keep out of reach of children"],
        ["Store below 25°C"],
    ],
)
def test_no_false_positives(lines):
    assert extract_dates(lines, today=TODAY).best is None


def test_manufacturing_date_is_separated():
    result = extract_dates(["MFG 03/2025 EXP 02/2028"], today=TODAY)
    assert result.mfg is not None and result.mfg.iso == "2025-03"
    assert result.best.role == "expiry"


def test_ambiguous_day_month_uses_household_order():
    assert extract_dates(["03/04/2027"], date_order="DMY", today=TODAY).best.iso == "2027-04-03"
    assert extract_dates(["03/04/2027"], date_order="MDY", today=TODAY).best.iso == "2027-03-04"


def test_month_precision_is_end_of_month():
    best = extract_dates(["EXP 02/2028"], today=TODAY).best
    assert best.precision == "month"
    assert best.value == date(2028, 2, 29)  # leap year


def test_latest_date_wins_without_labels():
    best = extract_dates(["03/2025", "02/2028"], today=TODAY).best
    assert best.iso == "2028-02"


def test_implausible_dates_lose():
    # A price that looks like MM.YY (12.50 -> Dec 2050) must not beat a real expiry.
    best = extract_dates(["Rs. 12.50", "EXP 05/2028"], today=TODAY).best
    assert best.iso == "2028-05"


def test_table_header_with_geometry():
    # Separate OCR boxes: labels on one row, values below them (RapidOCR style).
    lines = [
        TextLine("MFG.DT.", 0.99, (100, 100, 220, 130)),
        TextLine("EXP.DT.", 0.99, (300, 100, 420, 130)),
        TextLine("03/2025", 0.99, (100, 150, 220, 180)),
        TextLine("02/2028", 0.99, (300, 150, 420, 180)),
    ]
    result = extract_dates(lines, today=TODAY)
    assert result.best.iso == "2028-02"
    assert result.mfg.iso == "2025-03"


def test_sideways_text_geometry():
    # Vertical boxes from a box side panel: label column left of the value column.
    lines = [
        TextLine("EXP.DT.", 1.0, (1149, 340, 1192, 483)),
        TextLine("02/2028", 1.0, (1215, 316, 1266, 479)),
        TextLine("MFG.DT.", 1.0, (1155, 518, 1197, 675)),
        TextLine("MP24117 03/2025", 0.96, (1222, 491, 1277, 824)),
    ]
    result = extract_dates(lines, today=TODAY)
    assert result.best.iso == "2028-02"
    assert result.mfg.iso == "2025-03"


def test_digit_confusions_only_in_date_shaped_runs():
    assert normalize_line("EXPO3/2O27") == "EXP 03/2027"
    assert "DL2401" in normalize_line("B.NO. DL2401")


def test_low_ocr_confidence_lowers_score():
    high = extract_dates([TextLine("EXP 03/2027", 1.0)], today=TODAY).best.score
    low = extract_dates([TextLine("EXP 03/2027", 0.3)], today=TODAY).best.score
    assert low < high


@pytest.mark.parametrize(
    "text, expected",
    [
        ("2027-03", (date(2027, 3, 31), "month")),
        ("2027-03-15", (date(2027, 3, 15), "day")),
        ("03/2027", (date(2027, 3, 31), "month")),
        ("3/27", (date(2027, 3, 31), "month")),
        ("15/03/2027", (date(2027, 3, 15), "day")),
        ("Mar 2027", (date(2027, 3, 31), "month")),
        ("", None),
        ("garbage", None),
    ],
)
def test_parse_expiry_input(text, expected):
    assert parse_expiry_input(text) == expected


# ------------------------------------------------------------------ research-driven rules


def choices(lines, **kw):
    r = extract_dates(lines, today=TODAY, **kw)
    return [c.iso for c in r.choices()], r


def test_ambiguous_dates_offer_both_readings():
    got, r = choices(["03/04/2027"])
    assert got == ["2027-04-03", "2027-03-04"]  # day-first preferred, other reading offered
    assert r.choices()[1].alternate and r.tier == "choose"


@pytest.mark.parametrize("lines, kw", [
    (["NDC 0123-4567-89  Rx only", "EXP 03/04/2027"], {}),
    (["Distributed by Acme, Newark, NJ 07102", "EXP 03/04/2027"], {}),
    (["EXP 03/04/2027"], {"us_origin": True}),
])
def test_us_origin_switches_to_month_first(lines, kw):
    got, _ = choices(lines, **kw)
    assert got[0] == "2027-03-04"


def test_prices_are_not_dates():
    assert extract_dates(["MRP ₹ 10.27"], today=TODAY).best is None
    assert extract_dates(["Price S$ 12.05", "EXP 05/2028"], today=TODAY).best.iso == "2028-05"


@pytest.mark.parametrize("lines, expected", [
    (["MFG 03/2025", "Shelf life: 24 months"], "2027-02"),
    (["生产日期 2025年03月", "保质期 36个月"], "2028-02"),
    (["Mfd. 01/2025  Best before 18 months from manufacture"], "2026-06"),
])
def test_expiry_computed_from_shelf_life(lines, expected):
    r = extract_dates(lines, today=TODAY)
    assert r.best.iso == expected and r.best.source == "computed"
    assert any("computed" in n for n in r.best.notes)


def test_printed_expiry_wins_over_shelf_life():
    r = extract_dates(["MFG 03/2025 EXP 02/2028", "Shelf life 24 months"], today=TODAY)
    assert r.best.iso == "2028-02" and r.best.source == "ocr"


@pytest.mark.parametrize("lines, expected", [
    (["有效期至 2027.03"], "2027-03"),
    (["有效期至 2027年3月"], "2027-03"),
    (["失效日期 2028年01月15日"], "2028-01-15"),
    (["使用期限 2027.03"], "2027-03"),
    (["Tarikh luput: MAC 2027"], "2027-03"),
    (["Tarikh dibuat 01/2025", "Tarikh luput 31/12/2027"], "2027-12-31"),
    (["EXP OGOS 2027"], "2027-08"),
])
def test_multilingual_labels(lines, expected):
    assert extract_dates(lines, today=TODAY).best.iso == expected


def test_expiry_before_manufacture_is_flagged():
    r = extract_dates(["MFG 05/2025 EXP 04/2025"], today=TODAY)
    assert "not after the manufacturing date" in r.best.notes
    assert r.best.score < 0.85


def test_plausibility_window_minus3_plus6_years():
    assert extract_dates(["EXP 03/2033"], today=TODAY).tier == "unsure"
    assert extract_dates(["EXP 03/2032"], today=TODAY).best.score > 0.9


def test_agreement_between_readings_makes_it_confident():
    one = extract_dates([TextLine("EXP 05/2028", 0.99, (0, 0, 200, 30), 0)], today=TODAY)
    two = extract_dates([TextLine("EXP 05/2028", 0.99, (0, 0, 200, 30), 0),
                         TextLine("EXP 05/2028", 0.97, (0, 0, 200, 30), 4)], today=TODAY)
    assert one.tier == "choose" and two.tier == "confident" and two.best.agreement == 2


def test_redacted_lines_are_ignored():
    line = TextLine("NRIC S1234567D 03/2027", 1.0)
    line.redacted = True
    assert extract_dates([line], today=TODAY).best is None
