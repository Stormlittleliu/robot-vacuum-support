#!/usr/bin/env python
"""Turn a pytest JUnit report into a short Markdown summary for CI.

Usage: python scripts/ci_summary.py PATH_TO_JUNIT_XML [--top N]

Prints Markdown to stdout. The exit status is non-zero only when the report
is missing or unreadable; failing tests do not change it, because this
script reports results and does not judge them.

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


def summarize(report: Path, top: int) -> str:
    root = ET.parse(report).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    cases = [case for suite in suites for case in suite.iter("testcase")]

    per_file: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    reasons: collections.Counter = collections.Counter()
    failures: dict[str, dict] = {}
    skips: collections.Counter = collections.Counter()
    for case in cases:
        path = _test_file(case.get("classname", ""))
        if case.find("failure") is not None:
            outcome = "fail"
            message = case.find("failure").get("message", "") or ""
        elif case.find("error") is not None:
            outcome = "error"
            message = case.find("error").get("message", "") or ""
        elif case.find("skipped") is not None:
            outcome = "skip"
            message = case.find("skipped").get("message", "") or ""
        else:
            outcome, message = "pass", ""
        per_file[path][outcome] += 1
        if outcome in ("fail", "error"):
            key = _normalize(message)
            row = failures.setdefault(key, {"count": 0, "outcome": outcome, "reason": _reason(message), "example": ""})
            row["count"] += 1
            row["example"] = f"{path}::{case.get('name', '')}"
            reasons[row["reason"]] += 1
        elif outcome == "skip":
            skips[_normalize(message)] += 1

    totals = collections.Counter({outcome: sum(c[outcome] for c in per_file.values()) for outcome in ("pass", "fail", "error", "skip")})
    total = sum(totals.values())
    lines = ["## Test results", "", f"| total | pass | fail | error | skip |", "|---|---|---|---|---|"]
    lines.append(f"| {total} | {totals['pass']} | {totals['fail']} | {totals['error']} | {totals['skip']} |")
    lines.append("")

    if reasons:
        lines += ["### Failure reasons (keyword heuristic)", "", "| bucket | count |", "|---|---|"]
        lines += [f"| {name} | {count} |" for name, count in reasons.most_common()]
        lines.append("")

    problem_files = {path: c for path, c in per_file.items() if c["fail"] or c["error"]}
    if problem_files:
        lines += [f"### Files with failures or errors ({len(problem_files)})", "", "| file | pass | fail | error |", "|---|---|---|---|"]
        lines += [f"| {path} | {c['pass']} | {c['fail']} | {c['error']} |" for path, c in sorted(problem_files.items(), key=lambda kv: (-(kv[1]['fail'] + kv[1]['error']), kv[0]))]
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


def notice(report: Path) -> str:
    """One GitHub workflow command: totals plus the names of failing tests.

    The full report is an artifact that only repository collaborators can
    download. A notice annotation on the run page is visible to anyone.
    """
    root = ET.parse(report).getroot()
    cases = list(root.iter("testcase"))
    totals = collections.Counter()
    failed: list[str] = []
    for case in cases:
        path = _test_file(case.get("classname", ""))
        if case.find("failure") is not None:
            totals["fail"] += 1
            failed.append(f"{path}::{case.get('name', '')}")
        elif case.find("error") is not None:
            totals["error"] += 1
            failed.append(f"{path}::{case.get('name', '')}")
        elif case.find("skipped") is not None:
            totals["skip"] += 1
        else:
            totals["pass"] += 1
    summary = f"pass {totals['pass']}, fail {totals['fail']}, error {totals['error']}, skip {totals['skip']} (total {sum(totals.values())})"
    if failed:
        body = f"{summary}. Failed: " + ", ".join(failed)
    else:
        body = f"{summary}."
    # GitHub truncates annotation messages; keep the list whole where it fits.
    limit = 3800
    if len(body) > limit:
        shown = len(failed)
        while shown and len(f"{summary}. Failed ({len(failed) - shown} not listed): " + ", ".join(failed[:shown])) > limit:
            shown -= 1
        body = f"{summary}. Failed ({len(failed) - shown} not listed): " + ", ".join(failed[:shown])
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
