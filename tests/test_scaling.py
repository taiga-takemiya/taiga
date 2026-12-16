import math

import pytest

from hayate.desktop.base import Rect
from hayate.desktop.scaling import (
    MODEL_MAX_EDGE, MODEL_MAX_TOKENS, QUALITY_LIMITS, Viewport, fit_size, image_size_for, visual_tokens,
)


def test_visual_tokens_rounds_up_per_patch():
    assert visual_tokens(28, 28) == 1
    assert visual_tokens(29, 28) == 2
    assert visual_tokens(1456, 819) == 52 * 30


def test_fit_size_matches_documented_examples():
    # Documented behaviour for the 1568 px / 1568 token tier.
    saver = QUALITY_LIMITS["saver"]
    assert fit_size(1920, 1080, saver) == (1456, 819)
    assert fit_size(1075, 1520, saver) == (924, 1307)
    assert fit_size(800, 600, saver) == (800, 600)  # already fits: untouched


@pytest.mark.parametrize("size", [(1920, 1080), (2560, 1440), (3840, 2160), (3440, 1440), (1080, 1920), (1366, 768), (5120, 1440)])
@pytest.mark.parametrize("quality", ["auto", "saver", "max"])
@pytest.mark.parametrize("dpi", [1.0, 1.25, 1.5, 2.0])
def test_image_size_always_within_model_limits(size, quality, dpi):
    w, h = image_size_for(*size, quality=quality, dpi_scale=dpi)
    assert w <= size[0] and h <= size[1]
    assert max(w, h) <= MODEL_MAX_EDGE
    assert visual_tokens(w, h) <= MODEL_MAX_TOKENS
    assert abs(w / h - size[0] / size[1]) < 0.01


def test_auto_quality_keeps_text_legible_but_saves_tokens():
    assert image_size_for(1920, 1080, "auto", 1.0) == (1459, 821) or visual_tokens(*image_size_for(1920, 1080, "auto", 1.0)) <= 1680
    # 4K at 150 %: logical 2560x1440 -> about 1946 px wide, far more detail than "saver".
    w, _ = image_size_for(3840, 2160, "auto", 1.5)
    assert 1900 <= w <= 2000
    # "saver" is a floor for auto.
    assert image_size_for(3840, 2160, "auto", 3.0)[0] >= image_size_for(3840, 2160, "saver")[0]


def test_viewport_round_trip_is_exact_enough():
    vp = Viewport(Rect(-1920, 0, 1920, 1080), 1456, 819)
    for ix, iy in [(0, 0), (728, 409), (1455, 818), (100, 700)]:
        sx, sy = vp.to_screen(ix, iy)
        assert vp.region.contains(sx, sy)
        bx, by = vp.to_image(sx, sy)
        assert abs(bx - ix) <= 1 and abs(by - iy) <= 1


def test_viewport_clamps_out_of_range_points():
    vp = Viewport(Rect(0, 0, 1920, 1080), 1456, 819)
    assert vp.to_screen(99999, -5) == (1919, 0)
    assert not vp.in_image(1456, 10)


def test_viewport_rect_to_screen_is_clipped():
    vp = Viewport(Rect(100, 50, 1000, 500), 500, 250)
    r = vp.rect_to_screen(400, 200, 300, 300)
    assert r.left == 900 and r.top == 450 and r.right == 1100 and r.bottom == 550


def _claude_code_resize(width: int, height: int, max_edge: int = 2000, max_tokens: int = 4784) -> tuple[int, int]:
    """What Claude Code does to a tool-result image (its own sizing, ported from the bundled CLI)."""
    def js_round(x: float) -> int:
        return math.floor(x + 0.5)

    def tokens(w: int, h: int) -> int:
        return math.ceil(w / 28) * math.ceil(h / 28)

    def by_tokens(w: int, h: int) -> tuple[int, int]:
        if tokens(w, h) <= max_tokens:
            return w, h
        if h > w:
            a, b = by_tokens(h, w)
            return b, a
        aspect, lo, hi = w / h, 1, w
        while lo + 1 < hi:
            mid = (lo + hi) >> 1
            if tokens(mid, max(js_round(mid / aspect), 1)) <= max_tokens:
                lo = mid
            else:
                hi = mid
        return lo, max(js_round(lo / aspect), 1)

    if width > max_edge:
        height, width = js_round(height * max_edge / width), max_edge
    if height > max_edge:
        width, height = js_round(width * max_edge / height), max_edge
    return by_tokens(width, height)


DISPLAYS = [
    (1366, 768), (1920, 1080), (1920, 1200), (2560, 1440), (2560, 1600), (2880, 1920), (3440, 1440),
    (3840, 1600), (3840, 2160), (5120, 2880), (5120, 1440), (1440, 2560), (1080, 1920),
]


@pytest.mark.parametrize("size", DISPLAYS)
@pytest.mark.parametrize("quality", ["auto", "saver", "max"])
@pytest.mark.parametrize("dpi", [1.0, 1.25, 1.5, 2.0])
def test_claude_code_never_resizes_what_we_send(size, quality, dpi):
    """Claude Code shrinks images over 2000 px without saying so; ours must reach the model as sent."""
    w, h = image_size_for(*size, quality=quality, dpi_scale=dpi)
    assert max(w, h) <= 2000  # the literal cap: MODEL_MAX_EDGE must not drift back above it
    assert _claude_code_resize(w, h) == (w, h)
    assert _claude_code_resize(w, h, max_edge=2576) == (w, h)


def test_large_displays_use_the_whole_allowance():
    """4K at 100 % and an ultrawide still get as much detail as Claude Code passes through."""
    assert image_size_for(3840, 2160, "max") == (1988, 1118)
    assert image_size_for(3440, 1440, "auto", 1.0)[0] == 1988
