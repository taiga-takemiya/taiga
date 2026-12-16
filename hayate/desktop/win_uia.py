"""UI Automation look-ups: what control is under a point, what control has the focus.

Windows only and best effort. ``create_client`` returns None when comtypes or UI Automation
cannot be used, and a look-up never raises: callers treat "no answer" as normal. The pure
parts (role names, when to report a control's parent) import on any OS for the unit tests.
"""

from __future__ import annotations

import logging
import sys
import time
from typing import Any, Callable

from . import win32
from .base import ElementInfo, Rect

log = logging.getLogger(__name__)

#: UIA_*ControlTypeId -> short English role name.
CONTROL_TYPE_ROLES: dict[int, str] = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
    50039: "SemanticZoom",
    50040: "AppBar",
}

#: Roles that say nothing about what a click does: the hit may be the label or icon of a control.
PASSIVE_ROLES = frozenset({"", "Text", "Image", "Pane", "Group", "Custom"})

#: Roles worth reporting instead of an anonymous passive child.
ACTIONABLE_ROLES = frozenset(
    {
        "Button", "CheckBox", "ComboBox", "DataItem", "Edit", "HeaderItem", "Hyperlink", "ListItem",
        "MenuItem", "RadioButton", "SplitButton", "TabItem", "TreeItem",
    }
)  # fmt: skip

_VALUE_ROLES = frozenset({"Edit", "ComboBox"})
_UIA_VALUE_VALUE_PROPERTY = 30045  # UIA_ValueValuePropertyId
_CLSID_CUIAUTOMATION = "{ff48dba4-60ef-4201-aa87-54103eef594e}"
_TEXT_LIMIT = 200

CONNECTION_TIMEOUT_MS = 1000
TRANSACTION_TIMEOUT_MS = 1500
SLOW_QUERY_S = 0.8
SKIP_SLOW_PROCESS_S = 60.0


def role_for_control_type(control_type: int) -> str:
    """Role name for a UI Automation control type id; "" for ids this module does not know."""
    return CONTROL_TYPE_ROLES.get(control_type, "")


def wants_parent(role: str, name: str) -> bool:
    """An unnamed passive element is probably the inside of a button: look at its parent."""
    return not name and role in PASSIVE_ROLES


class UiaClient:
    """IUIAutomation for the thread that created it, with a time budget per process.

    The look-ups run before every click, so a process that keeps answering slowly is left
    alone for a while. One slow answer is forgiven: a program prepares its accessibility
    data on the first request. Skipping it for a minute right away is the likely reason why
    a freshly started browser sometimes went without the check of its buttons on the test
    machines.
    """

    def __init__(self, automation: Any, point_type: Any) -> None:
        self._automation = automation
        self._walker = automation.ControlViewWalker
        self._point_type = point_type
        self._slow: set[int] = set()  # processes whose latest answer was slow
        self._skip_until: dict[int, float] = {}

    def element_at(self, x: int, y: int, pid: int) -> ElementInfo | None:
        """Control at a screen point; ``pid`` owns the window there (for the time budget)."""
        return self._query(pid, lambda: self._automation.ElementFromPoint(self._point_type(x, y)))

    def focused_element(self, pid: int) -> ElementInfo | None:
        """Control with the keyboard focus; ``pid`` owns the foreground window."""
        return self._query(pid, lambda: self._automation.GetFocusedElement())

    def close(self) -> None:
        """Let go of the COM objects. COM itself stays initialised: the thread may still use it."""
        self._automation = self._walker = None

    def _query(self, pid: int, find: Callable[[], Any]) -> ElementInfo | None:
        if self._automation is None or self._skip_until.get(pid, 0.0) > time.monotonic():
            return None
        started = time.monotonic()
        try:
            element = find()
            info = self._describe(element) if element else None
        except Exception:  # COM errors, timeouts, elements that vanished: all mean "no answer"
            log.debug("UI Automation look-up failed", exc_info=True)
            info = None
        elapsed = time.monotonic() - started
        if elapsed <= SLOW_QUERY_S:
            self._slow.discard(pid)
        elif pid in self._slow:  # slow twice in a row, and again whenever it is still slow afterwards
            self._skip_until[pid] = time.monotonic() + SKIP_SLOW_PROCESS_S
            log.info("UI Automation took %.1f s for process %d again; skipping it for %.0f s", elapsed, pid, SKIP_SLOW_PROCESS_S)
        else:
            self._slow.add(pid)
        return info

    def _describe(self, element: Any) -> ElementInfo:
        info = _read(element)
        if wants_parent(info.role, info.name):
            parent = self._walker.GetParentElement(element)
            if parent:
                parent_info = _read(parent)
                if parent_info.role in ACTIONABLE_ROLES:
                    return parent_info
        return info


def _read(element: Any) -> ElementInfo:
    role = role_for_control_type(int(element.CurrentControlType))
    is_password = bool(element.CurrentIsPassword)
    value = None
    if role in _VALUE_ROLES and not is_password:  # never read what a password field holds
        current = element.GetCurrentPropertyValue(_UIA_VALUE_VALUE_PROPERTY)
        value = current[:_TEXT_LIMIT] if isinstance(current, str) else None
    box = element.CurrentBoundingRectangle
    width, height = box.right - box.left, box.bottom - box.top
    return ElementInfo(
        name=(element.CurrentName or "")[:_TEXT_LIMIT],
        role=role,
        rect=Rect(box.left, box.top, width, height) if width > 0 and height > 0 else None,
        value=value,
        enabled=bool(element.CurrentIsEnabled),
        is_password=is_password,
    )


def create_client() -> UiaClient | None:
    """A UI Automation client for the calling thread, or None when there cannot be one."""
    if sys.platform != "win32":
        return None
    try:
        from ctypes import wintypes  # the POINT type the generated UI Automation wrapper expects

        client = _comtypes_client()
        core = client.GetModule("UIAutomationCore.dll")
        try:
            automation = client.CreateObject(core.CUIAutomation8, interface=core.IUIAutomation2)
            # Without these a hung application blocks a look-up for a very long time.
            automation.ConnectionTimeout = CONNECTION_TIMEOUT_MS
            automation.TransactionTimeout = TRANSACTION_TIMEOUT_MS
        except Exception:  # Windows 7 has neither that class nor the timeouts
            automation = client.CreateObject(_CLSID_CUIAUTOMATION, interface=core.IUIAutomation)
        return UiaClient(automation, wintypes.POINT)
    except Exception:
        log.debug("UI Automation is unavailable", exc_info=True)
        return None


def _comtypes_client() -> Any:
    """``comtypes.client`` with the calling thread in the multithreaded apartment.

    UI Automation clients belong on a thread without windows. comtypes initialises COM for
    whichever thread imports it first and takes the mode from ``sys.coinit_flags``, which is
    set only for the duration of the import so that no other thread inherits it. The explicit
    CoInitializeEx covers a comtypes that another thread imported earlier; it fails, and UI
    Automation stays off, on a thread that already is a single-threaded apartment (a GUI thread).
    """
    result = win32.ole32().CoInitializeEx(None, win32.COINIT_MULTITHREADED)
    if result < 0:
        raise OSError(f"CoInitializeEx failed ({result & 0xFFFFFFFF:#010x})")
    unset = object()
    previous = getattr(sys, "coinit_flags", unset)
    setattr(sys, "coinit_flags", win32.COINIT_MULTITHREADED)
    try:
        import comtypes.client
    finally:
        if previous is unset:
            delattr(sys, "coinit_flags")
        else:
            setattr(sys, "coinit_flags", previous)
    return comtypes.client
