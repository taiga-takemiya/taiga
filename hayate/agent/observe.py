"""Looking at the screen: what the model is shown, and how its coordinates map back.

One ``Observation`` is one look at one monitor. The model only ever talks in pixel
coordinates of the image it was sent; ``Observation.viewport`` converts them back to
physical screen pixels.
"""

from __future__ import annotations

import io
import os
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Callable

from PIL import Image, ImageChops, ImageDraw

from ..desktop.base import DesktopBackend, Monitor, Rect, WindowInfo
from ..desktop.scaling import QUALITY_LIMITS, Viewport, fit_size, image_size_for
from ..safety.policy import Policy

JPEG_QUALITY = 85
#: Claude Code decodes and compresses again every picture over 512,000 bytes, with its own
#: quality. Pictures are kept under this size so that they reach the model as encoded here.
JPEG_BUDGET = 500_000
_JPEG_FALLBACK_QUALITIES = (75, 65)
_MASK_COLOR = (38, 38, 42)
_OWN_COLOR = (120, 124, 132)
_SIGNATURE_REDUCE = 4  # change detection works on a 1/4-size grey frame
_SIGNATURE_DELTA = 24  # grey-level difference that counts as "this pixel changed"
#: Up to this share of changed pixels, a change since the previous screenshot is "small" and
#: its place is named; above it the picture speaks for itself.
SMALL_CHANGE = 0.02
MAX_WINDOWS_LISTED = 12
MAX_TITLE = 60
#: Shell windows that draw live thumbnails of other windows (Windows 11 Task View, Alt+Tab and
#: Snap Assist; Windows 10 Task View and Alt+Tab; the taskbar's previews; the classic Alt+Tab).
#: A protected window's content shows inside them, so while a protected window exists they are
#: blanked out as a whole. Window class names, lower case.
_SWITCHER_CLASSES = frozenset({"xamlexplorerhostislandwindow", "multitaskingviewframe", "tasklistthumbnailwnd", "taskswitcherwnd"})


def _hidden_character(ch: str) -> bool:
    """Control, format (zero-width, text-direction, Unicode tag ...) and line-separator
    characters: invisible or misleading when shown, so they are replaced by U+FFFD."""
    return unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp")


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


def reduced(image: Image.Image) -> Image.Image:
    """A frame at 1/4 size (each pixel the mean of 4x4), the base of ``signature``; a frame
    too small for that is returned as it is."""
    return image.reduce(_SIGNATURE_REDUCE) if min(image.size) >= _SIGNATURE_REDUCE * 8 else image


def signature(image: Image.Image) -> Image.Image:
    """Small grey version of a frame, for cheap change detection."""
    return reduced(image).convert("L")


#: No channel of any pixel of a reduced frame above this: the capture came back black.
BLANK_LEVEL = 10
#: What the model is told instead of being shown a black capture.
SCREEN_HIDDEN_NOTE = (
    "The screen cannot be seen right now: the picture came back completely black (the screen may be locked or "
    "asleep, or shown only in a minimised Remote Desktop window). Do not act on the screen; stop and tell the user."
)


def is_blank(image: Image.Image) -> bool:
    """Whether a frame is black all over, as a capture of a locked screen or of a minimised
    Remote Desktop session is. A ``reduced`` frame is 16 times cheaper to check, and a few
    strokes of text still show in it."""
    extrema = image.getextrema()
    highs = [high for _, high in extrema] if isinstance(extrema[0], tuple) else [extrema[1]]
    return max(highs) <= BLANK_LEVEL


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


def _jpeg(image: Image.Image, quality: int) -> bytes:
    buf = io.BytesIO()
    # 4:4:4 chroma keeps thin coloured text and icons crisp for the model.
    image.save(buf, "JPEG", quality=quality, subsampling=0)
    return buf.getvalue()


def encode_jpeg(image: Image.Image, quality: int = JPEG_QUALITY) -> bytes:
    """The picture as JPEG at ``quality``. When that is over ``JPEG_BUDGET`` bytes (dense
    content such as a spreadsheet on a large display), it is encoded again at 75 and then at
    65, so that Claude Code passes it on untouched; if even that is too large, the smallest
    result is returned (Claude Code then shrinks it itself)."""
    data = _jpeg(image, quality)
    for lower in _JPEG_FALLBACK_QUALITIES:
        if len(data) <= JPEG_BUDGET:
            break
        if lower < quality:
            data = _jpeg(image, lower)
    return data


def short_title(text: str | None, limit: int = MAX_TITLE) -> str:
    """A window title, app name or other text from the screen, made fit for one line of a
    message: line breaks and runs of white space become one space, control characters and
    invisible format characters (zero-width characters, text-direction marks, Unicode tag
    characters) are shown as U+FFFD, and the text is cut to ``limit`` characters with "…"."""
    flat = " ".join((text or "").split())
    flat = "".join("\ufffd" if _hidden_character(ch) else ch for ch in flat)
    limit = max(int(limit), 1)
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


