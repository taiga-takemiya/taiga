"""Japanese labels of the app shell: tray, settings window, start-up messages, self-test.

The panel's own labels live in ``hayate.ui.strings``; text produced by the agent side
lives in ``hayate.strings``.
"""

from __future__ import annotations

from pathlib import Path

from ..events import Phase


def _installer_path() -> str:
    """Where install.bat is, so the user can find the folder; "" when Hayate was not set up from its folder."""
    path = Path(__file__).resolve().parents[2] / "scripts" / "install.bat"
    return str(path) if path.is_file() else ""


APP_TITLE = "ハヤテ"

#: How the user adds or repairs a part: the installer refuses to run while Hayate runs,
#: and it adds voice input by default.
_RUN_INSTALLER = "ハヤテを終了してから、ハヤテのフォルダーの scripts の中にある install.bat をダブルクリック"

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

# ---- tray ---------------------------------------------------------------------------
TRAY_TOOLTIP = "ハヤテ — {phase}"
TRAY_SHOW = "表示"
TRAY_HIDE = "隠す"
TRAY_NEW = "新しい会話"
TRAY_SETTINGS = "設定…"
TRAY_SETTINGS_BUSY = "設定…（操作中は開けません）"
TRAY_SELFTEST = "動作チェック…"
TRAY_SELFTEST_BUSY = "動作チェック…（操作中はできません）"
TRAY_LOG = "ログを開く"
TRAY_QUIT = "終了"

# ---- start-up and notices -------------------------------------------------------------
ALREADY_RUNNING = "ハヤテはすでに起動しています。"
ALREADY_RUNNING_HINT = (
    "{key} を押すと開けます。画面右下の通知領域（タスクトレイ）のアイコンからも開けます"
    "（アイコンが見えないときは「^」を押してください）。"
)
START_FAILED = "ハヤテを起動できませんでした。"
START_FAILED_HINT = "詳しくはログをご確認ください:\n{path}"
LOCK_FAILED_HINT = "次のフォルダーに書き込めませんでした。PCを再起動してから、もう一度お試しください。\n{path}"
LOCK_FAILED_DENIED = (
    "次のフォルダーに書き込む許可がありません。PCを再起動してから、もう一度お試しください。"
    "直らないときは、PCの管理者にご相談ください。\n{path}"
)
LOCK_FAILED_FULL = (
    "ディスクの空き容量が足りないため、次のフォルダーに書き込めませんでした。"
    "不要なファイルを削除してから、もう一度お試しください。\n{path}"
)
HOTKEY_FAILED = (
    "ショートカットキー（{keys}）を登録できませんでした。ほかのアプリが使っている可能性があります。"
    "設定の「操作」で変更できます。"
)
#: Started with raised rights: everything Hayate opens runs with them too (and without a UAC prompt).
#: The panel's warnings show 4 lines at rest (NoticeBanner.MAX_LINES): the details are in the self-test
#: hints (HINT_ELEVATED_APP, HINT_ELEVATED_ALWAYS).
ELEVATED_NOTICE = (
    "ハヤテが管理者として実行されているため、ハヤテが開くアプリも管理者の権限で動きます。"
    "終了して、デスクトップの「Hayate」をダブルクリックして起動し直してください。"
)
#: The same, where every program of the account has those rights (UAC off, or Windows' built-in
#: Administrator): starting Hayate again changes nothing, so the notice says what does.
ELEVATED_ALWAYS_NOTICE = (
    "ユーザーアカウント制御（UAC）がオフのため、ハヤテも、ハヤテが開くアプリも管理者の権限で動きます。"
    "通常の権限で使うには、UAC をオンにしてください（起動し直しても変わりません）。"
)
SETTINGS_WHILE_BUSY = "操作中は設定を開けません。停止してからもう一度お試しください。"
LOG_OPEN_FAILED = "ログを開けませんでした: {path}"
VOICE_UNAVAILABLE_NOTICE = "音声入力の部品を読み込めないため、音声入力を使えません。くわしくは設定の「音声」をご覧ください。"

