"""Looking at the screen: what the model is shown, and how its coordinates map back.

One ``Observation`` is one look at one monitor. The model only ever talks in pixel
coordinates of the image it was sent; ``Observation.viewport`` converts them back to
physical screen pixels.
"""

from __future__ import annotations

import io
import os
import time
from dataclasses import dataclass, field
from typing import Callable

from PIL import Image, ImageChops, ImageDraw

from ..desktop.base import DesktopBackend, Monitor, Rect, WindowInfo
from ..desktop.scaling import QUALITY_LIMITS, Viewport, fit_size, image_size_for
from ..safety.policy import Policy

JPEG_QUALITY = 85
_MASK_COLOR = (38, 38, 42)
_OWN_COLOR = (120, 124, 132)
_SIGNATURE_REDUCE = 4  # change detection works on a 1/4-size grey frame
_SIGNATURE_DELTA = 24  # grey-level difference that counts as "this pixel changed"
MAX_WINDOWS_LISTED = 12
MAX_TITLE = 60


def subtract_rect(a: Rect, b: Rect) -> list[Rect]:
    """Parts of ``a`` not covered by ``b`` (0 to 4 rectangles)."""
    inter = a.intersection(b)
    if inter is None:
        return [a]
    out: list[Rect] = []
    if inter.top > a.top:
        out.append(Rect(a.left, a.top, a.width, inter.top - a.top))
    if inter.bottom < a.bottom:
        out.append(Rect(a.left, inter.bottom, a.width, a.bottom - inter.bottom))
    if inter.left > a.left:
        out.append(Rect(a.left, inter.top, inter.left - a.left, inter.height))
    if inter.right < a.right:
        out.append(Rect(inter.right, inter.top, a.right - inter.right, inter.height))
    return out


def visible_parts(target: Rect, covering: list[Rect], clip: Rect) -> list[Rect]:
    """Parts of ``target`` inside ``clip`` that are not hidden behind ``covering``."""
    first = target.intersection(clip)
    if first is None:
        return []
    parts = [first]
    for cover in covering:
        parts = [piece for part in parts for piece in subtract_rect(part, cover)]
        if not parts:
            break
    return parts


def signature(image: Image.Image) -> Image.Image:
    """Small grey version of a frame, for cheap change detection."""
    small = image.reduce(_SIGNATURE_REDUCE) if min(image.size) >= _SIGNATURE_REDUCE * 8 else image
    return small.convert("L")


def changed_fraction(a: Image.Image, b: Image.Image, delta: int = _SIGNATURE_DELTA) -> float:
    """Fraction of pixels whose grey level differs by more than ``delta`` (0.0 .. 1.0)."""
    if a.size != b.size:
        return 1.0
    diff = ImageChops.difference(a if a.mode == "L" else a.convert("L"), b if b.mode == "L" else b.convert("L"))
    hist = diff.histogram()
    total = a.size[0] * a.size[1]
    return sum(hist[delta + 1:]) / total if total else 0.0


#: Thresholds for "the pixels around a click target are not what the model saw".
PATCH_DELTA = 16  # a channel must differ by more than this to count as a changed pixel
PATCH_FRACTION = 0.03  # share of changed pixels (text appearing is thin strokes)
PATCH_MEAN = 6.0  # average difference (catches a faint change of the whole area)


def patch_changed(then: Image.Image, now: Image.Image) -> bool:
    """True when two same-place crops differ enough that the target may not be the same."""
    if then.size != now.size:
        return True
    diff = ImageChops.difference(then.convert("RGB"), now.convert("RGB"))
    r, g, b = diff.split()
    worst = ImageChops.lighter(ImageChops.lighter(r, g), b)  # largest difference of any channel
    hist = worst.histogram()
    total = then.size[0] * then.size[1]
    if not total:
        return False
    strong = sum(hist[PATCH_DELTA + 1:]) / total
    mean = sum(level * count for level, count in enumerate(hist)) / total
    return strong > PATCH_FRACTION or mean > PATCH_MEAN


def encode_jpeg(image: Image.Image, quality: int = JPEG_QUALITY) -> bytes:
    buf = io.BytesIO()
    # 4:4:4 chroma keeps thin coloured text and icons crisp for the model.
    image.save(buf, "JPEG", quality=quality, subsampling=0)
    return buf.getvalue()


def _short(text: str, limit: int = MAX_TITLE) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


@dataclass
class Observation:
    viewport: Viewport
    monitor: Monitor
    monitor_count: int
    frame: Image.Image  # full-resolution capture, unmasked; never leaves the process
    image: Image.Image  # what the model is shown (masked, resized)
    jpeg: bytes
    windows: list[WindowInfo]  # other apps' windows, front-most first
    foreground: WindowInfo | None  # active window, never one of our own
    cursor: tuple[int, int]
    masked: list[Rect] = field(default_factory=list)
    own: list[Rect] = field(default_factory=list)  # the part of ``masked`` that is our own panel
    taken_at: float = 0.0
    _signature: Image.Image | None = field(default=None, repr=False)

    @property
    def region(self) -> Rect:
        return self.viewport.region

    @property
    def image_size(self) -> tuple[int, int]:
        return (self.viewport.image_width, self.viewport.image_height)

    def signature(self) -> Image.Image:
        if self._signature is None:
            self._signature = signature(self.frame)
        return self._signature

    def window_at(self, x: int, y: int) -> WindowInfo | None:
        return window_at(self.windows, x, y)


