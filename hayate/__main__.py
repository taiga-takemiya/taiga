"""Command line of Hayate: ``hayate`` (console) and ``hayatew`` (no console window).

Imports stay inside the functions so that ``--version`` and ``--selftest`` start
without loading the GUI.
"""

from __future__ import annotations

import argparse
import os
import sys


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hayate", description="ハヤテ: 声と文字でWindows PCを操作するアシスタント",
    )
    parser.add_argument("--version", action="store_true", help="バージョンを表示して終了します")
    parser.add_argument("--selftest", action="store_true", help="動作チェックを実行して結果を表示します")
    parser.add_argument(
        "--input-test", action="store_true",
        help="--selftest と一緒に指定すると、マウスポインターを少し動かして確認します",
    )
    parser.add_argument("--hidden", action="store_true", help="パネルを表示せずに起動します（自動起動用）")
    parser.add_argument("--debug", action="store_true", help="詳しいログを記録します")
    parser.add_argument("--make-icon", metavar="PATH", help=argparse.SUPPRESS)  # used by scripts/install.ps1
    return parser


def _text_output() -> None:
    """Make printing Japanese and check marks safe on any console or pipe."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue  # no console at all (hayatew), or a replaced stream
        try:
            if stream.isatty():
                reconfigure(errors="replace")
            else:  # a pipe or a file would get the legacy code page on Windows
                reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


def _make_icon(path: str) -> int:
    """Write the app's mark as an .ico file, for the shortcuts the installer creates."""
    from io import BytesIO

    from PIL import Image
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtGui import QGuiApplication

    from .ui.icons import app_icon

    app = QGuiApplication.instance() or QGuiApplication(["hayate"])  # noqa: F841 (pixmaps need it alive)
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not app_icon().pixmap(256, 256).save(buffer, "PNG"):
        return 1
    image = Image.open(BytesIO(bytes(buffer.data()))).convert("RGBA")
    if image.size != (256, 256):  # a scaled display hands out a larger pixmap
        image = image.resize((256, 256), Image.Resampling.LANCZOS)
    image.save(path, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (256, 256)])
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(sys.argv[1:] if argv is None else argv)
    if args.version:
        from . import APP_NAME, __version__

        print(f"{APP_NAME} {__version__}")
        return 0
    if args.make_icon:
        return _make_icon(args.make_icon)
    if args.debug:
        os.environ["HAYATE_DEBUG"] = "1"
    if args.selftest:
        _text_output()
        from .selftest import main as selftest_main

        return selftest_main(["--input-test"] if args.input_test else [])
    from .app import main as app_main

    return app_main(["--hidden"] if args.hidden else [])


if __name__ == "__main__":
    sys.exit(main())
