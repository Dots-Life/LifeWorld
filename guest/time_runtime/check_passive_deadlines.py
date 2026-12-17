"""Check that passive timers become global cuts only when their files are owned."""

import argparse
from pathlib import Path


def check(select_source: Path, eventpoll_source: Path, timerfd_source: Path):
    select = select_source.read_text()
    eventpoll = eventpoll_source.read_text()
    timerfd = timerfd_source.read_text()
    assert "sources & (UML_TT_UNKNOWN | UML_TT_EXTERNAL)" in select
    assert "schedule_hrtimeout_range_sync" in select
    assert "sources & (UML_TT_UNKNOWN | UML_TT_EXTERNAL)" in eventpoll
    assert "schedule_hrtimeout_range_sync" in eventpoll
    assert "is_tt_sync = true" in timerfd
    print("controlled select/epoll timeouts and timerfd are passive time cuts")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--select", required=True, type=Path)
    parser.add_argument("--eventpoll", required=True, type=Path)
    parser.add_argument("--timerfd", required=True, type=Path)
    args = parser.parse_args()
    check(args.select, args.eventpoll, args.timerfd)
