"""The billing guards of the agent controller ("plan only"), against the scripted session."""

import asyncio
import json
import os
import sys
import threading
import time

import pytest
from claude_agent_sdk import SystemMessage

from hayate import strings as S
from hayate.agent import auth as auth_module
from hayate.agent import session as session_module
from hayate.agent.auth import BILLING_ENV_VARS, MODEL_ENV_VARS, REQUEST_ENV_VARS, AuthStatus
from hayate.events import Notice, Phase, PhaseChanged, SessionReady, TaskStarted, UsageChanged
from test_session import MODEL, PLAN_AUTH, PLAN_INFO, Rig, assistant, hello, rate, result, tool_use


@pytest.fixture
def make_rig(tmp_path, monkeypatch):
    rigs = []

    def make(**kw):
        made = Rig(tmp_path, monkeypatch, **kw)
        rigs.append(made)
        return made

    yield make
    for made in rigs:
        made.close()


@pytest.fixture
def rig(make_rig):
    return make_rig().start()


KEY_ACCOUNT = {"apiKeySource": "ANTHROPIC_API_KEY", "apiProvider": "firstParty"}
PROFILE_ACCOUNT = {"apiProvider": "firstParty"}  # all a session on an Anthropic profile says about itself
PROFILE_STATUS = AuthStatus("/fake/claude", logged_in=True, method="oauth_token", provider="firstParty")


def credits_report(resets_at=None, **kw):
    """What Claude Code reports once usage credits pay for the requests (the plan's window is used up)."""
    return rate("rejected", rate_limit_type="five_hour", overage_status="allowed", resets_at=resets_at, raw={"isUsingOverage": True}, **kw)


def switch(rig, **settings):
    rig.store.update(**settings)
    rig.controller.apply_settings()


def until_reset(reset):
    return S.CREDITS_UNTIL_RESET.format(time=session_module.clock_text(reset))


def unused(rig):
    return rig.log.of(SessionReady) == [] and all(c.sent == [] and not c.connected for c in rig.hub.clients)


# ---- usage credits ------------------------------------------------------------------
def test_after_credits_were_reported_nothing_more_is_sent_until_the_reset(rig):
    reset = int(time.time()) + 3 * 3600

    @rig.script
    async def billed(client):
        yield credits_report(reset)
        yield assistant("続けます")
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    first = rig.finished(1)
    assert (first.outcome, first.summary) == ("limit", S.OVERAGE_STOPPED.format(until=until_reset(reset)))
    rig.idle()
    rig.controller.submit("二つ目")  # 「続けて」 or anything else: it would be paid from credits
    second = rig.finished(2)
    assert (second.outcome, second.summary) == ("limit", S.CREDITS_HOLD.format(until=until_reset(reset)))
    assert len(rig.hub.sent_texts) == 1  # the second request never reached Claude Code
    rig.idle()
    paused = rig.log.of(UsageChanged)[-1]
    assert (paused.status, paused.limit_type, paused.resets_at, paused.using_overage) == ("rejected", "five_hour", reset, False)


def test_a_request_waiting_behind_the_billed_one_is_dropped_at_the_stop(rig):
    reset = int(time.time()) + 3600

    @rig.script
    async def billed(client):
        yield assistant("作業中")
        await client.wait_interrupt()  # replaced by the second request
        yield credits_report(reset)  # the response that was already on its way

    rig.controller.submit("一つ目")
    rig.wait(lambda: rig.log.of(TaskStarted) and rig.hub.sent_texts, what="the first request sent")
    rig.controller.submit("二つ目")
    first = rig.finished(1)
    assert (first.outcome, first.summary) == ("limit", S.OVERAGE_STOPPED.format(until=until_reset(reset)))
    rig.wait(lambda: [n for n in rig.log.of(Notice) if n.message == S.CREDITS_HOLD.format(until=until_reset(reset))], what="why")
    rig.idle()
    assert len(rig.hub.sent_texts) == 1 and [t.text for t in rig.log.of(TaskStarted)] == ["一つ目"]


def test_credits_beside_an_open_plan_hold_every_model(rig):
    # overageInUse with the plan's window open: credits pay for some model's requests although
    # the plan is not used up. The report does not say for which model (it can be a side
    # request's, on another model than the session's), so every model is held: fail closed.
    reset = int(time.time()) + 3 * 3600

    @rig.script
    async def billed(client):
        yield rate("allowed", rate_limit_type="five_hour", utilization=0.2, resets_at=reset, raw={"isUsingOverage": False, "overageInUse": True})
        yield assistant("終わりました")
        await client.wait_interrupt()

    rig.controller.submit("やって")
    done = rig.finished()
    assert sorted(rig.controller._holds) == [""]
    hold = rig.controller._holds[""]
    assert abs(hold.until - (time.time() + session_module.CREDITS_HOLD_MODEL_GUESS)) < 60  # not the plan's reset
    until = S.CREDITS_UNTIL_GUESS.format(time=session_module.clock_text(hold.until))
    assert (done.outcome, done.summary) == ("limit", S.OVERAGE_STOPPED.format(until=until))  # no "pick another model"
    assert rig.hub.clients[0].interrupts == 1 and rig.log.of(UsageChanged)[0].using_overage is True
    rig.idle()
    # The panel goes on showing the plan's own figures: its limit is not reached.
    shown = rig.log.of(UsageChanged)[-1]
    assert (shown.status, shown.limit_type, shown.utilization, shown.resets_at, shown.using_overage) == ("allowed", "five_hour", 0.2, reset, False)
    switch(rig, model="haiku")  # it may be the model credits pay for
    rig.wait(lambda: rig.hub.clients[0].models == ["haiku"], what="the model switched")
    rig.controller.submit("ハイクで")
    again = rig.finished(2)
    assert (again.outcome, again.summary) == ("limit", S.CREDITS_HOLD.format(until=until))
    assert len(rig.hub.sent_texts) == 1


def test_credits_while_the_plans_window_is_used_up_hold_every_model(rig):
    # overageInUse with the window used up (rejected): the plan pays for no model.
    reset = int(time.time()) + 3600

    @rig.script
    async def billed(client):
        yield rate("rejected", rate_limit_type="five_hour", overage_status="allowed", resets_at=reset, raw={"overageInUse": True})
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    assert rig.finished(1).summary == S.OVERAGE_STOPPED.format(until=until_reset(reset))
    rig.idle()
    switch(rig, model="haiku")
    rig.wait(lambda: rig.hub.clients[0].models == ["haiku"], what="the model switched")
    rig.controller.submit("二つ目")
    second = rig.finished(2)
    assert (second.outcome, second.summary) == ("limit", S.CREDITS_HOLD.format(until=until_reset(reset)))
    assert len(rig.hub.sent_texts) == 1


def open_windows(reset):
    """The plan's own windows as Claude Code reports them alongside any limit: neither used up."""
    return {"five_hour": {"utilization": 0.3, "resetsAt": int(time.time()) + 3600}, "seven_day": {"utilization": 0.5, "resetsAt": reset - 86400}}


def test_credits_for_a_models_own_weekly_limit_hold_that_model_only(make_rig):
    rig = make_rig(model="opus").start()
    reset = int(time.time()) + 5 * 86400

    @rig.script
    async def billed(client):
        yield rate("rejected", rate_limit_type="seven_day_opus", overage_status="allowed", resets_at=reset,
                   raw={"isUsingOverage": True, "unifiedWindows": open_windows(reset)})
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    first = rig.finished(1)
    until = S.CREDITS_MODEL_UNTIL_RESET.format(time=session_module.clock_text(reset), model="Opus")
    assert (first.outcome, first.summary) == ("limit", S.OVERAGE_STOPPED_MODEL.format(until=until, model="Opus"))
    rig.idle()
    shown = rig.log.of(UsageChanged)[-1]
    assert (shown.status, shown.limit_type, shown.resets_at, shown.using_overage) == ("rejected", "seven_day_opus", reset, False)
    switch(rig, model="sonnet")
    rig.wait(lambda: rig.hub.clients[0].models == ["sonnet"], what="the model switched")

    @rig.script
    async def on_plan(client):
        yield rate("allowed", rate_limit_type="five_hour", utilization=0.31)
        yield assistant("ソネットで実行しました")

    rig.controller.submit("二つ目")
    assert rig.finished(2).summary == "ソネットで実行しました"
    rig.idle()
    switch(rig, model="opus")  # back to the model credits pay for
    rig.wait(lambda: rig.hub.clients[0].models == ["sonnet", "opus"], what="the model switched back")
    rig.controller.submit("三つ目")
    third = rig.finished(3)
    assert (third.outcome, third.summary) == ("limit", S.CREDITS_HOLD_MODEL.format(until=until, model="Opus"))
    assert len(rig.hub.sent_texts) == 2


