"""Canonical key names and parsing of key combinations such as ``ctrl+shift+s``.

The model writes keys in several styles ("ctrl+s", "Return", "Page_Down", "super"); this
module turns them into one canonical vocabulary that every backend maps to its own key
codes. Backends must support every name in ``NAMED_KEYS`` plus any single printable
ASCII character.
"""

from __future__ import annotations

from dataclasses import dataclass

MODIFIERS: tuple[str, ...] = ("ctrl", "shift", "alt", "win")

NAMED_KEYS: frozenset[str] = frozenset(
    {
        "enter", "esc", "tab", "space", "backspace", "delete", "insert",
        "home", "end", "pageup", "pagedown", "up", "down", "left", "right",
        "ctrl", "shift", "alt", "win",
        "printscreen", "capslock", "numlock", "scrolllock", "pause", "menu",
        "volumeup", "volumedown", "volumemute", "medianext", "mediaprev", "mediaplaypause",
        "hankaku_zenkaku", "henkan", "muhenkan", "kana",
    }
    | {f"f{i}" for i in range(1, 25)}
)

_ALIASES: dict[str, str] = {
    # modifiers
    "control": "ctrl", "ctl": "ctrl", "lctrl": "ctrl", "rctrl": "ctrl", "control_l": "ctrl", "control_r": "ctrl",
    "lshift": "shift", "rshift": "shift", "shift_l": "shift", "shift_r": "shift",
    "option": "alt", "opt": "alt", "lalt": "alt", "ralt": "alt", "alt_l": "alt", "alt_r": "alt", "altgr": "alt",
    "super": "win", "meta": "win", "cmd": "win", "command": "win", "windows": "win", "lwin": "win", "rwin": "win",
    "super_l": "win", "super_r": "win", "start": "win",
    # editing / navigation
    "return": "enter", "kp_enter": "enter", "ret": "enter",
    "escape": "esc",
    "spacebar": "space",
    "back": "backspace", "bksp": "backspace", "back_space": "backspace",
    "del": "delete", "ins": "insert",
    "page_up": "pageup", "pgup": "pageup", "prior": "pageup",
    "page_down": "pagedown", "pgdn": "pagedown", "pgdown": "pagedown", "next": "pagedown",
    "arrowup": "up", "arrowdown": "down", "arrowleft": "left", "arrowright": "right",
    "uparrow": "up", "downarrow": "down", "leftarrow": "left", "rightarrow": "right",
    "prtsc": "printscreen", "prtscn": "printscreen", "print": "printscreen", "print_screen": "printscreen",
    "snapshot": "printscreen",
    "caps_lock": "capslock", "caps": "capslock", "num_lock": "numlock", "scroll_lock": "scrolllock",
    "break": "pause",
    "apps": "menu", "contextmenu": "menu", "context_menu": "menu", "application": "menu",
    # media
    "volume_up": "volumeup", "volume_down": "volumedown", "volume_mute": "volumemute", "mute": "volumemute",
    "media_next": "medianext", "media_prev": "mediaprev", "media_previous": "mediaprev",
    "media_play_pause": "mediaplaypause", "playpause": "mediaplaypause", "play_pause": "mediaplaypause",
    # Japanese keyboard
    "zenkaku_hankaku": "hankaku_zenkaku", "hankaku": "hankaku_zenkaku", "zenkaku": "hankaku_zenkaku",
    "kanji": "hankaku_zenkaku", "半角/全角": "hankaku_zenkaku", "半角全角": "hankaku_zenkaku",
    "変換": "henkan", "convert": "henkan", "無変換": "muhenkan", "nonconvert": "muhenkan",
    "hiragana_katakana": "kana", "katakana_hiragana": "kana", "hiragana": "kana", "かな": "kana",
    # punctuation spelled out
    "plus": "+", "minus": "-", "hyphen": "-", "equal": "=", "equals": "=", "comma": ",", "period": ".", "dot": ".",
    "slash": "/", "backslash": "\\", "semicolon": ";", "apostrophe": "'", "quote": "'", "grave": "`",
    "backtick": "`", "bracketleft": "[", "bracketright": "]", "asterisk": "*", "underscore": "_",
}

