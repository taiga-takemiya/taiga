"""The in-memory backend's safety-test helpers: they must play the cases they claim to play."""

from hayate.desktop.base import DesktopBackend, Rect
from hayate.desktop.fake import FakeBackend


def test_owned_windows_are_in_all_windows_only():
    fb = FakeBackend(800, 600)
    main = fb.add_window("1Password", Rect(0, 0, 400, 300), "1Password.exe", pid=77)
    dialog = fb.add_window("Unlock", Rect(100, 100, 200, 100), owner=main)
    tool = fb.add_window("", Rect(0, 0, 800, 600), "overlay.exe", owned=True, activate=False, color=None)
    assert [w.handle for w in fb.list_windows()] == [main.handle]
    assert [w.handle for w in fb.all_windows()] == [tool.handle, dialog.handle, main.handle]
    assert (dialog.app, dialog.pid) == ("1Password.exe", 77)  # an owned window belongs to its owner's process
    assert fb.foreground_window().handle == dialog.handle  # the overlay did not take the focus
    assert fb.capture(Rect(0, 0, 800, 600)).getpixel((700, 500)) == (236, 238, 242)  # color=None paints nothing
    fb.remove_window(dialog.handle)
    assert dialog.handle not in [w.handle for w in fb.all_windows()]


def test_base_backend_defaults():
    fb = FakeBackend(800, 600)
    fb.add_window("メモ帳", Rect(0, 0, 400, 300), "notepad.exe")
    fb.add_window("Dialog", Rect(0, 0, 100, 100), owned=True)
    assert DesktopBackend.all_windows(fb) == fb.list_windows()  # base: the filtered list
    assert DesktopBackend.clipboard_is_private(fb) is False
    assert DesktopBackend.clipboard_is_private(fb, lambda w: True) is False


def test_window_classes_and_item_types_are_kept():
    fb = FakeBackend(800, 600)
    console = fb.add_window("cmd", Rect(0, 0, 400, 300), "cmd.exe", class_name="ConsoleWindowClass")
    assert fb.list_windows()[0].class_name == "ConsoleWindowClass" == console.class_name
    item = fb.add_button(Rect(10, 10, 100, 20), "setup", role="ListItem", item_type="アプリケーション", value="setup.exe")
    assert fb.element_at(20, 20) == item
    assert (item.item_type, item.value, item.role) == ("アプリケーション", "setup.exe", "ListItem")


def test_clipboard_privacy():
    fb = FakeBackend(800, 600)
    vault = fb.add_window("KeePass", Rect(0, 0, 400, 300), "KeePass.exe")
    assert not fb.clipboard_is_private()
    fb.user_copies("hunter2", private=True)
    assert fb.get_clipboard_text() == "hunter2" and fb.clipboard_is_private()
    assert fb.events_of("clipboard") == []  # the human's copy is not an agent event
    fb.user_copies("from the vault", owner=vault)
    assert not fb.clipboard_is_private()  # the backend alone does not know the block list
    assert fb.clipboard_is_private(lambda w: w.app == "KeePass.exe")
    assert not fb.clipboard_is_private(lambda w: False)
    fb.set_clipboard_text("the agent's own text")
    assert not fb.clipboard_is_private(lambda w: True) and fb.clipboard_owner is None


def test_capture_hooks_run_once_before_or_after_the_pixels_are_taken():
    fb = FakeBackend(800, 600)
    fb.on_capture(lambda b: b.fill(Rect(0, 0, 10, 10), (255, 0, 0)))
    fb.on_capture(lambda b: b.fill(Rect(20, 0, 10, 10), (0, 255, 0)), after=True)
    first = fb.capture(Rect(0, 0, 800, 600))
    assert first.getpixel((5, 5)) == (255, 0, 0)  # before: in the picture
    assert first.getpixel((25, 5)) == (236, 238, 242)  # after: not in this picture ...
    assert fb.capture(Rect(0, 0, 800, 600)).getpixel((25, 5)) == (0, 255, 0)  # ... but in the next one
    fb.on_capture(lambda b: b.fill(Rect(40, 0, 10, 10), (0, 0, 255)), region=Rect(0, 0, 100, 100))
    assert fb.capture(Rect(0, 0, 800, 600)).getpixel((45, 5)) == (236, 238, 242)  # other region: not yet
    assert fb.capture(Rect(0, 0, 100, 100)).getpixel((45, 5)) == (0, 0, 255)
    assert fb.capture(Rect(0, 0, 100, 100)).getpixel((45, 5)) == (0, 0, 255)  # once only (pixels stay)
    assert fb.capture_count == 5


