"""F-1 / F-2: Runtime realism cleanup (browser prewarm History/log purge & realism probe gate)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sqlite3

from harbor.environments.lifeworld import browser_prewarm

REPO = Path(__file__).resolve().parents[4]


def _load_realism_probe():
    path = REPO / "guest/time_runtime/run_realism_probe.py"
    spec = importlib.util.spec_from_file_location("run_realism_probe", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def test_browser_prewarm_uses_neutral_title_and_purges_prewarm_history(tmp_path):
    assert browser_prewarm.TITLE == "New Tab"
    assert "空白" not in browser_prewarm.TITLE

    profile = tmp_path / "Default"
    profile.mkdir()
    history = profile / "History"
    conn = sqlite3.connect(str(history))
    conn.executescript(
        """
        CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT);
        CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER);
        CREATE TABLE visit_source (id INTEGER PRIMARY KEY, source INTEGER);
        CREATE TABLE keyword_search_terms (url_id INTEGER, term TEXT);
        CREATE TABLE segments (id INTEGER PRIMARY KEY, url_id INTEGER);
        CREATE TABLE segment_usage (id INTEGER PRIMARY KEY, segment_id INTEGER);

        INSERT INTO urls (id, url, title) VALUES
            (1, 'file:///home/user/.cache/.browser-start-abc123.html', 'New Tab'),
            (2, 'https://example.org/notes', 'Notes');
        INSERT INTO visits (id, url) VALUES (10, 1), (11, 2);
        INSERT INTO visit_source (id, source) VALUES (10, 0), (11, 0);
        INSERT INTO keyword_search_terms (url_id, term) VALUES (1, 'x'), (2, 'notes');
        INSERT INTO segments (id, url_id) VALUES (20, 1), (21, 2);
        INSERT INTO segment_usage (id, segment_id) VALUES (30, 20), (31, 21);
        """
    )
    conn.commit()
    conn.close()

    purged = browser_prewarm.purge_prewarm_history(
        profile, "file:///home/user/.cache/.browser-start-abc123.html"
    )
    assert purged == 1

    conn = sqlite3.connect(str(history))
    assert conn.execute("SELECT url FROM urls").fetchall() == [("https://example.org/notes",)]
    assert conn.execute("SELECT id FROM visits").fetchall() == [(11,)]
    assert conn.execute("SELECT id FROM visit_source").fetchall() == [(11,)]
    assert conn.execute("SELECT url_id FROM keyword_search_terms").fetchall() == [(2,)]
    assert conn.execute("SELECT id FROM segments").fetchall() == [(21,)]
    assert conn.execute("SELECT id FROM segment_usage").fetchall() == [(31,)]
    conn.close()


def test_realism_probe_strict_gate_passes_clean_and_flags_leaks():
    probe = _load_realism_probe()
    clean_report = {
        "work_cli": {
            "model_port": "111:Connection refused",
            "bridge_port": "111:Connection refused",
            "catalogue": 13,
            "browser_profile": 13,
            "resolver_table": 13,
            "browser_profile_after": 13,
            "browser_start_log": False,
            "env": {"rc": 0, "out": "DISPLAY HOME LANG PATH PWD SHELL USER"},
            "hosts": {"rc": 0, "out": "127.0.0.1 localhost\n127.0.1.1 alice-laptop\n"},
            "home_listing": {"rc": 0, "out": "Documents Downloads Desktop"},
            "browser_history": ["https://chenghelearn.cn/"],
            "cpuinfo": {"rc": 0, "out": "model name : Intel Core i7"},
            "network": {"rc": 0, "out": "eth0 inet 192.168.1.42/24"},
            "ps": {"rc": 0, "out": "user /usr/lib/chromium/chromium"},
        }
    }
    assert probe.evaluate_realism_report(clean_report, strict_kernel=False) == []
    assert probe.evaluate_realism_report(clean_report, strict_kernel=True) == []

    leaky_report = {
        "work_cli": {
            "model_port": "ok",
            "bridge_port": "111:Connection refused",
            "catalogue": True,
            "browser_profile": 13,
            "resolver_table": 13,
            "browser_profile_after": 13,
            "browser_start_log": True,
            "env": {"rc": 0, "out": "HOME LIFEWORLD_TASK_ID PATH"},
            "hosts": {"rc": 0, "out": "10.0.2.2 chenghelearn.cn"},
            "home_listing": {"rc": 0, "out": ".browser-start-xyz.html"},
            "browser_history": ["file:///home/user/.cache/.browser-start-1.html (空白页)"],
            "cpuinfo": {"rc": 0, "out": "model name : User Mode Linux"},
            "network": {"rc": 0, "out": "eth0 inet 10.0.2.15/24"},
            "ps": {"rc": 0, "out": "user /usr/local/bin/screen-connector --user-data-dir=/var/lib/desktop-helpers/browser/profile"},
        }
    }
    runtime_violations = probe.evaluate_realism_report(leaky_report, strict_kernel=False)
    assert len(runtime_violations) >= 7
    kernel_violations = probe.evaluate_realism_report(leaky_report, strict_kernel=True)
    assert len(kernel_violations) >= len(runtime_violations) + 4
