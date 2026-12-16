"""Japanese labels of the panel (header, feed, cards, status line, voice).

Text produced by the agent side (step titles, outcome summaries, notices) lives in
``hayate.strings``; this module only holds what the panel itself says.
"""

from __future__ import annotations

import datetime as _dt
import re as _re

from ..events import Phase

APP_TITLE = "ハヤテ"

# ---- header / bar ------------------------------------------------------------------
PHASE_TEXT = {
    Phase.STARTING: "起動中…",
    Phase.NEEDS_LOGIN: "サインインが必要です",
    Phase.IDLE: "準備OK",
    Phase.THINKING: "考え中…",
    Phase.ACTING: "操作中…",
    Phase.CONFIRMING: "確認待ち",
    Phase.STOPPING: "停止中…",
    Phase.ERROR: "エラー",
}

TIP_NEW = "新しい会話"
TIP_SETTINGS = "設定"
TIP_COLLAPSE = "小さくする"
TIP_EXPAND = "開く"
TIP_SEND = "送信"
TIP_STOP = "停止"
TIP_CLOSE = "閉じる"
TIP_MIC = "音声で入力"
TIP_MIC_STOP = "聞き取りを終了"
TIP_MIC_BUSY = "音声を準備しています"
TIP_MIC_NEEDS_MODEL = "音声入力を使えるようにする"

MENU_NEW = "新しい会話"
MENU_SETTINGS = "設定"
MENU_HIDE = "隠す"
MENU_QUIT = "終了"
MENU_COPY = "コピー"
MENU_SELECT_ALL = "すべて選択"

STOP = "停止"

# ---- request editor ----------------------------------------------------------------
PLACEHOLDER = "やってほしいことを入力（Enterで送信）"
PLACEHOLDER_SHORT = "やってほしいことを入力"  # where the field has too few lines for all of its hint
PLACEHOLDER_STARTING = "起動しています…"
PLACEHOLDER_LOGIN = "サインインすると使えます"
PLACEHOLDER_ERROR = "いまは使えません"
PLACEHOLDER_BUSY = "クリックで止めて、指示を変更できます"
PLACEHOLDER_BUSY_SHORTER = ("クリックで指示を変更", "クリックで変更")  # for a narrow field with few lines
PLACEHOLDER_QUESTION = "答えはここにも入力できます"
PLACEHOLDER_QUESTION_SHORTER = ("ここにも答えを入力",)
PLACEHOLDER_LISTENING = "聞いています…"
PLACEHOLDER_TRANSCRIBING = "文字にしています…"
HOTKEY_HINT_SUMMON = "呼び出し {keys}"
HOTKEY_HINT_HOLD = "長押しで音声入力"  # under HOTKEY_HINT_SUMMON: holding that key talks
HOTKEY_HINT_TALK = "押している間 音声入力 {keys}"  # the extra talk key, when one is set

# ---- feed --------------------------------------------------------------------------
OUTCOME_LABEL = {
    "done": "完了",
    "stopped": "停止しました",
    "takeover": "中断しました",
    "limit": "上限に達しました",
    "error": "エラー",
}


def duration_text(seconds: float) -> str:
    """"3.2秒" / "1分05秒"; empty for durations too short to be worth showing."""
    if seconds < 0.05:
        return ""
    if seconds < 60:
        return f"{seconds:.1f}秒"
    minutes, rest = divmod(int(round(seconds)), 60)
    return f"{minutes}分{rest:02d}秒"


def meta_text(outcome: str, seconds: float, steps: int) -> str:
    """The small line under a finished request, e.g. "完了・3.2秒・4手順"."""
    parts = [OUTCOME_LABEL["done"]] if outcome == "done" else []
    duration = duration_text(seconds)
    if duration:
        parts.append(duration)
    if steps > 0:
        parts.append(f"{steps}手順")
    return "・".join(parts)


# ---- text written by the model ----------------------------------------------------
_HEADING = _re.compile(r"^([ \t]*)#{1,6}(?:[ \t]+|$)", _re.MULTILINE)
_BULLET = _re.compile(r"^([ \t]*)[-*][ \t]+", _re.MULTILINE)
_INLINE = _re.compile(
    r"(`+)(?P<code>[^`\n](?:[^\n]*?[^`\n])?)\1"  # `code`, ``code``
    r"|\*\*(?=\S)(?P<strong>[^\n]+?)(?<=\S)\*\*"  # **strong**
    r"|__(?=\S)(?P<under>[^\n]+?)(?<=\S)__"  # __strong__
)
_NAME = _re.compile(r"[A-Za-z0-9_]+")


