"""Turn a pytest JUnit report (and optional text files and screenshots) into GitHub annotations.

The checks run on a Windows machine nobody is sitting at, so everything worth knowing is
surfaced as annotations and in the job summary, where it can be read without opening logs.
Standard library only, except for ``--image``, which needs Pillow.

GitHub keeps 4096 characters of an annotation and ten notices per step, so long text is cut
to its end and a screenshot is shrunk until it fits into ten notices (about 30 kB).
"""

from __future__ import annotations

import base64
import io
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

MAX_ERRORS = 9  # GitHub shows at most ten error annotations per step
MAX_CHARS = 3500  # GitHub cuts an annotation at 4096 characters
IMAGE_CHUNK = 4000
IMAGE_CHUNKS = 10  # ten notices per step
#: (scale, quality) pairs, best first; the first that fits is used
IMAGE_ATTEMPTS = ((1.0, 75), (1.0, 60), (1.0, 45), (0.8, 60), (0.8, 45), (1.0, 30), (0.66, 50), (0.66, 35), (0.5, 40), (0.5, 25),
                  (0.4, 30), (0.33, 30), (0.33, 15), (0.25, 20), (0.25, 5))


def escape(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def command(kind: str, title: str, message: str) -> None:
    title = title.replace(",", " ").replace("::", ": ")[:200]
    print(f"::{kind} title={escape(title)}::{escape(message[:MAX_CHARS])}")


def summary_line(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")


def report_junit(path: Path, label: str) -> int:
    if not path.exists():
        command("error", f"{label}: no test report", f"{path} was not written; the test run crashed before finishing.")
        return 1
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    total = failed = errors = skipped = 0
    problems: list[tuple[str, str]] = []
    skips: list[str] = []
    for suite in suites:
        for case in suite.iter("testcase"):
            total += 1
            name = f"{case.get('classname', '')}::{case.get('name', '')}"
            for kind in ("failure", "error"):
                node = case.find(kind)
                if node is not None:
                    if kind == "failure":
                        failed += 1
                    else:
                        errors += 1
                    problems.append((name, (node.get("message") or "") + "\n" + (node.text or "")))
            node = case.find("skipped")
            if node is not None:
                skipped += 1
                skips.append(f"{name}: {(node.get('message') or '').strip()[:160]}")
    passed = total - failed - errors - skipped
    line = f"{label}: {passed} passed, {failed} failed, {errors} errors, {skipped} skipped"
    command("notice", label, line + ("\nSkipped:\n" + "\n".join(skips[:40]) if skips else ""))
    summary_line(f"### {line}")
    for name, text in problems[:MAX_ERRORS]:
        command("error", f"{label}: {name}", text.strip()[-MAX_CHARS:])
        summary_line(f"- FAILED `{name}`")
    if len(problems) > MAX_ERRORS:
        rest = "\n".join(name for name, _ in problems[MAX_ERRORS:])
        command("error", f"{label}: {len(problems) - MAX_ERRORS} more failures", rest)
    return 1 if problems else 0


def report_text(path: Path, label: str) -> None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        command("warning", label, f"{path} was not written.")
        return
    shown = text if len(text) <= MAX_CHARS else "…" + text[-(MAX_CHARS - 1):]  # the end matters most
    command("notice", label, shown or "(empty)")
    summary_line(f"### {label}\n```\n{text[-20000:]}\n```")


def report_image(path: Path, name: str) -> None:
    """Carry a screenshot as base64 WebP in notices titled ``IMG <name> <i>/<n>``."""
    try:
        from PIL import Image

        image = Image.open(path).convert("RGB")
    except Exception as e:
        command("warning", f"image {name}", f"{path} could not be read: {e}")
        return
    limit = IMAGE_CHUNK * IMAGE_CHUNKS * 3 // 4
    data = b""
    for scale, quality in IMAGE_ATTEMPTS:
        size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        shrunk = image if scale == 1.0 else image.resize(size, Image.LANCZOS)
        buffer = io.BytesIO()
        shrunk.save(buffer, "WEBP", quality=quality, method=6)
        data = buffer.getvalue()
        if len(data) <= limit:
            break
    else:
        command("warning", f"image {name}", f"{path} is still {len(data)} bytes at the smallest setting; not sent.")
        return
    text = base64.b64encode(data).decode("ascii")
    chunks = [text[i:i + IMAGE_CHUNK] for i in range(0, len(text), IMAGE_CHUNK)]
    for index, chunk in enumerate(chunks, 1):
        print(f"::notice title=IMG {name} {index}/{len(chunks)}::{chunk}")


def main(argv: list[str]) -> int:
    """usage: annotate.py LABEL [--junit FILE] [--text TITLE FILE]... [--image NAME FILE]... [--image-from DIR N]..."""
    label = argv[0]
    status = 0
    args = argv[1:]
    while args:
        flag = args.pop(0)
        if flag == "--junit":
            status |= report_junit(Path(args.pop(0)), label)
        elif flag == "--text":
            title = args.pop(0)
            report_text(Path(args.pop(0)), f"{label}: {title}")
        elif flag == "--image":
            name = args.pop(0)
            report_image(Path(args.pop(0)), name)
        elif flag == "--image-from":  # the N-th picture of a folder, if there is one
            folder, number = Path(args.pop(0)), int(args.pop(0))
            pictures = sorted(folder.glob("*.png")) if folder.is_dir() else []
            if len(pictures) >= number:
                report_image(pictures[number - 1], pictures[number - 1].stem)
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
