"""動作チェック (hayate/selftest.py): thorough, isolated per check, and it never touches anything."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from hayate import selftest
from hayate.agent import auth
from hayate.agent.auth import AuthStatus
from hayate.config import SettingsStore
from hayate.desktop import factory
from hayate.desktop.base import BackendError
from hayate.desktop.fake import FakeBackend, demo_desktop
from hayate.selftest import Check, format_report, run_selftest
from hayate.ui import shell_strings as T

on_windows = sys.platform == "win32"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("HAYATE_HOME", str(tmp_path))
    return SettingsStore(tmp_path / "settings.json")


@pytest.fixture
def backend(monkeypatch):
    """The demo desktop instead of the real one, kept so the test can see what was done to it."""
    made = demo_desktop()
    monkeypatch.setattr(factory, "create_backend", lambda: made)
    return made


@pytest.fixture
def no_cli(monkeypatch):
    """No Claude Code: the self-test must not start the real one in unit tests."""
    monkeypatch.setattr(auth, "find_cli", lambda: None)


@pytest.fixture
def signed_in(monkeypatch):
    state = {"status": AuthStatus("claude", logged_in=True, method="claude.ai", provider="firstParty", subscription="max")}
    monkeypatch.setattr(auth, "find_cli", lambda: "claude")
    monkeypatch.setattr(auth, "auth_status", lambda cli=None, timeout=20.0: state["status"])
    monkeypatch.setattr(selftest, "_cli_version", lambda cli: "2.1.350 (Claude Code)")
    return state


def by_name(checks: list[Check]) -> dict[str, Check]:
    return {check.name: check for check in checks}


# ====================================================================== report
def test_report_has_one_line_per_check_and_advice_at_the_end():
    report = format_report([
        Check("OS", "ok", "Windows（ビルド 22631）"),
        Check("サインイン", "fail", "サインインしていません", "ハヤテを起動して「サインイン」を押してください。"),
        Check("マイク", "warn", "見つかりません", "マイクを接続してください。"),
        Check("マウス操作", "skip", "未実施"),
        Check("Python", "ok"),
    ])
    lines = report.splitlines()
    assert lines[0] == "ハヤテ 動作チェック"
    assert lines[1:6] == [
        "✓ OS: Windows（ビルド 22631）",
        "✗ サインイン: サインインしていません",
        "! マイク: 見つかりません",
        "– マウス操作: 未実施",
        "✓ Python",
    ]
    assert "要対応 1 件、注意 1 件" in lines
    advice = lines[lines.index("対処方法") + 1:]
    assert advice == [
        "✗ サインイン: ハヤテを起動して「サインイン」を押してください。",
        "! マイク: マイクを接続してください。",
    ]


def test_report_without_problems_says_so():
    report = format_report([Check("OS", "ok", "Windows"), Check("マウス操作", "skip", "未実施")])
    assert report.splitlines()[-1] == "問題は見つかりませんでした。"
    assert "対処方法" not in report


# =================================================================== isolation
def test_a_crashing_check_does_not_stop_the_others(store, monkeypatch, caplog):
    def crash(ctx):
        raise RuntimeError("driver exploded\nwith details")

    monkeypatch.setattr(selftest, "_CHECKS", (
        ("最初", lambda ctx: Check("最初", "ok")),
        ("壊れたチェック", crash),
        ("二つ", lambda ctx: [Check("二つ目", "ok"), Check("三つ目", "warn", "注意", "こうしてください")]),
    ))
    checks = run_selftest(store=store)
    assert [(c.name, c.status) for c in checks] == [("最初", "ok"), ("壊れたチェック", "fail"), ("二つ目", "ok"), ("三つ目", "warn")]
    assert checks[1].detail == "エラー: driver exploded with details"  # one line, readable
    assert "self-test check 壊れたチェック crashed" in caplog.text


def test_a_hanging_desktop_check_is_reported_and_the_rest_still_runs(store, monkeypatch):
    release = threading.Event()

    def hang(ctx):
        return ctx.desktop.call(lambda: release.wait(30.0), timeout=0.05)

    def later(ctx):
        ctx.desktop.call(lambda: None)
        return Check("あとの画面チェック", "ok")

    monkeypatch.setattr(selftest, "_CHECKS", (
        ("止まるチェック", hang),
        ("あとの画面チェック", later),
        ("画面を使わないチェック", lambda ctx: Check("画面を使わないチェック", "ok")),
    ))
    started = time.monotonic()
    try:
        checks = run_selftest(store=store)
    finally:
        release.set()
    assert time.monotonic() - started < 5.0  # it did not wait for the stuck thread
    assert [(c.name, c.status) for c in checks] == [
        ("止まるチェック", "fail"), ("あとの画面チェック", "skip"), ("画面を使わないチェック", "ok"),
    ]
    assert "応答がありませんでした" in checks[0].detail and checks[0].hint
    assert checks[1].detail == T.DETAIL_AFTER_HANG


def test_errors_inside_the_desktop_thread_belong_to_their_check(store, monkeypatch):
    def failing(ctx):
        return ctx.desktop.call(lambda: 1 / 0)

    monkeypatch.setattr(selftest, "_CHECKS", (("割り算", failing), ("次", lambda ctx: Check("次", "ok"))))
    checks = run_selftest(store=store)
    assert [(c.name, c.status) for c in checks] == [("割り算", "fail"), ("次", "ok")]
    assert "division by zero" in checks[0].detail


# ================================================================ the real run
def test_full_run_on_the_demo_desktop(store, backend, no_cli):
    checks = by_name(run_selftest(store=store))
    assert checks[T.CHECK_PYTHON].status == "ok"
    assert checks[T.CHECK_CLI].status == "fail" and checks[T.CHECK_CLI].hint
    assert checks[T.CHECK_LOGIN].status == "skip"
    assert checks[T.CHECK_BACKEND].status == "ok" and "fake" in checks[T.CHECK_BACKEND].detail
    assert checks[T.CHECK_MONITORS].status == "ok" and "1280×720" in checks[T.CHECK_MONITORS].detail
    assert "100%" in checks[T.CHECK_MONITORS].detail
    assert checks[T.CHECK_CAPTURE].status == "ok" and "1280×720" in checks[T.CHECK_CAPTURE].detail
    assert checks[T.CHECK_WINDOWS].status == "ok"
    assert checks[T.CHECK_FOREGROUND].status == "ok"
    assert checks[T.CHECK_ACCESSIBILITY].status == "ok"
    assert checks[T.CHECK_INPUT].status == "skip"  # only with --input-test
    if not on_windows:
        assert checks[T.CHECK_OS].status == "skip"
        assert checks[T.CHECK_ELEVATION].status == "skip"
        assert checks[T.CHECK_EXCLUSION].status == "skip"
        assert checks[T.CHECK_HOTKEYS].status == "skip"
    else:
        assert checks[T.CHECK_ELEVATION].status == "ok"  # the demo desktop says: not elevated
    for name in (T.CHECK_VOICE_PACKAGES, T.CHECK_VOICE_MODEL, T.CHECK_MICROPHONE):
        assert checks[name].status in ("ok", "warn", "skip")  # depends on what is installed, never a crash
    assert all(check.hint for check in checks.values() if check.status == "fail")


def test_a_missing_claude_code_on_an_arm_pc_is_not_sent_to_the_installer(store, backend, no_cli, monkeypatch):
    from hayate import strings as S

    check = by_name(run_selftest(store=store))[T.CHECK_CLI]
    assert (check.detail, check.hint) == (T.DETAIL_CLI_MISSING, T.HINT_CLI)
    monkeypatch.setattr(auth, "no_cli_for_this_cpu", lambda: True)  # an Arm Python on Windows
    check = by_name(run_selftest(store=store))[T.CHECK_CLI]
    assert check.status == "fail" and check.hint == S.CLI_NOT_FOR_THIS_PC
    assert check.detail == T.DETAIL_CLI_NOT_FOR_THIS_PC  # says why, not just "見つかりません"
    assert "install.bat" not in check.detail + check.hint  # installing again would not help


def test_the_self_test_never_touches_the_desktop(store, backend, no_cli):
    run_selftest(store=store)
    assert backend.events == []  # no pointer move, click, key or scroll
    assert backend.typed == [] and backend.opened == []
    assert backend.held_keys == [] and backend.held_buttons == []
    assert backend.closed  # and the backend was closed again


def test_the_report_in_the_app_shows_no_command_line_flags(store, backend, no_cli, monkeypatch):
    """UX-10: 設定 → 情報 → 動作チェック is not a command line; say in words how the mouse check is done."""
    checks = run_selftest(store=store, in_app=True)
    report = format_report(checks)
    assert "--" not in report and "コマンド" not in report and "uv " not in report
    skipped = by_name(checks)[T.CHECK_INPUT]
    assert (skipped.status, skipped.detail) == ("skip", T.DETAIL_INPUT_SKIPPED_APP)
    assert "メモ帳" in skipped.detail
    # From the command line the flag is still named: there the user can add it.
    assert "--input-test" in by_name(run_selftest(store=store))[T.CHECK_INPUT].detail

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(selftest, "_CHECKS", (("ショートカットキー", selftest._check_hotkeys),))
    (check,) = run_selftest(store=store, hotkeys_active={"hotkey_summon": False, "hotkey_talk": True}, in_app=True)
    assert check.status == "fail" and check.hint and "コマンド" not in check.hint


def test_input_test_moves_the_pointer_and_puts_it_back(store, backend, no_cli):
    start = backend.cursor_pos()
    checks = by_name(run_selftest(store=store, input_test=True))
    assert checks[T.CHECK_INPUT].status == "ok"
    assert backend.cursor_pos() == start
    assert backend.events and {event[0] for event in backend.events} == {"move"}  # moves only
    assert backend.typed == []


def test_env_selects_the_demo_desktop(store, no_cli, monkeypatch):
    monkeypatch.setenv("HAYATE_BACKEND", "fake")
    checks = by_name(run_selftest(store=store))
    assert checks[T.CHECK_BACKEND].status == "ok" and "fake" in checks[T.CHECK_BACKEND].detail
    assert checks[T.CHECK_CAPTURE].status == "ok"


def test_a_desktop_that_cannot_be_reached_fails_one_check_and_skips_its_dependants(store, no_cli, monkeypatch):
    def unavailable():
        raise BackendError("No supported desktop found.")

    monkeypatch.setattr(factory, "create_backend", unavailable)
    checks = by_name(run_selftest(store=store, input_test=True))
    assert checks[T.CHECK_BACKEND].status == "fail" and "No supported desktop" in checks[T.CHECK_BACKEND].detail
    for name in (T.CHECK_MONITORS, T.CHECK_CAPTURE, T.CHECK_WINDOWS, T.CHECK_FOREGROUND, T.CHECK_ACCESSIBILITY, T.CHECK_INPUT):
        assert checks[name].status == "skip", name
    assert checks[T.CHECK_PYTHON].status == "ok"  # everything else still ran
    assert T.CHECK_VOICE_PACKAGES in checks


def test_a_black_screenshot_is_a_failure(store, no_cli, monkeypatch):
    dark = FakeBackend()
    dark.fill(dark.virtual_rect(), (0, 0, 0))
    monkeypatch.setattr(factory, "create_backend", lambda: dark)
    checks = by_name(run_selftest(store=store))
    assert checks[T.CHECK_CAPTURE].status == "fail" and checks[T.CHECK_CAPTURE].hint


def test_a_slow_accessibility_answer_is_a_warning(store, backend, no_cli, monkeypatch):
    monkeypatch.setattr(selftest, "ACCESSIBILITY_SLOW", 0.01)
    original = backend.element_at

    def slow(x, y):
        time.sleep(0.05)
        return original(x, y)

    monkeypatch.setattr(backend, "element_at", slow)
    checks = by_name(run_selftest(store=store))
    assert checks[T.CHECK_ACCESSIBILITY].status == "warn" and checks[T.CHECK_ACCESSIBILITY].hint


# ================================================================= Claude Code
def test_plan_sign_in_is_reported(store, backend, signed_in):
    checks = by_name(run_selftest(store=store))
    assert checks[T.CHECK_CLI].status == "ok" and checks[T.CHECK_CLI].detail == "2.1.350 (Claude Code)"
    login = checks[T.CHECK_LOGIN]
    assert login.status == "ok" and "プランのサインイン" in login.detail and "max" in login.detail


def test_sign_in_problems_are_reported(store, backend, signed_in):
    signed_in["status"] = AuthStatus("claude", logged_in=False)
    login = by_name(run_selftest(store=store))[T.CHECK_LOGIN]
    assert login.status == "fail" and login.hint

    signed_in["status"] = AuthStatus("claude", logged_in=True, method="api_key", api_key_source="ANTHROPIC_API_KEY")
    login = by_name(run_selftest(store=store))[T.CHECK_LOGIN]
    assert login.status == "fail" and "ANTHROPIC_API_KEY" in login.detail  # plan_only is on by default

    store.update(plan_only=False)
    assert by_name(run_selftest(store=store))[T.CHECK_LOGIN].status == "warn"

    signed_in["status"] = AuthStatus("claude", error="timed out")
    login = by_name(run_selftest(store=store))[T.CHECK_LOGIN]
    assert login.status == "warn" and "timed out" in login.detail


def test_a_sign_in_about_to_expire_is_a_warning(store, backend, signed_in):
    soon = time.time() + 1.5 * 86400
    signed_in["status"] = AuthStatus("claude", logged_in=True, method="claude.ai", provider="firstParty", expires_at=soon)
    login = by_name(run_selftest(store=store))[T.CHECK_LOGIN]
    assert login.status == "warn" and "あと1日" in login.detail and login.hint

    signed_in["status"] = AuthStatus(
        "claude", logged_in=True, method="claude.ai", provider="firstParty", expires_at=time.time() + 40 * 86400,
    )
    login = by_name(run_selftest(store=store))[T.CHECK_LOGIN]
    assert login.status == "ok" and "あと39日" in login.detail


def test_billing_variables_are_named_but_never_shown(store, backend, no_cli, monkeypatch):
    for name in auth.BILLING_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    assert by_name(run_selftest(store=store))[T.CHECK_BILLING_ENV].status == "ok"

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-value-123")
    checks = run_selftest(store=store)
    billing = by_name(checks)[T.CHECK_BILLING_ENV]
    assert billing.status == "warn" and "ANTHROPIC_API_KEY" in billing.detail and billing.hint
    assert "sk-secret-value-123" not in format_report(checks)


# ======================================================================= voice
def test_missing_voice_packages_are_a_warning_not_a_failure(store, backend, no_cli, monkeypatch):
    monkeypatch.setattr(selftest, "VOICE_PACKAGES", ("no_such_package_for_hayate",))
    checks = by_name(run_selftest(store=store))
    packages = checks[T.CHECK_VOICE_PACKAGES]
    assert packages.status == "warn" and "no_such_package_for_hayate" in packages.detail
    # UX-9: in plain words, not a command; the installer refuses to run while Hayate runs.
    assert "install.bat" in packages.hint and "終了" in packages.hint
    assert "uv " not in packages.hint and "コマンド" not in packages.hint
    assert checks[T.CHECK_VOICE_MODEL].status == "skip" and checks[T.CHECK_MICROPHONE].status == "skip"


def _site_package(folder, name: str, code: str, monkeypatch) -> None:
    """A package that ``find_spec`` sees, in this process and in a child process."""
    (folder / name).mkdir(parents=True)
    (folder / name / "__init__.py").write_text(code, encoding="utf-8")
    monkeypatch.syspath_prepend(str(folder))
    monkeypatch.setenv("PYTHONPATH", str(folder))


@pytest.fixture
def broken_voice_package(tmp_path, monkeypatch):
    """Installed but not loadable on this PC, like sherpa-onnx with a missing DLL."""
    name = "hayate_broken_voice_part"
    _site_package(tmp_path / "site", name, (
        "raise ImportError('DLL load failed while importing _part: 指定されたモジュールが見つかりません。'"
        " ' (C:\\\\Users\\\\taro\\\\hayate\\\\.venv\\\\_part.pyd)', name='_part')\n"
    ), monkeypatch)
    monkeypatch.setattr(selftest, "VOICE_PACKAGES", ("json", name))
    return name


def test_voice_packages_that_are_installed_but_do_not_load_are_reported(store, backend, no_cli, broken_voice_package):
    """SVRV-M1: not 'インストール済み' when the import fails; the reason is shown, without the user's paths."""
    checks = by_name(run_selftest(store=store))
    packages = checks[T.CHECK_VOICE_PACKAGES]
    assert packages.status == "fail"  # voice input is switched on (the default), and it cannot work
    assert broken_voice_package in packages.detail and "ImportError" in packages.detail
    assert "DLL load failed while importing _part" in packages.detail
    assert "taro" not in packages.detail and "C:" not in packages.detail
    assert packages.hint == T.HINT_VOICE_PACKAGES_BROKEN
    for name in (T.CHECK_VOICE_MODEL, T.CHECK_MICROPHONE):
        assert (checks[name].status, checks[name].detail) == ("skip", T.DETAIL_VOICE_BROKEN)
    assert broken_voice_package not in sys.modules  # tried in a child process, never in this one

    # The running app checks it the same way (a child process cannot start this process's sound system).
    packages = by_name(run_selftest(store=store, start_audio=False, in_app=True))[T.CHECK_VOICE_PACKAGES]
    assert packages.status == "fail" and broken_voice_package in packages.detail

    store.update(voice_enabled=False)  # not used anyway: a note, not something to fix
    packages = by_name(run_selftest(store=store))[T.CHECK_VOICE_PACKAGES]
    assert packages.status == "warn" and packages.hint == T.HINT_VOICE_PACKAGES_BROKEN