def test_moving_minimising_and_the_human_activating_windows():
    fb = FakeBackend(800, 600)
    a = fb.add_window("A", Rect(0, 0, 100, 100), color=(255, 0, 0))
    b = fb.add_window("B", Rect(200, 0, 100, 100), color=(0, 255, 0))
    moved = fb.move_window(a.handle, Rect(400, 300, 100, 100))
    assert moved.rect == Rect(400, 300, 100, 100)
    assert fb.capture(Rect(0, 0, 800, 600)).getpixel((450, 350)) == (255, 0, 0)
    assert fb.set_minimized(b.handle).minimized
    fb.fill(Rect(200, 0, 100, 100), (9, 9, 9))
    assert not fb.set_minimized(b.handle, False).minimized
    assert fb.capture(Rect(0, 0, 800, 600)).getpixel((250, 50)) == (0, 255, 0)  # restored: painted again
    fb.user_activates_window(a.handle)
    assert fb.foreground_window().handle == a.handle and fb.list_windows()[0].handle == a.handle
    assert fb.events_of("focus") == []  # not an agent event


def test_tab_moves_the_focus_along_the_focus_order():
    fb = FakeBackend(800, 600)
    user = fb.add_button(Rect(0, 0, 10, 10), "ユーザー名", role="Edit")
    password = fb.add_button(Rect(0, 20, 10, 10), "パスワード", role="Edit", is_password=True)
    send = fb.add_button(Rect(0, 40, 10, 10), "ログイン")
    assert fb.focused_element() is None
    fb.focus_order = [user, password, send]
    fb.focused = user
    fb.key_down("tab")
    fb.key_up("tab")
    assert fb.focused_element() == password
    fb.type_text("secret\t")
    assert fb.focused_element() == send
    fb.key_down("shift")
    fb.key_down("tab")
    fb.key_up("tab")
    fb.key_up("shift")
    assert fb.focused_element() == password
    fb.focus_order = []
    fb.type_text("\t")
    assert fb.focused_element() == password  # without a focus order Tab changes nothing


def test_window_list_calls_are_counted():
    fb = FakeBackend(800, 600)
    fb.list_windows()
    fb.all_windows()
    assert fb.list_calls == 2


def test_setting_the_clipboard_ends_a_private_copy():
    fb = FakeBackend(800, 600)
    fb.user_copies("pw", private=True)
    assert fb.clipboard_is_private()
    fb.set_clipboard_text("the agent's own text")
    assert not fb.clipboard_is_private()


def test_the_clipboard_sequence_counts_every_change():
    fb = FakeBackend(800, 600)
    start = fb.clipboard_sequence()
    fb.user_copies("口座番号 1234567")
    fb.set_clipboard_text("x")
    assert fb.clipboard_sequence() == start + 2
    assert DesktopBackend.clipboard_sequence(fb) is None  # base: unknown


def test_a_copy_key_copies_only_when_the_application_does():
    fb = FakeBackend(800, 600)
    console = fb.add_window("cmd", Rect(0, 0, 400, 300), "cmd.exe", class_name="ConsoleWindowClass")
    fb.user_copies("the user's text")
    before = fb.clipboard_sequence()
    for key in ("ctrl", "c"):
        fb.key_down(key)
    for key in ("c", "ctrl"):
        fb.key_up(key)
    assert fb.clipboard_sequence() == before and fb.get_clipboard_text() == "the user's text"  # Ctrl+C in a console: interrupt
    fb.copy_handler = lambda b: b.user_copies("selected text", owner=console)
    for key in ("ctrl", "insert"):
        fb.key_down(key)
    for key in ("insert", "ctrl"):
        fb.key_up(key)
    assert fb.clipboard_sequence() == before + 1 and fb.get_clipboard_text() == "selected text"
    for key in ("ctrl", "alt", "c"):  # Ctrl+Alt+C is not a copy key
        fb.key_down(key)
    for key in ("c", "alt", "ctrl"):
        fb.key_up(key)
    assert fb.clipboard_sequence() == before + 1


