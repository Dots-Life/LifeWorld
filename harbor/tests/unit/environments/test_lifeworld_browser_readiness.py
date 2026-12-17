from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from harbor.environments.lifeworld import browser_readiness


BAD_WINDOW = """X Error of failed request:  BadWindow (invalid Window parameter)
  Major opcode of failed request:  15 (X_QueryTree)
  Resource id in failed request:  0x1e00001
  Serial number of failed request:  7952
  Current serial number in output stream:  7952
"""


@pytest.fixture(autouse=True)
def desktop_environment(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")


def test_missing_desktop_configuration_fails_before_waiting(monkeypatch):
    monkeypatch.delenv("DISPLAY")
    run = Mock()
    monkeypatch.setattr(browser_readiness.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="DISPLAY"):
        browser_readiness.wait_for_desktop_session()
    run.assert_not_called()


def test_session_waits_for_live_window_manager_not_a_stale_root_property(monkeypatch):
    results = [
        "1280 720\n",
        "_NET_SUPPORTING_WM_CHECK(WINDOW): window id # 0x12\n",
        '_NET_SUPPORTING_WM_CHECK(WINDOW): window id # 0x13\n_NET_WM_NAME(UTF8_STRING) = "stale"\n',
        "1280 720\n",
        "_NET_SUPPORTING_WM_CHECK(WINDOW): window id # 0x24\n",
        '_NET_SUPPORTING_WM_CHECK(WINDOW): window id # 0x24\n_NET_WM_NAME(UTF8_STRING) = "Xfwm4"\n',
    ]
    run = Mock(
        side_effect=[CompletedProcess([], 0, stdout=x, stderr="") for x in results]
    )
    sleep = Mock()
    monkeypatch.setattr(browser_readiness.subprocess, "run", run)
    monkeypatch.setattr(browser_readiness.time, "sleep", sleep)
    browser_readiness.wait_for_desktop_session()
    assert run.call_count == 6
    sleep.assert_called_once_with(0.25)
