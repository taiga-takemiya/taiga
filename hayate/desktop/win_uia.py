"""UI Automation look-ups: what control is under a point, what control has the focus, which
controls an access key can press.

Windows only and best effort. ``create_client`` returns None when comtypes or UI Automation
cannot be used, and a look-up never raises: callers treat "no answer" as normal. The pure
parts (role names, when to report a control's parent, what Chromium answers before its
accessibility tree exists) import on any OS for the unit tests.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from dataclasses import replace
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

#: What a Chromium window answers with before its accessibility tree exists: no element, or an
#: element that fills the window under the point, either a pane with one of these names
#: (children or not) or a pane or document without children. Chrome and Edge both answered
#: with an unnamed pane on the test machines. Anything smaller is page content, also when it
#: is an empty container: Chromium exposes every generic <div> as a group, an icon made of
#: one for instance.
PLACEHOLDER_PANE_NAMES = frozenset({"", "Chrome Legacy Window"})
PLACEHOLDER_ROLES = frozenset({"Pane", "Document"})
PLACEHOLDER_SHARE = 0.5  # of the window under the point that a placeholder covers at least

#: List entries, and the roles of what they are made of in Explorer: the icon and the text of
#: each column ("Edit" elements named after the column in the details view). A point on such a
#: part stands for the entry when the entry has an item type: that is what opening it opens.
ITEM_ROLES = frozenset({"ListItem", "DataItem"})
ITEM_PART_ROLES = frozenset({"", "Text", "Image", "Edit"})

#: Explorer does not name the type of its entries itself (ItemType stayed empty on Windows
#: Server 2022), but its details view makes each column of an entry a child named after the
#: column ("Name", "Date modified" were seen there), with the text as its value: the type
#: column says "Windows バッチ ファイル". It is recognised by the property it shows or, failing
#: that, by its name.
TYPE_COLUMN_IDS = frozenset({"System.ItemTypeText"})
TYPE_COLUMN_NAMES = frozenset({"type", "種類"})
_COLUMN_LIMIT = 16  # children of an entry looked at for its type column

_VALUE_ROLES = frozenset({"Edit", "ComboBox"})
_UIA_BOUNDING_RECTANGLE_PROPERTY = 30001  # UIA_BoundingRectanglePropertyId
_UIA_CONTROL_TYPE_PROPERTY = 30003  # UIA_ControlTypePropertyId
_UIA_NAME_PROPERTY = 30005  # UIA_NamePropertyId
_UIA_ACCESS_KEY_PROPERTY = 30007  # UIA_AccessKeyPropertyId
_UIA_IS_ENABLED_PROPERTY = 30010  # UIA_IsEnabledPropertyId
_UIA_VALUE_VALUE_PROPERTY = 30045  # UIA_ValueValuePropertyId
_TREE_SCOPE_DESCENDANTS = 4  # TreeScope_Descendants
_ELEMENT_MODE_NONE = 0  # AutomationElementMode_None: cached properties only, no reference back to the program
_CLSID_CUIAUTOMATION = "{ff48dba4-60ef-4201-aa87-54103eef594e}"
_TEXT_LIMIT = 200

#: The controls an access key presses: Button, SplitButton, CheckBox, MenuItem.
ACCESS_KEY_CONTROL_TYPES = (50000, 50031, 50002, 50011)
_MENU_CONTAINERS = frozenset({50009, 50010})  # Menu, MenuBar
_MENU_ITEM = 50011
#: What lies between a menu and a control inside it: its entries (an entry holds the buttons of
#: Edge's zoom row) and groups (Office's paste options).
_MENU_INSIDES = frozenset({_MENU_ITEM, 50026})  # MenuItem, Group
_MENU_DEPTH = 4  # ancestors of the focused control looked at for the menu it lies in
_UNKNOWN_MENU = object()  # the focus lies inside a menu that was not reached
#: How long the caller of ``access_key_controls`` waits: it runs before a key press.
ACCESS_KEY_BUDGET_S = 0.15
ACCESS_KEY_LIMIT = 2000  # controls read at most: a window with more gets none reported
_ACCESS_KEY_TEXT_LIMIT = 32

CONNECTION_TIMEOUT_MS = 1000
TRANSACTION_TIMEOUT_MS = 1500
SLOW_QUERY_S = 0.8
SKIP_SLOW_PROCESS_S = 60.0
#: How long to keep asking a Chromium window that has no accessibility tree yet, and how often.
#: On the test machines the button of a page that had just opened was there after 0.3 s in
#: Chrome and after 0.3 s or 1.8 s in Edge, whose look-ups once ran into the timeout meanwhile.
#: The wait ends when the tree is there; a fruitless one costs this much, once a minute at most.
TREE_WAIT_S = 3.0
TREE_POLL_S = 0.05


def role_for_control_type(control_type: int) -> str:
    """Role name for a UI Automation control type id; "" for ids this module does not know."""
    return CONTROL_TYPE_ROLES.get(control_type, "")


def wants_parent(role: str, name: str) -> bool:
    """An unnamed passive element is probably the inside of a button: look at its parent."""
    return not name and role in PASSIVE_ROLES


def is_chromium_window(class_name: str) -> bool:
    """A window of a Chromium-based program: Chrome, Edge, Electron applications, WebView2.

    Web content lives in a "Chrome_RenderWidgetHostHWND" child; the frames are
    "Chrome_WidgetWin_<n>" windows.
    """
    return class_name == "Chrome_RenderWidgetHostHWND" or class_name.startswith("Chrome_WidgetWin_")


def fills_window(rect: Rect | None, window: Rect) -> bool:
    """Whether an element covers at least half of ``window``, as Chromium's placeholder does.

    An element without a size counts too: it cannot be the control the user sees there.
    """
    if rect is None:
        return True
    overlap = rect.intersection(window)
    return overlap is not None and overlap.area >= window.area * PLACEHOLDER_SHARE


def is_placeholder(info: ElementInfo | None, window: Rect, has_children: Callable[[], bool]) -> bool:
    """Whether the answer of a Chromium window is what it gives before its accessibility tree exists.

    ``window`` is where the window under the point (or in front) is; ``has_children`` is only
    asked when it decides, since it costs another round trip to the browser.
    """
    if info is None:
        return True
    if not fills_window(info.rect, window):
        return False
    if info.role == "Pane" and info.name in PLACEHOLDER_PANE_NAMES:
        return True
    return info.role in PLACEHOLDER_ROLES and not has_children()


class UiaClient:
    """IUIAutomation for the thread that created it, with a time budget per process.

    The look-ups run before every click, so a process that keeps answering slowly is left
    alone for a while. One slow answer is forgiven: a program prepares its accessibility
    data on the first request. Skipping it for a minute right away is the likely reason why
    a freshly started browser sometimes went without the check of its buttons on the test
    machines.

    Chromium builds its accessibility tree only once a client asks for it, and the tree
    arrives a moment later; until then a look-up finds a placeholder that fills the window
    (an unnamed pane, the "Chrome Legacy Window" pane, an empty document) instead of the
    button under the pointer (``is_placeholder``). For a Chromium window the client therefore
    asks again for a little while when the answer looks like one, also when a look-up runs
    into the timeout meanwhile. A window that never builds a tree is not waited for again for
    a minute.
    """

    def __init__(self, automation: Any, point_type: Any) -> None:
        self._automation = automation
        self._walker = automation.ControlViewWalker
        self._point_type = point_type
        self._slow: set[int] = set()  # processes whose latest answer was slow
        self._skip_until: dict[int, float] = {}
        self._no_wait_until: dict[int, float] = {}  # Chromium processes that built no tree when asked
        self._key_search: threading.Thread | None = None  # the latest search of ``access_key_controls``

    def element_at(self, x: int, y: int, pid: int, chromium_window: Rect | None = None) -> ElementInfo | None:
        """Control at a screen point; ``pid`` owns the window there (for the time budget).

        ``chromium_window``: where that window is, if it belongs to a Chromium-based program
        (``is_chromium_window``); such a window may answer with a placeholder at first.
        """
        point = self._point_type(x, y)
        return self._query(pid, lambda: self._automation.ElementFromPoint(point), chromium_window, at_point=True)

    def focused_element(self, pid: int, chromium_window: Rect | None = None) -> ElementInfo | None:
        """Control with the keyboard focus; ``pid`` owns the foreground window, and ``chromium_window``
        is where that one is if it belongs to a Chromium-based program."""
        return self._query(pid, lambda: self._automation.GetFocusedElement(), chromium_window, at_point=False)

    def access_key_controls(
        self, window: int, pid: int, *, menu: bool = False, dpi_context: int | None = None
    ) -> list[ElementInfo] | None:
        """The enabled buttons, split buttons, check boxes and menu items in ``window``, each with
        its access key (UIA AccessKey, "Alt+N" or "N"), name, role and box.

        ``menu``: ``window`` is a pop-up menu. Otherwise a menu that has the keyboard focus or
        holds the control that has it takes the place of ``window``, since letters go to it:
        the menus of WinUI, Chromium and Office programs are no "#32768" windows, and neither
        is the menu bar of a classic program after Alt. The menu is looked for above the focus
        through menu entries and groups, a few levels up (``_menu_of_focus``); where the focus
        lies in a menu entry but that menu is not reached, the answer is None rather than the
        window's controls, which would pass for the menu's. ``pid`` owns ``window``; a process
        that answers UI Automation slowly (see the class) is not asked. ``dpi_context``: the
        caller's DPI awareness (``win32.thread_dpi_context``), which the helper thread below
        borrows so that the boxes come in the caller's pixels.

        One FindAll with a cache request finds the controls and fetches their properties in a
        single call to the program, AccessKey included. A browser can have thousands of
        elements, and the caller is about to press a key, so the search runs on a helper thread
        and the caller waits ``ACCESS_KEY_BUDGET_S`` at most. A search that is still running
        when the next one is asked for is not joined by a second one.

        All of them or none: a list that misses a control would pass for the whole one, and a
        letter whose control is missing would seem to press nothing. A list is therefore always
        complete, [] when the search ran to its end and found no such control. None means "not
        known" (the caller asks before a key that may choose one): the process is skipped, an
        earlier search still runs, the search takes longer than the budget, fails (the window
        has gone, a control cannot be read), finds more than ``ACCESS_KEY_LIMIT``, or the menu
        that has the focus is not reached. The process id and the reason are logged, never a
        control's name.
        """
        automation = self._automation
        if automation is None or self._skip_until.get(pid, 0.0) > time.monotonic():
            return None
        if self._key_search is not None and self._key_search.is_alive():
            log.info("Access keys: the previous search in process %d is still running; not known", pid)
            return None
        whole: list[list[ElementInfo]] = []  # the controls, put there in one piece once all are read
        walker = self._walker

        def search() -> None:
            ole32 = win32.ole32()
            initialised = ole32.CoInitializeEx(None, win32.COINIT_MULTITHREADED) >= 0  # this worker's apartment
            try:
                with win32.borrowed_dpi_awareness(dpi_context):  # a new thread has the process's awareness
                    controls = _find_access_key_controls(automation, walker, window, menu, pid)
                if controls is not None:
                    whole.append(controls)
            except Exception:  # COM errors, timeouts, windows that closed: all mean "no answer"
                log.debug("The search for access keys failed; not known", exc_info=True)
            finally:
                if initialised:
                    ole32.CoUninitialize()

        thread = self._key_search = threading.Thread(target=search, name="hayate-access-keys", daemon=True)
        thread.start()
        thread.join(ACCESS_KEY_BUDGET_S)
        if thread.is_alive():
            log.info("Access keys: the search in process %d took longer than %.2f s; not known", pid, ACCESS_KEY_BUDGET_S)
            return None
        return whole[0] if whole else None

    def close(self) -> None:
        """Let go of the COM objects. COM itself stays initialised: the thread may still use it."""
        self._automation = self._walker = None

    def _query(self, pid: int, find: Callable[[], Any], chromium_window: Rect | None, at_point: bool) -> ElementInfo | None:
        if self._automation is None or self._skip_until.get(pid, 0.0) > time.monotonic():
            return None
        if self._no_wait_until.get(pid, 0.0) > time.monotonic():
            chromium_window = None  # it built no tree when asked a moment ago: take what it answers
        info, placeholder, elapsed = self._look_up(find, chromium_window, at_point)
        # A slow first answer is normal while Chromium sets up its accessibility; a slow failure
        # is a program that does not answer, and asking it again would only add to the delay.
        if placeholder and (info is not None or elapsed <= SLOW_QUERY_S):
            info, elapsed = self._wait_for_tree(pid, lambda: self._look_up(find, chromium_window, at_point), info)
        if elapsed <= SLOW_QUERY_S:
            self._slow.discard(pid)
        elif pid in self._slow:  # slow twice in a row, and again whenever it is still slow afterwards
            self._skip_until[pid] = time.monotonic() + SKIP_SLOW_PROCESS_S
            log.info("UI Automation took %.1f s for process %d again; skipping it for %.0f s", elapsed, pid, SKIP_SLOW_PROCESS_S)
        else:
            self._slow.add(pid)
        return info

    def _look_up(
        self, find: Callable[[], Any], chromium_window: Rect | None, at_point: bool
    ) -> tuple[ElementInfo | None, bool, float]:
        """One look-up: the answer, whether it looks like Chromium's placeholder, and its duration."""
        started = time.monotonic()
        try:
            element = find()
            info = self._describe(element, at_point) if element else None
            placeholder = chromium_window is not None and is_placeholder(
                info, chromium_window, lambda: bool(self._walker.GetFirstChildElement(element))
            )
        except Exception:  # COM errors, timeouts, elements that vanished: all mean "no answer"
            log.debug("UI Automation look-up failed", exc_info=True)
            info, placeholder = None, chromium_window is not None
        return info, placeholder, time.monotonic() - started

    def _wait_for_tree(
        self, pid: int, look_up: Callable[[], tuple[ElementInfo | None, bool, float]], first: ElementInfo | None
    ) -> tuple[ElementInfo | None, float]:
        """Ask again until Chromium's accessibility tree is there; the first look-up asked it to build one.

        A look-up that runs into the timeout meanwhile does not end the wait: the browser is
        busy building the tree. Returns the last answer and how long its look-up took (for the
        time budget).
        """
        answer = (first.role or "no role") if first is not None else "none"
        log.debug("No accessibility tree yet in process %d (answer: %s); asking again", pid, answer)
        started = time.monotonic()
        info, elapsed = first, 0.0
        while time.monotonic() - started < TREE_WAIT_S:
            time.sleep(TREE_POLL_S)
            info, placeholder, elapsed = look_up()
            if not placeholder:
                log.debug("The accessibility tree of process %d arrived after %.2f s", pid, time.monotonic() - started)
                return info, elapsed
        self._no_wait_until[pid] = time.monotonic() + SKIP_SLOW_PROCESS_S
        log.info(
            "Process %d built no accessibility tree within %.1f s; not waiting for one for %.0f s",
            pid, TREE_WAIT_S, SKIP_SLOW_PROCESS_S,
        )  # fmt: skip
        return info, elapsed

    def _describe(self, element: Any, at_point: bool) -> ElementInfo:
        """The element, or its parent when that is what the user sees as the control.

        An unnamed passive element is probably the inside of a button. Under a point, a part
        of a list entry with an item type stands for the entry (``ITEM_PART_ROLES``). A list
        entry that names no item type gets the one its type column shows.
        """
        info = _read(element)
        inside = wants_parent(info.role, info.name)
        part = at_point and info.role in ITEM_PART_ROLES
        if inside or part:
            parent = self._walker.GetParentElement(element)
            role = role_for_control_type(int(parent.CurrentControlType)) if parent else ""
            if (inside and role in ACTIONABLE_ROLES) or (part and role in ITEM_ROLES):
                parent_info = self._with_type_column(parent, _read(parent))
                if inside or parent_info.item_type:
                    return parent_info
        return self._with_type_column(element, info)

    def _with_type_column(self, element: Any, info: ElementInfo) -> ElementInfo:
        """``info`` of a list entry that names no item type, with the text of its type column."""
        if info.item_type or info.role not in ITEM_ROLES:
            return info
        item_type = self._type_column(element)
        return replace(info, item_type=item_type) if item_type else info

    def _type_column(self, entry: Any) -> str:
        """The text in the type column of a list entry; "" where it shows none (a view without columns).

        Best effort, like the item type itself: a failure here must not cost the answer.
        """
        try:
            child = self._walker.GetFirstChildElement(entry)
            for _ in range(_COLUMN_LIMIT):
                if not child:
                    break
                if _is_type_column(child):
                    text = child.GetCurrentPropertyValue(_UIA_VALUE_VALUE_PROPERTY)
                    return text.strip()[:_TEXT_LIMIT] if isinstance(text, str) else ""
                child = self._walker.GetNextSiblingElement(child)
        except Exception:
            log.debug("The type column of a list entry could not be read", exc_info=True)
        return ""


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
        item_type=_item_type(element),
    )


