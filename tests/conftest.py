"""Pytest configuration helpers."""

from __future__ import annotations

import os

import pytest


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter, exitstatus: int) -> None:
    """Fail the test session if any test is skipped when FAIL_ON_SKIP=1 (used in CI)."""
    if os.environ.get("FAIL_ON_SKIP") == "1" and terminalreporter.stats.get("skipped"):
        terminalreporter.write_sep("=", "FAIL_ON_SKIP: skipped tests are not allowed")
        raise pytest.UsageError("Skipped tests detected while FAIL_ON_SKIP=1.")