@pytest.mark.parametrize("held", ["opus", "every model"])
@pytest.mark.parametrize("when", ["before the stop", "after the stop"])
def test_a_plan_report_later_in_the_same_turn_does_not_end_the_hold_it_began(make_rig, held, when):
    # A report later in the turn can be another request's (a side request on another model):
    # it does not show that the plan pays for what credits were paying for a moment ago.
    rig = make_rig(model="opus").start()
    reset = int(time.time()) + 5 * 86400
    if held == "opus":
        billed_report = rate("rejected", rate_limit_type="seven_day_opus", overage_status="allowed", resets_at=reset,
                             raw={"isUsingOverage": True, "unifiedWindows": open_windows(reset)})
    else:  # credits beside the open plan, for some model: every model is held
        billed_report = rate("allowed", rate_limit_type="five_hour", utilization=0.2, resets_at=reset,
                             raw={"isUsingOverage": False, "overageInUse": True})
    plan_report = rate("allowed", rate_limit_type="five_hour", utilization=0.31)

    @rig.script
    async def billed(client):
        yield billed_report
        if when == "before the stop":
            yield plan_report
        await client.wait_interrupt()
        if when == "after the stop":
            yield plan_report

    rig.controller.submit("一つ目")
    assert rig.finished(1).outcome == "limit"
    rig.idle()
    assert sorted(rig.controller._holds) == (["opus"] if held == "opus" else [""])
    rig.controller.submit("二つ目")
    assert rig.finished(2).outcome == "limit"
    assert len(rig.hub.sent_texts) == 1  # the second request never reached Claude Code


def test_a_plan_report_in_a_later_turn_ends_the_hold(make_rig):
    # Without "plan only" a held request is sent; its plan report shows the plan pays again.
    rig = make_rig(model="opus", plan_only=False).start()
    reset = int(time.time()) + 5 * 86400

    @rig.script
    async def billed(client):
        yield rate("rejected", rate_limit_type="seven_day_opus", overage_status="allowed", resets_at=reset,
                   raw={"isUsingOverage": True, "unifiedWindows": open_windows(reset)})
        yield assistant("続けます")

    rig.controller.submit("一つ目")
    rig.finished(1)
    assert sorted(rig.controller._holds) == ["opus"]

    @rig.script
    async def on_plan(client):
        yield rate("allowed", rate_limit_type="five_hour", utilization=0.31)
        yield assistant("プランで実行しました")

    rig.controller.submit("二つ目")
    assert rig.finished(2).summary == "プランで実行しました"
    assert rig.controller._holds == {}


@pytest.mark.parametrize("windows", [None, "five_hour_used_up"])
def test_a_models_weekly_limit_holds_every_model_unless_the_plan_is_shown_open(make_rig, windows):
    # Claude Code names the used-up window that resets last: a used-up 5-hour window can
    # hide behind the weekly Opus one, and then every model would be paid from credits.
    rig = make_rig(model="opus").start()
    reset = int(time.time()) + 5 * 86400
    raw = {"isUsingOverage": True}
    if windows:
        raw["unifiedWindows"] = {**open_windows(reset), "five_hour": {"utilization": 1.0, "resetsAt": int(time.time()) + 3600}}

    @rig.script
    async def billed(client):
        yield rate("rejected", rate_limit_type="seven_day_opus", overage_status="allowed", resets_at=reset, raw=raw)
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    assert rig.finished(1).summary == S.OVERAGE_STOPPED.format(until=until_reset(reset))
    rig.idle()
    switch(rig, model="sonnet")
    rig.wait(lambda: rig.hub.clients[0].models == ["sonnet"], what="the model switched")
    rig.controller.submit("二つ目")
    second = rig.finished(2)
    assert (second.outcome, second.summary) == ("limit", S.CREDITS_HOLD.format(until=until_reset(reset)))
    assert len(rig.hub.sent_texts) == 1


def test_another_models_weekly_limit_holds_every_model(make_rig):
    # The report names Opus's own window while the session runs Sonnet: it came from another
    # request than the session's (a side request, say) and says nothing certain about Sonnet.
    rig = make_rig(model="sonnet").start()
    reset = int(time.time()) + 3 * 86400

    @rig.script
    async def billed(client):
        yield rate("rejected", rate_limit_type="seven_day_opus", overage_status="allowed", resets_at=reset,
                   raw={"isUsingOverage": True, "unifiedWindows": open_windows(reset)})
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    assert rig.finished(1).summary == S.OVERAGE_STOPPED.format(until=until_reset(reset))
    rig.idle()
    switch(rig, model="haiku")
    rig.wait(lambda: rig.hub.clients[0].models == ["haiku"], what="the model switched")
    rig.controller.submit("二つ目")
    assert rig.finished(2).summary == S.CREDITS_HOLD.format(until=until_reset(reset))
    assert len(rig.hub.sent_texts) == 1


def test_plan_only_and_another_model_in_one_change_stop_the_held_models_request_at_once(make_rig):
    # Opus is held (its own weekly limit, paid from credits) while "plan only" is off, and an Opus
    # request runs. "Plan only" and Sonnet chosen in one change: the model changes only once that
    # request has ended, and until then it is still paid from credits.
    rig = make_rig(model="opus", plan_only=False).start()
    reset = int(time.time()) + 4 * 86400
    started = threading.Event()

    @rig.script
    async def billed(client):
        yield rate("rejected", rate_limit_type="seven_day_opus", overage_status="allowed", resets_at=reset,
                   raw={"isUsingOverage": True, "unifiedWindows": open_windows(reset)})
        yield assistant("済みました")

    rig.controller.submit("一つ目")
    assert rig.finished(1).outcome == "done"
    rig.idle()
    assert sorted(rig.controller._holds) == ["opus"]

    @rig.script
    async def runs_on(client):
        yield assistant("作業中")
        started.set()
        await client.wait_interrupt()

    rig.controller.submit("二つ目")
    assert started.wait(5)
    switch(rig, plan_only=True, model="sonnet")
    second = rig.finished(2)
    until = S.CREDITS_MODEL_UNTIL_RESET.format(time=session_module.clock_text(reset), model="Opus")
    assert (second.outcome, second.summary) == ("limit", S.CREDITS_STOPPED_FOR_PLAN_ONLY.format(until=until))
    assert rig.hub.clients[0].interrupts >= 1


def test_the_plan_serving_another_model_narrows_the_hold_to_the_model_whose_limit_it_was(make_rig):
    # Held for every model on the weekly Opus limit; without "plan only" Sonnet then runs on
    # the plan, so the plan's own windows are open. The Opus limit may still be used up.
    rig = make_rig(model="opus").start()
    reset = int(time.time()) + 5 * 86400

    @rig.script
    async def billed(client):
        yield rate("rejected", rate_limit_type="seven_day_opus", overage_status="allowed", resets_at=reset, raw={"isUsingOverage": True})
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    assert rig.finished(1).summary == S.OVERAGE_STOPPED.format(until=until_reset(reset))
    rig.idle()
    switch(rig, plan_only=False, model="sonnet")
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="the session without plan only")
    rig.idle()

    @rig.script
    async def on_plan(client):
        yield rate("allowed", rate_limit_type="five_hour", utilization=0.3)
        yield assistant("ソネットで実行しました")

    rig.controller.submit("二つ目")
    assert rig.finished(2).summary == "ソネットで実行しました"
    rig.idle()
    switch(rig, plan_only=True)
    rig.wait(lambda: len(rig.hub.clients) == 3 and rig.hub.clients[2].connected, what="the session with plan only")
    rig.idle()
    switch(rig, model="opus")
    rig.wait(lambda: rig.hub.clients[2].models == ["opus"], what="the model switched")
    # The session takes the model first and shows the hold right after it.
    rig.wait(lambda: rig.log.of(UsageChanged)[-1].status == "rejected", what="the hold shown again")
    shown = rig.log.of(UsageChanged)[-1]
    assert (shown.status, shown.limit_type, shown.resets_at) == ("rejected", "seven_day_opus", reset)
    rig.controller.submit("三つ目")
    third = rig.finished(3)
    until = S.CREDITS_MODEL_UNTIL_RESET.format(time=session_module.clock_text(reset), model="Opus")
    assert (third.outcome, third.summary) == ("limit", S.CREDITS_HOLD_MODEL.format(until=until, model="Opus"))
    assert len(rig.hub.sent_texts) == 2
    switch(rig, model="sonnet")
    rig.wait(lambda: rig.hub.clients[2].models == ["opus", "sonnet"], what="the model switched back")
    rig.script(hello)
    rig.controller.submit("四つ目")
    assert rig.finished(4).outcome == "done"