# ---- settings window ------------------------------------------------------------------
SETTINGS_TITLE = "ハヤテの設定"
TAB_ACCOUNT = "アカウント"
TAB_BEHAVIOR = "動作"
TAB_SCREEN = "画面"
TAB_CONTROLS = "操作"
TAB_VOICE = "音声"
TAB_ABOUT = "情報"

# account
ACCOUNT_STARTING = "起動しています…"
ACCOUNT_PLAN_OK = "プランのサインインで動作しています"
ACCOUNT_NOT_PLAN = "プラン以外の認証で動作しています。APIの利用料金がかかる可能性があります。"
ACCOUNT_NEEDS_LOGIN = "サインインしていません。"
ACCOUNT_ERROR = "いまは使えません。"
ACCOUNT_DETAILS = "モデル: {model}"
ACCOUNT_DETAILS_CLI = "モデル: {model}・Claude Code {version}"
ACCOUNT_RELOGIN = "サインインし直す"
ACCOUNT_RECHECK = "状態を再確認"
PLAN_ONLY = "プラン内のみで使う"
#: Only what the code does: the switch to usage credits is known from the answer to a request already
#: sent (the stop message, hayate.strings.OVERAGE_STOPPED, says the same of the exchange before it).
PLAN_ONLY_NOTE = (
    "オンのときは、API キーなどでの課金を使いません。使用量クレジット（追加の利用料金）への切り替わりを"
    "検知すると、ハヤテが停止します。直前の1回分のやり取りは、クレジットで支払われることがあります。"
)
PLAN_SHARED_NOTE = "ハヤテの利用は、Claude や Claude Code と同じプランの利用枠から消費されます。"

# behaviour
MODEL = "モデル"
MODEL_CHOICES = (("haiku", "速い（Haiku）"), ("sonnet", "標準（Sonnet）"), ("opus", "高精度（Opus）"))
MODEL_NOTE = "Opus は利用枠を早く消費します。"
CONFIRM_MODE = "確認"
CONFIRM_CHOICES = (("standard", "標準（送信・削除などの前だけ確認）"), ("every_step", "毎回確認"))
MAX_STEPS = "1回の依頼の手順の上限"
MAX_STEPS_SUFFIX = " 回"
KEEP_CONTEXT = "会話を引き継ぐ時間"
KEEP_CONTEXT_SUFFIX = " 分"
KEEP_CONTEXT_NOTE = "この時間内に続けて依頼すると、前の内容を踏まえて実行します。"
ADVANCED = "詳細"
EFFORT = "考える深さ"
EFFORT_CHOICES = (("auto", "自動"), ("low", "低"), ("medium", "中"), ("high", "高"))

# screen
TARGET_MONITOR = "操作するモニター"
MONITOR_AUTO = "自動（作業中のウィンドウがある画面）"
MONITOR_ITEM = "モニター {number}（{width}×{height}）"
MONITOR_ITEM_PRIMARY = "モニター {number}（{width}×{height}・メイン）"
MONITOR_ITEM_MISSING = "モニター {number}（未接続）"
IMAGE_QUALITY = "画像の品質"
QUALITY_CHOICES = (("auto", "自動"), ("saver", "節約（速く、利用枠を節約）"), ("max", "高精細（小さな文字向け）"))
SHOW_POINTER = "クリックした位置を画面に表示する"
SHOW_BORDER = "操作中の画面に枠を表示する"
SHOW_BORDER_UNAVAILABLE = "このPCでは、枠が Claude に送る画像に写ってしまうため使えません。"
COMPACT = "操作中はパネルを小さくする"
STOP_ON_MOUSE = "操作中にマウスを動かしたら止める"
STOP_ON_MOUSE_NOTE = "オフのときは、「停止」ボタンか Esc キーで止めます。Claude がクリックする瞬間は、ポインターが操作先に戻ります。"
BLOCKED_WINDOWS = "操作させないウィンドウ"
BLOCKED_WINDOWS_NOTE = "タイトルの一部を1行に1つ書きます。該当するウィンドウは見えず、操作もされません。"