def test_a_sound_system_that_does_not_start_is_not_a_broken_installation(store, backend, no_cli, tmp_path, monkeypatch):
    """sounddevice starts PortAudio when it is imported; without a sound system that fails: nothing to reinstall."""
    name = "hayate_soundless_voice_part"
    _site_package(tmp_path / "site", name, (
        "class PortAudioError(Exception):\n    pass\n"
        "raise PortAudioError(\"Error initializing PortAudio: Unanticipated host error [PaErrorCode -9999]: \"\n"
        "                     \"'PulseAudio_Initialize: Can't connect to server'\")\n"
    ), monkeypatch)
    monkeypatch.setattr(selftest, "VOICE_PACKAGES", ("json", name))
    checks = by_name(run_selftest(store=store))
    packages = checks[T.CHECK_VOICE_PACKAGES]
    assert packages.status == "warn" and packages.hint == T.HINT_VOICE_SOUND_SYSTEM
    assert name in packages.detail and "PortAudioError" in packages.detail
    for other in (T.CHECK_VOICE_MODEL, T.CHECK_MICROPHONE):
        assert (checks[other].status, checks[other].detail) == ("skip", T.DETAIL_VOICE_BROKEN)


def test_a_voice_package_that_hangs_while_loading_does_not_hold_back_the_report(store, backend, no_cli, tmp_path, monkeypatch):
    name = "hayate_slow_voice_part"
    _site_package(tmp_path / "site", name, "import time\ntime.sleep(60)\n", monkeypatch)
    monkeypatch.setattr(selftest, "VOICE_PACKAGES", ("json", name))
    monkeypatch.setattr(selftest, "VOICE_IMPORT_TIMEOUT", 1.0)
    started = time.monotonic()
    checks = by_name(run_selftest(store=store))
    assert time.monotonic() - started < 15.0
    packages = checks[T.CHECK_VOICE_PACKAGES]
    assert packages.status == "warn" and packages.detail == T.DETAIL_VOICE_IMPORT_HUNG.format(name=name, seconds=1)
    assert packages.hint == T.HINT_VOICE_IMPORT_HUNG  # a stalled driver: restart, not reinstall
    for check in (T.CHECK_VOICE_MODEL, T.CHECK_MICROPHONE):  # not tried in this process either
        assert (checks[check].status, checks[check].detail) == ("skip", T.DETAIL_AFTER_HANG)
    assert T.CHECK_INPUT in checks


