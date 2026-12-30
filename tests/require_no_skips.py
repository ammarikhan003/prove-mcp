"""Fail the test run if anything was skipped, when REQUIRE_NO_SKIPS is set.

The database tests skip themselves when their env vars are missing, which
is right on a laptop without Postgres but would let CI go green without
ever touching a database. CI sets REQUIRE_NO_SKIPS=1 so a skip is a
failure there. Loaded from tests/conftest.py.
"""

from __future__ import annotations

import os

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if not os.environ.get("REQUIRE_NO_SKIPS"):
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    skipped = len(reporter.stats.get("skipped", [])) if reporter else 0
    if skipped and session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        reporter.write_line(f"REQUIRE_NO_SKIPS is set, but {skipped} test(s) were skipped", red=True)