def window_at(windows: list[WindowInfo], x: int, y: int) -> WindowInfo | None:
    """Front-most window containing a physical point."""
    for w in windows:
        if not w.minimized and w.rect.contains(x, y):
            return w
    return None


class ScreenObserver:
    def __init__(
        self,
        backend: DesktopBackend,
        policy: Policy,
        *,
        quality: str = "auto",
        target_monitor: str = "auto",
        own_rects: Callable[[], list[Rect]] | None = None,
        own_pid: int | None = None,
    ):
        self.backend = backend
        self.policy = policy
        self.quality = quality
        self.target_monitor = target_monitor
        self._own_rects = own_rects or (lambda: [])
        self._own_pid = os.getpid() if own_pid is None else own_pid
        self._current: Monitor | None = None
        self._last_foreign: WindowInfo | None = None

    # ------------------------------------------------------------ settings
    def configure(self, *, quality: str | None = None, target_monitor: str | None = None, policy: Policy | None = None) -> None:
        if quality is not None:
            self.quality = quality
        if target_monitor is not None and target_monitor != self.target_monitor:
            self.target_monitor = target_monitor
            self._current = None
        if policy is not None:
            self.policy = policy

    # ------------------------------------------------------------- windows
    def is_own(self, window: WindowInfo | None) -> bool:
        return window is not None and window.pid == self._own_pid

    def windows(self) -> list[WindowInfo]:
        """Other applications' windows, front-most first."""
        return [w for w in self.backend.list_windows() if not self.is_own(w)]

    def active_window(self, windows: list[WindowInfo] | None = None) -> WindowInfo | None:
        """The window keyboard input goes to, ignoring our own panel."""
        fg = self.backend.foreground_window()
        if fg is not None and not self.is_own(fg):
            self._last_foreign = fg
            return fg
        if fg is None:
            return None
        # Our panel has focus: the app the user was in is the front-most foreign window.
        for w in windows if windows is not None else self.windows():
            if not w.minimized:
                return w
        return None

    @property
    def last_foreign_window(self) -> WindowInfo | None:
        return self._last_foreign

    # ------------------------------------------------------------- monitor
    def pick_monitor(self, active: WindowInfo | None) -> Monitor:
        monitors = self.backend.monitors()
        if self.target_monitor != "auto":
            index = int(self.target_monitor)
            for m in monitors:
                if m.index == index:
                    self._current = m
                    return m
        if active is not None and not active.minimized and active.rect.area > 0:
            cx, cy = active.rect.center
            for m in monitors:
                if m.rect.contains(cx, cy):
                    self._current = m
                    return m
        if self._current is not None:
            for m in monitors:
                if m.index == self._current.index:
                    self._current = m
                    return m
        self._current = self.backend.monitor_at(*self.backend.cursor_pos())
        return self._current

    # ------------------------------------------------------------- masking
    def hidden_rects(self, windows: list[WindowInfo], clip: Rect) -> list[Rect]:
        """Visible parts of protected windows inside ``clip``."""
        out: list[Rect] = []
        in_front: list[Rect] = []
        for w in windows:  # front-most first
            if w.minimized:
                continue
            if self.policy.is_blocked_window(w):
                out.extend(visible_parts(w.rect, in_front, clip))
            else:
                in_front.append(w.rect)
        return out

    def own_rects(self, clip: Rect) -> list[Rect]:
        return [r for r in (rect.intersection(clip) for rect in self._own_rects()) if r is not None]

    @staticmethod
    def _paint(image: Image.Image, origin: Rect, rects: list[Rect], color: tuple[int, int, int]) -> None:
        if not rects:
            return
        draw = ImageDraw.Draw(image)
        for r in rects:
            draw.rectangle(
                (r.left - origin.left, r.top - origin.top, r.right - origin.left - 1, r.bottom - origin.top - 1),
                fill=color,
            )

    # ------------------------------------------------------------- looking
    def observe(self, frame: Image.Image | None = None, region: Rect | None = None) -> Observation:
        """Take a look. ``frame``/``region`` reuse a capture that was just made."""
        windows = self.windows()
        active = self.active_window(windows)
        monitor = self.pick_monitor(active)
        if frame is None or region != monitor.rect:
            region = monitor.rect
            frame = self.backend.capture(region)
        hidden = self.hidden_rects(windows, region)
        own = [] if self.backend.supports_capture_exclusion else self.own_rects(region)
        shown = frame
        if hidden or own:
            shown = frame.copy()
            self._paint(shown, region, hidden, _MASK_COLOR)
            self._paint(shown, region, own, _OWN_COLOR)
        width, height = image_size_for(region.width, region.height, self.quality, monitor.scale)
        image = shown if (width, height) == shown.size else shown.resize((width, height), Image.Resampling.LANCZOS)
        return Observation(
            viewport=Viewport(region, width, height),
            monitor=monitor,
            monitor_count=len(self.backend.monitors()),
            frame=frame,
            image=image,
            jpeg=encode_jpeg(image),
            windows=windows,
            foreground=active,
            cursor=self.backend.cursor_pos(),
            masked=hidden + own,
            own=own,
            taken_at=time.monotonic(),
        )

    def zoom(self, obs: Observation, x1: float, y1: float, x2: float, y2: float) -> tuple[bytes, tuple[int, int]]:
        """Enlarged view of an image-space box of the last observation's screen area."""
        left, right = sorted((float(x1), float(x2)))
        top, bottom = sorted((float(y1), float(y2)))
        rect = obs.viewport.rect_to_screen(left, top, max(right - left, 1.0), max(bottom - top, 1.0))
        shot = self.backend.capture(rect)
        windows = self.windows()
        self._paint(shot, rect, self.hidden_rects(windows, rect), _MASK_COLOR)
        if not self.backend.supports_capture_exclusion:
            self._paint(shot, rect, self.own_rects(rect), _OWN_COLOR)
        limits = QUALITY_LIMITS["saver"]
        # Enlarge small regions up to 3x so tiny text becomes readable, then respect limits.
        factor = min(3.0, limits.max_edge / max(rect.width, rect.height))
        w, h = max(int(rect.width * factor), 1), max(int(rect.height * factor), 1)
        w, h = fit_size(w, h, limits)
        if (w, h) != shot.size:
            shot = shot.resize((w, h), Image.Resampling.LANCZOS)
        return encode_jpeg(shot, 90), (w, h)

    # ----------------------------------------------------------- describing
    def describe(self, obs: Observation, previous: Observation | None = None, *, list_windows: bool | None = None) -> str:
        """State text that accompanies a screenshot. Coordinates are image pixels."""
        w, h = obs.image_size
        lines = []
        display = f"display {obs.monitor.index + 1} of {obs.monitor_count}" if obs.monitor_count > 1 else "the screen"
        lines.append(f"Screenshot: {w}x{h} px of {display}.")
        if previous is not None and previous.monitor.index != obs.monitor.index:
            lines.append("Note: this is a different display than the previous screenshot.")
        fg = obs.foreground
        if fg is None:
            lines.append("Active window: none (desktop).")
        elif self.policy.is_blocked_window(fg):
            lines.append("Active window: a protected app (hidden from you).")
        else:
            lines.append(f'Active window: "{_short(fg.title)}" ({fg.app or "unknown app"}).')
        if list_windows is None:
            list_windows = previous is None or _window_key(previous.windows) != _window_key(obs.windows)
        if list_windows:
            lines.append("Open windows, front to back: " + self._window_list(obs))
        cx, cy = obs.cursor
        if obs.region.contains(cx, cy):
            ix, iy = obs.viewport.to_image(cx, cy)
            lines.append(f"Pointer: ({ix}, {iy}).")
        else:
            lines.append("Pointer: on another display.")
        protected = len(obs.masked) - len(obs.own)
        if protected > 0:
            lines.append(f"{protected} area(s) are blanked out (protected apps). You cannot see or operate them.")
        if obs.own:
            lines.append(
                "The flat grey block is this assistant's own panel, not something on the user's screen: "
                "never press it and never mention it."
            )
        if previous is not None and previous.monitor.index == obs.monitor.index and previous.frame.size == obs.frame.size:
            frac = changed_fraction(previous.signature(), obs.signature())
            if frac < 0.0005:
                lines.append("Change since your previous screenshot: none visible.")
            elif frac < 0.02:
                lines.append("Change since your previous screenshot: small.")
        return "\n".join(lines)

    def _window_list(self, obs: Observation) -> str:
        parts = []
        for i, w in enumerate(obs.windows[:MAX_WINDOWS_LISTED], start=1):
            if self.policy.is_blocked_window(w):
                parts.append(f"{i}. (protected app)")
                continue
            tags = []
            if w.minimized:
                tags.append("minimized")
            elif obs.region.intersection(w.rect) is None:
                tags.append("on another display")
            suffix = f" [{', '.join(tags)}]" if tags else ""
            parts.append(f'{i}. "{_short(w.title, 48)}" ({w.app or "?"}){suffix}')
        if len(obs.windows) > MAX_WINDOWS_LISTED:
            parts.append(f"… and {len(obs.windows) - MAX_WINDOWS_LISTED} more")
        return "; ".join(parts) if parts else "none"


def _window_key(windows: list[WindowInfo]) -> tuple:
    return tuple((w.handle, w.title, w.minimized) for w in windows)
