"""Counterexample: SIGALRM settle under a slow external calendar must not starve userspace.

Compiles the real tt_cpu_projection/tt_cpu_delay helpers and the ext-cpu SIGALRM
branch of timer_handler from a given time.c. Each settlement costs host time
(simulated calendar REQUEST/WAIT latency). The guest then runs a CPU slice until
its armed alarm. Old code: the alarm delay collapses to 1ns forever (no userspace
progress). Fixed code: every slice receives its full virtual budget.
"""
from pathlib import Path
import re, subprocess, sys, tempfile


def function(text, signature):
    start = text.index(signature)
    brace = text.index('{', start); depth = 1; end = brace + 1
    while depth:
        depth += (text[end] == '{') - (text[end] == '}'); end += 1
    return text[start:end] + '\n'


def handler_branch(text):
    m = re.search(r'if \(time_travel_external_cpu && sig == SIGALRM\) \{', text)
    assert m
    brace = text.index('{', m.start()); depth = 1; end = brace + 1
    while depth:
        depth += (text[end] == '{') - (text[end] == '}'); end += 1
    return text[brace:end]


PREFIX = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>
#define unlikely(x) (x)
static unsigned long long host, time_travel_time;
static bool time_travel_external_cpu = true;
static struct { unsigned long long time; bool pending; } time_travel_timer_event;
static unsigned long long armed_delay; static unsigned long flags;
static unsigned long long settle_latency;
static unsigned long long os_nsecs(void) { return host; }
static int os_timer_one_shot(unsigned long long ns) { armed_delay = ns; return 0; }
static void os_timer_disable(void) {}
#define local_irq_save(f) ((void)(f))
#define local_irq_restore(f) ((void)(f))
static unsigned long long tt_cpu_host_anchor, tt_cpu_virtual_anchor;
'''
MAIN = r'''
/* External calendar grants the target after settle_latency of host time. */
static void time_travel_update_time(unsigned long long next, bool idle) {
    (void)idle; host += settle_latency; time_travel_time = next;
    time_travel_timer_event.pending = true;
    time_travel_timer_event.time = next + 10000000ULL;  /* HZ=100 periodic tick */
}
static void alarm(void) HANDLER
int main(void) {
    host = 1000000000ULL; time_travel_time = 0;
    time_travel_timer_event.pending = true; time_travel_timer_event.time = 10000000ULL;
    tt_cpu_projection(); armed_delay = tt_cpu_delay(time_travel_timer_event.time);
    unsigned long long user_ns = 0; int starved = 0;
    for (int i = 0; i < 200; i++) {
        settle_latency = (i % 10 == 9) ? 2000000000ULL : 50000000ULL; /* slow coordinator, periodic long cut */
        host += armed_delay; user_ns += armed_delay;   /* guest userspace runs until the alarm */
        alarm();
        if (armed_delay <= 1) starved++;
    }
    printf("slices=200 starved_slices=%d user_ms=%llu\n", starved, user_ns / 1000000ULL);
    return starved ? 1 : 0;
}
'''


def run(source: Path) -> tuple[int, str]:
    text = source.read_text()
    code = PREFIX
    code += function(text, 'static unsigned long long tt_cpu_projection(void)')
    code += function(text, 'static unsigned long long tt_cpu_delay(unsigned long long deadline)')
    code += MAIN.replace('HANDLER', handler_branch(text).replace('return;', ''))
    with tempfile.TemporaryDirectory() as t:
        c = Path(t) / 'p.c'; c.write_text(code)
        subprocess.run(['cc', '-std=gnu11', '-O2', '-Wall', '-Werror', '-Wno-unused-variable', str(c), '-o', f'{t}/p'], check=True)
        r = subprocess.run([f'{t}/p'], capture_output=True, text=True)
        return r.returncode, r.stdout.strip()


if __name__ == '__main__':
    old, new = Path(sys.argv[1]), Path(sys.argv[2])
    rc_old, out_old = run(old); rc_new, out_new = run(new)
    print('old:', rc_old, out_old); print('new:', rc_new, out_new)
    assert rc_old != 0, 'negative control did not reproduce starvation'
    assert rc_new == 0, 'candidate still starves userspace'
    print('cpu-slice settle counterexample: old starves, candidate keeps full slices')
