#!/usr/bin/env python
"""Turn a pytest JUnit report into a short Markdown summary for CI.

Usage: python scripts/ci_summary.py PATH_TO_JUNIT_XML [--top N] [--notice-only]

Prints Markdown to stdout, or with --notice-only a single GitHub workflow
command. The exit status is non-zero only when the report is missing or
unreadable; failing tests do not change it, because this script reports
results and does not judge them.

The "reason" column is a keyword heuristic over the error text. Use it to
decide where to look first, not as proof of why a test failed.
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

# GitHub caps an annotation message at 4096 characters.
ANNOTATION_LIMIT = 3800

# Keyword -> bucket, checked in order. The first match wins.
REASON_RULES = (
    ("local-evidence", ("outputs/", "eval/runs", "eval\\runs", "eval/reviews", "eval\\reviews")),
    ("local-asset", ("assets/", "assets\\", "bge-small", "rag_index", "knowledge_base", "knowledge/", "checkpoint")),
    ("credentials", ("api key", "api_key", "dashscope", "deepseek", "unauthorized", "401")),
    ("missing-package", ("modulenotfounderror", "importerror", "no module named")),
    ("platform", ("win32", "winerror", "chrome", "edge", "pywin", "odbc")),
    ("port-in-use", ("address already in use", "only one usage of each socket")),
)


def _test_file(classname: str) -> str:
    """Map a JUnit classname such as ``tests.test_x.TestY`` to ``tests/test_x.py``.

    The class part of the name is dropped so results group by file even when
    several classes in one file each hold failing tests.
    """
    parts = classname.split(".")
    for index, part in enumerate(parts):
        if part.startswith("test_") or part == "conftest":
            return "/".join(parts[: index + 1]) + ".py"
    return classname.replace(".", "/")


def _id(path: str, name: str) -> str:
    """A test id such as ``tests/test_x.py::test_y``.

    A collection error has no file: pytest reports the module name as the
    case name and leaves the classname empty.
    """
    return f"{path}::{name}" if path else name


def _normalize(message: str) -> str:
    """Collapse a failure message so identical errors count as one row."""
    text = " ".join(message.split())
    # Replacement text goes through callables: a replacement string ending in
    # a backslash is read as an unfinished escape.
    text = re.sub(r"/tmp/pytest-of-[^/]+/pytest-\d+/", lambda _: "<tmp>/", text)
    text = re.sub(r"[A-Za-z]:\\Users\\[^\\]+\\AppData\\Local\\Temp\\pytest-of-[^\\]+\\pytest-\d+", lambda _: "<tmp>", text)
    text = re.sub(r"\b[0-9a-f]{12,}\b", "<hash>", text)
    text = re.sub(r"\d+(\.\d+)?", "<n>", text)
    return text[:240]


def _reason(message: str) -> str:
    lowered = message.lower()
    for name, needles in REASON_RULES:
        if any(needle in lowered for needle in needles):
            return name
    return "other"


def _outcomes(report: Path) -> list[tuple[str, str, str, str]]:
    """(test file, test name, outcome, message) for every case in the report."""
    rows: list[tuple[str, str, str, str]] = []
    for case in ET.parse(report).getroot().iter("testcase"):
        path = _test_file(case.get("classname", ""))
        name = case.get("name", "")
        for outcome, tag in (("fail", "failure"), ("error", "error"), ("skip", "skipped")):
            node = case.find(tag)
            if node is not None:
                rows.append((path, name, outcome, node.get("message", "") or ""))
                break
        else:
            rows.append((path, name, "pass", ""))
    return rows


def _totals(rows: list[tuple[str, str, str, str]]) -> str:
    counts = collections.Counter(outcome for _, _, outcome, _ in rows)
    return f"pass {counts['pass']}, fail {counts['fail']}, error {counts['error']}, skip {counts['skip']} (total {len(rows)})"


def summarize(report: Path, top: int) -> str:
    rows = _outcomes(report)
    per_file: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    reasons: collections.Counter = collections.Counter()
    failures: dict[str, dict] = {}
    skips: collections.Counter = collections.Counter()
    for path, name, outcome, message in rows:
        per_file[path][outcome] += 1
        if outcome in ("fail", "error"):
            key = _normalize(message)
            row = failures.setdefault(key, {"count": 0, "outcome": outcome, "reason": _reason(message), "example": ""})
            row["count"] += 1
            row["example"] = _id(path, name)
            reasons[row["reason"]] += 1
        elif outcome == "skip":
            skips[_normalize(message)] += 1

    counts = collections.Counter(outcome for _, _, outcome, _ in rows)
    total = len(rows)
    lines = ["## Test results", "", "| total | pass | fail | error | skip |", "|---|---|---|---|---|"]
    lines.append(f"| {total} | {counts['pass']} | {counts['fail']} | {counts['error']} | {counts['skip']} |")
    lines.append("")

    if reasons:
        lines += ["### Failure reasons (keyword heuristic)", "", "| bucket | count |", "|---|---|"]
        lines += [f"| {name} | {count} |" for name, count in reasons.most_common()]
        lines.append("")

    problem_files = {path: c for path, c in per_file.items() if c["fail"] or c["error"]}
    if problem_files:
        lines += [f"### Files with failures or errors ({len(problem_files)})", "", "| file | pass | fail | error |", "|---|---|---|---|"]
        lines += [f"| {path} | {c['pass']} | {c['fail']} | {c['error']} |" for path, c in sorted(problem_files.items(), key=lambda kv: (-(kv[1]["fail"] + kv[1]["error"]), kv[0]))]
        lines.append("")

    if failures:
        lines += [f"### Distinct failure messages (top {min(top, len(failures))} of {len(failures)})", ""]
        for key, row in sorted(failures.items(), key=lambda kv: -kv[1]["count"])[:top]:
            lines.append(f"- [{row['outcome']}/{row['reason']}] x{row['count']} `{key}` (e.g. `{row['example']}`)")
        lines.append("")

    if skips:
        lines += [f"### Skip reasons ({sum(skips.values())} skipped, {len(skips)} distinct)", ""]
        lines += [f"- x{count} `{message}`" for message, count in skips.most_common()]
        lines.append("")

    lines += ["### Report", "", f"`{report.name}` sha256 `{hashlib.sha256(report.read_bytes()).hexdigest()[:16]}`"]
    return "\n".join(lines)


def _fit(items: list[str], budget: int, joiner: str) -> str:
    """Join as many of ``items`` as fit in ``budget`` characters.

    Items that do not fit are replaced by a note saying how many were left
    out, so the text never ends mid-item.
    """
    placeholder = f"({len(items)} not listed)"
    if budget <= len(placeholder):
        return placeholder
    shown = len(items)
    while shown:
        text = joiner.join(items[:shown])
        note = f" (+{len(items) - shown} not listed)" if shown < len(items) else ""
        if len(text) + len(note) <= budget:
            return text + note
        shown -= 1
    return placeholder


def notice(report: Path) -> str:
    """One GitHub workflow command carrying what the run page should say.

    The full report is an artifact that only repository collaborators can
    download, and the job log needs a login even on a public repository.
    A notice annotation is readable by anyone. Distinct error messages come
    first because they say why; test names come second because they only
    say where, and both give way whole when they do not fit.
    """
    rows = _outcomes(report)
    summary = _totals(rows)
    sections = [summary]
    budget = ANNOTATION_LIMIT - len(summary)

    messages: collections.Counter = collections.Counter()
    example: dict[str, str] = {}
    failed: list[str] = []
    for path, name, outcome, message in rows:
        if outcome not in ("fail", "error"):
            continue
        failed.append(_id(path, name))
        key = _normalize(message) or "(no message)"
        messages[key] += 1
        example.setdefault(key, _id(path, name))

    if messages:
        lines: list[str] = []
        for key, count in messages.most_common():
            lines.append(f"x{count} {key[:200]} (e.g. {example[key]})")
        text = _fit(lines, budget - len("Messages: "), "\n")
        if not text.startswith("("):
            sections.append("Messages: " + text)
            budget -= len(text) + len("Messages: ") + 1

    if failed:
        sections.append("Failed: " + _fit(failed, budget - len("Failed: "), ", "))

    body = "\n".join(sections)
    if len(sections) == 1:
        body += "."
    return "::notice title=test results::" + body.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("report", type=Path)
    parser.add_argument("--top", type=int, default=25, help="number of distinct failure messages to list")
    parser.add_argument("--notice-only", action="store_true", help="print only the one-line annotation instead of the Markdown report")
    args = parser.parse_args(argv)
    if not args.report.is_file():
        print(f"No report at {args.report}: pytest did not get as far as writing one.", file=sys.stderr)
        return 1
    try:
        print(notice(args.report) if args.notice_only else summarize(args.report, args.top))
    except ET.ParseError as error:
        print(f"Report at {args.report} is not well-formed XML: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
