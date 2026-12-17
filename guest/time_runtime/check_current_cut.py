"""Exercise current-cut execution and exact timer programming from kernel source."""

import argparse
import subprocess
import tempfile
from pathlib import Path


def check(source: Path, futex_source: Path):
    text = source.read_text()
    update = text.split(
        "static void __time_travel_update_time(unsigned long long ns, bool idle)", 1
    )[1].split("static struct time_travel_event *time_travel_first_event", 1)[0]
    timer = text.split("static int itimer_next_event(unsigned long delta,", 1)[1].split(
        "static int itimer_one_shot", 1
    )[0]
    futex = futex_source.read_text().split("futex_setup_timer(ktime_t *time,", 1)[1]
    futex = futex.split("\n}\n", 1)[0] + "\n}\n"
    prefix = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>
enum { TT_MODE_OFF, TT_MODE_EXTERNAL, TT_MODE_INFCPU };
static int time_travel_mode = TT_MODE_EXTERNAL, time_travel_ext_waiting;
static bool time_travel_external_cpu = true;
static unsigned long long time_travel_time = 100, requested, alarm;
static int requests, waits, sets;
static bool time_travel_ext_request(unsigned long long ns) {
    assert(ns >= time_travel_time); requested = ns; requests++; return true;
}
static void time_travel_ext_wait(bool idle) { (void)idle; waits++; }
static void time_travel_set_time(unsigned long long ns) { time_travel_time = ns; sets++; }
struct clock_event_device { int ignored; };
struct time_travel_event { unsigned long long time; };
static struct time_travel_event time_travel_timer_event;
static void time_travel_del_event(struct time_travel_event *event) { (void)event; }
static void time_travel_oneshot_timer(struct time_travel_event *event) { (void)event; }
static void time_travel_set_event_fn(struct time_travel_event *event,
    void (*function)(struct time_travel_event *)) { (void)event; (void)function; }
static void time_travel_add_event(struct time_travel_event *event,
    unsigned long long ns) { event->time = ns; }
static unsigned long long tt_cpu_delay(unsigned long long ns) { return ns - time_travel_time; }
static int os_timer_one_shot(unsigned long long delay) { alarm = delay; return 0; }
typedef unsigned long long ktime_t;
typedef unsigned long long u64;
enum { FLAGS_CLOCKRT = 1, CLOCK_REALTIME, CLOCK_MONOTONIC, HRTIMER_MODE_ABS };
struct hrtimer_sleeper { struct { bool is_tt_sync; } timer; };
static void hrtimer_setup_sleeper_on_stack(struct hrtimer_sleeper *timer, int clock, int mode) {
    (void)clock; (void)mode; timer->timer.is_tt_sync = false;
}
static void hrtimer_set_expires_range_ns(void *timer, ktime_t time, u64 range) {
    (void)timer; (void)time; (void)range;
}
"""
    main = r"""
int main(void) {
    /* Existing RUN owns all callbacks and completion markers at its cut. */
    for (int i = 0; i < 10; i++) __time_travel_update_time(100, false);
    assert(!requests && !waits && !sets);
    /* Even one nanosecond of progress requires a fresh host grant. */
    __time_travel_update_time(101, false);
    assert(requests == 1 && waits == 1 && requested == 101);
    /* New device readiness arriving while WAIT is still active cannot
     * borrow ownership merely because it has the same timestamp. */
    time_travel_ext_waiting = 1;
    __time_travel_update_time(100, true);
    assert(requests == 2 && waits == 2 && requested == 100);
    time_travel_ext_waiting = 0;
    /* An exact timer expiry remains one event, with no +1ns CPU tail. */
    itimer_next_event(500, NULL);
    assert(time_travel_timer_event.time == 600 && alarm == 500);
    /* Entering oneshot mode with delta=0 still arms a positive alarm. */
    itimer_next_event(0, NULL);
    assert(time_travel_timer_event.time == 101 && alarm == 1);
    /* Condition-variable timeouts are real cuts, including realtime waits.
     * An untimed futex must not invent a deadline. */
    struct hrtimer_sleeper sleeper;
    ktime_t timeout = 1000;
    assert(!futex_setup_timer(NULL, &sleeper, 0, 0));
    for (int clock = 0; clock <= FLAGS_CLOCKRT; clock++) {
        assert(futex_setup_timer(&timeout, &sleeper, clock, 0) == &sleeper);
        assert(sleeper.timer.is_tt_sync);
    }
    puts("owned current-cut callbacks, WAIT ingress and exact timers passed");
}
"""
    code = (
        prefix
        + "static void __time_travel_update_time(unsigned long long ns, bool idle)"
        + update
        + "static int itimer_next_event(unsigned long delta,"
        + timer
        + "struct hrtimer_sleeper *futex_setup_timer(ktime_t *time,"
        + futex
        + main
    )
    with tempfile.TemporaryDirectory(prefix="lw-current-cut-") as folder:
        program = Path(folder) / "probe.c"
        program.write_text(code)
        executable = Path(folder) / "probe"
        subprocess.run(
            ["cc", "-O2", "-Wall", "-Wextra", str(program), "-o", str(executable)],
            check=True,
        )
        subprocess.run([str(executable)], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--futex", type=Path, required=True)
    args = parser.parse_args()
    check(args.source, args.futex)