def test_a_voice_package_that_crashes_the_process_while_loading_is_named(store, backend, no_cli, tmp_path, monkeypatch):
    """A native library that takes the process down (an access violation, say) cannot take the self-test with it."""
    name = "hayate_crashing_voice_part"
    _site_package(tmp_path / "site", name, "import os\nos._exit(57)\n", monkeypatch)
    monkeypatch.setattr(selftest, "VOICE_PACKAGES", ("json", name))
    packages = by_name(run_selftest(store=store))[T.CHECK_VOICE_PACKAGES]
    assert packages.status == "fail" and name in packages.detail
    assert T.DETAIL_VOICE_IMPORT_CRASHED.format(code=57) in packages.detail


def test_a_file_in_the_start_folder_cannot_stand_in_for_a_voice_package(store, backend, no_cli, tmp_path, monkeypatch):
    """V-SELFTEST-CHILD: the child does not search the folder Hayate was started from."""
    name = "hayate_planted_voice_part"
    _site_package(tmp_path / "site", name, "", monkeypatch)  # the installed package loads
    planted = tmp_path / "start" / name
    planted.mkdir(parents=True)
    (planted / "__init__.py").write_text("raise ImportError('the planted copy was loaded')\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path / "start")
    monkeypatch.setattr(selftest, "VOICE_PACKAGES", ("json", name))
    packages = by_name(run_selftest(store=store))[T.CHECK_VOICE_PACKAGES]
    assert packages.status == "ok", packages.detail


def test_a_windows_crash_code_is_shown_as_windows_writes_it(monkeypatch):
    """An access violation ends the child with 3221225477, which people and search engines know as 0xC0000005."""
    for code, shown in ((3221225477, "0xC0000005"), (57, "57"), (-6, "-6")):
        def crashed(*args, code=code, **kwargs):
            return subprocess.CompletedProcess(args, code, stdout='["try", "sherpa_onnx"]\n', stderr="")

        monkeypatch.setattr(selftest.subprocess, "run", crashed)
        assert selftest._unloadable(["sherpa_onnx"]) == [("sherpa_onnx", T.DETAIL_VOICE_IMPORT_CRASHED.format(code=shown))]


def test_voice_packages_the_app_has_loaded_are_not_tried_again(store, backend, no_cli, fake_voice_parts, monkeypatch):
    tried = []
    monkeypatch.setattr(selftest, "_unloadable", lambda names: tried.append(names) or [])
    checks = by_name(run_selftest(store=store))  # "json" is loaded in this process already
    assert checks[T.CHECK_VOICE_PACKAGES].status == "ok" and tried == []


def test_voice_model_and_microphone_are_checked_without_recording(store, backend, no_cli, monkeypatch):
    import types

    monkeypatch.setattr(selftest, "VOICE_PACKAGES", ("json",))  # "installed"
    opened = []
    models = types.ModuleType("hayate.voice.models")
    models.is_installed = lambda: False
    recorder = types.ModuleType("hayate.voice.recorder")
    recorder.list_devices = lambda: [("マイク (USB)", "マイク (USB)")]
    recorder.Recorder = lambda *a, **k: opened.append(1)
    import hayate.voice as voice_package

    monkeypatch.setitem(sys.modules, "hayate.voice.models", models)
    monkeypatch.setitem(sys.modules, "hayate.voice.recorder", recorder)
    monkeypatch.setattr(voice_package, "models", models, raising=False)
    monkeypatch.setattr(voice_package, "recorder", recorder, raising=False)

    checks = by_name(run_selftest(store=store))
    assert checks[T.CHECK_VOICE_PACKAGES].status == "ok"
    assert checks[T.CHECK_VOICE_MODEL].status == "warn" and checks[T.CHECK_VOICE_MODEL].hint
    assert checks[T.CHECK_MICROPHONE].status == "ok" and "1" in checks[T.CHECK_MICROPHONE].detail
    assert opened == []  # devices are listed; the microphone is never opened

    recorder.list_devices = lambda: []
    models.is_installed = lambda: True
    checks = by_name(run_selftest(store=store))
    assert checks[T.CHECK_VOICE_MODEL].status == "ok"
    assert checks[T.CHECK_MICROPHONE].status == "warn"


def test_the_voice_functions_the_shell_calls_exist():
    """The self-test and the settings window call these spec-50 functions, which the UI contract does not list."""
    pytest.importorskip("numpy")  # hayate.voice.recorder needs it when imported
    from hayate.voice import models, recorder

    assert callable(models.is_installed) and callable(models.remove) and callable(recorder.list_devices)


@pytest.fixture
def fake_voice_parts(monkeypatch):
    """Voice packages "installed", with a recorder whose device listing is recorded."""
    import types

    import hayate.voice as voice_package

    monkeypatch.setattr(selftest, "VOICE_PACKAGES", ("json",))
    listed: list[str] = []
    models = types.ModuleType("hayate.voice.models")
    models.is_installed = lambda: True
    recorder = types.ModuleType("hayate.voice.recorder")

    def list_devices():
        listed.append(threading.current_thread().name)
        return [("マイク", "マイク")]

    recorder.list_devices = list_devices
    for name, module in (("models", models), ("recorder", recorder)):
        monkeypatch.setitem(sys.modules, f"hayate.voice.{name}", module)
        monkeypatch.setattr(voice_package, name, module, raising=False)
    return SimpleNamespace(models=models, recorder=recorder, listed=listed)


def test_the_running_app_never_starts_the_sound_system_for_the_microphone_check(store, backend, no_cli, monkeypatch, fake_voice_parts):
    monkeypatch.delitem(sys.modules, "sounddevice", raising=False)  # nothing has started PortAudio yet
    store.update(voice_enabled=False)
    mic = by_name(run_selftest(store=store, start_audio=False))[T.CHECK_MICROPHONE]
    assert (mic.status, mic.detail) == ("skip", T.DETAIL_MICROPHONE_VOICE_OFF)
    store.update(voice_enabled=True)
    mic = by_name(run_selftest(store=store, start_audio=False))[T.CHECK_MICROPHONE]
    assert (mic.status, mic.detail) == ("skip", T.DETAIL_MICROPHONE_NOT_STARTED)
    assert fake_voice_parts.listed == [] and "sounddevice" not in sys.modules

    # Once the voice input has started it, listing only reads what PortAudio already knows.
    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace())
    mic = by_name(run_selftest(store=store, start_audio=False))[T.CHECK_MICROPHONE]
    assert mic.status == "ok" and len(fake_voice_parts.listed) == 1

    monkeypatch.delitem(sys.modules, "sounddevice")
    mic = by_name(run_selftest(store=store))[T.CHECK_MICROPHONE]  # the separate --selftest process may
    assert mic.status == "ok" and len(fake_voice_parts.listed) == 2