# controls
HOTKEY_SUMMON = "呼び出しキー"
HOTKEY_SUMMON_NOTE = "押すとパネルを表示・非表示にします。長押しすると、押している間だけ音声で入力できます。"
HOTKEY_TALK = "音声入力専用キー（任意）"
HOTKEY_TALK_NOTE = "設定すると、押している間だけ聞き取ります。ふだんは呼び出しキーの長押しで足ります。"
HOTKEY_NONE = "なし"  # the extra talk key's field while none is set
HOTKEY_APPLY = "変更"
HOTKEY_CLEAR = "なしにする"
HOTKEY_OK = "変更しました"
HOTKEY_CLEARED = "なしにしました。呼び出しキーの長押しで音声入力できます。"
HOTKEY_UNUSABLE_FORMAT = "この組み合わせは使えません（Ctrl か Alt と、文字・数字・F キーなどを組み合わせてください）"
HOTKEY_UNUSABLE_TAKEN = "この組み合わせは使えません（ほかのアプリが使用中です）"
HOTKEY_UNUSABLE_RESERVED = "この組み合わせは使えません（Windows や多くのアプリで使われています）"
HOTKEY_UNUSABLE_SAME = "この組み合わせは使えません（ハヤテのもう一方のキーと同じです）"
HOTKEY_WINDOWS_ONLY = "ショートカットキーは Windows でのみ使えます。"
AUTOSTART = "Windows の起動時にハヤテを起動する"
AUTOSTART_WINDOWS_ONLY = "Windows でのみ使えます。"
AUTOSTART_OFF_IN_WINDOWS = "Windows の「スタートアップ アプリ」でオフになっています。チェックを入れると、オンに戻ります。"
AUTOSTART_FAILED = "自動起動を設定できませんでした: {message}"
#: The start command would be longer than Windows runs (autostart.MAX_COMMAND): a folder moved needs the
#: installer again (the environment in .venv and the shortcuts name the old place).
AUTOSTART_PATH_TOO_LONG = (
    "ハヤテのフォルダーの場所が長すぎるため、自動起動を設定できません。ハヤテを終了してフォルダーを"
    "短い場所（例: C:\\Users\\名前\\Hayate）に移し、移した先の scripts の中にある install.bat を"
    "ダブルクリックしてから、もう一度オンにしてください。"
)
STOP_HINT = "操作を止めるには、「停止」ボタンか Esc キーを押します。"

# voice
VOICE_ENABLED = "音声入力を使う"
VOICE_AUTO_SEND = "聞き取った内容をそのまま送信する"
VOICE_DEVICE = "マイク"
VOICE_DEFAULT_DEVICE = "既定のマイク"
VOICE_MODEL = "音声モデル"
VOICE_STATE = {
    "off": "停止中",
    "needs_model": "未ダウンロード（通信量 約700MB・保存 約160MB）",
    "downloading": "ダウンロード中… {percent}%",
    "loading": "読み込み中…",
    "ready": "準備OK",
    "listening": "聞き取り中",
    "transcribing": "文字に変換中",
    "error": "エラー",
}
VOICE_DOWNLOAD = "ダウンロード"
VOICE_CANCEL = "キャンセル"
VOICE_DELETE = "削除"
VOICE_DELETED = "音声モデルを削除しました。"
VOICE_DELETE_FAILED = "音声モデルを削除できませんでした: {message}"
VOICE_MISSING = f"音声入力の部品が入っていません。追加するには、{_RUN_INSTALLER}してください（インターネット接続が必要です）。"
#: Shown under VOICE_MISSING in a field the user can copy from: where install.bat is ("" hides the field).
VOICE_INSTALL_COMMAND = _installer_path()
VOICE_CANNOT_LOAD_PACKAGE = (
    "音声入力の部品（{package}）を読み込めないため、音声入力を使えません。"
    f"{_RUN_INSTALLER}すると、直ることがあります。直らないときは、音声入力をオフにしてください。"
)
VOICE_OFF_NOTE = "音声入力はオフです。"
VOICE_PRIVACY = "音声は、このPCの中で文字に変換されます。外部には送信されません。"

