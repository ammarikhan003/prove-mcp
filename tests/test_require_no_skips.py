"""The REQUIRE_NO_SKIPS switch (tests/require_no_skips.py): CI sets it so a
database test that silently skips -- e.g. because an env var went missing
-- fails the run instead of passing it.

Each test runs a tiny inner pytest session with the hook loaded as its
conftest, so nothing here needs a database.
"""

from __future__ import annotations

from pathlib import Path

import pytest

HOOK_SOURCE = (Path(__file__).with_name("require_no_skips.py")).read_text(encoding="utf-8")

ONE_PASS_ONE_SKIP = """
import pytest

def test_runs():
    pass

@pytest.mark.skip(reason="pretend the database is missing")
def test_needs_database():
    pass
"""

ONE_PASS = """
def test_runs():
    pass
"""


@pytest.fixture
def inner(pytester):
    pytester.makeconftest(HOOK_SOURCE)
    return pytester


def test_skip_fails_the_run_when_required(inner, monkeypatch):
    monkeypatch.setenv("REQUIRE_NO_SKIPS", "1")
    inner.makepyfile(ONE_PASS_ONE_SKIP)
    result = inner.runpytest()
    result.assert_outcomes(passed=1, skipped=1)
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(["*REQUIRE_NO_SKIPS is set, but 1 test(s) were skipped*"])


def test_no_skips_passes_when_required(inner, monkeypatch):
    monkeypatch.setenv("REQUIRE_NO_SKIPS", "1")
    inner.makepyfile(ONE_PASS)
    result = inner.runpytest()
    assert result.ret == pytest.ExitCode.OK


def test_skips_are_fine_when_not_required(inner, monkeypatch):
    # Local `pytest` with no database must keep passing.
    monkeypatch.delenv("REQUIRE_NO_SKIPS", raising=False)
    inner.makepyfile(ONE_PASS_ONE_SKIP)
    result = inner.runpytest()
    assert result.ret == pytest.ExitCode.OK


def test_a_real_failure_is_not_hidden(inner, monkeypatch):
    monkeypatch.setenv("REQUIRE_NO_SKIPS", "1")
    inner.makepyfile("def test_broken():\n    assert False\n")
    result = inner.runpytest()
    assert result.ret == pytest.ExitCode.TESTS_FAILED