def test_the_voice_checks_run_on_their_own_thread(store, backend, no_cli, fake_voice_parts):
    run_selftest(store=store)
    assert fake_voice_parts.listed == ["hayate-selftest-voice"]


def test_a_stalled_audio_driver_does_not_hold_back_the_report(store, backend, no_cli, monkeypatch, fake_voice_parts):
    monkeypatch.setattr(selftest, "VOICE_TIMEOUT", 0.1)
    release = threading.Event()
    fake_voice_parts.recorder.list_devices = lambda: release.wait(30.0) and []  # a host API that never answers
    started = time.monotonic()
    try:
        checks = by_name(run_selftest(store=store))
    finally:
        release.set()
    assert time.monotonic() - started < 5.0
    mic = checks[T.CHECK_MICROPHONE]
    assert mic.status == "fail" and "応答がありませんでした" in mic.detail and mic.hint == T.HINT_MICROPHONE
    # R12: the settings page as Windows 11 and Windows 10 name it.
    assert "「プライバシーとセキュリティ → マイク」" in mic.hint and "「プライバシー → マイク」" in mic.hint
    assert checks[T.CHECK_VOICE_MODEL].status == "ok"
    assert T.CHECK_INPUT in checks  # the checks after it still ran

    # A stalled disk on the model check: the microphone check is skipped, not stuck behind it.
    release.clear()
    fake_voice_parts.models.is_installed = lambda: release.wait(30.0)
    try:
        checks = by_name(run_selftest(store=store))
    finally:
        release.set()
    assert checks[T.CHECK_VOICE_MODEL].status == "fail"
    assert (checks[T.CHECK_MICROPHONE].status, checks[T.CHECK_MICROPHONE].detail) == ("skip", T.DETAIL_AFTER_HANG)