def strip_marks(text: str) -> str:
    """The model's text without the Markdown marks it sometimes writes although it is told not to.

    The panel shows text as plain text (never rendered: it is untrusted), so the marks
    would show as raw symbols. Only these change: ``**x**`` and ``__x__`` -> x, `` `x` `` -> x
    (inside it nothing else changes), leading ``#``s of a line -> removed, a leading "- " or
    "* " of a line -> "・". A lone ``*`` or ``_`` stays, and so does a name such as
    ``__init__`` (``__`` around a plain ASCII name is part of the name, not emphasis).
    """

    def inline(match: _re.Match[str]) -> str:
        if match.group("code") is not None:
            return match.group("code")
        inner = match.group("strong")
        if inner is None:
            inner = match.group("under")
            if _NAME.fullmatch(inner):
                return match.group(0)
        return _INLINE.sub(inline, inner)

    text = _HEADING.sub(r"\1", text)
    text = _BULLET.sub(r"\1・", text)
    return _INLINE.sub(inline, text)


# ---- cards -------------------------------------------------------------------------
CONFIRM_TAG = {"model": "確認", "policy": "安全確認", "every_step": "毎回確認"}
CONFIRM_APPROVE = "実行する"
CONFIRM_DENY = "やめる"

QUESTION_TAG = "質問"
QUESTION_PLACEHOLDER = "答えを入力"
QUESTION_SEND = "送信"
QUESTION_DISMISS = "やめる"

SIGNIN_TITLE = "Claude にサインインしてください"
SIGNIN_BODY = "ブラウザーが開きます。Claude のプラン（Pro / Max）のアカウントでサインインしてください。"
SIGNIN_OPEN = "サインインする"
SIGNIN_RECHECK = "もう一度確認"

ERROR_TITLE = "問題が起きています"
ERROR_FALLBACK = "原因を特定できませんでした。もう一度お試しください。"
ERROR_RETRY = "再試行"

WELCOME_TITLE = "ハヤテへようこそ"
WELCOME_LINES = (
    ("type", "やりたいことを入力するか、マイクを押して話してください。Claude が画面を見て操作します。"),
    ("stop", "止めるには Esc キーを押すか、マウスを動かします。"),
    ("check", "送信・削除・購入などの前には、確認を出すようにしています。"),  # best effort: never 「必ず」
    ("screenshot", "画面が Claude に送られるのは、依頼の実行中だけです。"),
)
WELCOME_START = "はじめる"

# ---- status line -------------------------------------------------------------------
PLAN_OK = "プラン内で動作中"
NOT_PLAN = "プラン以外の認証で動作中"
NOT_PLAN_TIP = (
    "Claude のプラン以外の認証（APIキーなど）が使われています。APIの利用料金がかかる可能性があります。\n"
    "設定 → 「プラン内のみで使う」をオンにすると、プランのサインイン以外では動作しなくなります。"
)
OVERAGE = "追加利用（課金）中"
OVERAGE_STATE = "追加利用（課金）で動作中"
OVERAGE_TIP = "プランの上限を超えた分の追加利用（使用量クレジット）で動作しています。料金がかかります。"
USAGE_LABEL = {
    "five_hour": "5時間枠",
    "seven_day": "週間枠",
    "seven_day_opus": "週間枠（Opus）",
    "seven_day_sonnet": "週間枠（Sonnet）",
    "overage": "追加利用",
}
USAGE_FALLBACK_LABEL = "利用枠"
USAGE_REJECTED = "上限に到達"
USAGE_NEAR = "残りわずか"
USAGE_RESET_TIP = "{time} にリセットされます"

MODEL_NAMES = (("haiku", "Haiku"), ("sonnet", "Sonnet"), ("opus", "Opus"))


def model_name(model_id: str) -> str:
    """A model id -> the family name in it ("...-sonnet-..." -> "Sonnet"); unknown ids are shown as they are."""
    lowered = model_id.lower()
    for key, name in MODEL_NAMES:
        if key in lowered:
            return name
    return model_id