# about
ABOUT_VERSION = "ハヤテ バージョン {version}"
ABOUT_SELFTEST = "動作チェック"
ABOUT_SELFTEST_RUNNING = "チェック中…"
ABOUT_SELFTEST_INTRO = "このPCでハヤテが正しく動くかを確認します（画面の操作はしません）。"
ABOUT_COPY = "結果をコピー"
ABOUT_LOG = "ログを開く"
#: Only what is true of the code as it is: Claude Code adds the PC line to every conversation
#: by itself (its working folder is in the user's profile). The clipboard line may promise a
#: question only once the executor asks one (tests/test_ui_shell.py checks that).
ABOUT_PRIVACY = (
    "依頼の実行中に、Claude（Anthropic 社。お使いのプランで利用）へ送るのは次のものだけです。\n"
    "・依頼の文と、この会話のやり取り\n"
    "・画面の画像（保護されたアプリは黒く塗りつぶします）\n"
    "・開いているウィンドウとアプリの名前（最小化したものも含みます）\n"
    "・クリップボードの内容（Claude が読むときだけ）\n"
    "・PCの基本情報（Windows の種類、今日の日付、ハヤテの作業フォルダーの場所など。"
    "この場所には Windows のユーザー名が含まれます）\n\n"
    "音声はこのPCの中で文字にし、送信しません（音声モデルは最初に一度だけ GitHub からダウンロードします）。"
    "会話や画像は、このPCのディスクに保存しません。ほかに外部へ送るものはありません。"
)

# ---- self-test ------------------------------------------------------------------------
SELFTEST_TITLE = "ハヤテ 動作チェック"
SELFTEST_MARK = {"ok": "✓", "warn": "!", "fail": "✗", "skip": "–"}
SELFTEST_SUMMARY_OK = "問題は見つかりませんでした。"
SELFTEST_SUMMARY = "要対応 {fail} 件、注意 {warn} 件"
SELFTEST_ADVICE = "対処方法"
SELFTEST_CRASHED = "チェック中にエラーが発生しました: {error}"

CHECK_OS = "OS"
CHECK_PYTHON = "Python"
CHECK_CLI = "Claude Code"
CHECK_LOGIN = "サインイン"
CHECK_BILLING_ENV = "課金に関わる環境変数"
CHECK_BACKEND = "画面操作の準備"
CHECK_ELEVATION = "実行の権限"
CHECK_MONITORS = "モニター"
CHECK_CAPTURE = "画面の取得"
CHECK_WINDOWS = "ウィンドウ一覧"
CHECK_FOREGROUND = "前面のウィンドウ"
CHECK_ACCESSIBILITY = "画面部品の読み取り"
CHECK_EXCLUSION = "パネルを画面取得から除外"
CHECK_HOTKEYS = "ショートカットキー"
CHECK_VOICE_PACKAGES = "音声入力のパッケージ"
CHECK_VOICE_MODEL = "音声モデル"
CHECK_MICROPHONE = "マイク"
CHECK_INPUT = "マウス操作"

