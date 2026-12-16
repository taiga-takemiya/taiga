"""Turn a pytest JUnit report (and optional text files) into GitHub annotations.

The checks run on a Windows machine nobody is sitting at, so everything worth knowing is
surfaced as annotations and in the job summary, where it can be read without opening logs.
Standard library only.
"""

from __future__ import annotations

import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

MAX_ERRORS = 9  # GitHub shows at most ten error annotations per step
MAX_CHARS = 3500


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


def main(argv: list[str]) -> int:
    """usage: annotate.py LABEL [--junit FILE] [--text TITLE FILE]..."""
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
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
