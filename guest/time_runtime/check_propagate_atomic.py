"""Inject a CPU alarm at the real kernel's UPDATE argument/entry boundary.

Uses the function from an explicitly supplied, patched kernel source tree.
This is an isolated C regression probe, never a formal guest or model route.
"""

import argparse
from pathlib import Path
import subprocess
import tempfile


def check(source: Path):
    text = source.read_text()
    start = text.index("void __time_travel_propagate_time(void)")
    end = text.index("EXPORT_SYMBOL_GPL(__time_travel_propagate_time);", start)
    function = text[start:end]
    prefix = r"""#include <assert.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
static unsigned long long time_travel_time, time_travel_shm_offset;
static unsigned int time_travel_shm_id;
static struct { unsigned int running_id; unsigned long long current_time; } *time_travel_shm;
static int irq_enabled = 1, hard_blocked, alarm_pending, updates;
static unsigned long long published;
static void alarm_delivery(void) {
    if (alarm_pending && irq_enabled && !hard_blocked) {
        alarm_pending = 0;
        time_travel_time += 10000000;
    }
}
#define local_irq_save(flags) do { (flags) = irq_enabled; irq_enabled = 0; } while (0)
#define local_irq_restore(flags) do { irq_enabled = (flags); alarm_delivery(); } while (0)
static void block_signals_hard(void) { hard_blocked++; }
static void unblock_signals_hard(void) { assert(hard_blocked); hard_blocked--; alarm_delivery(); }
#define UM_TIMETRAVEL_UPDATE 5
#define panic(...) do { fprintf(stderr, __VA_ARGS__); abort(); } while (0)
static void time_travel_ext_req(int op, unsigned long long snapshot) {
    /* A real ext-cpu alarm may arrive after C evaluates the argument but
     * before ext_req blocks interrupts. Model its next authorized RUN.
     */
    alarm_delivery();
    assert(op == UM_TIMETRAVEL_UPDATE);
    assert(snapshot == time_travel_time);
    published = snapshot;
    updates++;
}
"""
    suffix = r"""int main(void) {
    time_travel_time = 334670000001ULL;
    alarm_pending = 1;
    __time_travel_propagate_time();
    assert(updates == 1 && published == 334670000001ULL);
    assert(time_travel_time == 334680000001ULL);
    assert(!hard_blocked && irq_enabled && !alarm_pending);
    __time_travel_propagate_time();
    assert(updates == 2 && published == time_travel_time);
    __time_travel_propagate_time();
    assert(updates == 2);
    assert(!hard_blocked && irq_enabled);
    puts("UPDATE snapshot, publication and duplicate suppression survive an injected CPU alarm");
}
"""
    with tempfile.TemporaryDirectory(prefix="lw-propagate-atomic-") as temporary:
        root = Path(temporary)
        program = root / "probe.c"
        program.write_text(prefix + function + suffix)
        executable = root / "probe"
        subprocess.run(
            ["cc", "-O2", "-Wall", "-Wextra", str(program), "-o", str(executable)],
            check=True,
        )
        subprocess.run([str(executable)], check=True, cwd=root)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True, type=Path)
    check(parser.parse_args().source)