DETAIL_OS_WINDOWS = "Windows（ビルド {build}）"
DETAIL_OS_OLD = "Windows（ビルド {build}）: パネルを画面取得から除外するにはビルド 19041 以上が必要です"
DETAIL_OS_OTHER = "{system}（開発用。製品版は Windows で動作します）"
DETAIL_PYTHON = "{version}"
DETAIL_CLI_FOUND = "見つかりました"
DETAIL_CLI_MISSING = "見つかりません"
DETAIL_CLI_NOT_FOR_THIS_PC = "この PC で動くものは、ハヤテに含まれていません"
DETAIL_LOGIN_PLAN = "プランのサインイン（{method}）"
DETAIL_LOGIN_PLAN_NAMED = "プランのサインイン（{method}・{plan}）"
DETAIL_LOGIN_EXPIRES = "{base}、有効期限まであと{days}日"
DETAIL_LOGIN_NONE = "サインインしていません"
DETAIL_LOGIN_NOT_PLAN = "プラン以外の認証（{source}）: API課金になる可能性があります"
DETAIL_LOGIN_UNKNOWN = "確認できませんでした（{error}）"
DETAIL_ENV_NONE = "なし"
DETAIL_ENV_FOUND = "設定されています: {names}（「プラン内のみ」がオンなら起動時に無効化されます）"
DETAIL_BACKEND = "{name}"
DETAIL_ELEVATED = "管理者として実行されています（ハヤテが開くアプリも管理者の権限で動きます）"
DETAIL_NOT_ELEVATED = "通常の権限"
DETAIL_MONITORS = "{count}台: {items}"
DETAIL_MONITOR_ITEM = "{width}×{height}（{scale}%）"
DETAIL_CAPTURE = "{width}×{height}"
DETAIL_CAPTURE_BLACK = "{width}×{height}: 真っ黒な画像です"
DETAIL_WINDOWS = "{count}個"
DETAIL_FOREGROUND_FOUND = "取得できました"
DETAIL_FOREGROUND_NONE = "見つかりません（デスクトップが前面の可能性があります）"
DETAIL_ACCESSIBILITY = "{ms}ミリ秒で応答"
DETAIL_ACCESSIBILITY_NONE = "{ms}ミリ秒で応答（部品の情報はありません）"
DETAIL_ACCESSIBILITY_SLOW = "応答に{ms}ミリ秒かかりました"
DETAIL_EXCLUSION_OK = "有効（パネルは Claude に送る画像に写りません）"
DETAIL_EXCLUSION_FAILED = "無効（代わりにパネルの部分を塗りつぶして送ります）"
DETAIL_EXCLUSION_UNSUPPORTED = "このシステムでは使えません（代わりにパネルの部分を塗りつぶして送ります）"
DETAIL_HOTKEY_ITEM_OK = "{label} 使用可"
DETAIL_HOTKEY_ITEM_TAKEN = "{label} 使用不可"
DETAIL_HOTKEY_ITEM_INVALID = "{text} は無効な組み合わせ"
DETAIL_VOICE_PACKAGES_OK = "インストール済み"
DETAIL_VOICE_PACKAGES_MISSING = "未インストール: {names}"
DETAIL_VOICE_PACKAGES_BROKEN = "インストール済みですが、読み込めません: {items}"
DETAIL_VOICE_PACKAGE_ITEM = "{name}（{reason}）"
DETAIL_VOICE_SOUND_SYSTEM = "音声入力のパッケージは入っていますが、パソコンの音の仕組みを使い始められません: {items}"
DETAIL_VOICE_IMPORT_CRASHED = "読み込み中に異常終了・終了コード {code}"
DETAIL_VOICE_IMPORT_HUNG = "{name} の読み込みが{seconds}秒たっても終わりませんでした"
DETAIL_VOICE_MODEL_OK = "ダウンロード済み"
DETAIL_VOICE_MODEL_MISSING = "未ダウンロード"
DETAIL_MICROPHONE = "{count}個見つかりました"
DETAIL_MICROPHONE_NONE = "見つかりません"
DETAIL_MICROPHONE_VOICE_OFF = "音声入力がオフのため確認していません"
DETAIL_MICROPHONE_NOT_STARTED = "音声入力の準備がまだのため確認していません"
DETAIL_INPUT_OK = "ポインターを動かして元に戻せました"
DETAIL_INPUT_FAILED = "ポインターが指示どおりに動きませんでした"
DETAIL_NEEDS_BACKEND = "画面操作の準備ができなかったため確認していません"
DETAIL_WINDOWS_ONLY = "Windows でのみ確認します"
DETAIL_NO_GUI = "画面のない環境のため確認していません"
DETAIL_NOT_REQUESTED = "--input-test を付けると確認します（ポインターが少し動きます）"  # the command line only
DETAIL_INPUT_SKIPPED_APP = "ポインターを動かすため、ここでは確認していません（「メモ帳を開いて」などと頼むと、実際の操作で確かめられます）"
DETAIL_VOICE_OFF = "音声入力のパッケージがないため確認していません"
DETAIL_VOICE_BROKEN = "音声入力のパッケージを読み込めないため確認していません"
DETAIL_VOICE_UNAVAILABLE = "音声入力の機能を読み込めませんでした"
DETAIL_ERROR = "エラー: {error}"
DETAIL_HUNG = "{seconds}秒待っても応答がありませんでした"
DETAIL_AFTER_HANG = "前のチェックが応答しなかったため確認していません"
DETAIL_NEEDS_CLI = "Claude Code が見つからないため確認していません"