def test_switching_plan_only_off_and_on_again_keeps_the_hold(rig):
    reset = int(time.time()) + 3 * 3600

    @rig.script
    async def billed(client):
        yield credits_report(reset)
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    assert rig.finished(1).outcome == "limit"
    rig.idle()
    switch(rig, plan_only=False)  # the user opens the settings, switches it off ...
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="the session without plan only")
    rig.idle()
    switch(rig, plan_only=True)  # ... and changes their mind before sending anything
    rig.wait(lambda: len(rig.hub.clients) == 3 and rig.hub.clients[2].connected, what="the session with plan only")
    rig.idle()
    shown = rig.log.of(UsageChanged)[-1]
    assert (shown.status, shown.limit_type, shown.resets_at) == ("rejected", "five_hour", reset)
    rig.controller.submit("二つ目")
    second = rig.finished(2)
    assert (second.outcome, second.summary) == ("limit", S.CREDITS_HOLD.format(until=until_reset(reset)))
    assert len(rig.hub.sent_texts) == 1


def test_the_hold_outlasts_a_restart(make_rig):
    rig = make_rig().start()
    reset = int(time.time()) + 3 * 3600

    @rig.script
    async def billed(client):
        yield credits_report(reset)
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    assert rig.finished(1).outcome == "limit"
    rig.idle()
    rig.close()  # Hayate quits (the PC shut down for the night, say)

    again = make_rig().start()  # the same work folder
    shown = again.log.of(UsageChanged)[-1]
    assert (shown.status, shown.limit_type, shown.resets_at) == ("rejected", "five_hour", reset)
    again.controller.submit("二つ目")
    done = again.finished(1)
    assert (done.outcome, done.summary) == ("limit", S.CREDITS_HOLD.format(until=until_reset(reset)))
    assert again.hub.sent_texts == []


def test_a_clock_moved_forward_while_hayate_was_closed_does_not_end_the_kept_hold(make_rig, tmp_path, monkeypatch):
    monkeypatch.setattr(session_module, "_boot_id", lambda: "boot-1")
    rig = make_rig().start()
    reset = int(time.time()) + 3 * 3600

    @rig.script
    async def billed(client):
        yield credits_report(reset)
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    assert rig.finished(1).outcome == "limit"
    rig.idle()
    rig.close()
    (entry,) = json.loads((tmp_path / "work" / session_module.CREDITS_HOLD_FILE).read_text(encoding="utf-8"))
    assert entry["boot"] == "boot-1" and 3 * 3600 - 60 < entry["deadline"] - session_module._awake() <= 3 * 3600

    real = time.time
    monkeypatch.setattr(session_module.time, "time", lambda: real() + 5 * 3600)  # set five hours on meanwhile
    again = make_rig().start()  # the same work folder, the same boot
    hold = again.controller._holds[""]
    assert not hold.reset_known and abs(hold.until - (time.time() + 3 * 3600)) < 60  # the reset, by the awake clock
    assert again.log.of(UsageChanged)[-1].resets_at is None  # the old reset time is not shown
    again.controller.submit("二つ目")
    done = again.finished(1)
    assert done.outcome == "limit" and again.hub.sent_texts == []
    assert done.summary == S.CREDITS_HOLD.format(until=S.CREDITS_UNTIL_GUESS.format(time=session_module.clock_text(hold.until)))


@pytest.mark.parametrize("boot", ["boot-1", ""])  # "": no boot id, as on Windows
def test_a_clock_set_back_by_days_while_running_holds_at_most_the_longest_and_over_a_restart(make_rig, monkeypatch, boot):
    # NTP puts right a clock that ran nine days ahead. Neither end of the hold is told apart from
    # the other, so it holds on (fail closed), but no longer than a kept hold is believed: dropped
    # as not believable after a restart, the next request would be billed.
    monkeypatch.setattr(session_module, "_boot_id", lambda: boot)
    rig = make_rig().start()
    reset = int(time.time()) + 3 * 3600

    @rig.script
    async def billed(client):
        yield credits_report(reset)
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    assert rig.finished(1).outcome == "limit"
    rig.idle()
    real = time.time
    monkeypatch.setattr(session_module.time, "time", lambda: real() - 9 * 86400)
    time.sleep(0.3)  # a few housekeeping rounds with the moved clock
    hold = rig.controller._holds[""]
    longest = session_module.CREDITS_HOLD_LONGEST
    assert hold.until <= time.time() + longest + 1 and hold.deadline <= session_module._awake() + longest + 1
    assert hold.until >= time.time() + longest - 60  # still held, by the clock as it is now
    rig.controller.submit("二つ目")
    assert rig.finished(2).outcome == "limit"
    rig.close()

    again = make_rig().start()  # the same work folder
    assert sorted(again.controller._holds) == [""]
    again.controller.submit("三つ目")
    assert again.finished(1).outcome == "limit" and again.hub.sent_texts == []
    assert len(rig.hub.sent_texts) == 1


@pytest.mark.parametrize("boot", ["", "boot-1"])
def test_a_hold_lowered_by_a_clock_set_back_keeps_its_reset_for_a_restart_with_the_clock_set_right(make_rig, monkeypatch, boot):
    # The clock is set back by ten days while Hayate runs, so the hold is lowered to the longest
    # for this run. Hayate closes, time sync puts the clock right and Hayate starts again three
    # days before the reset: the work folder must still hold until the reset Claude Code gave.
    monkeypatch.setattr(session_module, "_boot_id", lambda: boot)
    rig = make_rig().start()
    reset = int(time.time()) + 3 * 86400

    @rig.script
    async def billed(client):
        yield credits_report(reset)
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    assert rig.finished(1).outcome == "limit"
    rig.idle()
    real = time.time
    monkeypatch.setattr(session_module.time, "time", lambda: real() - 10 * 86400)
    time.sleep(0.3)  # a few housekeeping rounds with the moved clock
    hold = rig.controller._holds[""]
    assert hold.until <= time.time() + session_module.CREDITS_HOLD_LONGEST + 1  # lowered for this run
    rig.close()

    monkeypatch.setattr(session_module.time, "time", real)  # set right while Hayate was closed
    again = make_rig().start()  # the same work folder
    hold = again.controller._holds[""]
    assert hold.until >= reset - 1  # never before the reset (in the same boot, the end on the awake clock is later)
    if not boot:
        assert hold.reset_known and abs(hold.until - reset) <= 1
    again.controller.submit("二つ目")
    assert again.finished(1).outcome == "limit" and again.hub.sent_texts == []
    assert len(rig.hub.sent_texts) == 1


DAY, HOUR = 86400.0, 3600.0


def clocks(monkeypatch, wall=0.0, awake=0.0, _real=(time.time, session_module._awake)):
    """The PC's clock reads real time + ``wall``; the awake clock has run ``awake`` more."""
    monkeypatch.setattr(session_module.time, "time", lambda: _real[0]() + wall)
    monkeypatch.setattr(session_module, "_awake", lambda: _real[1]() + awake)


def weekly(reset):
    """Credits pay because the plan's weekly window is used up (it resets at ``reset``)."""
    return rate("rejected", rate_limit_type="seven_day", overage_status="allowed", resets_at=reset, raw={"isUsingOverage": True})


def billed(rig, report, count=1):
    @rig.script
    async def paid(client):
        yield report
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    assert rig.finished(count).outcome == "limit"
    rig.idle()


def refused(rig, count=1):
    """The next request is refused for the hold, and nothing reaches Claude Code."""
    before = len(rig.hub.sent_texts)
    rig.controller.submit("二つ目")
    return rig.finished(count).outcome == "limit" and len(rig.hub.sent_texts) == before


@pytest.mark.parametrize("back_days", [10, 398])
def test_a_clock_set_back_while_running_holds_over_a_restart_with_the_clock_still_back(make_rig, monkeypatch, back_days):
    # Further back than a year, the end as the hold began is not believable at the next start:
    # the end it had while running still is.
    monkeypatch.setattr(session_module, "_boot_id", lambda: "")
    rig = make_rig().start()
    billed(rig, weekly(int(time.time()) + 3 * DAY))
    clocks(monkeypatch, wall=-back_days * DAY)
    time.sleep(0.3)
    rig.close()
    clocks(monkeypatch, wall=HOUR - back_days * DAY, awake=HOUR)  # an hour later, the clock still set back
    again = make_rig().start()
    hold = again.controller._holds[""]
    assert abs(hold.until - (time.time() - HOUR + session_module.CREDITS_HOLD_LONGEST)) < 60  # as it held while running
    assert refused(again)


@pytest.mark.parametrize("ahead_days", [30, 500])
def test_a_clock_thrown_ahead_and_put_right_while_running_holds_at_least_until_the_reset_over_a_restart(make_rig, monkeypatch, ahead_days):
    # A bad time source throws the clock ahead and time sync puts it right minutes later: a
    # restart holds as long as the hold had while running (the longest believed), never less
    # than until the reset Claude Code gave.
    monkeypatch.setattr(session_module, "_boot_id", lambda: "")
    rig = make_rig().start()
    reset = int(time.time()) + 3 * DAY
    billed(rig, weekly(reset))
    clocks(monkeypatch, wall=ahead_days * DAY)
    time.sleep(0.3)
    clocks(monkeypatch)
    time.sleep(0.3)
    rig.close()
    clocks(monkeypatch, wall=HOUR, awake=HOUR)
    again = make_rig().start()
    hold = again.controller._holds[""]
    assert reset <= hold.until <= time.time() + session_module.CREDITS_HOLD_LONGEST
    assert refused(again)


