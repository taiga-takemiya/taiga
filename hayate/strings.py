"""User-facing Japanese text produced outside the UI layer (steps, confirmations, errors).

Keeping it in one module makes the wording easy to review and change. UI-only labels
live in ``hayate.ui.strings``.
"""

from __future__ import annotations

# ---- step titles shown in the activity feed -------------------------------------
STEP_TITLES = {
    "left_click": "クリック",
    "right_click": "右クリック",
    "middle_click": "中クリック",
    "double_click": "ダブルクリック",
    "triple_click": "トリプルクリック",
    "mouse_move": "ポインターを移動",
    "left_click_drag": "ドラッグ",
    "left_mouse_down": "ボタンを押す",
    "left_mouse_up": "ボタンを離す",
    "cursor_position": "ポインター位置を確認",
    "scroll": "スクロール",
    "type": "入力",
    "key": "キー操作",
    "hold_key": "キーを長押し",
    "wait": "待機",
    "screenshot": "画面を確認",
    "zoom": "拡大して確認",
    "focus_window": "ウィンドウを前面に",
    "read_clipboard": "クリップボードを読む",
    "write_clipboard": "クリップボードに書く",
    "open": "開く",
}

SCROLL_DIRECTIONS = {"up": "上", "down": "下", "left": "左", "right": "右"}

# ---- confirmations --------------------------------------------------------------
CONFIRM_EVERY_STEP_TITLE = "次の操作を実行します"
CONFIRM_RISKY_CLICK = "「{name}」を押します"
CONFIRM_RISKY_CLICK_DETAIL = "取り消せない可能性のある操作です。実行してよいですか？"
CONFIRM_PASSWORD_FIELD = "パスワード欄に入力します"
CONFIRM_PASSWORD_FIELD_DETAIL = "パスワード欄への自動入力です。心当たりがなければ「やめる」を選んでください。"
CONFIRM_TERMINAL = "コマンドを入力します"
CONFIRM_TERMINAL_DETAIL = "「{window}」に次の内容を入力します:\n{text}"
CONFIRM_PERMANENT_DELETE = "完全に削除します（Shift+Delete）"
CONFIRM_PERMANENT_DELETE_DETAIL = "ごみ箱を経由せずに削除されます。実行してよいですか？"
CONFIRM_OPEN_PROGRAM = "プログラムを実行します"
CONFIRM_OPEN_PROGRAM_DETAIL = "次のファイルを実行します:\n{target}"

# ---- blocks ---------------------------------------------------------------------
BLOCK_LOCK = "画面のロック（Win+L）は実行できません"
BLOCK_SAS = "Ctrl+Alt+Delete は自動操作できません"
BLOCK_WINDOW = "「{window}」は操作対象から除外されています"

# ---- task outcomes --------------------------------------------------------------
OUTCOME_DONE = "完了しました"
OUTCOME_STOPPED = "停止しました"
OUTCOME_TAKEOVER = "マウス操作を検知したので停止しました"
OUTCOME_ESCAPE = "Escキーで停止しました"
OUTCOME_MAX_STEPS = "手順が上限（{n}回）に達したので中断しました。続ける場合は「続けて」と入力してください。"
OUTCOME_ERROR = "エラーで中断しました: {message}"

