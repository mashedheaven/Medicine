from __future__ import annotations

from dataclasses import dataclass


@dataclass
class TextLine:
    """One piece of recognised text.

    ``box`` is (x0, y0, x1, y1) in pixels of the image *view* it came from
    (views are rotated copies of the photo, so boxes are only comparable
    between lines with the same ``view``).
    """

    text: str
    confidence: float = 1.0
    box: tuple[float, float, float, float] | None = None
    view: int = 0
    redacted: bool = False  # personal data (patient name / NRIC) — never parsed or stored

    @property
    def height(self) -> float:
        return (self.box[3] - self.box[1]) if self.box else 0.0

    @property
    def vertical(self) -> bool:
        return is_vertical(self.box)

    @property
    def size(self) -> float:
        """Approximate font size: the box's short side (works for sideways text too)."""
        if not self.box:
            return 0.0
        return min(self.box[2] - self.box[0], self.box[3] - self.box[1])

    def as_dict(self) -> dict:
        return {
            "text": "[redacted]" if self.redacted else self.text,
            "confidence": round(self.confidence, 3),
            "box": [round(v, 1) for v in self.box] if self.box else None,
            "view": self.view,
        }


def as_lines(items) -> list[TextLine]:
    return [i if isinstance(i, TextLine) else TextLine(str(i)) for i in items]


def is_vertical(box) -> bool:
    """A text box much taller than wide holds sideways text (box side panels)."""
    if not box:
        return False
    return (box[3] - box[1]) > 1.5 * (box[2] - box[0])