_PRINTABLE = set(chr(c) for c in range(0x21, 0x7F))

_DISPLAY: dict[str, str] = {
    "ctrl": "Ctrl", "shift": "Shift", "alt": "Alt", "win": "Win", "enter": "Enter", "esc": "Esc",
    "tab": "Tab", "space": "Space", "backspace": "Backspace", "delete": "Delete", "insert": "Insert",
    "home": "Home", "end": "End", "pageup": "PageUp", "pagedown": "PageDown",
    "up": "↑", "down": "↓", "left": "←", "right": "→", "printscreen": "PrintScreen",
    "capslock": "CapsLock", "numlock": "NumLock", "scrolllock": "ScrollLock", "pause": "Pause", "menu": "Menu",
    "volumeup": "音量+", "volumedown": "音量−", "volumemute": "ミュート", "medianext": "次の曲",
    "mediaprev": "前の曲", "mediaplaypause": "再生/停止", "hankaku_zenkaku": "半角/全角",
    "henkan": "変換", "muhenkan": "無変換", "kana": "かな",
}


class KeyParseError(ValueError):
    """The text is not a key or key combination we know how to press."""


@dataclass(frozen=True)
class KeyCombo:
    """Modifiers held while ``key`` is pressed. ``key`` may itself be a modifier name."""

    modifiers: tuple[str, ...]
    key: str

    def display(self) -> str:
        parts = [_DISPLAY.get(m, m) for m in self.modifiers]
        parts.append(_DISPLAY.get(self.key, self.key.upper() if len(self.key) == 1 else self.key.capitalize()))
        return "+".join(parts)

    def canonical(self) -> str:
        return "+".join((*self.modifiers, self.key))


def normalize_key(name: str) -> str:
    """Canonical name for one key, or raise ``KeyParseError``."""
    raw = name.strip()
    if not raw:
        raise KeyParseError("empty key name")
    if len(raw) == 1:
        if raw in _PRINTABLE:
            return raw.lower()
        if raw == " ":
            return "space"
        raise KeyParseError(f"{raw!r} is not a key; use the type action for text")
    low = raw.lower().replace("-", "_") if len(raw) > 1 else raw.lower()
    low = _ALIASES.get(low, low)
    low = _ALIASES.get(low.replace("_", ""), low)
    if low in NAMED_KEYS:
        return low
    if len(low) == 1 and low in _PRINTABLE:
        return low
    squashed = low.replace("_", "")
    if squashed in NAMED_KEYS:
        return squashed
    raise KeyParseError(f"unknown key {name!r}")


def parse_combo(text: str) -> KeyCombo:
    """Parse ``"ctrl+shift+s"``, ``"Return"``, ``"alt+F4"``, ``"ctrl++"`` ..."""
    raw = text.strip()
    if not raw:
        raise KeyParseError("empty key combination")
    if raw == "+":
        return KeyCombo((), "+")
    tokens: list[str]
    if raw.endswith("++"):
        tokens = [t for t in raw[:-2].split("+") if t.strip()] + ["+"]
    else:
        tokens = [t for t in raw.split("+")]
        if any(not t.strip() for t in tokens):
            raise KeyParseError(f"malformed key combination {text!r}")
    keys = [normalize_key(t) for t in tokens]
    *mods, key = keys
    seen: list[str] = []
    for m in mods:
        if m not in MODIFIERS:
            raise KeyParseError(f"{m!r} cannot be used as a modifier in {text!r}")
        if m not in seen:
            seen.append(m)
    ordered = tuple(m for m in MODIFIERS if m in seen)
    return KeyCombo(ordered, key)


def parse_keys(text: str) -> list[KeyCombo]:
    """Parse one combination or a space-separated sequence such as ``"ctrl+a ctrl+c"``."""
    parts = text.split()
    if not parts:
        raise KeyParseError("empty key combination")
    return [parse_combo(p) for p in parts]


def is_printable_key(key: str) -> bool:
    return len(key) == 1 and key in _PRINTABLE