def test_access_key_controls_double_click_limits_and_translucent_windows():
    fb = FakeBackend(800, 600)
    assert DesktopBackend.access_key_controls(fb) == [] and fb.access_key_controls() == []
    dont = fb.add_button(Rect(10, 10, 80, 20), "保存しない(N)", access_key="Alt+N")
    fb.access_controls = [dont]
    assert fb.access_key_controls() == [dont] and dont.access_key == "Alt+N"
    fb.access_controls = None  # the search ran out of time: "not known", not "nothing"
    assert fb.access_key_controls() is None
    assert DesktopBackend.double_click_limits(fb) == (0.5, 4, 4) == fb.double_click_limits()
    fb.double_click = (0.4, 8, 8)
    assert fb.double_click_limits() == (0.4, 8, 8)
    terminal = fb.add_window("PowerShell", Rect(0, 0, 400, 300), "WindowsTerminal.exe", translucent=True)
    assert terminal.translucent and fb.list_windows()[0].translucent
    assert not fb.add_window("メモ帳", Rect(0, 0, 10, 10), "notepad.exe").translucent


def test_a_text_written_back_onto_the_clipboard_is_as_private_as_it_was():
    """As the Windows backend does: the executor puts the user's text back after a paste."""
    fb = FakeBackend(800, 600)
    vault = fb.add_window("KeePass", Rect(0, 0, 400, 300), "KeePass.exe")
    fb.user_copies("hunter2", private=True)
    fb.set_clipboard_text("a pasted line\nand another")  # the agent's paste
    assert not fb.clipboard_is_private()
    fb.set_clipboard_text("hunter2")  # put back
    assert fb.clipboard_is_private() and fb.get_clipboard_text() == "hunter2"
    fb.user_copies("from the vault", owner=vault)
    fb.set_clipboard_text("x")
    fb.set_clipboard_text("from the vault")
    assert fb.clipboard_owner == vault and fb.clipboard_is_private(lambda w: w.app == "KeePass.exe")
    fb.user_copies("hunter2")  # the user copies the same text again, not privately: that decides
    fb.set_clipboard_text("y")
    fb.set_clipboard_text("hunter2")
    assert not fb.clipboard_is_private()
    assert fb.events_of("clipboard")[-1] == ("clipboard", "hunter2")


def test_a_press_activates_the_window_under_the_pointer():
    fb = FakeBackend(800, 600)
    back = fb.add_window("A", Rect(0, 0, 300, 300))
    dialog = fb.add_window("保存", Rect(50, 50, 100, 100), owner=back)
    front = fb.add_window("B", Rect(400, 0, 300, 300))
    note = fb.add_window("通知", Rect(500, 400, 200, 100), activate=False)
    assert fb.foreground_window().handle == front.handle
    fb.move(200, 250)
    fb.mouse_down()
    fb.mouse_up()
    assert fb.foreground_window().handle == back.handle and fb.list_windows()[0].handle == back.handle
    fb.move(80, 80)  # an owned dialog is activated like any other window
    fb.mouse_down("right")
    fb.mouse_up("right")
    assert fb.foreground_window().handle == dialog.handle
    fb.move(600, 450)  # a notification does not take the focus
    fb.mouse_down()
    fb.mouse_up()
    assert fb.foreground_window().handle == dialog.handle
    fb.move(700, 590)  # nothing there: the active window stays
    fb.mouse_down()
    fb.mouse_up()
    assert fb.foreground_window().handle == dialog.handle and note.handle in [w.handle for w in fb.list_windows()]


def test_a_window_can_change_its_title():
    fb = FakeBackend(800, 600)
    tab = fb.add_window("新しいタブ - Google Chrome", Rect(0, 0, 400, 300), "chrome.exe")
    assert fb.set_title(tab.handle, "Example - Google Chrome").title == "Example - Google Chrome"
    assert fb.foreground_window().title == "Example - Google Chrome" and fb.foreground_window().handle == tab.handle
