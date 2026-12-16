"""Turn a pytest JUnit report (and optional text files and screenshots) into GitHub annotations.

The checks run on machines nobody is sitting at, so everything worth knowing is surfaced as
annotations and in the job summary, where it can be read without opening logs.
Standard library only, except for ``--image``, which needs Pillow.

A test report fails the step when a test failed or erred, and also when no test passed at
all: a job whose tests were all skipped, or that ran none, has checked nothing. With
``--expected-skips`` every skip is compared with the reasons that job expects (the sections of
``expected_skips.txt`` next to this file); any other skip is listed as new in the job summary,
so that lost coverage is noticed. ``--fail-on-new-skips`` makes such a skip fail the step.

``--checks`` reads the ``OK: ...`` / ``FAILED: ...`` / ``NOTE: ...`` lines a job's own script
wrote (the installer job does) and fails the step on any ``FAILED`` line.

GitHub keeps 4096 characters of an annotation and ten notices per step, so long text is cut
to its end and a screenshot is shrunk until it fits into ten notices (about 30 kB).
"""

from __future__ import annotations

import base64
import io
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

MAX_ERRORS = 9  # GitHub shows at most ten error annotations per step
MAX_CHARS = 3500  # GitHub cuts an annotation at 4096 characters
MAX_LISTED = 200  # lines of one list in the job summary
IMAGE_CHUNK = 4000
IMAGE_CHUNKS = 10  # ten notices per step
#: (scale, quality) pairs, best first; the first that fits is used
IMAGE_ATTEMPTS = ((1.0, 75), (1.0, 60), (1.0, 45), (0.8, 60), (0.8, 45), (1.0, 30), (0.66, 50), (0.66, 35), (0.5, 40), (0.5, 25),
                  (0.4, 30), (0.33, 30), (0.33, 15), (0.25, 20), (0.25, 5))
EXPECTED_SKIPS = Path(__file__).with_name("expected_skips.txt")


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


def code(text: str) -> str:
    """``text`` as inline code in the summary, so that ``<undefined>`` and the like show as written."""
    text = " ".join(text.split())
    fence = "`"
    while fence in text:
        fence += "`"
    return f"{fence} {text} {fence}" if text.startswith("`") or text.endswith("`") else f"{fence}{text}{fence}"


