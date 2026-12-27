"""Isolated test process. Never load inherited credentials."""
from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Убедимся что импорты пакетов работают когда pytest вызван из корня репо.
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


os.environ["IMPERIA_PROFILE"] = "test"
os.environ["IMPERIA_PROCESS"] = "web"
from core import offline

offline.install(unit_tests=True)


import http.client
import smtplib
from collections import Counter
from unittest.mock import AsyncMock, patch

import aiohttp
import aiosmtplib
# SSH is blocked below. Skip optional native library discovery (ldconfig/ld)
# during the import, without relaxing the subprocess guard for the suite.
with patch("ctypes.util.find_library", return_value=None):
    import asyncssh
import httpx
import pytest


def _block(protocol):
    def reject(*args, **kwargs):
        offline.denied[protocol] += 1
        raise PermissionError(f"VPN Imperia: {protocol} disabled in tests")
    return reject


# Install before collection. ASGITransport and in-memory MockTransport remain usable.
httpx.HTTPTransport.handle_request = _block("http")
httpx.AsyncHTTPTransport.handle_async_request = _block("http")
http.client.HTTPConnection.connect = _block("http")
http.client.HTTPSConnection.connect = _block("http")
aiohttp.TCPConnector._create_connection = _block("http")
asyncssh.connect = _block("ssh")
smtplib.SMTP.connect = _block("smtp")
aiosmtplib.SMTP.connect = _block("smtp")


@pytest.fixture
def default_bot_messages(monkeypatch):
    from bot import bot_content
    monkeypatch.setattr(bot_content, "get_message", AsyncMock(return_value=None))


@pytest.fixture(autouse=True)
def verify_no_outbound_calls():
    before = offline.denied.copy()
    yield
    # Catch suppressed errors at their source. Session finish also checks collection.
    assert not offline.denied - before, f"Unexpected outbound attempts: {offline.denied - before}"


@pytest.fixture
def expected_denials(monkeypatch):
    """Negative controls must match the exact number and kind of blocked calls."""
    expected = Counter()
    monkeypatch.setattr(offline, "denied", Counter())
    yield expected
    assert offline.denied == expected


def pytest_sessionfinish(session, exitstatus):
    if offline.denied:
        reporter = session.config.pluginmanager.getplugin("terminalreporter")
        if reporter:
            reporter.write_line(f"Unexpected outbound attempts: {dict(offline.denied)}", red=True)
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