def test_a_clock_moved_ahead_while_running_holds_until_the_reset_over_a_restart_with_it_still_ahead(make_rig, monkeypatch):
    # The reset Claude Code gave is still to come by the moved clock, but sooner than the real
    # reset: a restart holds as long as the hold had while running.
    monkeypatch.setattr(session_module, "_boot_id", lambda: "")
    rig = make_rig().start()
    reset = int(time.time()) + 3 * DAY
    billed(rig, weekly(reset))
    clocks(monkeypatch, wall=DAY)
    time.sleep(0.3)
    rig.close()
    clocks(monkeypatch, wall=DAY + HOUR, awake=HOUR)
    again = make_rig().start()
    clocks(monkeypatch, wall=DAY + 3 * DAY - 12 * HOUR, awake=3 * DAY - 12 * HOUR)  # 12 hours before the real reset
    time.sleep(0.3)
    assert refused(again)


def test_a_guess_made_on_a_slow_clock_set_right_while_running_holds_over_a_restart(make_rig, monkeypatch):
    # No reset given: five hours on a clock three hours slow. Time sync puts the clock right
    # while Hayate runs, and the hold follows it; a restart must not go back to the end
    # reckoned on the slow clock.
    monkeypatch.setattr(session_module, "_boot_id", lambda: "")
    clocks(monkeypatch, wall=-3 * HOUR)
    rig = make_rig().start()
    billed(rig, credits_report())
    clocks(monkeypatch)
    time.sleep(0.3)
    rig.close()
    clocks(monkeypatch, wall=0.2 * HOUR, awake=0.2 * HOUR)
    again = make_rig().start()
    clocks(monkeypatch, wall=2.5 * HOUR, awake=2.5 * HOUR)
    time.sleep(0.3)
    assert refused(again)


def test_a_clock_moved_ahead_while_running_and_partly_back_while_closed_still_holds(make_rig, monkeypatch):
    # Ten days ahead while running, six of them taken back while closed: the reset looks past,
    # and the end held while running is more than eight days away; it holds for the longest.
    monkeypatch.setattr(session_module, "_boot_id", lambda: "")
    rig = make_rig().start()
    billed(rig, weekly(int(time.time()) + 3 * DAY))
    clocks(monkeypatch, wall=10 * DAY)
    time.sleep(0.3)
    rig.close()
    clocks(monkeypatch, wall=4 * DAY + HOUR, awake=HOUR)
    again = make_rig().start()
    hold = again.controller._holds[""]
    assert abs(hold.until - (time.time() + session_module.CREDITS_HOLD_LONGEST)) < 60
    clocks(monkeypatch, wall=4 * DAY + 3 * DAY - 12 * HOUR, awake=3 * DAY - 12 * HOUR)
    time.sleep(0.3)
    assert refused(again)


def test_a_clock_set_ahead_while_running_holds_over_a_restart_with_the_clock_still_ahead(make_rig, monkeypatch):
    # By the PC's clock the reset is now past, but the hold had not ended while Hayate ran:
    # a restart with the clock still ahead holds as it did then.
    monkeypatch.setattr(session_module, "_boot_id", lambda: "")
    rig = make_rig().start()
    billed(rig, weekly(int(time.time()) + 3 * DAY))
    clocks(monkeypatch, wall=10 * DAY)
    time.sleep(0.3)
    rig.close()
    clocks(monkeypatch, wall=10 * DAY + HOUR, awake=HOUR)
    again = make_rig().start()
    hold = again.controller._holds[""]
    assert abs(hold.until - (time.time() + 3 * DAY - HOUR)) < 60  # the real reset, as the moved clock reads it
    assert refused(again)


def test_a_clock_far_ahead_at_the_report_and_put_right_while_running_holds_over_a_restart(make_rig, monkeypatch):
    # By the PC's clock the reset looked long past (a guess was made); set right while
    # running, the end Hayate held to then still holds after a restart.
    monkeypatch.setattr(session_module, "_boot_id", lambda: "")
    clocks(monkeypatch, wall=450 * DAY)
    rig = make_rig().start()
    billed(rig, credits_report(int(time.time()) - 450 * DAY + 3 * HOUR))
    clocks(monkeypatch)
    time.sleep(0.3)
    rig.close()
    clocks(monkeypatch, wall=HOUR, awake=HOUR)
    again = make_rig().start()
    assert sorted(again.controller._holds) == [""]
    assert refused(again)


def test_a_hold_restored_with_the_clock_set_back_keeps_its_reset_when_written_again(make_rig, monkeypatch, tmp_path):
    # Started with the clock still set back, the file is written again (the clock moved a little
    # more): a later start with the clock set right still holds until the reset.
    monkeypatch.setattr(session_module, "_boot_id", lambda: "")
    rig = make_rig().start()
    reset = int(time.time()) + 3 * DAY
    billed(rig, weekly(reset))
    clocks(monkeypatch, wall=-10 * DAY)
    time.sleep(0.3)
    rig.close()
    clocks(monkeypatch, wall=0.1 * DAY - 10 * DAY, awake=0.1 * DAY)
    second = make_rig().start()
    clocks(monkeypatch, wall=0.1 * DAY - 10 * DAY - 120, awake=0.1 * DAY)
    time.sleep(0.3)
    second.close()
    kept = json.loads((tmp_path / "work" / session_module.CREDITS_HOLD_FILE).read_text(encoding="utf-8"))
    assert [entry["until"] for entry in kept] == [reset]
    clocks(monkeypatch, wall=0.2 * DAY, awake=0.2 * DAY)
    third = make_rig().start()
    hold = third.controller._holds[""]
    assert hold.reset_known and hold.until == reset
    assert refused(third)


@pytest.mark.parametrize("offset_days", [-9, 4])
def test_a_weekly_limit_reported_with_the_clock_days_off_holds_for_a_week(make_rig, monkeypatch, offset_days):
    # The weekly reset is not believed when the PC's clock is days off: the guess is a week,
    # not five hours (after which the next request would be billed, days before the reset).
    clocks(monkeypatch, wall=offset_days * DAY)
    rig = make_rig().start()
    billed(rig, weekly(int(time.time()) - offset_days * DAY + 3 * DAY))
    hold = rig.controller._holds[""]
    assert not hold.reset_known and hold.until >= time.time() + session_module.CREDITS_HOLD_MODEL_GUESS - 60
    clocks(monkeypatch, wall=offset_days * DAY + 5 * HOUR + 120, awake=5 * HOUR + 120)
    time.sleep(0.3)
    assert refused(rig, count=2)


def test_a_reset_further_away_than_the_longest_in_a_report_naming_no_window_holds_for_a_week(make_rig, monkeypatch):
    # The clock is six days slow: a reset three days away reads as nine, and is not believed.
    clocks(monkeypatch, wall=-6 * DAY)
    rig = make_rig().start()
    report = rate("rejected", rate_limit_type=None, overage_status="allowed", resets_at=int(time.time()) + 9 * DAY, raw={"isUsingOverage": True})
    billed(rig, report)
    hold = rig.controller._holds[""]
    assert not hold.reset_known and hold.until >= time.time() + session_module.CREDITS_HOLD_MODEL_GUESS - 60
    clocks(monkeypatch, wall=-6 * DAY + 5 * HOUR + 120, awake=5 * HOUR + 120)
    time.sleep(0.3)
    assert refused(rig, count=2)


def test_the_credits_windows_own_far_reset_holds_for_the_usual_guess(make_rig):
    # The credits window names the end of the credits period (weeks away) as its reset: that is
    # no sign of a slow clock, and says nothing of the plan's reset.
    rig = make_rig().start()
    report = rate("rejected", rate_limit_type="overage", overage_status="allowed", resets_at=int(time.time()) + 20 * DAY, raw={"isUsingOverage": True})
    billed(rig, report)
    hold = rig.controller._holds[""]
    assert not hold.reset_known and abs(hold.until - (time.time() + session_module.CREDITS_HOLD_GUESS)) < 60


def test_a_guess_never_ends_a_hold_that_is_there_sooner(make_rig, monkeypatch):
    # With the clock set back, the user lets credits pay for one request; its report (the same
    # weekly reset, not believed now) must not shorten the hold once "plan only" is back on.
    monkeypatch.setattr(session_module, "_boot_id", lambda: "")
    rig = make_rig().start()
    reset = int(time.time()) + 3 * DAY
    billed(rig, weekly(reset))
    clocks(monkeypatch, wall=-10 * DAY)
    time.sleep(0.3)
    before = rig.controller._holds[""].until
    switch(rig, plan_only=False)
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="the session without plan only")
    rig.idle()

    @rig.script
    async def paid(client):
        yield weekly(reset)
        yield assistant("済みました")

    rig.controller.submit("二つ目")
    rig.finished(2)
    rig.idle()
    hold = rig.controller._holds[""]
    assert hold.until >= before and hold.kept_end == (reset, True)
    switch(rig, plan_only=True)
    rig.wait(lambda: len(rig.hub.clients) == 3 and rig.hub.clients[2].connected, what="the session with plan only")
    rig.idle()
    clocks(monkeypatch, wall=-10 * DAY + 5 * HOUR + 120, awake=5 * HOUR + 120)
    time.sleep(0.3)
    before_sent = len(rig.hub.sent_texts)
    rig.controller.submit("三つ目")
    assert rig.finished(3).outcome == "limit" and len(rig.hub.sent_texts) == before_sent