_short = short_title  # the earlier, private name


def _unique(rects: list[Rect]) -> list[Rect]:
    """``rects`` without exact repeats, in their order."""
    return list(dict.fromkeys(rects))


def _clipped(rects: list[Rect], clip: Rect) -> list[Rect]:
    """The parts of ``rects`` inside ``clip``."""
    return [r for r in (rect.intersection(clip) for rect in rects) if r is not None]


def _is_switcher(window: WindowInfo) -> bool:
    return any(part.strip() in _SWITCHER_CLASSES for part in window.class_name.casefold().split("\0"))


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
    #: the capture came back black (locked screen, minimised Remote Desktop window): the picture
    #: shows nothing, and ``describe`` says so instead of describing it
    blank: bool = False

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

    def all_windows(self) -> list[WindowInfo]:
        """Every visible top-level window of other processes, front-most first, including owned
        windows (dialogs, pop-up menus) and tool windows. For blanking out and point tests
        only; the model is told about ``windows()``."""
        return [w for w in self.backend.all_windows() if not self.is_own(w)]

    def _all_windows_or(self, listed: list[WindowInfo]) -> list[WindowInfo]:
        """``all_windows()``; ``listed`` itself when the backend has no fuller list (then the
        base implementation would only list the same windows a second time)."""
        if getattr(self.backend.all_windows, "__func__", None) is DesktopBackend.all_windows:
            return listed
        return self.all_windows()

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
        """Visible parts of protected windows inside ``clip``. A translucent window in front
        does not hide them: they show through it."""
        out: list[Rect] = []
        in_front: list[Rect] = []
        for w in windows:  # front-most first
            if w.minimized:
                continue
            if self.policy.is_blocked_window(w):
                out.extend(visible_parts(w.rect, in_front, clip))
            elif not w.translucent:
                in_front.append(w.rect)
        return out

    def _protected(self, clip: Rect, listed: list[WindowInfo], everything: list[WindowInfo]) -> list[Rect]:
        """Visible parts of protected windows inside ``clip``.

        ``everything`` (``all_windows``) is searched for protected windows, so a dialog or
        pop-up of a protected app is found even when its main window is minimised. Only the
        opaque application windows of ``listed`` count as covering one: a tool window can be a
        transparent overlay across the whole screen. The rule over ``listed`` alone
        (``hidden_rects``) is applied as well, so this never blanks out less than it did.
        While any protected window exists (minimised or covered included), the shell's task
        switchers and previews are blanked out as a whole: they draw its live thumbnail.
        """
        out = self.hidden_rects(listed, clip)
        if everything is not listed:
            covering = {w.handle for w in listed}
            in_front: list[Rect] = []
            for w in everything:  # front-most first
                if w.minimized:
                    continue
                if self.policy.is_blocked_window(w):
                    out.extend(visible_parts(w.rect, in_front, clip))
                elif w.handle in covering and not w.translucent:
                    in_front.append(w.rect)
        if any(self.policy.is_blocked_window(w) for w in everything):
            for w in everything:
                if not w.minimized and _is_switcher(w):
                    shown = w.rect.intersection(clip)
                    if shown is not None:
                        out.append(shown)
        return _unique(out)

    def protected_rects(self, region: Rect) -> list[Rect]:
        """Visible parts of protected windows inside ``region`` (physical pixels), from window
        lists taken now.

        A caller that captures a frame itself calls this right before the capture and passes
        the result to ``observe(frame, region, hidden_before=...)``: observe lists the windows
        again after the capture and blanks out both, so a protected window that appears or
        moves in between is hidden in either place.
        """
        listed = self.windows()
        return self._protected(region, listed, self._all_windows_or(listed))

    def protected_at(self, x: int, y: int) -> bool:
        """Whether a screenshot taken now would blank out this physical point as protected.

        That is: the point is in a window of a protected app (its dialogs and pop-ups
        included) and no opaque application window in front of it covers the point, or the
        point is in a task switcher or preview of the shell while a protected window exists
        (it shows that window's thumbnail); our own windows are ignored. A tool window, a
        translucent window or another app's dialog in front does not count as covering, the
        same as in the screenshot. For the executor's checks of where a click, scroll or drag
        lands.
        """
        return bool(self.protected_rects(Rect(int(x), int(y), 1, 1)))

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
    def observe(
        self, frame: Image.Image | None = None, region: Rect | None = None, *, hidden_before: list[Rect] | None = None,
        own_before: list[Rect] | None = None,
    ) -> Observation:
        """Take a look. ``frame``/``region`` reuse a capture that was just made; ``hidden_before``
        is what ``protected_rects(region)`` returned right before that capture, and
        ``own_before`` what ``own_rects(region)`` returned then (needed only when the backend
        cannot keep our own windows out of captures)."""
        windows = self.windows()
        active = self.active_window(windows)
        monitor = self.pick_monitor(active)
        excluded = self.backend.supports_capture_exclusion
        if frame is None or region != monitor.rect:
            region = monitor.rect
            before = self._protected(region, windows, self._all_windows_or(windows))
            own_seen = [] if excluded else self.own_rects(region)
            frame = self.backend.capture(region)
        else:
            before = _clipped(hidden_before or [], region)
            own_seen = [] if excluded else _clipped(own_before or [], region)
        # The windows are listed again after the capture: a protected window that appeared or
        # moved while the picture was taken is blanked out where it was and where it is now,
        # and so is our own panel when captures cannot leave it out.
        hidden = _unique(before + self._protected(region, windows, self.all_windows()))
        own = [] if excluded else _unique(own_seen + self.own_rects(region))
        small = reduced(frame)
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
            _signature=small.convert("L"),
            blank=is_blank(small),
        )

    def zoom(self, obs: Observation, x1: float, y1: float, x2: float, y2: float) -> tuple[bytes, tuple[int, int]]:
        """Enlarged view of an image-space box of the last observation's screen area."""
        left, right = sorted((float(x1), float(x2)))
        top, bottom = sorted((float(y1), float(y2)))
        rect = obs.viewport.rect_to_screen(left, top, max(right - left, 1.0), max(bottom - top, 1.0))
        windows = self.windows()
        before = self._protected(rect, windows, self._all_windows_or(windows))
        excluded = self.backend.supports_capture_exclusion
        own_before = [] if excluded else self.own_rects(rect)
        shot = self.backend.capture(rect)
        hidden = _unique(before + self._protected(rect, windows, self.all_windows()))
        self._paint(shot, rect, hidden, _MASK_COLOR)
        if not excluded:  # where our panel was right before the capture, and where it is now
            self._paint(shot, rect, _unique(own_before + self.own_rects(rect)), _OWN_COLOR)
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
        if obs.blank:
            return f"Screenshot: {w}x{h} px of {display}, completely black.\n{SCREEN_HIDDEN_NOTE}"
        lines.append(f"Screenshot: {w}x{h} px of {display}.")
        if previous is not None and previous.monitor.index != obs.monitor.index:
            lines.append("Note: this is a different display than the previous screenshot.")
        fg = obs.foreground
        if fg is None:
            lines.append("Active window: none (desktop).")
        elif self.policy.is_blocked_window(fg):
            lines.append("Active window: a protected app (hidden from you).")
        else:
            lines.append(f'Active window: "{short_title(fg.title)}" ({short_title(fg.app, 40) or "unknown app"}).')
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
            change = change_since(previous, obs)
            if change:
                lines.append(change)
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
            parts.append(f'{i}. "{short_title(w.title, 48)}" ({short_title(w.app, 40) or "?"}){suffix}')
        if len(obs.windows) > MAX_WINDOWS_LISTED:
            parts.append(f"… and {len(obs.windows) - MAX_WINDOWS_LISTED} more")
        return "; ".join(parts) if parts else "none"


