import io

from PIL import Image

from hayate.agent.observe import (
    ScreenObserver,
    changed_fraction,
    signature,
    subtract_rect,
    visible_parts,
    window_at,
)
from hayate.desktop.base import Monitor, Rect
from hayate.desktop.fake import FakeBackend
from hayate.safety.policy import Policy


def area(rects):
    return sum(r.area for r in rects)


def test_subtract_rect_cases():
    a = Rect(0, 0, 100, 100)
    assert subtract_rect(a, Rect(200, 200, 10, 10)) == [a]
    assert subtract_rect(a, Rect(-10, -10, 200, 200)) == []
    parts = subtract_rect(a, Rect(25, 25, 50, 50))
    assert len(parts) == 4 and area(parts) == 100 * 100 - 50 * 50
    parts = subtract_rect(a, Rect(50, -10, 100, 200))
    assert parts == [Rect(0, 0, 50, 100)]
    for p in subtract_rect(a, Rect(10, 10, 30, 200)):
        assert p.intersection(Rect(10, 10, 30, 200)) is None


def test_visible_parts_respects_clip_and_covers():
    clip = Rect(0, 0, 1000, 1000)
    target = Rect(900, 900, 200, 200)
    assert visible_parts(target, [], clip) == [Rect(900, 900, 100, 100)]
    assert visible_parts(target, [Rect(0, 0, 2000, 2000)], clip) == []
    assert visible_parts(Rect(2000, 0, 10, 10), [], clip) == []
    parts = visible_parts(Rect(0, 0, 100, 100), [Rect(0, 0, 50, 100), Rect(50, 0, 50, 50)], clip)
    assert parts == [Rect(50, 50, 50, 50)]


def test_changed_fraction():
    a = Image.new("L", (100, 100), 0)
    b = a.copy()
    assert changed_fraction(a, b) == 0.0
    b.paste(255, (0, 0, 10, 10))
    assert abs(changed_fraction(a, b) - 0.01) < 1e-9
    c = Image.new("L", (100, 100), 10)  # faint global change is below the delta
    assert changed_fraction(a, c) == 0.0
    assert changed_fraction(a, Image.new("L", (50, 50), 0)) == 1.0


def test_signature_is_small_grey():
    sig = signature(Image.new("RGB", (1920, 1080), (10, 20, 30)))
    assert sig.mode == "L" and sig.size == (480, 270)


def test_observation_scales_and_maps_coordinates():
    fb = FakeBackend(1920, 1080)
    obs = ScreenObserver(fb, Policy()).observe()
    assert obs.image_size == (1459, 821)
    assert obs.image.size == (1459, 821)
    assert Image.open(io.BytesIO(obs.jpeg)).size == (1459, 821)
    assert obs.frame.size == (1920, 1080)
    assert obs.viewport.to_screen(0, 0) == (0, 0)
    sx, sy = obs.viewport.to_screen(729, 410)
    assert abs(sx - 960) <= 2 and abs(sy - 540) <= 2


def test_saver_and_max_quality():
    fb = FakeBackend(2560, 1440)
    assert ScreenObserver(fb, Policy(), quality="saver").observe().image_size == (1456, 819)
    w, h = ScreenObserver(fb, Policy(), quality="max").observe().image_size
    assert (w, h) == (1988, 1118)  # Claude Code would shrink anything over 2000 px behind our back


def test_hidpi_auto_quality_uses_logical_size():
    fb = FakeBackend(3840, 2160, scale=2.0)
    assert ScreenObserver(fb, Policy()).observe().image_size == (1459, 821)


def test_protected_window_is_blanked_but_only_where_visible():
    fb = FakeBackend(1000, 800)
    fb.add_window("1Password", Rect(100, 100, 400, 400), "1Password.exe", color=(255, 0, 0))
    fb.add_window("メモ帳", Rect(300, 100, 400, 400), "notepad.exe", color=(0, 255, 0))  # in front, covers right half
    observer = ScreenObserver(fb, Policy(["1Password"]), quality="max")
    obs = observer.observe()
    assert obs.image.getpixel((150, 300)) == (38, 38, 42)  # visible part of the vault is hidden
    assert obs.image.getpixel((500, 300)) == (0, 255, 0)  # notepad on top stays visible
    assert obs.frame.getpixel((150, 300)) == (255, 0, 0)  # private frame is untouched
    assert area(obs.masked) == 200 * 400
    text = observer.describe(obs)
    assert "1Password" not in text
    assert "protected app" in text
    assert "blanked out" in text


def test_own_windows_are_ignored():
    fb = FakeBackend(1000, 800)
    app = fb.add_window("メモ帳", Rect(0, 0, 500, 500), "notepad.exe", pid=10)
    fb.add_window("Hayate", Rect(600, 600, 300, 100), "python.exe", pid=4242)  # our panel, foreground
    observer = ScreenObserver(fb, Policy(), own_pid=4242)
    obs = observer.observe()
    assert [w.title for w in obs.windows] == ["メモ帳"]
    assert obs.foreground is not None and obs.foreground.handle == app.handle
    assert "Hayate" not in observer.describe(obs)