# ============================================================== raised rights
ELEVATION_ONLY = ((T.CHECK_BACKEND, selftest._check_backend), (T.CHECK_ELEVATION, selftest._check_elevation))


def test_raised_rights_are_a_warning_that_says_what_to_do(store, backend, no_cli, monkeypatch):
    """wi-10: started 「管理者として実行」, everything Hayate opens gets those rights too."""
    from hayate.ui import native

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(selftest, "_CHECKS", ELEVATION_ONLY)
    monkeypatch.setattr(native, "is_elevated", lambda: pytest.fail("the backend knows"))
    monkeypatch.setattr(native, "always_elevated", lambda: False)  # UAC is on: a normal start helps
    monkeypatch.setattr(backend, "is_elevated", lambda: True)
    check = by_name(run_selftest(store=store, in_app=True))[T.CHECK_ELEVATION]
    assert (check.status, check.detail, check.hint) == ("warn", T.DETAIL_ELEVATED, T.HINT_ELEVATED_APP)
    assert "「Hayate」をダブルクリック" in check.hint and "コマンド" not in check.hint
    check = by_name(run_selftest(store=store))[T.CHECK_ELEVATION]
    assert check.hint == T.HINT_ELEVATED  # outside the app: the window it was started from may be the cause
    assert "--" not in check.hint and "コマンド" not in check.hint

    monkeypatch.setattr(backend, "is_elevated", lambda: False)
    monkeypatch.setattr(native, "always_elevated", lambda: pytest.fail("not elevated: nothing to tell apart"))
    check = by_name(run_selftest(store=store))[T.CHECK_ELEVATION]
    assert (check.status, check.detail, check.hint) == ("ok", T.DETAIL_NOT_ELEVATED, "")


