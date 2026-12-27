"""The colours of the dimmed picture."""

from __future__ import annotations

from PIL import Image


def apply(image: Image.Image, look: str) -> Image.Image:
    if look == "half":
        return image.point(lambda v: v // 2)
    if look == "quarter":
        return image.point(lambda v: v // 4)
    if look in ("grey", "warm"):
        grey = image.convert("L")
        parts = (35, 35, 35) if look == "grey" else (40, 24, 0)
        return Image.merge("RGB", [grey.point(lambda v, p=p: v * p // 100) for p in parts])
    return image
