"""Unit tests for scripts/ci_summary.py, the CI report summarizer.

The summarizer decides what is visible about a CI run on the run page,
so its handling of each outcome and of long failure lists is pinned.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci_summary.py"

REPORT = """<testsuites><testsuite name="pytest" errors="1" failures="2" skipped="1" tests="6" time="1">
<testcase classname="tests.test_a" name="test_pass" time="0.01"/>
<testcase classname="tests.test_a" name="test_skip"><skipped type="pytest.skip" message="no local evidence"/></testcase>
<testcase classname="tests.test_a.TestGroup" name="test_fail" time="0.01"><failure message="outputs/evidence.json missing">assert</failure></testcase>
<testcase classname="tests.development-next.test_c" name="test_err" time="0.01"><error message="fixture blew up">Traceback</error></testcase>
<testcase classname="tests.test_a" name="test_fail2" time="0.01"><failure message="outputs/evidence.json missing">assert</failure></testcase>
<testcase classname="tests.test_c" name="test_pass2" time="0.01"/>
</testsuite></testsuites>"""


def run(report: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(report), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_markdown_report_counts_each_outcome_and_groups_by_file(tmp_path):
    result = run(write(tmp_path / "r.xml", REPORT))

    assert result.returncode == 0, result.stderr
    assert "| 6 | 2 | 2 | 1 | 1 |" in result.stdout
    # The class part of the classname is dropped, so both failures in
    # test_a land on one row and the path keeps its directory.
    assert "| tests/test_a.py | 1 | 2 | 0 |" in result.stdout
    # test_c.py and development-next/test_c.py are different files, so the
    # passing case does not count toward the file that has the error.
    assert "| tests/development-next/test_c.py | 0 | 0 | 1 |" in result.stdout
    assert "| tests/test_c.py | 1 | 0 | 0 |" not in result.stdout  # only files with problems are listed
    assert "- x1 `no local evidence`" in result.stdout


def test_failure_bucket_is_a_keyword_heuristic(tmp_path):
    result = run(write(tmp_path / "r.xml", REPORT))

    assert "| local-evidence | 2 |" in result.stdout
    assert "| other | 1 |" in result.stdout


def test_notice_carries_totals_messages_and_failing_test_names(tmp_path):
    result = run(write(tmp_path / "r.xml", REPORT), "--notice-only")

    assert result.returncode == 0, result.stderr
    line = result.stdout.strip()
    assert line.startswith("::notice title=test results::")
    assert "pass 2, fail 2, error 1, skip 1 (total 6)" in line
    # Identical messages are counted once, with one example each.
    assert "Messages: x2 outputs/evidence.json missing (e.g. tests/test_a.py::test_fail)" in line
    assert "x1 fixture blew up (e.g. tests/development-next/test_c.py::test_err)" in line
    # Failing ids follow the order of the report.
    assert "Failed: tests/test_a.py::test_fail, tests/development-next/test_c.py::test_err, tests/test_a.py::test_fail2" in line
    assert "\n" not in line


def test_notice_shows_the_message_of_a_collection_error(tmp_path):
    # pytest reports a module that fails to import as one case whose name is
    # the module and whose classname is empty.
    collection_error = (
        '<testsuite name="pytest" tests="1">'
        '<testcase classname="" name="tests.test_eval_selection">'
        "<error message=\"ModuleNotFoundError: No module named 'inspect_ai'\">Traceback</error>"
        "</testcase></testsuite>"
    )
    result = run(write(tmp_path / "collect.xml", collection_error), "--notice-only")

    assert "pass 0, fail 0, error 1, skip 0 (total 1)" in result.stdout
    assert "No module named 'inspect_ai'" in result.stdout
    # The id is the module name pytest reported; there is no file to point at.
    assert "Failed: tests.test_eval_selection\n" in result.stdout
    assert "::tests.test_eval_selection" not in result.stdout


def test_notice_truncates_a_long_failure_list_instead_of_being_cut_off(tmp_path):
    cases = "".join(
        f'<testcase classname="tests.test_long_test_file_name.TestGroup" '
        f'name="test_case_with_a_long_parametrized_name_number_{index:03d}" time="0.01">'
        f"<failure message=\"boom\">assert</failure></testcase>"
        for index in range(200)
    )
    result = run(write(tmp_path / "big.xml", f'<testsuite name="pytest" tests="200">{cases}</testsuite>'), "--notice-only")

    assert result.returncode == 0, result.stderr
    line = result.stdout.strip()
    # GitHub caps annotation messages at 4096 characters.
    assert len(line) <= 4096
    assert "fail 200" in line
    assert "not listed)" in line
    assert "test_case_with_a_long_parametrized_name_number_000" in line


def test_notice_without_failures_has_no_failed_section(tmp_path):
    passing = '<testsuite name="pytest" tests="1"><testcase classname="tests.test_a" name="test_pass" time="0.01"/></testsuite>'
    result = run(write(tmp_path / "ok.xml", passing), "--notice-only")

    assert result.stdout.strip() == "::notice title=test results::pass 1, fail 0, error 0, skip 0 (total 1)."


@pytest.mark.parametrize("content", ["", "<broken"])
def test_missing_or_malformed_report_fails(tmp_path, content):
    assert run(tmp_path / "missing.xml").returncode == 1
    assert run(write(tmp_path / "bad.xml", content)).returncode == 1