def test_own_rects_are_painted_when_capture_exclusion_is_unavailable():
    fb = FakeBackend(1000, 800)
    fb.supports_capture_exclusion = False
    observer = ScreenObserver(fb, Policy(), quality="max", own_rects=lambda: [Rect(700, 600, 200, 100)])
    obs = observer.observe()
    assert obs.image.getpixel((800, 650)) == (120, 124, 132)
    text = observer.describe(obs)
    assert "own panel" in text and "never mention it" in text
    assert "protected app" not in text  # the grey block is not presented as somebody else's window
    fb.supports_capture_exclusion = True
    hidden = observer.observe()
    assert hidden.image.getpixel((800, 650)) != (120, 124, 132)
    assert "own panel" not in observer.describe(hidden)


def test_the_own_panel_and_a_protected_app_are_described_separately():
    fb = FakeBackend(1000, 800)
    fb.supports_capture_exclusion = False
    fb.add_window("1Password", Rect(100, 100, 300, 300), "1Password.exe", color=(255, 0, 0))
    observer = ScreenObserver(fb, Policy(["1Password"]), quality="max", own_rects=lambda: [Rect(700, 600, 200, 100)])
    obs = observer.observe()
    text = observer.describe(obs)
    assert "1 area(s) are blanked out (protected apps)" in text
    assert "own panel" in text
    assert len(obs.masked) == 2 and len(obs.own) == 1


def test_monitor_follows_the_active_window():
    mons = [Monitor(0, Rect(0, 0, 1000, 800), True), Monitor(1, Rect(1000, 0, 1000, 800), False)]
    fb = FakeBackend(monitors=mons)
    fb.user_moves_mouse(100, 100)
    observer = ScreenObserver(fb, Policy())
    assert observer.observe().monitor.index == 0  # nothing open: where the pointer is
    fb.add_window("右の画面", Rect(1100, 100, 500, 500), "app.exe")
    second = observer.observe()
    assert second.monitor.index == 1
    assert second.region == Rect(1000, 0, 1000, 800)
    assert "display 2 of 2" in observer.describe(second)
    observer.configure(target_monitor="0")
    assert observer.observe().monitor.index == 0


def test_describe_lists_windows_once_and_reports_pointer():
    fb = FakeBackend(1000, 800)
    fb.add_window("受信トレイ - Outlook", Rect(0, 0, 900, 700), "olk.exe")
    fb.add_window("無題 - メモ帳", Rect(50, 50, 400, 300), "notepad.exe")
    fb.user_moves_mouse(500, 400)
    observer = ScreenObserver(fb, Policy(), quality="max")
    first = observer.observe()
    text = observer.describe(first)
    assert 'Active window: "無題 - メモ帳" (notepad.exe).' in text
    assert "Open windows, front to back" in text and "Outlook" in text
    assert "Pointer: (500, 400)." in text
    again = observer.observe()
    text2 = observer.describe(again, first)
    assert "Open windows" not in text2
    assert "Change since your previous screenshot: none visible." in text2
    fb.add_window("電卓", Rect(600, 100, 200, 300), "calc.exe")
    text3 = observer.describe(observer.observe(), again)
    assert "Open windows" in text3 and "電卓" in text3


def test_window_at_uses_z_order_and_skips_minimized():
    fb = FakeBackend(1000, 800)
    back = fb.add_window("back", Rect(0, 0, 500, 500))
    front = fb.add_window("front", Rect(100, 100, 100, 100))
    assert window_at(fb.list_windows(), 150, 150).handle == front.handle
    assert window_at(fb.list_windows(), 50, 50).handle == back.handle
    assert window_at(fb.list_windows(), 900, 700) is None


def test_zoom_enlarges_and_hides_protected_content():
    fb = FakeBackend(1000, 800)
    fb.add_window("KeePass", Rect(0, 0, 200, 200), "KeePass.exe", color=(255, 0, 0))
    observer = ScreenObserver(fb, Policy(["KeePass"]), quality="max")
    obs = observer.observe()
    jpeg, (w, h) = observer.zoom(obs, 0, 0, 400, 300)
    img = Image.open(io.BytesIO(jpeg))
    assert img.size == (w, h) == (1200, 900)
    r, g, b = img.getpixel((60, 60))
    assert r < 80 and g < 80  # the vault area is dark, not red


def test_patch_changed_thresholds():
    from PIL import ImageDraw

    from hayate.agent.observe import patch_changed

    base = Image.new("RGB", (72, 40), (255, 255, 255))
    assert not patch_changed(base, base.copy())
    caret = base.copy()
    ImageDraw.Draw(caret).line((30, 10, 30, 28), fill=(0, 0, 0), width=1)  # blinking text caret
    assert not patch_changed(base, caret)
    text = base.copy()
    d = ImageDraw.Draw(text)
    for y in (8, 20, 32):  # a few lines of thin dark strokes, like menu text appearing
        d.line((4, y, 66, y), fill=(20, 20, 20), width=1)
    assert patch_changed(base, text)
    faint = Image.new("RGB", (72, 40), (236, 238, 242))  # whole area changed slightly (new surface)
    assert patch_changed(base, faint)
    noise = Image.new("RGB", (72, 40), (252, 253, 254))  # rendering noise
    assert not patch_changed(base, noise)
    hue = Image.new("RGB", (72, 40), (0, 0, 255))
    same_luma = Image.new("RGB", (72, 40), (29, 29, 29))
    assert patch_changed(hue, same_luma)  # same brightness, different colour
    assert patch_changed(base, Image.new("RGB", (10, 10)))