def test_a_kept_hold_further_away_than_the_longest_holds_for_the_longest(make_rig, tmp_path):
    # Kept by a clock ahead of the PC's now (set back since Hayate closed, with no boot to tell).
    kept = tmp_path / "work" / session_module.CREDITS_HOLD_FILE
    kept.parent.mkdir(parents=True)
    until = time.time() + 9 * 86400
    kept.write_text(json.dumps([{"until": until, "reset_known": True, "model": "", "usage": {"status": "rejected", "limit_type": "five_hour", "resets_at": int(until)}}]), encoding="utf-8")
    rig = make_rig().start()
    hold = rig.controller._holds[""]
    assert not hold.reset_known and abs(hold.until - (time.time() + session_module.CREDITS_HOLD_LONGEST)) < 60
    assert rig.log.of(UsageChanged)[-1].resets_at is None  # the far reset is not shown
    rig.controller.submit("やって")
    assert rig.finished().outcome == "limit" and rig.hub.sent_texts == []


@pytest.mark.parametrize("wall_left, awake_left, kept_left, known", [
    (-3600, 3 * 3600, 3 * 3600, False),  # the PC's clock was set on past the reset: the end on the awake clock
    (10 * 3600, 3 * 3600, 10 * 3600, True),  # set back: the later end, the PC's clock's (as while Hayate runs)
    (9 * 86400, 3 * 3600, 3 * 3600, False),  # set back further than a hold can last: the end on the awake clock
    (3 * 3600, 9 * 86400, 3 * 3600, True),  # an end on the awake clock no hold can have is not believed: the PC's clock's
])
def test_a_hold_kept_in_the_same_boot_ends_at_the_later_of_its_two_ends(make_rig, tmp_path, monkeypatch, wall_left, awake_left, kept_left, known):
    monkeypatch.setattr(session_module, "_boot_id", lambda: "boot-1")
    kept = tmp_path / "work" / session_module.CREDITS_HOLD_FILE
    kept.parent.mkdir(parents=True)
    reset = int(time.time() + wall_left)
    kept.write_text(json.dumps([{
        "until": reset, "reset_known": True, "model": "", "boot": "boot-1", "deadline": session_module._awake() + awake_left,
        "usage": {"status": "rejected", "limit_type": "five_hour", "resets_at": reset},
    }]), encoding="utf-8")
    rig = make_rig().start()
    hold = rig.controller._holds[""]
    assert abs(hold.until - (time.time() + kept_left)) < 60 and hold.reset_known is known
    assert abs(hold.deadline - (session_module._awake() + kept_left)) < 60
    assert rig.log.of(UsageChanged)[-1].resets_at == (reset if known else None)
    rig.controller.submit("やって")
    assert rig.finished().outcome == "limit" and rig.hub.sent_texts == []


@pytest.mark.parametrize("boot_now, extra", [
    ("boot-2", {"boot": "boot-1", "deadline": "AWAKE+3h"}),  # another boot: its awake clock means nothing here
    ("", {"boot": "boot-1", "deadline": "AWAKE+3h"}),  # no boot identifier here (Windows): the PC's clock alone
    ("boot-1", {}),  # kept by a Hayate that did not keep the awake end
    ("boot-1", {"boot": "boot-1", "deadline": "NaN"}),
    ("boot-1", {"boot": "boot-1", "deadline": "AWAKE+9d"}),  # not believable
    ("boot-1", {"boot": "boot-1", "deadline": "AWAKE-60"}),  # over by the awake clock as well
    ("boot-1", {"boot": "boot-1", "deadline": "soon"}),
])
def test_a_kept_hold_over_by_the_pcs_clock_ends_unless_its_boot_says_otherwise(make_rig, tmp_path, monkeypatch, boot_now, extra):
    monkeypatch.setattr(session_module, "_boot_id", lambda: boot_now)
    awake = session_module._awake()
    values = {"AWAKE+3h": awake + 3 * 3600, "AWAKE+9d": awake + 9 * 86400, "AWAKE-60": awake - 60, "NaN": float("nan")}
    entry = {"until": time.time() - 60, "reset_known": True, "model": "", "usage": {"status": "rejected", "limit_type": "five_hour"}}
    entry.update({key: values.get(value, value) for key, value in extra.items()})
    kept = tmp_path / "work" / session_module.CREDITS_HOLD_FILE
    kept.parent.mkdir(parents=True)
    kept.write_text(json.dumps([entry]), encoding="utf-8")
    rig = make_rig().start()
    assert rig.controller._holds == {} and not kept.exists()
    rig.script(hello)
    rig.controller.submit("やって")
    assert rig.finished().outcome == "done"


def test_there_is_a_boot_identifier_on_linux_only():
    boot = session_module._boot_id()
    if sys.platform.startswith("linux"):
        assert boot and boot == session_module._boot_id()
    else:
        assert boot == ""


@pytest.mark.parametrize("content", [
    "{not json",
    "[]",
    '{"until": 1}',
    '[{"until": 1, "reset_known": true, "model": "", "usage": {"status": "rejected"}}]',  # long over
    '[{"until": 1e12, "reset_known": true, "model": "", "usage": {"status": "rejected"}}]',  # not believable
    '[{"until": "soon", "model": "", "usage": {"status": "rejected"}}]',
    '[{"until": Infinity, "reset_known": true, "model": "", "usage": {"status": "rejected"}}]',  # Python's json reads these
    '[{"until": NaN, "reset_known": true, "model": "", "usage": {"status": "rejected"}}]',
    pytest.param("[" * 100000 + "]" * 100000, id="nested-too-deep"),  # RecursionError, not a ValueError
])
def test_a_kept_hold_that_is_over_or_broken_is_dropped(make_rig, tmp_path, content):
    kept = tmp_path / "work" / session_module.CREDITS_HOLD_FILE
    kept.parent.mkdir(parents=True)
    kept.write_text(content, encoding="utf-8")
    rig = make_rig().start()
    assert not kept.exists()
    rig.script(hello)
    rig.controller.submit("やって")
    assert rig.finished().outcome == "done"


@pytest.mark.parametrize("usage", ['{"limit_type": "five_hour"}', '{"status": "weird"}', '{"status": null}'])
def test_a_kept_hold_without_a_valid_status_is_dropped(make_rig, tmp_path, usage):
    kept = tmp_path / "work" / session_module.CREDITS_HOLD_FILE
    kept.parent.mkdir(parents=True)
    kept.write_text('[{"until": %r, "reset_known": true, "model": "", "usage": %s}]' % (time.time() + 3600, usage), encoding="utf-8")
    rig = make_rig().start()
    assert rig.controller._holds == {} and not kept.exists()
    rig.script(hello)
    rig.controller.submit("やって")
    assert rig.finished().outcome == "done"


@pytest.mark.parametrize("figures, shown", [
    ('"status": "rejected", "resets_at": Infinity', {"resets_at": None}),
    ('"status": "rejected", "resets_at": NaN', {"resets_at": None}),
    ('"status": "rejected", "resets_at": 1e18', {"resets_at": None}),  # beyond any clock: the panel's tip would fail
    ('"status": "rejected", "resets_at": -5', {"resets_at": None}),
    ('"status": "allowed", "utilization": NaN, "resets_at": RESET', {"utilization": None, "resets_at": "RESET"}),
    ('"status": "allowed", "utilization": -Infinity', {"utilization": None}),
])
def test_a_kept_hold_with_impossible_figures_still_holds_and_shows_none_of_them(make_rig, tmp_path, figures, shown):
    reset = int(time.time()) + 3600
    kept = tmp_path / "work" / session_module.CREDITS_HOLD_FILE
    kept.parent.mkdir(parents=True)
    usage = '{"limit_type": "five_hour", %s}' % figures.replace("RESET", str(reset))
    kept.write_text('[{"until": %r, "reset_known": true, "model": "", "usage": %s}]' % (time.time() + 3600, usage), encoding="utf-8")
    rig = make_rig().start()
    assert sorted(rig.controller._holds) == [""]
    panel = rig.log.of(UsageChanged)[-1]
    for name, value in shown.items():
        assert getattr(panel, name) == (reset if value == "RESET" else value)
    rig.controller.submit("やって")
    done = rig.finished()
    assert done.outcome == "limit" and rig.hub.sent_texts == []