def _window_key(windows: list[WindowInfo]) -> tuple:
    return tuple((w.handle, w.title, w.minimized) for w in windows)


def change_since(previous: Observation, obs: Observation) -> str | None:
    """The "Change since your previous screenshot" line, or None when there is nothing to say.

    The two pictures the model was shown are compared pixel by pixel, so blanked-out areas
    compare as the grey blocks the model saw: what happens inside a protected window, or in
    our own panel, is never reported. "none" means the pictures are identical. When up to
    ``SMALL_CHANGE`` of the pixels changed, the line names the box (screenshot pixels, both
    corners inside) around every changed pixel. A larger change gets no line, nor do pictures
    of different sizes.
    """
    a, b = previous.image, obs.image
    if a.size != b.size:
        return None
    if a.mode != b.mode or a.mode not in ("RGB", "L"):
        a, b = a.convert("RGB"), b.convert("RGB")
    diff = ImageChops.difference(a, b)
    box = diff.getbbox()
    if box is None:
        return "Change since your previous screenshot: none."
    x0, y0, x1, y1 = box
    limit = SMALL_CHANGE * a.size[0] * a.size[1]
    if (x1 - x0) * (y1 - y0) > limit:  # otherwise the share is small whatever is inside the box
        changed = diff.crop(box)
        hist = (changed if changed.mode == "L" else changed.convert("L")).histogram()
        if sum(hist[_SIGNATURE_DELTA + 1:]) > limit:
            return None
    return f"Change since your previous screenshot: small, around ({x0}, {y0})-({x1 - 1}, {y1 - 1})."
