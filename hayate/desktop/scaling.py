"""Image sizing for Claude's vision input and exact coordinate mapping.

Claude reports click points as pixel positions in the image it is shown. If an image is
larger than the model's limits it is silently downscaled and every coordinate shifts, so
we always send an image that already fits and convert coordinates ourselves.

An image costs ``ceil(w / 28) * ceil(h / 28)`` visual tokens. Current models accept a long
edge up to 2576 px and 4784 visual tokens, but the binding limit is Claude Code's: it shrinks a
tool-result image to 2000 px on its long edge unless a remote feature flag lifts that cap, and it
tells nobody. A picture it shrank would no longer match our viewport and every click would land
short of its target, so no preset sends more than 2000 px on either edge.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .base import Rect

PATCH = 28
MODEL_MAX_EDGE = 2000  # Claude Code's own cap for tool-result images (the model itself takes 2576)
MODEL_MAX_TOKENS = 4784


@dataclass(frozen=True)
class VisionLimits:
    max_edge: int
    max_tokens: int


#: "saver" keeps plan usage low; "max" sends as much detail as the model accepts.
QUALITY_LIMITS: dict[str, VisionLimits] = {
    "saver": VisionLimits(1568, 1568),
    "max": VisionLimits(MODEL_MAX_EDGE, MODEL_MAX_TOKENS),
}
QUALITIES = ("auto", "saver", "max")

#: In "auto" quality the image keeps at least this fraction of the *logical* resolution,
#: which keeps ordinary 9 pt UI text legible to the model.
AUTO_LOGICAL_FRACTION = 0.76


def visual_tokens(width: int, height: int) -> int:
    return math.ceil(width / PATCH) * math.ceil(height / PATCH)


def fit_size(width: int, height: int, limits: VisionLimits) -> tuple[int, int]:
    """Largest aspect-preserving size within ``limits`` (never upscales)."""
    if width <= 0 or height <= 0:
        raise ValueError("image size must be positive")

    def fits(w: int, h: int) -> bool:
        return (
            math.ceil(w / PATCH) * PATCH <= limits.max_edge
            and math.ceil(h / PATCH) * PATCH <= limits.max_edge
            and visual_tokens(w, h) <= limits.max_tokens
        )

    if fits(width, height):
        return width, height
    if height > width:
        h, w = fit_size(height, width, limits)
        return w, h
    aspect = width / height
    lo, hi = 1, width  # lo always fits, hi never fits
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if fits(mid, max(round(mid / aspect), 1)):
            lo = mid
        else:
            hi = mid
    return lo, max(round(lo / aspect), 1)


def image_size_for(width: int, height: int, quality: str = "auto", dpi_scale: float = 1.0) -> tuple[int, int]:
    """Image size to send for a captured region of ``width`` x ``height`` physical px."""
    hard = QUALITY_LIMITS["max"]
    if quality == "max":
        return fit_size(width, height, hard)
    if quality == "saver":
        return fit_size(width, height, QUALITY_LIMITS["saver"])
    # auto: aim for ~76 % of the logical (DPI-independent) resolution, then respect limits.
    scale = max(dpi_scale, 1.0)
    target_w = max(1, min(width, round(width / scale * AUTO_LOGICAL_FRACTION)))
    target_h = max(1, round(target_w * height / width))
    # Never go below what "saver" would send for this region.
    saver_w, saver_h = fit_size(width, height, QUALITY_LIMITS["saver"])
    if target_w < saver_w:
        target_w, target_h = saver_w, saver_h
    return fit_size(target_w, target_h, hard)


@dataclass(frozen=True)
class Viewport:
    """Maps between a captured screen region and the image shown to the model."""

    region: Rect  # physical pixels on the virtual desktop
    image_width: int
    image_height: int

    def to_screen(self, x: float, y: float) -> tuple[int, int]:
        """Image pixel -> physical screen pixel (centre of the image pixel), clamped."""
        ix = min(max(float(x), 0.0), self.image_width - 1)
        iy = min(max(float(y), 0.0), self.image_height - 1)
        sx = self.region.left + (ix + 0.5) * self.region.width / self.image_width
        sy = self.region.top + (iy + 0.5) * self.region.height / self.image_height
        return self.region.clamp_point(int(sx), int(sy))

    def to_image(self, sx: int, sy: int) -> tuple[int, int]:
        """Physical screen pixel -> image pixel, clamped to the image."""
        ix = (sx - self.region.left) * self.image_width / self.region.width
        iy = (sy - self.region.top) * self.image_height / self.region.height
        return (
            int(min(max(ix, 0), self.image_width - 1)),
            int(min(max(iy, 0), self.image_height - 1)),
        )

    def in_image(self, x: float, y: float) -> bool:
        return 0 <= x < self.image_width and 0 <= y < self.image_height

    def rect_to_screen(self, x: float, y: float, w: float, h: float) -> Rect:
        """Image-space rectangle -> physical rectangle, clipped to the region."""
        left = self.region.left + x * self.region.width / self.image_width
        top = self.region.top + y * self.region.height / self.image_height
        right = self.region.left + (x + w) * self.region.width / self.image_width
        bottom = self.region.top + (y + h) * self.region.height / self.image_height
        rect = Rect(int(left), int(top), max(int(round(right - left)), 1), max(int(round(bottom - top)), 1))
        return rect.intersection(self.region) or Rect(self.region.left, self.region.top, 1, 1)
