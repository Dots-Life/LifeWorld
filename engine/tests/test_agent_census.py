"""I-17 condition 4: read-only census of the whole user slice."""

import os

from lifeworld.time_runtime import guest_session


def _slice(tmp_path, layout):
    group = tmp_path / "user-1000.slice"
    for relative, text in layout.items():
        directory = group / relative if relative != "." else group
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "cgroup.procs").write_text(text)
    return group


def test_census_covers_the_whole_user_slice_including_desktop(
    tmp_path, monkeypatch
):
    me = os.getpid()
    group = _slice(
        tmp_path,
        {
            # Desktop session cgroup (xfce4-session, GUI terminal shells).
            ".": f"{me}\n",
            guest_session.WORK: "",
            f"{guest_session.WORK_CLI}/nested": "999999999\n",
            guest_session.WORK_CLI: "",
        },
    )
    crontab = tmp_path / "crontab"
    crontab.write_text("0 9 * * * opencode run --attach x\n")
    monkeypatch.setattr(guest_session, "GROUP", group)
    monkeypatch.setattr(guest_session, "USER_CRONTAB", crontab)
    monkeypatch.setattr(guest_session, "AT_SPOOLS", (tmp_path / "absent",))
    census = guest_session.agent_census()
    assert census["complete"] is True
    assert census["coverage"] == "user_slice"
    # Every cgroup with members is counted, by path relative to the slice.
    assert census["scopes"] == {".": 1, f"{guest_session.WORK_CLI}/nested": 1}
    # The vanished PID is dropped; the live one is fully described.
    assert [row["pid"] for row in census["processes"]] == [me]
    row = census["processes"][0]
    assert row["cgroup"] == "."
    assert row["ppid"] == os.getppid() and row["state"] in "RSD"
    assert type(row["start_ticks"]) is int and row["argv"] and row["exe"]
    assert census["user_crontab"].startswith("0 9")
    assert census["at_jobs"] == [] and type(census["cost_ns"]) is int


def test_missing_slice_is_incomplete(tmp_path, monkeypatch):
    monkeypatch.setattr(guest_session, "GROUP", tmp_path / "absent")
    monkeypatch.setattr(guest_session, "USER_CRONTAB", tmp_path / "none")
    monkeypatch.setattr(guest_session, "AT_SPOOLS", ())
    census = guest_session.agent_census()
    assert census["complete"] is False and census["processes"] == []


def test_unreadable_scope_makes_census_incomplete(tmp_path, monkeypatch):
    group = tmp_path / "user-1000.slice"
    (group / guest_session.WORK).mkdir(parents=True)
    (group / guest_session.WORK / "cgroup.procs").write_text("not-a-pid\n")
    monkeypatch.setattr(guest_session, "GROUP", group)
    monkeypatch.setattr(guest_session, "USER_CRONTAB", tmp_path / "none")
    monkeypatch.setattr(guest_session, "AT_SPOOLS", ())
    census = guest_session.agent_census()
    assert census["complete"] is False
    assert census["processes"] == []