HINT_OS_OLD = "Windows Update で Windows 10 バージョン 2004 以降（または Windows 11）に更新してください。そのままでも使えます。"
HINT_CLI = f"{_RUN_INSTALLER}してください（インターネット接続が必要です）。"
HINT_LOGIN = "ハヤテを起動して「サインインする」を押し、Claude のプラン（Pro / Max）のアカウントでサインインしてください。"
HINT_NOT_PLAN = "設定の「アカウント」で「サインインし直す」を押し、Claude のプランのアカウントでサインインしてください。"
HINT_LOGIN_EXPIRING = "設定の「アカウント」で「サインインし直す」を押すと更新できます。"
HINT_BILLING_ENV = "プランの利用枠だけで使う場合は、これらの環境変数を Windows の設定から削除してください。"
HINT_BACKEND = "PCを再起動してからもう一度お試しください。解決しない場合はログを確認してください。"
HINT_ELEVATED_APP = (
    "ハヤテを終了して、デスクトップの「Hayate」をダブルクリックして起動し直してください（「管理者として実行」は使わないでください）。"
    "それでも管理者として実行される場合は、Windows のユーザーアカウント制御（UAC）がオフになっていないか確認してください。"
)
HINT_ELEVATED = (  # outside the app: the window it was started from may itself run as administrator
    "管理者として開いたウィンドウから起動すると、管理者として実行されます。ハヤテは、デスクトップの「Hayate」を"
    "ダブルクリックして起動してください。Windows のユーザーアカウント制御（UAC）がオフだと、いつも管理者として実行されます。"
)
HINT_ELEVATED_ALWAYS = (  # every program of the account runs with raised rights: no other start helps
    "Windows のユーザーアカウント制御（UAC）がオフのため、どのように起動しても管理者として実行されます。"
    "通常の権限で使うには、UAC をオンにしてください。"
)
HINT_CAPTURE_BLACK = "画面がロックされていないか、リモート接続が切れていないかを確認してください。"
HINT_FOREGROUND = "アプリのウィンドウを1つ開いた状態で、もう一度お試しください。"
HINT_ACCESSIBILITY = "読み取りが遅いアプリでは、ボタン名の確認を省略して動作します。そのままでも使えます。"
HINT_EXCLUSION = "そのままでも使えます。パネルの下にあるものを操作するときは、パネルを移動してください。"
HINT_HOTKEYS = "設定の「操作」で別の組み合わせに変更してください（ハヤテの起動中にコマンドからチェックした場合も、使用不可と表示されます）。"
HINT_HOTKEYS_APP = "設定の「操作」で別の組み合わせに変更してください。"
HINT_VOICE_PACKAGES = f"音声入力を使う場合は、{_RUN_INSTALLER}してください（インターネット接続が必要です）。"
HINT_VOICE_SOUND_SYSTEM = (
    "マイクがつながっているか、Windows の「設定」→「システム」→「サウンド」で入力デバイスを使えるかを確認して、"
    "ハヤテを起動し直してください。文字での依頼はこのままでも使えます。"
)
HINT_VOICE_PACKAGES_BROKEN = (
    f"{_RUN_INSTALLER}すると、直ることがあります。"
    "直らないときは、設定の「音声」で音声入力をオフにしてください（文字での依頼は使えます）。"
)
HINT_VOICE_IMPORT_HUNG = (
    "PCを再起動してから、もう一度お試しください。"
    "直らないときは、設定の「音声」で音声入力をオフにしてください（文字での依頼は使えます）。"
)
HINT_VOICE_MODEL = "設定の「音声」で音声モデルをダウンロードしてください。"
HINT_MICROPHONE = (  # the page has another name on Windows 10
    "マイクを接続し、Windows の設定でアプリのマイクの使用を許可してください"
    "（Windows 11 は「プライバシーとセキュリティ → マイク」、Windows 10 は「プライバシー → マイク」）。"
)
HINT_INPUT = "管理者として実行中のアプリが前面にあると操作できません。通常のアプリを前面にしてお試しください。"