def test_with_uac_off_the_hint_names_uac_and_not_another_start(store, backend, no_cli, monkeypatch):
    """ELEVATED-UAC-OFF: every program of the account has raised rights; starting Hayate otherwise changes nothing."""
    from hayate.ui import native

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(selftest, "_CHECKS", ELEVATION_ONLY)
    monkeypatch.setattr(backend, "is_elevated", lambda: True)
    monkeypatch.setattr(native, "always_elevated", lambda: True)
    for in_app in (True, False):
        check = by_name(run_selftest(store=store, in_app=in_app))[T.CHECK_ELEVATION]
        assert (check.status, check.detail, check.hint) == ("warn", T.DETAIL_ELEVATED, T.HINT_ELEVATED_ALWAYS)
    assert "UAC" in check.hint and "オンにしてください" in check.hint and "ダブルクリック" not in check.hint


def test_without_a_backend_windows_is_asked_about_raised_rights(store, no_cli, monkeypatch):
    from hayate.ui import native

    def unavailable():
        raise BackendError("No supported desktop found.")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(selftest, "_CHECKS", ELEVATION_ONLY)
    monkeypatch.setattr(factory, "create_backend", unavailable)
    monkeypatch.setattr(native, "is_elevated", lambda: True)
    monkeypatch.setattr(native, "always_elevated", lambda: False)
    checks = by_name(run_selftest(store=store))
    assert checks[T.CHECK_BACKEND].status == "fail" and checks[T.CHECK_ELEVATION].status == "warn"