def plan_text(plan: str, model_id: str) -> str:
    text = f"{PLAN_OK}（{plan}）" if plan else PLAN_OK
    name = model_name(model_id)
    return f"{text}・{name}" if name else text


def overage_text(model_id: str) -> str:
    """The status line while extra usage is paid for (never also "in the plan")."""
    name = model_name(model_id)
    return f"{OVERAGE_STATE}・{name}" if name else OVERAGE_STATE


def usage_text(limit_type: str, utilization: float | None, status: str) -> str:
    """"5時間枠 62%"; without a known utilization only a state that needs attention is shown."""
    label = USAGE_LABEL.get(limit_type, USAGE_FALLBACK_LABEL)
    if utilization is not None:
        return f"{label} {round(utilization * 100)}%"
    if status == "rejected":
        return f"{label} {USAGE_REJECTED}"
    if status == "allowed_warning":
        return f"{label} {USAGE_NEAR}"
    return ""


def reset_tip(resets_at: object, now: _dt.datetime | None = None) -> str:
    """"14:05 にリセットされます" for a Unix time; "" when there is no such time to show.

    The number comes from Claude Code's rate-limit event as it was sent: anything that is no
    usable time (not finite, not after 1970, beyond what the platform's clock functions take,
    such as 10**18 or 2**63, or no number at all) shows no reset time instead of raising in
    the middle of updating the status line.
    """
    if isinstance(resets_at, bool) or not isinstance(resets_at, (int, float)):
        return ""
    try:
        if not resets_at > 0:  # also NaN
            return ""
        when = _dt.datetime.fromtimestamp(resets_at)
    except (OverflowError, OSError, ValueError):
        return ""
    now = now or _dt.datetime.now()
    text = f"{when:%H:%M}" if when.date() == now.date() else f"{when.month}/{when.day} {when:%H:%M}"
    return USAGE_RESET_TIP.format(time=text)


# ---- settings window (texts the panel's team keeps; the rest is in shell_strings) -----
HOTKEY_CAPTURE = "キーを押してください"
HOTKEY_CAPTURE_NOTE = "Ctrl と Alt を押しながら、使いたいキー（文字・数字・F キーなど）を押してください。名前を入力して Enter でも変えられます。"
HOTKEY_CAPTURE_REGISTERED = (
    "いまのキー（{keys}）は使用中のため、ここでは押せません。変えるときは、Ctrl と Alt を押しながら新しいキーを押してください。"
)
HOTKEY_CAPTURE_COMMON = "{keys} は、ほかのアプリでよく使われる組み合わせです。Ctrl と Alt を押しながら、文字などのキーを押してください（例: Ctrl+Alt+K）。"
VOICE_CANNOT_LOAD = (
    "音声入力の部品は入っていますが、読み込めませんでした。このパソコンでは、いまは音声入力を使えません。"
    "ハヤテを入れ直すと直ることがあります。"
)
VOICE_NOT_LOADED = "使えません"

# ---- voice -------------------------------------------------------------------------
VOICE_LISTENING = "聞いています…"
VOICE_TRANSCRIBING = "文字にしています…"
VOICE_NOT_HEARD = "聞き取れませんでした"
VOICE_TYPING_WAIT = "音声を聞き取っている間は入力できません。終わってから入力してください。"
VOICE_NEEDS_MODEL = "音声入力には音声モデルのダウンロードが必要です（通信量 約700MB・保存 約160MB）"
VOICE_DOWNLOAD = "ダウンロード"
VOICE_DOWNLOADING = "音声モデルをダウンロード中…"
VOICE_CANCEL = "キャンセル"
VOICE_UNAVAILABLE = "音声入力は使えません。設定の「音声」を確認してください。"
VOICE_NOT_READY = {
    "off": "音声入力の準備ができていません。マイクボタンを押して準備してください。",
    "needs_model": "音声入力には音声モデルのダウンロードが必要です。マイクボタンを押してください。",
    "downloading": "音声モデルをダウンロード中です。終わるまでお待ちください。",
    "loading": "音声モデルを読み込み中です。少し待ってからもう一度お試しください。",
    "transcribing": "前の音声を文字にしています。少し待ってからもう一度お試しください。",
    "error": "音声入力でエラーが起きています。マイクボタンを押してもう一度お試しください。",
}
