"""QR codes as inline SVG (via zxing-cpp, already used for barcode reading)."""

from __future__ import annotations

import re

from markupsafe import Markup


def qr_svg(text: str) -> Markup | None:
    try:
        import zxingcpp  # type: ignore

        code = zxingcpp.create_barcode(text, zxingcpp.BarcodeFormat.QRCode)
        svg = zxingcpp.write_barcode_to_svg(code, add_quiet_zones=True)
    except Exception:
        return None
    svg = re.sub(r"^<\?xml[^>]*>\s*<!DOCTYPE[^>]*>\s*", "", svg)
    # Scale with CSS instead of fixed pixel width/height.
    svg = re.sub(r'<svg width="(\d+)" height="(\d+)"', r'<svg class="qr" viewBox="0 0 \1 \2"', svg, count=1)
    return Markup(svg)