# ---- session / account ----------------------------------------------------------
NEED_LOGIN = "Claude にサインインしていません。サインインしてください。"
API_KEY_REMOVED = "課金先を切り替える環境変数（{names}）は、「プラン内のみで使う」がオンの間は使いません。使う場合は設定でオフにしてください。"
# {found} is AUTH_FOUND with the name of what was found, or empty when it has no name in AUTH_SOURCES.
NOT_PLAN_LOGIN = (
    "プランのサインインか確認できない認証{found}のため、接続を止めています。"
    "設定の「サインインし直す」でプランのアカウントにサインインするか、「プラン内のみで使う」をオフにしてください。"
)
NOT_PLAN_WARNING = (
    "プランのサインインか確認できない認証{found}で動作しています。API の利用料金がかかる可能性があります。"
    "プランの利用枠だけで使うには、設定で「プラン内のみで使う」をオンにしてください。"
)
AUTH_FOUND = "（{name}）"
#: What authenticates, in words: never the internal values Claude Code reports.
AUTH_SOURCES = {
    "ANTHROPIC_API_KEY": "環境変数 ANTHROPIC_API_KEY の APIキー",
    "api_key": "APIキー",
    "apiKeyHelper": "apiKeyHelper の設定で得る APIキー",
    "api_key_helper": "apiKeyHelper の設定で得る APIキー",
    "/login managed key": "Claude Console の APIキー",
    "ANTHROPIC_AUTH_TOKEN": "環境変数 ANTHROPIC_AUTH_TOKEN のトークン",
    "oauth_token": "種類を確認できないトークン",
    "profile": "Anthropic のプロファイル",
    "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR": "外部から渡されたトークン",
    "CCR_OAUTH_TOKEN_FILE": "外部から渡されたトークン",
    "third_party": "他社のクラウドサービス",
    "bedrock": "Amazon Bedrock",
    "vertex": "Google Vertex AI",
    "foundry": "Microsoft Foundry",
    "anthropicAws": "Claude Platform on AWS",
    "anthropicGoogleCloud": "Claude Platform on Google Cloud",
    "mantle": "Amazon Bedrock（Mantle）",
    "gateway": "クラウドのゲートウェイ",
}
AUTH_SOURCE_UNKNOWN = "種類を確認できない認証"
LIMIT_REACHED = "プランの利用上限に達しました。{reset}"
LIMIT_RESET_AT = "{time} にリセットされます。"
LIMIT_WARNING = "プランの利用上限が近づいています（{percent}%）。"
# {until} is CREDITS_UNTIL_RESET, or CREDITS_UNTIL_GUESS when Claude Code gave no reset time.
OVERAGE_STOPPED = (
    "プランの利用枠ではなく、使用量クレジット（課金）での利用に切り替わったため停止しました。"
    "直前の1回分のやり取りは、クレジットで支払われた可能性があります。{until}"
    "すぐに続けるには、設定で「プラン内のみで使う」をオフにしてください。"
)
CREDITS_HOLD = (
    "今は使用量クレジット（課金）での利用になるため、この依頼は実行しませんでした。{until}"
    "すぐに続けるには、設定で「プラン内のみで使う」をオフにしてください。"
)
CREDITS_STOPPED_FOR_PLAN_ONLY = "「プラン内のみで使う」をオンにしたため、使用量クレジット（課金）で動いていた依頼を停止しました。{until}"
CREDITS_UNTIL_RESET = "{time} にプランの利用枠がリセットされるまで、実行しません。"
CREDITS_UNTIL_GUESS = "リセットの時刻が分からないため、{time} 頃まで実行しません。"
# The same when only one model is paid from credits; {model} is a name from MODEL_NAMES.
OVERAGE_STOPPED_MODEL = (
    "{model} がプランの利用枠ではなく、使用量クレジット（課金）での利用に切り替わったため停止しました。"
    "直前の1回分のやり取りは、クレジットで支払われた可能性があります。{until}"
    "設定の「モデル」で別のモデルを選ぶと、プランの利用枠で続けられる場合があります。"
)
CREDITS_HOLD_MODEL = (
    "今は {model} が使用量クレジット（課金）での利用になるため、この依頼は実行しませんでした。{until}"
    "設定の「モデル」で別のモデルを選ぶと、プランの利用枠で続けられる場合があります。"
)
CREDITS_MODEL_UNTIL_RESET = "{time} に {model} の利用枠がリセットされるまで、{model} では実行しません。"
CREDITS_MODEL_UNTIL_GUESS = "リセットの時刻が分からないため、{time} 頃まで {model} では実行しません。"
MODEL_NAMES = {"haiku": "Haiku", "sonnet": "Sonnet", "opus": "Opus"}
CREDITS_IN_USE = "プランの利用枠ではなく、使用量クレジット（課金）で続けています。課金を止めるには、設定で「プラン内のみで使う」をオンにしてください。"
STOPPED_FOR_PLAN_ONLY = (
    "「プラン内のみで使う」をオンにしたため、プランのサインインか確認できない認証で動いていた依頼を停止しました。"
    "プランのサインインで使える状態になったら、もう一度依頼してください。"
)
LIMIT_WARNING_PLAIN = "プランの利用上限が近づいています。"
CREDITS_ENABLED_NOTE = " 使用量クレジットがオンになっているため、上限を超えると課金に切り替わります（「プラン内のみで使う」がオンならハヤテは切り替わりを検知した時点で停止します）。"
CLI_NOT_FOUND = "Claude Code が見つかりません。README の手順でインストールしてください。"
SESSION_LOST = "Claude との接続が切れました。再接続しています…"
CONNECT_FAILED = "Claude を起動できませんでした: {message}"
NO_RESPONSE = "Claude から応答がありません。通信環境を確認して、もう一度お試しください。"
DESKTOP_INIT_FAILED = "画面操作の準備に失敗しました: {message}"
DESKTOP_ERROR = "画面を取得できませんでした: {message}"
DESKTOP_NOT_RESPONDING = "画面の操作が応答しません。操作先のアプリが固まっていないか確認して、もう一度お試しください。"
LOGIN_EXPIRING = "Claude のサインインの有効期限があと{days}日ほどで切れます。設定の「サインインし直す」から更新してください。"
LOGIN_EXPIRING_SOON = "Claude のサインインの有効期限がまもなく（1日以内に）切れます。設定の「サインインし直す」から更新してください。"
LOGIN_EXPIRED = "Claude のサインインの有効期限が切れています。設定の「サインインし直す」からサインインし直してください。"
LOGIN_COMMAND_HINT = "サインイン用の画面を開けませんでした。ターミナルで次のコマンドを実行してください:\n{command}"
LOGIN_STARTED = "ブラウザーでサインインを完了してください。完了すると自動的に使えるようになります。"
NOT_READY = "まだ準備ができていません。少し待ってからもう一度お試しください。"
PLAN_LOGIN_OK = "プランのサインインで動作しています"
MODEL_ERROR = {
    "authentication_failed": "サインインの有効期限が切れています。もう一度サインインしてください。",
    "billing_error": "アカウントの支払い状況に問題があります。claude.ai の設定を確認してください。",
    "rate_limit": "利用上限に達しました。しばらくしてからもう一度お試しください。",
    "invalid_request": "リクエストが拒否されました。新しい会話でもう一度お試しください。",
    "server_error": "Claude 側で一時的なエラーが発生しました。もう一度お試しください。",
    "unknown": "不明なエラーが発生しました。もう一度お試しください。",
}


def quote(text: str, limit: int = 40) -> str:
    """「…」 around text, shortened for one-line display."""
    flat = " ".join(text.split())
    if len(flat) > limit:
        flat = flat[: limit - 1] + "…"
    return f"「{flat}」"