def utf8_output() -> None:
    """Annotations carry Japanese text: print UTF-8 whatever the code page (some jobs leave PYTHONUTF8 unset)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def load_expected_skips(names: list[str]) -> list[re.Pattern[str]]:
    """The patterns of the named sections of ``expected_skips.txt`` (an empty section expects no skip)."""
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    for number, raw in enumerate(EXPECTED_SKIPS.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1].strip(), [])
        elif current is None:
            raise ValueError(f"{EXPECTED_SKIPS.name}:{number}: a pattern before the first [section]")
        else:
            current.append(line)
    patterns = []
    for name in names:
        if name not in sections:
            raise ValueError(f"{EXPECTED_SKIPS.name} has no section [{name}]")
        patterns += [re.compile(pattern) for pattern in sections[name]]
    return patterns


def skip_reason(node: ET.Element) -> str:
    reason = (node.get("message") or "").strip()
    if reason == "collection skipped":  # a whole module was skipped: pytest keeps the reason in the text
        found = re.search(r"Skipped: (.*?)['\"]\)\s*$", (node.text or "").strip())
        if found:
            reason = found.group(1)
    return reason[:160]


def report_junit(path: Path, label: str, expected: list[re.Pattern[str]] | None = None, strict: bool = False) -> int:
    if not path.exists():
        command("error", f"{label}: no test report", f"{path} was not written; the test run crashed before finishing.")
        summary_line(f"### {label}: no test report ({path} was not written)")
        return 1
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as e:
        command("error", f"{label}: unreadable test report", f"{path} could not be read ({e}); the test run was probably cut off.")
        summary_line(f"### {label}: unreadable test report ({path})")
        return 1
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
                skips.append(f"{name}: {skip_reason(node)}")
    passed = total - failed - errors - skipped
    line = f"{label}: {passed} passed, {failed} failed, {errors} errors, {skipped} skipped"
    command("notice", label, line + ("\nSkipped:\n" + "\n".join(skips[:40]) if skips else ""))
    summary_line(f"### {line}")
    status = 1 if problems else 0
    for name, text in problems[:MAX_ERRORS]:
        command("error", f"{label}: {name}", text.strip()[-MAX_CHARS:])
    if len(problems) > MAX_ERRORS:
        rest = "\n".join(name for name, _ in problems[MAX_ERRORS:])
        command("error", f"{label}: {len(problems) - MAX_ERRORS} more failures", rest)
    for name, text in problems[:MAX_LISTED]:  # every failure, with the first line of its message
        first = next((part for part in text.strip().splitlines() if part.strip()), "")
        summary_line(f"- FAILED `{name}`" + (f": {code(first[:300])}" if first else ""))
    if len(problems) > MAX_LISTED:
        summary_line(f"- ... and {len(problems) - MAX_LISTED} more")
    if passed <= 0:
        command("error", f"{label}: no test passed",
                f"{total} tests in {path}: {failed} failed, {errors} errors, {skipped} skipped. "
                "A job whose tests were all skipped, or that ran none, has checked nothing.")
        summary_line(f"- NO TEST PASSED: {total} in the report, {skipped} skipped")
        status = 1
    if expected is not None:
        new = [entry for entry in skips if not any(pattern.search(entry) for pattern in expected)]
        if new:
            heading = f"{len(new)} new skip reason{'s' if len(new) > 1 else ''} (not expected in this job)"
            command("error" if strict else "warning", f"{label}: {heading}", "\n".join(new[:40]))
            summary_line(f"#### {heading}")
            for entry in new[:MAX_LISTED]:
                summary_line(f"- {code(entry)}")
            if strict:
                status = 1
        else:
            summary_line("- every skip is one this job expects" if skips else "- nothing was skipped")
    return status


def report_checks(path: Path, label: str) -> int:
    """``OK:`` / ``FAILED:`` / ``NOTE:`` lines written by a job's own script, in order."""
    try:
        lines = [line.strip() for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines() if line.strip()]
    except OSError:
        command("error", f"{label}: no results", f"{path} was not written; the checks did not run.")
        summary_line(f"### {label}: no results ({path} was not written)")
        return 1
    failed = [line.split(":", 1)[1].strip() for line in lines if line.startswith("FAILED:")]
    passed = [line for line in lines if line.startswith("OK:")]
    line = f"{label}: {len(passed)} passed, {len(failed)} failed"
    command("notice", label, line + "\n" + "\n".join(lines[-60:]))
    summary_line(f"### {line}")
    for entry in lines[:MAX_LISTED * 2]:
        summary_line(f"- {entry}")
    for text in failed[:MAX_ERRORS]:
        command("error", label, text)
    if len(failed) > MAX_ERRORS:
        command("error", f"{label}: {len(failed) - MAX_ERRORS} more failures", "\n".join(failed[MAX_ERRORS:]))
    if not passed and not failed:
        command("error", f"{label}: no checks ran", f"{path} holds no OK or FAILED line.")
        return 1
    return 1 if failed else 0


def report_text(path: Path, label: str) -> None:
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace").strip()  # utf-8-sig: Windows PowerShell writes a BOM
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
    """usage: annotate.py LABEL [--expected-skips SECTION[,SECTION]] [--fail-on-new-skips] [--junit FILE]
    [--checks TITLE FILE] [--text TITLE FILE]... [--image NAME FILE]... [--image-from DIR N]..."""
    utf8_output()
    label = argv[0]
    status = 0
    args = argv[1:]
    expected: list[re.Pattern[str]] | None = None
    strict = "--fail-on-new-skips" in args
    args = [arg for arg in args if arg != "--fail-on-new-skips"]
    if "--expected-skips" in args:  # applies to every --junit of this call, wherever it stands
        at = args.index("--expected-skips")
        names = [name.strip() for name in args[at + 1].split(",") if name.strip()]
        del args[at:at + 2]
        try:
            expected = load_expected_skips(names)
        except (OSError, ValueError, re.error) as e:
            command("error", f"{label}: expected skips", str(e))
            status = 1
    while args:
        flag = args.pop(0)
        if flag == "--junit":
            status |= report_junit(Path(args.pop(0)), label, expected, strict)
        elif flag == "--checks":
            title = args.pop(0)
            status |= report_checks(Path(args.pop(0)), f"{label}: {title}")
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
        else:
            command("error", f"{label}: annotate.py", f"unknown argument {flag!r}")
            status = 1
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
