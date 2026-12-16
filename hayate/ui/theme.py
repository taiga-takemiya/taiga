"""Colours, metrics, fonts and the application style sheet.

``apply_theme`` is called once by the shell; everything painted by hand asks
``palette()`` at paint time, so a light/dark switch only needs a repaint (which
re-applying the style sheet triggers for every widget).
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication, QToolTip

# ---- metrics (logical px) --------------------------------------------------------------
PANEL_WIDTH = 380
PANEL_MIN_WIDTH = 240  # below this the layout cannot work; only reached on screens under 600 px
PANEL_MAX_HEIGHT = 560
PANEL_MAX_WIDTH_RATIO = 0.40  # of the screen width
PANEL_MAX_HEIGHT_RATIO = 0.62  # of the available screen height
BAR_WIDTH = 340
BAR_HEIGHT = 40
HEADER_HEIGHT = 40
PAD = 12
GAP = 8
RADIUS = 6
ICON_BUTTON = 28
FEED_MAX_HEIGHT = 260
CARD_MAX_HEIGHT = 220
SCREEN_INSET = 16  # distance kept from the screen edge at the default position
AVOID_MARGIN = 24  # the panel stays this far away from a point the agent is about to use
SCROLLBAR = 8

# ---- fonts -----------------------------------------------------------------------------
FONT_FAMILIES = ["Yu Gothic UI", "Meiryo UI", "Segoe UI", "Noto Sans CJK JP", "sans-serif"]
BASE_PT = 10.0
SMALL_PT = 9.0
TINY_PT = 8.5  # nothing smaller than this anywhere


def ui_font(point_size: float = BASE_PT, *, bold: bool = False) -> QFont:
    font = QFont()
    font.setFamilies(FONT_FAMILIES)
    font.setStyleHint(QFont.StyleHint.SansSerif)
    font.setPointSizeF(max(point_size, TINY_PT))
    if bold:
        font.setWeight(QFont.Weight.DemiBold)
    return font


# ---- colours ---------------------------------------------------------------------------
def mix(a: str, b: str, t: float) -> str:
    """Blend colour ``a`` towards ``b`` by ``t`` (0 = a, 1 = b)."""
    ca, cb = QColor(a), QColor(b)
    r = round(ca.red() + (cb.red() - ca.red()) * t)
    g = round(ca.green() + (cb.green() - ca.green()) * t)
    bl = round(ca.blue() + (cb.blue() - ca.blue()) * t)
    return f"#{r:02X}{g:02X}{bl:02X}"


@dataclass(frozen=True)
class Palette:
    dark: bool
    bg: str  # the panel itself
    surface: str  # cards, secondary buttons, bubbles
    border: str
    text: str
    muted: str
    accent: str  # accent used as text / icon / indicator on ``bg``
    ok: str
    warn: str
    danger: str
    field: str  # background of text inputs
    accent_fill: str = "#2F6FEB"  # primary button fill; white text reaches AA on it
    danger_fill: str = "#CD2B31"  # stop button fill; white text reaches AA on it
    on_fill: str = "#FFFFFF"
    gray: str = ""  # text of disabled controls when the system names it (high contrast: GrayText)
    high_contrast: bool = False  # the system's high-contrast colours: no tints of our own

    def tone(self, name: str) -> QColor:
        """Colour for a text tone: text, muted, accent, ok, warn or danger."""
        return QColor(getattr(self, name))

    @property
    def hover(self) -> str:
        return mix(self.bg, self.text, 0.09)

    @property
    def pressed(self) -> str:
        return mix(self.bg, self.text, 0.16)

    @property
    def surface_hover(self) -> str:
        return mix(self.surface, self.text, 0.08)

    @property
    def disabled(self) -> str:
        """Text of disabled controls (deliberately below normal contrast)."""
        return self.gray or mix(self.muted, self.bg, 0.45)

    @property
    def scroll_handle(self) -> str:
        return mix(self.border, self.text, 0.22)

    def tint(self, color: str) -> str:
        """Background of a banner or tag in the given signal colour."""
        if self.high_contrast:
            return self.bg  # text keeps the contrast the user chose; the border marks the banner
        return mix(self.bg, color, 0.16 if self.dark else 0.10)

    def tint_border(self, color: str) -> str:
        if self.high_contrast:
            return self.text
        return mix(self.bg, color, 0.45 if self.dark else 0.40)


DARK = Palette(
    dark=True, bg="#1F2126", surface="#2A2D34", border="#3A3E47", text="#ECEDEE", muted="#9BA1A6",
    accent="#5B8DEF", ok="#3DD68C", warn="#F5A524", danger="#F2555A", field="#17191D",
)
LIGHT = Palette(
    dark=False, bg="#FFFFFF", surface="#F4F5F7", border="#D9DCE1", text="#1B1D21", muted="#687076",
    accent="#2F6FEB", ok="#18794E", warn="#AD5700", danger="#CD2B31", field="#FFFFFF",
)

_current: Palette = LIGHT
_forced: bool | None = None  # True / False pins dark / light (tests, screenshots)
_CONNECTED = "_hayate_theme_connected"


def palette() -> Palette:
    """The colours in use right now."""
    return _current


def _system_is_dark() -> bool:
    return QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark


_style_hints: list[object] = []  # see _accessibility_hints


def _accessibility_hints() -> object | None:
    """Qt's accessibility hints (Qt 6.10 and later; None before).

    PySide6 (6.12.1, measured) marks the Python side of these hints as deleted as soon as that
    of the style hints they came from goes, although Qt keeps both for the application's
    lifetime: ``styleHints().accessibility().contrastPreference()`` in one expression raises
    "already deleted". The style hints are therefore held here.
    """
    style_hints = QGuiApplication.styleHints()
    accessibility = getattr(style_hints, "accessibility", None)
    if not callable(accessibility):
        return None
    if not _style_hints or _style_hints[0] is not style_hints:
        _style_hints[:] = [style_hints]
    return accessibility()


def _system_wants_high_contrast() -> bool:
    """Is a high-contrast theme on (Windows: 設定 → アクセシビリティ → コントラスト テーマ)?"""
    preference = getattr(Qt, "ContrastPreference", None)
    try:
        hints = _accessibility_hints()
        return hints is not None and preference is not None and hints.contrastPreference() == preference.HighContrast
    except RuntimeError:  # never a reason to go without the theme
        return False


def high_contrast_palette(system: QPalette) -> Palette:
    """Our colours from a high-contrast theme's own: the system's pairs, nothing mixed in.

    The theme guarantees its pairs (window text on window, highlighted text on highlight,
    hyperlinks on window), not text on colours of our choosing: everything sits on the
    window colour, and signal colours give way to the text colour (the words and icons
    still say which state it is).
    """
    roles, disabled = QPalette.ColorRole, QPalette.ColorGroup.Disabled

    def name(role: QPalette.ColorRole, group: QPalette.ColorGroup = QPalette.ColorGroup.Active) -> str:
        return system.color(group, role).name().upper()

    bg, text = name(roles.Window), name(roles.WindowText)
    return Palette(
        dark=QColor(bg).lightnessF() < 0.5, bg=bg, surface=bg, border=text, text=text, muted=text,
        accent=name(roles.Link), ok=text, warn=text, danger=text, field=bg,
        accent_fill=name(roles.Highlight), danger_fill=name(roles.Highlight), on_fill=name(roles.HighlightedText),
        gray=name(roles.WindowText, disabled), high_contrast=True,
    )


def apply_theme(app: QApplication, *, dark: bool | None = None) -> None:
    """Set style, fonts, palette and style sheet, and keep following the system's colours.

    Light or dark as the system is; a high-contrast theme's own colours while one is on.
    ``dark`` pins one variant instead (used for tests and screenshots).
    """
    global _forced
    _forced = dark
    if not app.property(_CONNECTED):
        app.setProperty(_CONNECTED, True)
        app.styleHints().colorSchemeChanged.connect(_on_scheme_changed)
        hints = _accessibility_hints()
        if hints is not None:
            hints.contrastPreferenceChanged.connect(_on_scheme_changed)
        # Fusion looks the same on every platform and honours the palette everywhere,
        # which the native Windows styles do not.
        app.setStyle("Fusion")
    _refresh(app)


def _on_scheme_changed(_scheme: object = None) -> None:
    app = QApplication.instance()
    if isinstance(app, QApplication):
        _refresh(app)


def _refresh(app: QApplication) -> None:
    global _current
    if _forced is not None:
        _current = DARK if _forced else LIGHT
    elif _system_wants_high_contrast():
        app.setPalette(QPalette())  # back to the platform's palette, which holds the theme's colours
        _current = high_contrast_palette(app.palette())
    else:
        _current = DARK if _system_is_dark() else LIGHT
    app.setFont(ui_font())
    QToolTip.setFont(ui_font(SMALL_PT))
    app.setPalette(_qpalette(_current))
    app.setStyleSheet(style_sheet(_current))


def _qpalette(p: Palette) -> QPalette:
    q = QPalette()
    roles = {
        QPalette.ColorRole.Window: p.bg,
        QPalette.ColorRole.WindowText: p.text,
        QPalette.ColorRole.Base: p.field,
        QPalette.ColorRole.AlternateBase: p.surface,
        QPalette.ColorRole.Text: p.text,
        QPalette.ColorRole.Button: p.surface,
        QPalette.ColorRole.ButtonText: p.text,
        QPalette.ColorRole.BrightText: p.on_fill,
        QPalette.ColorRole.Highlight: p.accent_fill,
        QPalette.ColorRole.HighlightedText: p.on_fill,
        QPalette.ColorRole.ToolTipBase: p.surface,
        QPalette.ColorRole.ToolTipText: p.text,
        QPalette.ColorRole.PlaceholderText: p.muted,
        QPalette.ColorRole.Link: p.accent,
        QPalette.ColorRole.LinkVisited: p.accent,
        QPalette.ColorRole.Light: mix(p.surface, p.text, 0.10),
        QPalette.ColorRole.Midlight: mix(p.surface, p.text, 0.05),
        QPalette.ColorRole.Mid: p.border,
        QPalette.ColorRole.Dark: mix(p.border, "#000000", 0.25),
        QPalette.ColorRole.Shadow: mix(p.bg, "#000000", 0.6),
    }
    for role, color in roles.items():
        q.setColor(role, QColor(color))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
        q.setColor(QPalette.ColorGroup.Disabled, role, QColor(p.disabled))
    return q


def style_sheet(p: Palette) -> str:
    """Application style sheet: generic controls first, then the panel's own pieces."""
    return f"""
QToolTip {{
    background: {p.surface}; color: {p.text}; border: 1px solid {p.border}; padding: 4px 6px;
}}
QMenu {{
    background: {p.bg}; color: {p.text}; border: 1px solid {p.border}; padding: 4px;
}}
QMenu::item {{ padding: 6px 28px 6px 12px; border-radius: 4px; }}
QMenu::item:selected {{ background: {p.hover}; color: {p.text}; }}
QMenu::item:disabled {{ color: {p.disabled}; }}
QMenu::separator {{ height: 1px; background: {p.border}; margin: 4px 6px; }}

QPushButton {{
    background: {p.surface}; color: {p.text}; border: 1px solid {p.border};
    border-radius: {RADIUS}px; padding: 4px 12px; min-height: 20px;
}}
QPushButton:hover {{ background: {p.surface_hover}; }}
QPushButton:pressed {{ background: {mix(p.surface, p.text, 0.14)}; }}
QPushButton:focus {{ border: 1px solid {p.accent}; }}
QPushButton:disabled {{ color: {p.disabled}; background: {p.surface}; border-color: {p.border}; }}
QPushButton[kind="primary"] {{
    background: {p.accent_fill}; color: {p.on_fill}; border: 1px solid {p.accent_fill}; font-weight: 600;
}}
QPushButton[kind="primary"]:hover {{ background: {mix(p.accent_fill, "#FFFFFF", 0.12)}; }}
QPushButton[kind="primary"]:pressed {{ background: {mix(p.accent_fill, "#000000", 0.12)}; }}
QPushButton[kind="primary"]:focus {{ border: 1px solid {p.text}; }}
QPushButton[kind="primary"]:disabled {{
    background: {p.surface}; color: {p.disabled}; border-color: {p.border};
}}
QPushButton[kind="danger"] {{
    background: {p.danger_fill}; color: {p.on_fill}; border: 1px solid {p.danger_fill}; font-weight: 600;
}}
QPushButton[kind="danger"]:hover {{ background: {mix(p.danger_fill, "#FFFFFF", 0.12)}; }}
QPushButton[kind="danger"]:pressed {{ background: {mix(p.danger_fill, "#000000", 0.12)}; }}
QPushButton[kind="danger"]:focus {{ border: 1px solid {p.text}; }}
QPushButton[kind="quiet"] {{ background: transparent; border: 1px solid transparent; color: {p.muted}; }}
QPushButton[kind="quiet"]:hover {{ background: {p.hover}; color: {p.text}; }}
QPushButton[kind="quiet"]:focus {{ border: 1px solid {p.accent}; }}

QLineEdit, QPlainTextEdit {{
    background: {p.field}; color: {p.text}; border: 1px solid {p.border}; border-radius: {RADIUS}px;
    selection-background-color: {p.accent_fill}; selection-color: {p.on_fill};
    placeholder-text-color: {p.muted};
}}
QLineEdit {{ padding: 4px 8px; min-height: 20px; }}
QPlainTextEdit {{ padding: 5px 7px; }}
QLineEdit:focus, QPlainTextEdit:focus {{ border: 1px solid {p.accent}; }}
QLineEdit:disabled, QPlainTextEdit:disabled {{
    background: {p.surface}; color: {p.disabled}; placeholder-text-color: {p.muted};
}}

QScrollBar:vertical {{ background: transparent; width: {SCROLLBAR}px; margin: 0; border: none; }}
QScrollBar::handle:vertical {{
    background: {p.scroll_handle}; min-height: 24px; border-radius: 3px; margin: 0 1px;
}}
QScrollBar::handle:vertical:hover {{ background: {p.muted}; }}
QScrollBar::handle:vertical:disabled {{ background: transparent; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; border: none; background: none; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}

QProgressBar {{ background: {p.border}; border: none; border-radius: 2px; }}
QProgressBar::chunk {{ background: {p.accent}; border-radius: 2px; }}

QLabel[tone="muted"] {{ color: {p.muted}; }}
QLabel[tone="accent"] {{ color: {p.accent}; }}
QLabel[tone="ok"] {{ color: {p.ok}; }}
QLabel[tone="warn"] {{ color: {p.warn}; }}
QLabel[tone="danger"] {{ color: {p.danger}; }}

#Card QPushButton {{ background: {p.bg}; }}
#Card QPushButton:hover {{ background: {p.hover}; }}
#Card QPushButton:pressed {{ background: {p.pressed}; }}
#Card QPushButton:disabled {{ background: {p.surface}; }}
#Card QPushButton[kind="primary"] {{ background: {p.accent_fill}; }}
#Card QPushButton[kind="primary"]:hover {{ background: {mix(p.accent_fill, "#FFFFFF", 0.12)}; }}
#Card QPushButton[kind="primary"]:pressed {{ background: {mix(p.accent_fill, "#000000", 0.12)}; }}
#Card QPushButton[kind="primary"]:disabled {{ background: {p.surface}; }}
#Card QPushButton[kind="quiet"] {{ background: transparent; }}
#Card QPushButton[kind="quiet"]:hover {{ background: {p.surface_hover}; }}
QLabel#Tag {{
    background: {p.tint(p.accent)}; color: {p.text}; border: 1px solid {p.tint_border(p.accent)};
    border-radius: 4px; padding: 1px 6px;
}}
QLabel#Tag[tone="warn"] {{
    background: {p.tint(p.warn)}; color: {p.text}; border: 1px solid {p.tint_border(p.warn)};
}}
"""
