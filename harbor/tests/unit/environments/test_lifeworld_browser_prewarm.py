import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from harbor.environments.lifeworld import browser_prewarm as warmup


def test_window_search_prefers_owned_title_and_falls_back_to_owned_window(
    monkeypatch,
):
    run = Mock(
        side_effect=[
            SimpleNamespace(returncode=1, stdout="", stderr=""),
            SimpleNamespace(returncode=0, stdout="900\n", stderr=""),
        ]
    )
    monkeypatch.setattr(warmup.subprocess, "run", run)
    assert warmup.visible_windows(123) == ["900"]
    first, second = run.call_args_list
    assert "--all" in first.args[0] and "--sync" not in first.args[0]
    assert first.args[0][first.args[0].index("--pid") + 1] == "123"
    assert first.args[0][-2:] == ["--name", warmup.TITLE]
    assert "--name" not in second.args[0]
    assert all(call.kwargs["timeout"] == 5 for call in run.call_args_list)


def test_window_search_returns_empty_when_no_owned_window_is_visible(monkeypatch):
    run = Mock(return_value=SimpleNamespace(returncode=1, stdout="", stderr=""))
    monkeypatch.setattr(warmup.subprocess, "run", run)
    assert warmup.visible_windows(123) == []
    assert run.call_count == 2


@pytest.mark.parametrize("render", [True, False])
def test_warmup_closes_only_its_group_and_emits_handoff_only_after_success(
    tmp_path, monkeypatch, capsys, render
):
    monkeypatch.setenv("DISPLAY", ":1")
    process = Mock(pid=4321, returncode=0)
    process.poll.return_value = None if render else 1
    monkeypatch.setattr(warmup.subprocess, "Popen", Mock(return_value=process))
    kill = Mock()
    monkeypatch.setattr(warmup.os, "killpg", kill)
    monkeypatch.setattr(warmup, "owned_processes", lambda group: [])
    monkeypatch.setattr(
        warmup, "visible_windows", Mock(side_effect=[["900"], []] if render else [[]])
    )
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "Preferences").write_text('{"profile":{"exit_type":"Crashed"}}')
    if render:
        warmup.warm(["chrome", "{url}"], profile=profile, log=tmp_path / "warm.log")
    else:
        with pytest.raises(RuntimeError, match="exited before rendering"):
            warmup.warm(["chrome", "{url}"], profile=profile, log=tmp_path / "warm.log")
    kill.assert_called_once_with(4321, warmup.signal.SIGTERM)
    stages = [
        json.loads(line)["stage"] for line in capsys.readouterr().out.splitlines()
    ]
    assert "browser_closed" in stages
    assert ("desktop_handoff_ready" in stages) is render
    assert not list(tmp_path.glob(".browser-start-*.html"))


def test_cookie_store_wait_requires_the_cookies_table(tmp_path):
    import sqlite3
    from types import SimpleNamespace

    from harbor.environments.lifeworld import browser_prewarm

    store = tmp_path / "Cookies"
    connection = sqlite3.connect(store)
    connection.execute("CREATE TABLE meta(key LONGVARCHAR PRIMARY KEY, value LONGVARCHAR)")
    connection.commit()
    assert browser_prewarm._has_cookie_table(store) is False
    connection.execute("CREATE TABLE cookies(creation_utc INTEGER)")
    connection.commit()
    connection.close()
    assert browser_prewarm._has_cookie_table(store) is True
    assert browser_prewarm._has_cookie_table(tmp_path / "missing") is False