@pytest.mark.parametrize("resets_at", [10**18, -1])
def test_a_reported_reset_no_clock_can_show_is_not_passed_to_the_panel(rig, resets_at):
    @rig.script
    async def warned(client):
        yield rate("allowed_warning", rate_limit_type="five_hour", utilization=0.9, resets_at=resets_at)
        yield assistant("済みました")

    rig.controller.submit("やって")
    assert rig.finished().outcome == "done"
    shown = rig.log.of(UsageChanged)[-1]
    assert (shown.status, shown.utilization, shown.resets_at) == ("allowed_warning", 0.9, None)


def test_a_kept_entry_that_cannot_be_read_is_dropped_and_the_others_kept(make_rig, tmp_path, monkeypatch):
    kept = tmp_path / "work" / session_module.CREDITS_HOLD_FILE
    kept.parent.mkdir(parents=True)
    until = time.time() + 3600
    kept.write_text(json.dumps([
        {"until": until, "reset_known": False, "model": "opus", "usage": {"status": "rejected"}},
        {"until": until, "reset_known": False, "model": "", "usage": {"status": "rejected", "limit_type": "five_hour"}},
    ]), encoding="utf-8")
    restored = session_module._Hold.restored.__func__

    def fragile(cls, entry, now, clock, *rest):
        if entry.get("model") == "opus":
            raise OverflowError("a value nobody foresaw")
        return restored(cls, entry, now, clock, *rest)

    monkeypatch.setattr(session_module._Hold, "restored", classmethod(fragile))
    rig = make_rig().start()
    assert sorted(rig.controller._holds) == [""]
    assert [entry["model"] for entry in json.loads(kept.read_text(encoding="utf-8"))] == [""]  # the file is rewritten
    rig.controller.submit("やって")
    assert rig.finished().outcome == "limit" and rig.hub.sent_texts == []


def test_the_end_of_another_models_hold_does_not_restart_the_session(make_rig, tmp_path):
    # The session runs Sonnet; a hold kept for Opus ends. Nothing about Sonnet has changed: the
    # conversation goes on in the same Claude Code.
    kept = tmp_path / "work" / session_module.CREDITS_HOLD_FILE
    kept.parent.mkdir(parents=True)
    kept.write_text(json.dumps([{"until": time.time() + 0.5, "reset_known": True, "model": "opus",
                                 "usage": {"status": "rejected", "limit_type": "seven_day_opus"}}]), encoding="utf-8")
    rig = make_rig(model="sonnet").start()
    assert sorted(rig.controller._holds) == ["opus"]
    rig.wait(lambda: not rig.controller._holds, what="the Opus hold to end")
    rig.script(hello)
    rig.controller.submit("やって")
    assert rig.finished().outcome == "done"
    assert len(rig.hub.clients) == 1 and len(rig.hub.clients[0].sent) == 1


@pytest.mark.parametrize("jump", [4 * 3600, -4 * 3600])
def test_moving_the_pcs_clock_does_not_end_the_hold_early(rig, monkeypatch, jump):
    reset = int(time.time()) + 3 * 3600

    @rig.script
    async def billed(client):
        yield credits_report(reset)
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    assert rig.finished(1).outcome == "limit"
    rig.idle()
    real = time.time
    monkeypatch.setattr(session_module.time, "time", lambda: real() + jump)
    time.sleep(0.3)  # a few housekeeping rounds with the moved clock
    rig.controller.submit("二つ目")
    second = rig.finished(2)
    assert second.outcome == "limit" and len(rig.hub.sent_texts) == 1
    hold = rig.controller._holds[""]
    # Ends when the later of the two clocks says so: the reset by the old clock, and by the new one.
    assert hold.until >= reset + max(jump, 0) - 60 and hold.deadline - session_module._awake() >= 3 * 3600 + max(-jump, 0) - 60


def test_a_hold_ends_at_its_time_while_the_pc_sleeps(rig, monkeypatch):
    reset = int(time.time()) + 2 * 3600

    @rig.script
    async def billed(client):
        yield credits_report(reset)
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    assert rig.finished(1).outcome == "limit"
    rig.idle()
    real_time, real_awake = time.time, session_module._awake
    monkeypatch.setattr(session_module.time, "time", lambda: real_time() + 3 * 3600)  # three hours asleep:
    monkeypatch.setattr(session_module, "_awake", lambda: real_awake() + 3 * 3600)  # both clocks went on
    rig.wait(lambda: rig.log.of(UsageChanged)[-1].status == "allowed", what="the hold to end")
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="a fresh session")
    rig.idle()
    rig.script(hello)
    rig.controller.submit("二つ目")
    assert rig.finished(2).outcome == "done"


def test_the_hold_ends_when_its_time_has_come(rig):
    reset = int(time.time()) + 2

    @rig.script
    async def billed(client):
        yield credits_report(reset)
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    assert rig.finished(1).outcome == "limit"
    rig.wait(lambda: rig.log.of(UsageChanged)[-1].status == "allowed", timeout=5, what="the hold to end")
    assert time.time() >= reset
    # A fresh Claude Code takes the next request: the old one would not report again what it
    # has reported, were credits still to pay.
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="a fresh session")
    rig.script(hello)
    rig.controller.submit("二つ目")
    assert rig.finished(2).outcome == "done" and len(rig.hub.clients[1].sent) == 1


def test_with_plan_only_off_a_task_carried_by_credits_is_done(make_rig):
    rig = make_rig(plan_only=False).start()
    reset = int(time.time()) + 3600

    @rig.script
    async def on_credits(client):
        yield credits_report(reset)  # the real shape: status "rejected" while credits carry the requests
        yield tool_use()
        await rig.hub.runtime.computer({"actions": [{"action": "left_click", "coordinate": [460, 320]}]})
        yield credits_report(reset)
        yield assistant("OKを押しました")

    rig.controller.submit("OKを押して")
    done = rig.finished()
    assert (done.outcome, done.summary) == ("done", "OKを押しました") and rig.pressed == ["OK"]
    assert rig.hub.clients[0].interrupts == 0
    rig.script(hello)
    rig.controller.submit("もう一度")
    assert rig.finished(2).outcome == "done"
    (notice,) = [n for n in rig.log.of(Notice) if n.message == S.CREDITS_IN_USE]  # once, not per report
    assert notice.level == "warn"


def test_switching_plan_only_off_lets_credits_pay_and_on_again_holds(rig):
    reset = int(time.time()) + 3600

    @rig.script
    async def billed(client):
        yield credits_report(reset)
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    assert rig.finished(1).outcome == "limit"
    rig.idle()
    switch(rig, plan_only=False)  # what OVERAGE_STOPPED tells the user to do
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="the session without plan only")

    @rig.script
    async def on_credits(client):
        yield credits_report(reset)
        yield assistant("続きをやりました")

    rig.controller.submit("続けて")
    assert rig.finished(2).summary == "続きをやりました"
    rig.idle()
    switch(rig, plan_only=True)
    rig.wait(lambda: len(rig.hub.clients) == 3 and rig.hub.clients[2].connected, what="the session with plan only")
    rig.controller.submit("三つ目")
    third = rig.finished(3)
    assert (third.outcome, third.summary) == ("limit", S.CREDITS_HOLD.format(until=until_reset(reset)))
    assert len(rig.hub.sent_texts) == 2


def test_a_report_of_the_plan_serving_again_ends_the_hold(make_rig):
    rig = make_rig(plan_only=False).start()

    @rig.script
    async def on_credits(client):
        yield credits_report(int(time.time()) + 3600)
        yield assistant("一つ目")

    @rig.script
    async def on_plan(client):
        yield rate("allowed", rate_limit_type="five_hour", utilization=0.05)  # a new window
        yield assistant("二つ目")

    rig.controller.submit("一")
    rig.finished(1)
    rig.controller.submit("二")
    rig.finished(2)
    rig.idle()
    switch(rig, plan_only=True)
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="the session with plan only")
    rig.script(hello)
    rig.controller.submit("三")
    assert rig.finished(3).outcome == "done"


# ---- switching "plan only" on while a request runs ---------------------------------------
def test_switching_plan_only_on_holds_for_the_running_request(make_rig):
    rig = make_rig(plan_only=False).start()
    switched = threading.Event()

    @rig.script
    async def working(client):
        yield assistant("作業中")
        while not switched.is_set():
            await asyncio.sleep(0.005)
        yield credits_report(int(time.time()) + 3600)
        yield assistant("終わりました")
        await client.wait_interrupt()

    rig.controller.submit("やって")
    rig.wait(lambda: rig.hub.sent_texts, what="the request sent")
    switch(rig, plan_only=True)
    rig.wait(lambda: rig.controller._settings_dirty, what="the change noted")
    switched.set()
    done = rig.finished()
    assert done.outcome == "limit" and done.summary.startswith(S.OVERAGE_STOPPED.split("{")[0])
    assert rig.hub.clients[0].interrupts == 1


