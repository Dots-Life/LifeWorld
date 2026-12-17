"""Exercise real UML signal delivery with deferred host and virtual alarms.

Extracts the signal functions from an explicitly supplied patched Linux tree.
The isolated C fixture substitutes only the IRQ/World boundary and tests that
no virtual tick is delivered without a grant, including nested IRQ draining.
"""

import argparse
from pathlib import Path
import re
import subprocess
import tempfile


def function(source, name):
    match = re.search(
        r"(?:static )?(?:void|unsigned int|int) " + name + r"\([^;]+?\)\s*\{", source
    )
    if match is None:
        raise ValueError("kernel signal function missing: " + name)
    start = source.index("{", match.start())
    depth = 1
    end = start + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[match.start() : end] + "\n"


def check(source):
    text = source.read_text()
    constants = "\n".join(
        line
        for line in text.splitlines()
        if re.match(r"#define (?:SIGIO|SIGALRM|SIGCHLD|VIRTUAL_ALARM)_", line)
    )
    prefix = r"""
#include <assert.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
struct uml_pt_regs { int unused; };
struct siginfo;
static int signals_enabled;
static unsigned int signals_pending, signals_active;
static int grants, ticks, calls, inject_real, nested_drain, nested_virtual;
#define CONFIG_UML_TIME_TRAVEL_SUPPORT 1
#define IS_ENABLED(config) (config)
#define barrier() do {} while (0)
#define um_trace_signals_off() do {} while (0)
#define um_trace_signals_on() do {} while (0)
static void deliver_time_travel_irqs(void) {}
static void block_signals_trace(void) { signals_enabled = 0; }
void unblock_signals(void);
void deliver_alarm(void);
static void timer_alarm_handler(int, struct siginfo *, mcontext_t *);
static void um_set_signals_trace(int enabled) {
    if (enabled) unblock_signals(); else signals_enabled = 0;
}
static void get_regs_from_mc(struct uml_pt_regs *regs, mcontext_t *mc) {
    (void)mc; memset(regs, 0, sizeof(*regs));
}
static void sig_handler_common(int sig, struct siginfo *si, mcontext_t *mc) {
    (void)sig; (void)si; (void)mc;
}
static void sigchld_handler(int sig, struct siginfo *si,
                           struct uml_pt_regs *regs, void *mc) {
    (void)sig; (void)si; (void)regs; (void)mc;
}
static void timer_handler(int source, void *info, struct uml_pt_regs *regs) {
    (void)info; (void)regs;
    assert(++calls < 64); /* A signal storm must fail, not hang the probe. */
    if (source == SIGALRM) {
        grants++;
        deliver_alarm(); /* The real external-time callback after a RUN. */
        if (nested_virtual) {
            /* Device/IRQ draining can need the granted tick before the real
             * alarm returns; it must not be blocked by the host alarm owner. */
            unblock_signals();
            assert(ticks == grants);
        }
    } else {
        assert(source == 0);
        assert(ticks < grants); /* Never manufacture an ungranted tick. */
        ticks++;
        if (inject_real) {
            mcontext_t mc = {};
            inject_real = 0;
            timer_alarm_handler(SIGALRM, NULL, &mc);
            if (nested_drain) unblock_signals();
        }
    }
}
"""
    suffix = r"""
static void reset(void) {
    signals_enabled = 0;
    signals_pending = signals_active = 0;
    grants = ticks = calls = inject_real = nested_drain = nested_virtual = 0;
}
static void finished(int expected) {
    assert(grants == expected && ticks == expected);
    assert(signals_enabled && !signals_pending && !signals_active);
}
int main(void) {
    mcontext_t mc = {};
    /* Real host signal while guest IRQs are disabled loses its mcontext. */
    reset();
    timer_alarm_handler(SIGALRM, NULL, &mc);
    assert(!calls);
    unblock_signals();
    finished(1);
    /* Immediate host signal still requests one grant before the IRQ. */
    reset(); signals_enabled = 1;
    timer_alarm_handler(SIGALRM, NULL, &mc);
    finished(1);
    /* A virtual callback is already granted and must not request again. */
    reset(); grants = 1;
    deliver_alarm();
    assert(!calls);
    unblock_signals();
    finished(1);
    /* Both sources remain distinct when pending at the same time. */
    reset(); grants = 1;
    deliver_alarm();
    timer_alarm_handler(SIGALRM, NULL, &mc);
    unblock_signals();
    finished(2);
    /* OS-level coalescing of an outstanding real alarm remains bounded. */
    reset();
    timer_alarm_handler(SIGALRM, NULL, &mc);
    timer_alarm_handler(SIGALRM, NULL, &mc);
    unblock_signals();
    finished(1);
    /* An alarm arriving inside virtual delivery must retain its source. */
    reset(); grants = 1; inject_real = 1;
    deliver_alarm();
    unblock_signals();
    finished(2);
    /* A nested device-IRQ drain must not consume an active timer's alarm. */
    reset(); grants = 1; inject_real = 1; nested_drain = 1;
    deliver_alarm();
    unblock_signals();
    finished(2);
    reset(); nested_virtual = 1;
    timer_alarm_handler(SIGALRM, NULL, &mc);
    unblock_signals();
    finished(1);
    puts("8 real/virtual/deferred/nested alarm cases passed");
}
"""
    functions = "\n".join(
        function(text, name)
        for name in (
            "timer_alarms_blocked",
            "timer_real_alarm_handler",
            "timer_alarm_handler",
            "deliver_alarm",
            "unblock_signals",
        )
        if name + "(" in text
    )
    with tempfile.TemporaryDirectory(prefix="lw-alarm-source-") as temporary:
        root = Path(temporary)
        program = root / "probe.c"
        program.write_text(constants + prefix + functions + suffix)
        executable = root / "probe"
        subprocess.run(
            ["cc", "-O2", "-Wall", "-Wextra", str(program), "-o", str(executable)],
            check=True,
        )
        subprocess.run([str(executable)], cwd=root, check=True, timeout=5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True, type=Path)
    check(parser.parse_args().source)