def _find_access_key_controls(automation: Any, walker: Any, window: int, menu: bool, pid: int) -> list[ElementInfo] | None:
    """The search of ``UiaClient.access_key_controls``, on its helper thread: every control it
    finds ([] for none), None when what the keys can press is not known (the menu that has the
    focus is not reached, the window has gone, more than ``ACCESS_KEY_LIMIT`` controls), and an
    exception when one of them cannot be read; never a part of them. The COM objects are let
    go of when this returns, on the thread that used them.
    """
    root = None
    if not menu:
        try:  # a menu that has the focus, or holds the control that has it, gets the letters
            root = _menu_of_focus(automation, walker)
        except Exception:  # no focus to be found: the window it is
            log.debug("The focus could not be looked at for an open menu", exc_info=True)
        if root is _UNKNOWN_MENU:  # the window's controls would pass for the menu's
            log.debug("Access keys: the focus lies in a menu that was not found; not known")
            return None
    if root is None:
        root = automation.ElementFromHandle(window)
    if not root:  # the window closed meanwhile: whatever gets the keys now was not searched
        log.debug("Access keys: the window of process %d is gone; not known", pid)
        return None
    request = automation.CreateCacheRequest()
    for property_id in (
        _UIA_CONTROL_TYPE_PROPERTY, _UIA_NAME_PROPERTY, _UIA_ACCESS_KEY_PROPERTY,
        _UIA_BOUNDING_RECTANGLE_PROPERTY, _UIA_IS_ENABLED_PROPERTY,
    ):  # fmt: skip
        request.AddProperty(property_id)
    request.AutomationElementMode = _ELEMENT_MODE_NONE
    kind = None
    for control_type in ACCESS_KEY_CONTROL_TYPES:
        this = automation.CreatePropertyCondition(_UIA_CONTROL_TYPE_PROPERTY, control_type)
        kind = this if kind is None else automation.CreateOrCondition(kind, this)
    # A VARIANT_BOOL: the integer 1 would match no element at all.
    condition = automation.CreateAndCondition(kind, automation.CreatePropertyCondition(_UIA_IS_ENABLED_PROPERTY, True))
    elements = root.FindAllBuildCache(_TREE_SCOPE_DESCENDANTS, condition, request)
    if not elements:  # no match may come back as no array at all: a complete search that found none
        return []
    count = int(elements.Length)
    if count > ACCESS_KEY_LIMIT:  # reading them all would take longer than the caller waits
        log.info("Access keys: process %d has more than %d such controls; not known", pid, ACCESS_KEY_LIMIT)
        return None
    return [_read_cached(elements.GetElement(index)) for index in range(count)]