def test_switching_plan_only_on_stops_a_request_running_on_credits_at_once(make_rig):
    rig = make_rig(plan_only=False).start()
    reset = int(time.time()) + 3600

    @rig.script
    async def on_credits(client):
        yield credits_report(reset)
        yield assistant("作業中")
        await client.wait_interrupt()

    rig.controller.submit("やって")
    rig.wait(lambda: [n for n in rig.log.of(Notice) if n.message == S.CREDITS_IN_USE], what="credits in use")
    switch(rig, plan_only=True)  # no further report needed
    done = rig.finished()
    assert (done.outcome, done.summary) == ("limit", S.CREDITS_STOPPED_FOR_PLAN_ONLY.format(until=until_reset(reset)))
    assert rig.hub.clients[0].interrupts == 1
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="the session with plan only")
    rig.controller.submit("次")
    nxt = rig.finished(2)
    assert (nxt.outcome, nxt.summary) == ("limit", S.CREDITS_HOLD.format(until=until_reset(reset)))
    assert len(rig.hub.sent_texts) == 1


def test_switching_plan_only_on_in_the_store_alone_holds_at_the_last_moment(make_rig, monkeypatch):
    # The settings dialog saves before it tells the controller: the store already says
    # "plan only" while the request takes its first look.
    rig = make_rig(plan_only=False).start()
    reset = int(time.time()) + 3600

    @rig.script
    async def on_credits(client):
        yield credits_report(reset)
        yield assistant("済みました")

    rig.controller.submit("一つ目")
    assert rig.finished(1).outcome == "done"
    rig.idle()
    executor = rig.controller._executor
    look = executor.look

    def look_while_saved(*args, **kwargs):
        rig.store.update(plan_only=True)  # no apply_settings() (yet)
        return look(*args, **kwargs)

    monkeypatch.setattr(executor, "look", look_while_saved)
    rig.controller.submit("二つ目")
    second = rig.finished(2)
    assert (second.outcome, second.summary) == ("limit", S.CREDITS_HOLD.format(until=until_reset(reset)))
    assert len(rig.hub.sent_texts) == 1


def test_switching_plan_only_on_in_the_store_alone_holds_for_a_key_the_session_reports(make_rig):
    rig = make_rig(plan_only=False).start()
    saved = threading.Event()

    @rig.script
    async def on_a_key(client):
        yield assistant("作業中")
        while not saved.is_set():
            await asyncio.sleep(0.005)
        yield SystemMessage(subtype="init", data={"apiKeySource": "ANTHROPIC_API_KEY", "tools": []})
        yield assistant("続けます")
        await client.wait_interrupt()

    rig.controller.submit("やって")
    rig.wait(lambda: rig.hub.sent_texts, what="the request sent")
    rig.store.update(plan_only=True)  # no apply_settings()
    saved.set()
    done = rig.finished()
    assert (done.outcome, done.summary) == ("error", S.NOT_PLAN_LOGIN.format(found="（環境変数 ANTHROPIC_API_KEY の APIキー）"))
    assert rig.hub.clients[0].interrupts == 1
    rig.wait(lambda: rig.controller.phase == Phase.ERROR, what="the session dropped")


def test_a_sign_in_check_that_finds_a_key_outweighs_the_plan_the_session_names(make_rig):
    key = AuthStatus("/fake/claude", logged_in=True, method="claude.ai", provider="firstParty", api_key_source="ANTHROPIC_API_KEY")
    rig = make_rig(auth=key, plan_only=False).start()  # PLAN_INFO: the session names Claude Max
    ready = rig.log.of(SessionReady)[-1]
    assert ready.plan_login is False and ready.plan == ""
    assert [n for n in rig.log.of(Notice) if n.message == S.NOT_PLAN_WARNING.format(found="（環境変数 ANTHROPIC_API_KEY の APIキー）")]


def test_switching_plan_only_on_stops_a_request_on_another_credential(make_rig):
    rig = make_rig(plan_only=False)
    rig.hub.server_info = {**PLAN_INFO, "account": KEY_ACCOUNT}
    rig.start()

    @rig.script
    async def working(client):
        yield assistant("作業中")
        await client.wait_interrupt()

    rig.controller.submit("やって")
    rig.wait(lambda: rig.hub.sent_texts, what="the request sent")
    switch(rig, plan_only=True)
    done = rig.finished()
    assert (done.outcome, done.summary) == ("stopped", S.STOPPED_FOR_PLAN_ONLY)
    rig.wait(lambda: rig.controller.phase == Phase.ERROR, what="the next connection refused")
    assert rig.log.of(PhaseChanged)[-1].detail == S.NOT_PLAN_LOGIN.format(found="（環境変数 ANTHROPIC_API_KEY の APIキー）")


# ---- proof of the plan --------------------------------------------------------------
def test_an_unproven_token_is_refused_when_plan_only(make_rig):
    rig = make_rig(auth=PROFILE_STATUS)
    rig.hub.server_info = {**PLAN_INFO, "account": PROFILE_ACCOUNT}
    rig.start(Phase.ERROR)
    assert rig.log.of(PhaseChanged)[-1].detail == S.NOT_PLAN_LOGIN.format(found="（種類を確認できないトークン）")
    rig.wait(lambda: unused(rig), what="the session closed unused")
    rig.controller.submit("やって")
    rig.wait(lambda: [n for n in rig.log.of(Notice) if n.level == "error"], what="error notice")
    assert rig.hub.sent_texts == []


def test_an_unproven_token_runs_with_a_warning_without_plan_only(make_rig):
    rig = make_rig(auth=PROFILE_STATUS, plan_only=False)
    rig.hub.server_info = {**PLAN_INFO, "account": PROFILE_ACCOUNT}
    rig.start()
    ready = rig.log.of(SessionReady)[-1]
    assert ready.plan_login is False
    assert [n for n in rig.log.of(Notice) if n.message == S.NOT_PLAN_WARNING.format(found="（種類を確認できないトークン）")]


def test_an_unreadable_sign_in_check_leaves_the_proof_to_the_session(make_rig):
    rig = make_rig(auth=AuthStatus("/fake/claude", error="unreadable"))
    rig.hub.server_info = {**PLAN_INFO, "account": PROFILE_ACCOUNT}
    rig.start(Phase.ERROR)
    assert rig.log.of(PhaseChanged)[-1].detail == S.NOT_PLAN_LOGIN.format(found="")
    rig.hub.server_info = dict(PLAN_INFO)  # a plan's name in the session's own report
    rig.controller.recheck_login()
    rig.idle()
    assert rig.log.of(SessionReady)[-1] == SessionReady(MODEL, True, "2.1.350", "Claude Max")


def test_a_plan_claude_code_has_no_name_for_is_proven_by_the_sign_in_check(make_rig):
    rig = make_rig()  # the check says: the stored claude.ai sign-in
    rig.hub.server_info = {**PLAN_INFO, "account": {"subscriptionType": "Claude API", "apiProvider": "firstParty"}}
    rig.start()
    ready = rig.log.of(SessionReady)[-1]
    assert ready.plan_login is True and ready.plan == ""


def test_the_setup_token_is_the_plan(make_rig):
    auth = AuthStatus("/fake/claude", logged_in=True, method="oauth_token", provider="firstParty", oauth_token_env=True)
    rig = make_rig(auth=auth)
    rig.hub.server_info = {**PLAN_INFO, "account": {"tokenSource": "CLAUDE_CODE_OAUTH_TOKEN", "apiProvider": "firstParty"}}
    rig.start()
    assert rig.log.of(SessionReady)[-1].plan_login is True


def test_plan_only_hides_anthropic_profiles_from_claude_code(rig):
    (call,) = rig.sanitized
    assert call["profile_dir"] == rig.controller._work_dir / session_module.PROFILE_DIR_NAME
    assert call["kept"] is rig.controller._kept_env


# ---- the sign-in check --------------------------------------------------------------
def test_the_sign_in_check_runs_alongside_the_connect_on_the_same_executable(make_rig, monkeypatch):
    asked, seen = [], []

    def auth_status(cli_path=None, timeout=20.0):
        asked.append(cli_path)
        time.sleep(0.3)
        seen.append([c.connected for c in rig.hub.clients])
        return AuthStatus(cli_path, logged_in=True, method="claude.ai", provider="firstParty")

    monkeypatch.setattr(session_module, "find_cli", lambda: "/found/claude")
    monkeypatch.setattr(session_module, "auth_status", auth_status)
    rig = make_rig()
    rig.controller._auth_check = None  # as in the app: `claude auth status` of the executable found
    rig.start()
    assert seen == [[True]]  # Claude Code had started while the check ran
    assert asked == ["/found/claude"] and rig.hub.clients[0].options.cli_path == "/found/claude"
    assert rig.log.of(SessionReady)[-1].plan_login


