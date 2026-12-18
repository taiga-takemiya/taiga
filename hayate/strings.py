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
CLI_NOT_FOUND = "Claude Code が見つかりません。ハヤテを終了してから、ハヤテのフォルダーの scripts\\install.bat をもう一度実行してください。"
SESSION_LOST = "Claude との接続が切れました。再接続しています…"
NO_RESPONSE = "Claude から応答がありません。通信環境を確認して、もう一度お試しください。"
DESKTOP_NOT_RESPONDING = "画面の操作が応答しません。操作先のアプリが固まっていないか確認して、もう一度お試しください。"
LOGIN_EXPIRING = "Claude のサインインの有効期限があと{days}日ほどで切れます。設定の「サインインし直す」から更新してください。"
LOGIN_EXPIRING_SOON = "Claude のサインインの有効期限がまもなく（1日以内に）切れます。設定の「サインインし直す」から更新してください。"
LOGIN_EXPIRED = "Claude のサインインの有効期限が切れています。設定の「サインインし直す」からサインインし直してください。"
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


# ---- safety round 2 (policy) ----
CONFIRM_TERMINAL_KEY_DETAIL = "「{window}」にキー操作で文字を入力します: {key}"
CONFIRM_TERMINAL_ENTER = "コマンドを実行します"
CONFIRM_TERMINAL_ENTER_DETAIL = "「{window}」で Enter キーを押します。入力中のコマンドが実行されます。"
CONFIRM_TERMINAL_PASTE = "ターミナルに貼り付けます"
CONFIRM_TERMINAL_PASTE_DETAIL = "「{window}」にクリップボードの内容を貼り付けます。"
CONFIRM_TERMINAL_PASTE_TEXT = "「{window}」に次の内容を貼り付けます:\n{text}"
CONFIRM_TERMINAL_CLICK_DETAIL = "「{window}」を{button}します。ターミナルではクリックで文字が貼り付けられ、実行されることがあります。"
CONFIRM_PASTE_RUNS_NOTE = "改行が含まれているため、貼り付けるとすぐに実行されることがあります。"
CONFIRM_CLIPBOARD_TEXT = "クリップボードの内容:\n{text}"
CONFIRM_PASSWORD_PASTE = "パスワード欄に貼り付けます"
CONFIRM_PASSWORD_PASTE_DETAIL = "パスワード欄にクリップボードの内容を貼り付けます。心当たりがなければ「やめる」を選んでください。"
CONFIRM_PASSWORD_PASTE_TEXT = "パスワード欄に次の内容を貼り付けます:\n{text}\n心当たりがなければ「やめる」を選んでください。"
CONFIRM_PASSWORD_ENTER = "パスワードを送信します"
CONFIRM_PASSWORD_ENTER_DETAIL = "パスワード欄で Enter キーを押します。入力した内容が送信されます。心当たりがなければ「やめる」を選んでください。"
CONFIRM_CONSENT_CHECK = "「{name}」のチェックを切り替えます"
CONFIRM_CONSENT_CHECK_DETAIL = "同意や許可にあたる操作です。実行してよいですか？"
CONFIRM_OPEN_FILE = "ファイルを開きます"
CONFIRM_OPEN_FILE_DETAIL = "次のファイルを開きます。種類によってはプログラムとして実行されます:\n{target}"
CONFIRM_OPEN_NETWORK = "ネットワーク上の場所を開きます"
CONFIRM_OPEN_NETWORK_DETAIL = "次の場所に接続します:\n{target}\n接続先に、このパソコンのサインイン情報が送られることがあります。"
CONFIRM_READ_CLIPBOARD = "クリップボードの内容を Claude に渡します"
CONFIRM_READ_CLIPBOARD_DETAIL = "次の内容を Claude に送ります:\n{text}"
ITEM_WITH_TYPE = "{name}（{type}）"
TEXT_CUT = "…（全 {n} 文字）"
BLOCK_OPEN_EMPTY = "開く対象が空です"
BLOCK_OPEN_CHARACTERS = "開く対象に使えない文字が含まれています"
BLOCK_SESSION_COMMAND = "「{target}」はサインアウトやシャットダウンを行うため実行できません"
BLOCK_CLIPBOARD_PRIVATE = "クリップボードの内容は保護されているため読み取れません"
BLOCK_PROTECTED_POINT = "その位置には保護されたアプリが表示されているため操作できません"
# ---- safety round 2 (policy): input questions show everything that goes in ----
CONFIRM_INPUT_DETAIL = "「{window}」に次のとおり入力します:\n{text}"
CONFIRM_PASSWORD_INPUT_DETAIL = "「{window}」のパスワード欄に次のとおり入力します:\n{text}"
CONFIRM_COMMAND_BOX_PASTE = "コマンドを貼り付けます"
INPUT_RUNS_NOTE = "⏎ の位置で Enter キーが押され、その行の内容（前から入力されていた分も含みます）がコマンドとして実行されます。"
INPUT_SUBMIT_NOTE = "⏎ の位置で Enter キーが押され、入力した内容が送信されます。"
INPUT_CLIPBOARD_NOTE = "［クリップボードの内容］の位置には、そのときクリップボードにある内容が入ります。"
INPUT_MASK_NOTE = "キーで入力する文字は●で示しています。"
INPUT_UNSURE_NOTE = "心当たりがなければ「やめる」を選んでください。"
INPUT_BOX_CONTENT = "入力欄の今の内容: {value}"
CLIPBOARD_PLACEHOLDER = "［クリップボードの内容］"
BLOCK_INPUT_TOO_LONG = "コマンドやパスワードとして一度に入力できるのは {limit} 文字までです（{n} 文字ありました）"
CONFIRM_OPEN_SAME_NAME_DETAIL = "次の場所を開くと:\n{target}\n同じ名前の次のプログラムが実行されることがあります:\n{program}"
# ---- round 2B (policy) ----
# V3-03: keys are shown in 【 】, which typed or pasted text cannot produce.
INPUT_KEYS_NOTE = "【 】で囲んだものはキー操作です（【Space】は空白の入力、ほかは入力中の内容の編集、前に入力した内容の呼び出し、メニューを開く操作など）。[ ] はそのまま入力される文字です。"
INPUT_MARKS_NOTE = "入力する文字のうち、キー操作や［クリップボードの内容］などの表示とまぎらわしい記号は � で示しています。"
SELECTION_PLACEHOLDER = "［選択中の文字列］"
INPUT_SELECTION_NOTE = "［選択中の文字列］の位置には、そのとき画面で選択されている文字列（クリップボードとは別のもの）が入ります。"
MENU_KEY_PASTE_NOTE = "メニューが開いているため、このキーでメニューの項目が選ばれます。どの項目かは分かりませんが、「貼り付け」なら上の内容が入ります。"
MENU_KEY_OPEN_NOTE = "メニューが開いているため、このキーでメニューの項目が選ばれます。どの項目かは分かりませんが、「開く」ならこのファイルが実行されます。"
MENU_RUN_PASTE = "メニューが開いている間のキーは、メニューの項目を選びます。「貼り付け」が選ばれると、次の内容が入ります:\n{text}"
CONFIRM_SEND_MESSAGE = "メッセージを送信します"
CONFIRM_SEND_MESSAGE_DETAIL = "「{window}」で次の内容を送信します:\n{text}"
CONFIRM_SEND_MESSAGE_UNREAD = "「{window}」で入力欄の内容を送信します。内容は読み取れませんでした。"
SEND_MESSAGE_MORE_NOTE = "入力欄にすでに入っている内容は読み取れませんでした。あれば、それも一緒に送信されます。"
# Repair pass of round 2B part 1 (the verifier's VP-01 ... VP-14).
MENU_PASTE_CR_NOTE = "「貼り付け<CR>」が選ばれると、貼り付けたあとに Enter キーも押され、すぐに実行されます。"
CONFIRM_PROGRAM_MENU_ENTRY = "「{name}」を選びます"
CONFIRM_PROGRAM_MENU_ENTRY_DETAIL = "プログラムのメニューの項目です。選ぶと、次のファイルが実行されることがあります:\n{target}"
CONFIRM_SEND_MESSAGE_EMPTY = "「{window}」で入力欄の内容を送信します。入力欄に文字はありません（画像やファイルが入っていれば、それが送信されます）。"
CONFIRM_SEND_MAIL_DETAIL = "「{window}」で、作成中のメールを送信します。"
BLANK_IDEOGRAPHIC_SPACE = "全角スペース"
BLANK_OTHER = "特殊な空白"
INPUT_BLANKS_NOTE = "【全角スペース】【特殊な空白】は、行の始めや終わりにある、画面では見えない空白の文字です。"
# F5: a key that may press a button or choose a menu entry by its access key, while what it presses could not be read.
CONFIRM_KEY_UNKNOWN = "{key} キーを押します"
CONFIRM_KEY_UNKNOWN_BUTTON_DETAIL = "「{window}」で {key} キーを押します。このキーでどのボタンが押されるかを読み取れませんでした。"
CONFIRM_KEY_UNKNOWN_ENTRY_DETAIL = "「{window}」で {key} キーを押します。このキーでメニューのどの項目が選ばれるかを読み取れませんでした。"
# Policy round 3: a click on a part of a menu entry (C), input where VS Code's focus cannot be told (E),
# a mail app's send key with the focus on a control (F).
MENU_CLICK_PASTE_NOTE = "メニューが開いているため、このクリックでメニューの項目が選ばれることがあります。どの項目かは分かりませんが、「貼り付け」なら上の内容が入ります。"
INPUT_FOCUS_UNKNOWN_NOTE = "入力先を読み取れませんでした。ターミナルに入力される場合として示しています。"
SEND_KEY_PRESSES_NOTE = "このキーで、選択中の「{name}」が押されることもあります。"
# ---- round 2B (executor) ----
# Shown under a step in the panel when it did not run; the model gets its own English text.
STEP_DECLINED = "「やめる」が選ばれたため、実行しませんでした"
# The same, when part of the step had already gone out (the text is in the box, its sending Enter was declined).
STEP_DECLINED_PARTLY = "「やめる」が選ばれたため、ここから先は実行しませんでした"
STEP_OTHER_WINDOW = "前面のウィンドウが変わっていたため、入力しませんでした"
STEP_CHANGED_WHILE_ASKED = "確認している間に画面が変わったため、実行しませんでした"
STEP_CHANGED_WHILE_ASKED_PARTLY = "確認している間に画面が変わったため、ここから先は実行しませんでした"  # part of the step had gone out
STEP_INPUT_TARGET_CHANGED = "入力先が変わったため、ここから先は入力しませんでした"
STEP_DRAG_CANCELLED = "ドラッグの行き先が変わったため、Esc キーで取り消しました"
# The Esc that cancels a drag could not be sent (the user kept Ctrl, Alt, Shift or Win down, say), so the mouse
# button was let go where the pointer was, without it: under the step, and as a notice to look at the screen.
STEP_DRAG_DROPPED = "Esc キーで取り消せなかったため、ドラッグをその位置で終えました"
DRAG_DROPPED_NOTICE = "Esc キーでドラッグを取り消せなかったため、その位置でマウスのボタンを離しました。画面を確かめてください。"
STEP_PROTECTED_OPENED = "保護されたアプリが前面に出たため、ここで止めました"
STEP_SCREEN_CHANGED = "画面が変わっていたため、押しませんでした"
STEP_LOOK_AGAIN = "画面が変わったため、続きは新しい画面を確かめてから行います"
STEP_NO_NEW_WINDOW = "新しいウィンドウがまだ出ていないため、続きは画面を確かめてから行います"
# A line of the batch card: what a step types or presses, and the control it goes to.
CARD_ON = "{what} → {name}"
# A paste while the clipboard holds protected content (copied from a password manager or a protected app).
CONFIRM_PRIVATE_PASTE = "保護された内容を貼り付けます"
CONFIRM_PRIVATE_PASTE_DETAIL = (
    "クリップボードの保護された内容（パスワード管理ソフトなどがコピーしたもの）を{where}貼り付けます。"
    "貼り付けた内容は画面に表示され、Claude にも見えます。"
)
PRIVATE_PASTE_WHERE = "「{window}」に"
PRIVATE_PASTE_NOTE = "クリップボードの内容は保護されたもの（パスワード管理ソフトなどがコピーしたもの）です。貼り付けると画面に表示され、Claude にも見えます。"
# ---- round 2B (session) ----
# What went wrong, in Japanese, and what to do; the technical detail goes to the log only.
INTERNAL_ERROR = "ハヤテの内部でエラーが起きたため、依頼を中断しました。もう一度お試しください。"
INTERNAL_ERROR_RESTART = "ハヤテの内部でエラーが起きたため、依頼を受け付けられなくなりました。ハヤテを起動し直してください。"
DESKTOP_SETUP_FAILED = "画面を操作する準備ができませんでした。ハヤテを起動し直してください。"
SCREEN_UNREADABLE = "画面を読み取れなかったため、依頼を中断しました。画面がロックされていないか確認して、もう一度お試しください。"
CONNECT_FAILED_RETRY = "Claude に接続できませんでした。もう一度お試しください。続く場合は、ハヤテを起動し直してください。"
CONNECT_TIMED_OUT = "Claude への接続に時間がかかりすぎたため、中断しました。もう一度お試しください。"
CLAUDE_FAILED = "Claude の処理がエラーで終わったため、依頼を中断しました。もう一度お試しください。"
LOGIN_COMMAND_HINT_WINDOWS = (
    "サインイン用の画面を開けませんでした。スタートメニューから「コマンド プロンプト」を開き、"
    "次の1行を入力して Enter キーを押してください。サインインが終わると、自動的に使えるようになります。\n{command}"
)
LOGIN_COMMAND_HINT_OTHER = (
    "サインイン用の画面を開けませんでした。「端末」アプリを開き、"
    "次の1行を入力して Enter キーを押してください。サインインが終わると、自動的に使えるようになります。\n{command}"
)
CLI_NOT_FOR_THIS_PC = (
    "この PC（Arm 版 Windows）で動く Claude Code は、ハヤテに含まれていません。"
    "Claude Code を公式サイトの手順でインストールすると、ハヤテはそれを使って動きます。"
)
# ---- round 2B (latency) ----
SCREEN_NOT_VISIBLE = (
    "画面が真っ黒で読み取れないため、操作を止めました。"
    "画面がロックされていないか、リモート接続の画面が最小化されていないかを確認してください。"
)
# ---- safety final round (executor) ----
# Shown under a step in the panel when the desktop refused or failed it; the model gets the desktop's English text.
STEP_FAILED = "実行できませんでした"
# {why} is one of STEP_FAILED_WHY: why the desktop refused, where its text tells.
STEP_FAILED_BECAUSE = "{why}、実行できませんでした"
STEP_FAILED_WHY = {
    "modifier": "Ctrl や Shift などのキーが押されていたため",
    "blocked": "Windows が入力を受け付けなかったため",
    "admin": "管理者の権限で動いているアプリのため",
    "locked": "画面がロックされているか、Windows の確認画面が出ているため",
    "clipboard": "クリップボードを使えなかったため",
    "not_responding": "アプリが応答しなかったため",
}
STEP_OPEN_FAILED = "開けませんでした"
STEP_OPEN_UNFINISHED = "まだ開いていません。Windows の確認画面が出ていないか確かめてください"
# Part of the step had gone out when it failed; {done} is how many, {partly} one of these four.
STEP_PARTLY_TYPED = "途中まで入力したところで止まりました"
STEP_PARTLY_PRESSED = "{done} 回押したところで止まりました"
STEP_PARTLY_CLICKED = "{done} 回クリックしたところで止まりました"
STEP_PARTLY_SCROLLED = "{done} 回スクロールしたところで止まりました"
STEP_PARTLY_BECAUSE = "{why}、{partly}"
# Steps that did not run for reasons of the executor's own.
STEP_OWN_PANEL = "ハヤテのパネルが重なっている位置のため、実行しませんでした"
STEP_OUTSIDE = "指定された位置が画面の外だったため、実行しませんでした"
STEP_POINTER_BUSY = "マウスが動かされ続けていたため、実行しませんでした"
STEP_BUTTON_NOT_HELD = "マウスのボタンが押されていないため、実行しませんでした"
STEP_KEYS_ON_PANEL = "入力先がハヤテのパネルだったため、入力しませんでした"
STEP_NO_SUCH_WINDOW = "該当するウィンドウが見つかりませんでした"
STEP_NOT_TO_FRONT = "ウィンドウを前面に出せませんでした"
# Text typed where its letters may press a button by its access key, while what they press could not be read:
# one question (about its first such letter) stands for the whole text.
TYPE_KEYS_UNKNOWN_NOTE = "この操作では「{text}」を入力します。ほかの文字でも、ボタンが押されることがあります。"