def _menu_of_focus(automation: Any, walker: Any) -> Any:
    """The menu or menu bar that gets the letters, found from the control that has the focus: that
    control itself, its parent, or a menu further up through menu entries and groups (at most
    ``_MENU_DEPTH`` ancestors, one call to the program each). None where the focus lies in no
    menu: the walk left the entries and groups, or found nothing above them. ``_UNKNOWN_MENU``
    where it went through a menu entry, so lies in a menu, and did not reach that menu: deeper
    down than the walk goes, or a step of it failed.
    """
    kinds = automation.CreateCacheRequest()
    kinds.AddProperty(_UIA_CONTROL_TYPE_PROPERTY)
    element = automation.GetFocusedElementBuildCache(kinds)
    in_entry = False
    for depth in range(_MENU_DEPTH + 1):
        if not element:
            return None
        kind = int(element.CachedControlType)
        if kind in _MENU_CONTAINERS:
            return element
        if depth and kind not in _MENU_INSIDES:  # a toolbar, a pane, the window: no menu holds the focus
            return None
        in_entry = in_entry or kind == _MENU_ITEM
        if depth == _MENU_DEPTH:
            break
        try:
            element = walker.GetParentElementBuildCache(element, kinds)
        except Exception:
            if not in_entry:
                raise
            log.debug("Access keys: a step up from the focus failed inside a menu", exc_info=True)
            return _UNKNOWN_MENU
    return _UNKNOWN_MENU if in_entry else None