def test_the_first_session_runs_the_executable_the_sign_in_check_asked(make_rig, monkeypatch):
    monkeypatch.setattr(session_module, "find_cli", lambda: "/somewhere/else/claude")
    checked = AuthStatus("/stand-in/claude", logged_in=True, method="claude.ai", provider="firstParty")
    rig = make_rig(auth=checked)
    seen = []
    check = rig._auth

    def slow_check():
        time.sleep(0.2)
        seen.append(len(rig.hub.clients))
        return check()

    rig.controller._auth_check = slow_check
    rig.start()
    assert seen == [0]  # nothing was started before the check had named its executable
    assert [c.options.cli_path for c in rig.hub.clients] == ["/stand-in/claude"]


def test_a_session_started_on_another_executable_than_the_check_asked_is_not_used(rig):
    rig.auth = AuthStatus("/other/claude", logged_in=True, method="claude.ai", provider="firstParty")
    rig.controller.new_conversation()
    rig.wait(lambda: [c for c in rig.hub.clients if c.options.cli_path == "/other/claude" and c.connected], what="the session on the checked executable")
    rig.wait(lambda: all(not c.connected for c in rig.hub.clients if c.options.cli_path != "/other/claude"), what="the others closed")
    rig.idle()
    rig.script(hello)
    rig.controller.submit("やって")
    assert rig.finished().outcome == "done"
    assert [c.options.cli_path for c in rig.hub.clients if c.sent] == ["/other/claude"]


def test_a_refused_sign_in_closes_the_session_started_alongside(rig):
    def slow_check():
        time.sleep(0.2)
        return AuthStatus("/fake/claude", logged_in=False)

    rig.controller._auth_check = slow_check
    rig.controller.new_conversation()  # the executable is known now: it starts alongside the check
    rig.wait(lambda: rig.controller.phase == Phase.NEEDS_LOGIN, what="signed out")
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].disconnected, what="the session closed")
    assert rig.hub.clients[1].sent == [] and len(rig.log.of(SessionReady)) == 1


def test_every_connection_checks_the_sign_in(rig):
    calls = rig.auth_calls
    rig.controller.new_conversation()
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="the fresh session")
    assert rig.auth_calls == calls + 1


def built_in_check(monkeypatch, asked, signed_in=None):
    """``claude auth status`` as in the app, on whichever executable it is asked about."""

    def auth_status(cli_path=None, timeout=20.0):
        asked.append(cli_path)
        logged_in = signed_in is None or signed_in.is_set()
        return AuthStatus(cli_path, logged_in=logged_in, method="claude.ai" if logged_in else None, provider="firstParty")

    monkeypatch.setattr(session_module, "auth_status", auth_status)


def test_the_periodic_check_asks_the_executable_the_session_runs(make_rig, monkeypatch):
    asked = []
    built_in_check(monkeypatch, asked)
    monkeypatch.setattr(session_module, "find_cli", lambda: "/found/claude")
    monkeypatch.setattr(session_module, "SIGN_IN_RECHECK_INTERVAL", 0.05)
    rig = make_rig()
    rig.controller._auth_check = None
    rig.start()
    monkeypatch.setattr(session_module, "find_cli", lambda: "/found/later/claude")  # an update put another one in place
    rig.wait(lambda: len(asked) >= 3, what="the periodic checks")
    assert set(asked[:3]) == {"/found/claude"} and [c.options.cli_path for c in rig.hub.clients] == ["/found/claude"]


def test_the_sign_in_poll_asks_the_executable_the_check_found(make_rig, monkeypatch):
    asked, signed_in = [], threading.Event()
    built_in_check(monkeypatch, asked, signed_in)
    monkeypatch.setattr(session_module, "find_cli", lambda: "/found/claude")
    monkeypatch.setattr(session_module, "LOGIN_POLL_INTERVAL", 0.02)
    monkeypatch.setattr(session_module, "start_login", lambda cli_path=None: True)
    rig = make_rig()
    rig.controller._auth_check = None
    rig.start(Phase.NEEDS_LOGIN)
    monkeypatch.setattr(session_module, "find_cli", lambda: "/found/later/claude")
    first = len(asked)
    rig.controller.open_login()
    rig.wait(lambda: len(asked) >= first + 3, what="the poll")
    polled = asked[first:first + 3]
    signed_in.set()
    rig.idle()
    assert polled == ["/found/claude"] * 3


def test_the_expiry_is_checked_again_while_idle(make_rig, monkeypatch):
    monkeypatch.setattr(session_module, "SIGN_IN_RECHECK_INTERVAL", 0.2)
    rig = make_rig().start()
    assert not [n for n in rig.log.of(Notice) if "有効期限" in n.message]
    rig.auth = AuthStatus("/fake/claude", logged_in=True, method="claude.ai", provider="firstParty", expires_at=time.time() + 3600)
    rig.wait(lambda: [n for n in rig.log.of(Notice) if n.message == S.LOGIN_EXPIRING_SOON], what="the warning")
    time.sleep(0.5)
    assert len([n for n in rig.log.of(Notice) if "有効期限" in n.message]) == 1  # once per stage
    assert len(rig.hub.clients) == 1  # no new session for it


@pytest.mark.parametrize("days, text", [
    (2.5, S.LOGIN_EXPIRING.format(days=2)),
    (0.4, S.LOGIN_EXPIRING_SOON),  # not "あと0日ほど"
    (-0.1, S.LOGIN_EXPIRED),
])
def test_expiry_warning_wording(make_rig, days, text):
    auth = AuthStatus("/fake/claude", logged_in=True, method="claude.ai", provider="firstParty", expires_at=time.time() + days * 86400)
    rig = make_rig(auth=auth).start()
    assert [n.message for n in rig.log.of(Notice) if "有効期限" in n.message] == [text]


def test_the_sign_in_from_hayate_is_awaited_until_it_is_the_plan(make_rig, monkeypatch):
    monkeypatch.setattr(session_module, "LOGIN_POLL_INTERVAL", 0.05)
    monkeypatch.setattr(session_module, "start_login", lambda cli_path=None: True)
    console = AuthStatus("/fake/claude", logged_in=True, method="api_key", provider="firstParty", api_key_source="/login managed key")
    rig = make_rig(auth=console).start(Phase.ERROR)
    rig.controller.open_login()
    rig.wait(lambda: [n for n in rig.log.of(Notice) if n.message == S.LOGIN_STARTED], what="the sign-in opened")
    calls = rig.auth_calls
    rig.wait(lambda: rig.auth_calls >= calls + 3, what="the poll going on")
    assert rig.controller.phase == Phase.ERROR and rig.log.of(SessionReady) == []
    rig.auth = PLAN_AUTH  # the browser sign-in to the plan has completed
    rig.idle()
    assert rig.log.of(SessionReady)[-1].plan_login


# ---- the environment ----------------------------------------------------------------
def test_switching_plan_only_off_gives_the_environment_back(make_rig, monkeypatch):
    for name in (*BILLING_ENV_VARS, *MODEL_ENV_VARS, *REQUEST_ENV_VARS, auth_module.PROFILE_DIR_VAR):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-a-key")
    rig = make_rig()
    monkeypatch.setattr(session_module, "sanitize_environment", auth_module.sanitize_environment)  # the real one

    def check():
        if os.environ.get("ANTHROPIC_API_KEY"):
            return AuthStatus("/fake/claude", logged_in=True, method="api_key", provider="firstParty", api_key_source="ANTHROPIC_API_KEY")
        return AuthStatus("/fake/claude", logged_in=False)

    rig.controller._auth_check = check
    rig.hub.server_info = {**PLAN_INFO, "account": KEY_ACCOUNT}
    rig.start(Phase.NEEDS_LOGIN)
    profiles = rig.controller._work_dir / session_module.PROFILE_DIR_NAME
    assert "ANTHROPIC_API_KEY" not in os.environ and os.environ[auth_module.PROFILE_DIR_VAR] == str(profiles)
    assert [n for n in rig.log.of(Notice) if n.message == S.API_KEY_REMOVED.format(names="ANTHROPIC_API_KEY")]

    switch(rig, plan_only=False)  # no session exists: the key comes back before the check
    rig.idle()
    assert os.environ.get("ANTHROPIC_API_KEY") == "sk-ant-test-not-a-key" and auth_module.PROFILE_DIR_VAR not in os.environ
    assert rig.log.of(SessionReady)[-1].plan_login is False

    switch(rig, plan_only=True)
    rig.wait(lambda: rig.controller.phase == Phase.NEEDS_LOGIN, what="signed out without the key")
    assert "ANTHROPIC_API_KEY" not in os.environ


# ---- wording --------------------------------------------------------------------------
def test_a_rate_limit_outside_the_plan_is_not_called_the_plans_limit(make_rig):
    rig = make_rig(plan_only=False)
    rig.hub.server_info = {**PLAN_INFO, "account": KEY_ACCOUNT}
    rig.start()

    @rig.script
    async def limited(client):
        yield assistant("Rate limited", error="rate_limit", model="<synthetic>")
        yield result(is_error=True)

    rig.controller.submit("やって")
    done = rig.finished()
    assert (done.outcome, done.summary) == ("limit", S.MODEL_ERROR["rate_limit"])