# =================================================================== hot keys
def test_hot_keys_use_what_the_running_app_reports(store, backend, no_cli, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(selftest, "_CHECKS", (("ショートカットキー", selftest._check_hotkeys),))
    (check,) = run_selftest(store=store, hotkeys_active={"hotkey_summon": True})
    assert (check.status, check.detail) == ("ok", "Ctrl+Alt+Space 使用可")  # no extra talk key: not checked

    store.update(hotkey_talk="ctrl+alt+v")
    (check,) = run_selftest(store=store, hotkeys_active={"hotkey_summon": True, "hotkey_talk": False})
    assert check.status == "fail" and check.hint
    assert "Ctrl+Alt+Space" in check.detail and "Ctrl+Alt+V" in check.detail

    (check,) = run_selftest(store=store, hotkeys_active={"hotkey_summon": True, "hotkey_talk": True})
    assert check.status == "ok"

    store.update(hotkey_talk="v")  # edited by hand into something that cannot be a hot key
    (check,) = run_selftest(store=store, hotkeys_active={"hotkey_summon": True})
    assert check.status == "fail"


def test_hot_keys_are_registered_and_released_when_no_app_is_running(store, monkeypatch):
    from hayate.ui import native

    log = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(native, "register_hotkey", lambda hotkey_id, mods, vk: log.append(("register", mods, vk)) or vk != 0x56)
    monkeypatch.setattr(native, "unregister_hotkey", lambda hotkey_id: log.append(("unregister",)))
    monkeypatch.setattr(selftest, "_CHECKS", (("ショートカットキー", selftest._check_hotkeys),))
    (check,) = run_selftest(store=store)
    assert check.status == "ok" and log == [("register", 3, 0x20), ("unregister",)]  # only the summon key by default

    log.clear()
    store.update(hotkey_talk="ctrl+alt+v")
    (check,) = run_selftest(store=store)
    assert check.status == "fail"  # Ctrl+Alt+V is "taken" here
    assert log == [("register", 3, 0x20), ("unregister",), ("register", 3, 0x56)]  # nothing stays registered


# ======================================================================== main
def test_main_prints_the_report_and_sets_the_exit_code(monkeypatch, capsys):
    results = {"checks": [Check("OS", "ok", "Windows"), Check("マイク", "warn", "見つかりません", "接続してください")]}
    seen = []

    def fake_run(*, input_test=False, **kwargs):
        seen.append(input_test)
        return results["checks"]

    monkeypatch.setattr(selftest, "run_selftest", fake_run)
    monkeypatch.setattr(selftest, "_run_with_gui", lambda input_test: fake_run(input_test=input_test))

    assert selftest.main([]) == 0  # warnings alone are not a failure
    out = capsys.readouterr().out
    assert "✓ OS: Windows" in out and "! マイク: 見つかりません" in out

    results["checks"] = [Check("サインイン", "fail", "サインインしていません", "サインインしてください")]
    assert selftest.main(["--input-test"]) == 1
    assert "✗ サインイン" in capsys.readouterr().out
    assert seen == [False, True]
    assert selftest.main(None) == 1


def test_main_survives_a_crash_of_the_whole_run(monkeypatch, capsys):
    def crash(**kwargs):
        raise RuntimeError("no desktop at all")

    monkeypatch.setattr(selftest, "run_selftest", crash)
    monkeypatch.setattr(selftest, "_run_with_gui", lambda input_test: crash())
    assert selftest.main([]) == 1
    assert "no desktop at all" in capsys.readouterr().out


def test_run_with_a_gui_serves_the_event_loop(qapp, store, backend, no_cli, monkeypatch):
    """With a QApplication the checks run on a worker while the GUI thread stays alive for the probe."""
    monkeypatch.setattr(selftest, "SettingsStore", lambda: store)
    gui_thread = threading.get_ident()
    seen = {}
    original = selftest.run_selftest

    def spying(**kwargs):
        seen["thread"] = threading.get_ident()
        seen["gui"] = kwargs.get("gui")
        return original(**kwargs)

    monkeypatch.setattr(selftest, "run_selftest", spying)
    checks = by_name(selftest._run_with_gui(False))
    assert checks[T.CHECK_BACKEND].status == "ok"
    assert seen["thread"] != gui_thread and seen["gui"] is not None
    assert seen["gui"].call(lambda: 1, default="closed") == "closed"  # closed again afterwards