def _read_cached(element: Any) -> ElementInfo:
    """An element of the access-key search, from its cached properties alone (it has no live reference)."""
    box = element.CachedBoundingRectangle
    width, height = box.right - box.left, box.bottom - box.top
    key = element.CachedAccessKey
    return ElementInfo(
        name=(element.CachedName or "")[:_TEXT_LIMIT],
        role=role_for_control_type(int(element.CachedControlType)),
        rect=Rect(box.left, box.top, width, height) if width > 0 and height > 0 else None,
        enabled=bool(element.CachedIsEnabled),
        access_key=key.strip()[:_ACCESS_KEY_TEXT_LIMIT] if isinstance(key, str) else "",
    )


def _is_type_column(element: Any) -> bool:
    try:
        automation_id = element.CurrentAutomationId
    except Exception:  # then the name decides
        automation_id = None
    if isinstance(automation_id, str) and automation_id in TYPE_COLUMN_IDS:
        return True
    name = element.CurrentName
    return isinstance(name, str) and name.strip().casefold() in TYPE_COLUMN_NAMES


def _item_type(element: Any) -> str:
    """What kind of item the element is, in the program's words ("アプリケーション"); "" if it does not say.

    A property few programs set: its failure must not cost the rest of the answer.
    """
    try:
        item_type = element.CurrentItemType
    except Exception:
        return ""
    return item_type.strip()[:_TEXT_LIMIT] if isinstance(item_type, str) else ""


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
