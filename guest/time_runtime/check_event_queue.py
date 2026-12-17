"""Compile actual UML queue functions and interrupt every list mutation boundary.

The fixture preserves pending/list operations and deadline publication from the
patched kernel. It substitutes the external controller and IRQ boundary, drives
real SIGIO at deterministic stores, and rejects callbacks/RUN waits under the
queue hard block. This is a source regression; a real UBD guest stress is separate.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import resource
import subprocess
import tempfile


def function(text: str, name: str) -> str:
    match = re.search(r"(?m)^[^\n{};=]*\b" + name + r"\([^;{}]*?\)\n\{", text)
    if not match:
        raise ValueError("missing queue function: " + name)
    start = text.index("{", match.start())
    end, depth = start + 1, 1
    while depth:
        depth += (text[end] == "{") - (text[end] == "}")
        end += 1
    return text[match.start():end] + "\n"


PREFIX = r'''
#define _GNU_SOURCE
#include <assert.h>
#include <limits.h>
#include <signal.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>
struct list_head { struct list_head *next, *prev; };
struct time_travel_event {
    unsigned long long time;
    void (*fn)(struct time_travel_event *);
    struct list_head list;
    bool pending, onstack;
};
#define LIST_HEAD(name) struct list_head name = { &name, &name }
#define container_of(ptr, type, member) ((type *)((char *)(ptr) - offsetof(type, member)))
#define list_entry(ptr, type, member) container_of(ptr, type, member)
#define list_first_entry_or_null(head, type, member) \
    ((head)->next == (head) ? NULL : list_entry((head)->next, type, member))
#define list_for_each_entry(pos, head, member) \
    for (pos = list_entry((head)->next, __typeof__(*pos), member); \
         &pos->member != (head); \
         pos = list_entry(pos->member.next, __typeof__(*pos), member))
#define list_empty(head) ((head)->next == (head))
#define WARN_ON(value) (value)
#define BUG_ON(value) assert(!(value))
#define likely(value) (value)
#define S64_MAX LLONG_MAX
#define panic(...) abort()
#define irq_enter() do {} while (0)
#define irq_exit() do {} while (0)
#define atomic_read(value) (*(value))
static volatile sig_atomic_t hard, signals_enabled, irq_waiting;
static int inject_at = -1, mutation, irq_calls, calls, requests, waits;
static int irq_during_wait;
static unsigned long long requested, sync_expiry = S64_MAX;
static void irq_handler(int signal);
static void mutation_boundary(void) {
    assert(hard > 0); /* Every list write must be serialized against SIGIO. */
    if (mutation++ == inject_at) {
        inject_at = -1;
        assert(!raise(SIGIO));
    }
}
static void list_add_tail(struct list_head *new, struct list_head *head) {
    struct list_head *prev = head->prev, *next = head;
    mutation_boundary(); next->prev = new;
    mutation_boundary(); new->next = next;
    mutation_boundary(); new->prev = prev;
    mutation_boundary(); prev->next = new;
}
static void list_del_init(struct list_head *entry) {
    struct list_head *prev = entry->prev, *next = entry->next;
    mutation_boundary(); next->prev = prev;
    mutation_boundary(); prev->next = next;
    mutation_boundary(); entry->next = entry;
    mutation_boundary(); entry->prev = entry;
}
static void block_signals_hard(void) { hard++; }
static void unblock_signals_hard(void) {
    assert(hard > 0);
    if (--hard) return;
    while (irq_waiting) { irq_waiting = 0; irq_handler(SIGIO); }
}
void deliver_time_travel_irqs(void);
#define local_irq_save(flags) do { (flags) = signals_enabled; signals_enabled = 0; } while (0)
#define local_irq_restore(flags) do { signals_enabled = (flags); \
    if (signals_enabled) deliver_time_travel_irqs(); } while (0)
#define irqs_disabled() (!signals_enabled)
static int time_travel_mode = 1, time_travel_ext_waiting = 1;
static bool time_travel_external_cpu = true, time_travel_ext_prev_request_valid;
static unsigned long long time_travel_time = 10, time_travel_next_event;
/* World-deadline terminal cut sequence; never advanced by queue probes. */
static unsigned long long time_travel_terminal_sequence;
static unsigned long long time_travel_ext_prev_request, time_travel_shm_offset;
static unsigned long long *time_travel_ext_free_until;
static int tt_external_waiters, tt_unknown_waiters;
enum { TT_MODE_EXTERNAL = 1, UM_TIMETRAVEL_REQUEST = 2,
       UM_TIMETRAVEL_SHM_FLAGS_REQ_RUN = 1,
       UM_TIMETRAVEL_SCHEDSHM_FLAGS_REQ_RUN = 1,
       UM_TIMETRAVEL_SCHEDSHM_CAP_TIME_SHARE = 1 };
union um_timetravel_schedshm_client { struct { unsigned flags, capa; unsigned long long req_time; }; };
struct shm { int running_id; union um_timetravel_schedshm_client clients[1]; unsigned long long free_until; };
static struct shm *time_travel_shm;
static union um_timetravel_schedshm_client *time_travel_shm_client;
static LIST_HEAD(time_travel_events);
static LIST_HEAD(time_travel_irqs);
static struct time_travel_event time_travel_timer_event, ubd;
static struct time_travel_event *time_travel_first_event(void);
static void __time_travel_add_event(struct time_travel_event *, unsigned long long);
static void time_travel_ext_req(int op, unsigned long long time) {
    assert(op == UM_TIMETRAVEL_REQUEST);
    /* The publication helper owns its ordinary RPC guard; no queue lock
     * may remain around it, or the depth here would be at least two. */
    assert(hard == 1);
    requested = time; requests++;
}
static unsigned long long uml_tt_next_sync_expiry(void) { return sync_expiry; }
static void callback(struct time_travel_event *event) {
    (void)event; assert(!hard); calls++;
}
static void irq_handler(int signal) {
    (void)signal;
    if (hard) { irq_waiting = 1; return; }
    irq_calls++;
    if (!ubd.pending) __time_travel_add_event(&ubd, time_travel_time);
}
'''

WAIT = r'''
static void __time_travel_update_time(unsigned long long time, bool idle) {
    (void)idle; assert(!hard); waits++;
    if (irq_during_wait) { irq_during_wait = 0; assert(!raise(SIGIO)); }
    time_travel_ext_update_request(time, false);
    time_travel_time = time;
}
'''

MAIN = r'''
static void reset(void) {
    assert(!hard && !irq_waiting);
    time_travel_events.next = time_travel_events.prev = &time_travel_events;
    time_travel_irqs.next = time_travel_irqs.prev = &time_travel_irqs;
    time_travel_timer_event = (struct time_travel_event){ .fn = callback };
    ubd = (struct time_travel_event){ .fn = callback };
    time_travel_time = 10; time_travel_next_event = 0;
    requested = 0; requests = calls = waits = irq_calls = 0;
    time_travel_ext_prev_request_valid = false;
    signals_enabled = 0; inject_at = -1; mutation = 0;
    sync_expiry = S64_MAX; tt_external_waiters = tt_unknown_waiters = 0;
}
static unsigned count(struct list_head *head, struct time_travel_event *target) {
    struct list_head *p = head->next, *prev = head;
    unsigned length = 0, matches = 0;
    while (p != head) {
        assert(++length < 16); assert(p->prev == prev);
        if (p == &target->list) matches++;
        prev = p; p = p->next;
    }
    assert(head->prev == prev);
    return matches;
}
static void invariant(struct time_travel_event *event) {
    unsigned n = count(&time_travel_events, event) + count(&time_travel_irqs, event);
    assert(n == (unsigned)event->pending);
}
int main(void) {
    struct sigaction action = { .sa_handler = irq_handler };
    sigemptyset(&action.sa_mask); assert(!sigaction(SIGIO, &action, NULL));
    alarm(20);
    /* Every insertion pointer store: nested disk completion remains reachable
     * and its earlier request survives the outer publication. */
    for (int i = 0; i < 4; i++) {
        reset(); inject_at = i;
        __time_travel_add_event(&time_travel_timer_event, 100);
        invariant(&ubd); invariant(&time_travel_timer_event);
        assert(ubd.pending && requested == 10 && irq_calls == 1);
        __time_travel_add_event(&ubd, 200);
        assert(count(&time_travel_events, &ubd) == 1 && ubd.time == 10);
    }
    /* Every deletion store: a new IRQ may re-enqueue only after the complete
     * pending/list removal, never observe an intermediate list state. */
    for (int i = 0; i < 4; i++) {
        reset(); __time_travel_add_event(&ubd, 10);
        mutation = 0; inject_at = i;
        assert(time_travel_del_event(&ubd));
        invariant(&ubd); assert(ubd.pending && irq_calls == 1);
    }
    /* All eight stores of remove+defer: pending never drops during transfer,
     * so a coalesced SIGIO cannot mount the same node on two lists. */
    for (int i = 0; i < 8; i++) {
        reset(); __time_travel_add_event(&ubd, 10);
        mutation = 0; inject_at = i;
        time_travel_expire_due_events();
        invariant(&ubd);
        assert(!count(&time_travel_events, &ubd));
        assert(count(&time_travel_irqs, &ubd) == 1 && !calls);
        signals_enabled = 1; deliver_time_travel_irqs();
        invariant(&ubd); assert(!ubd.pending && calls == 1);
    }
    /* An IRQ during a ready-IRQ pop is queued separately and cannot corrupt
     * either list. Both callbacks run with the hard guard released. */
    for (int i = 0; i < 4; i++) {
        reset(); __time_travel_add_event(&ubd, 10);
        time_travel_expire_due_events(); mutation = 0; inject_at = i;
        deliver_time_travel_irqs(); invariant(&ubd);
        assert(calls == 1 && count(&time_travel_events, &ubd) == 1);
        time_travel_expire_due_events(); deliver_time_travel_irqs();
        invariant(&ubd); assert(calls == 2 && !ubd.pending);
    }
    /* On-stack markers preserve reverse order at an equal timestamp. */
    reset();
    struct time_travel_event outer = { .onstack = true }, inner = { .onstack = true };
    __time_travel_add_event(&outer, 20); __time_travel_add_event(&inner, 20);
    assert(time_travel_first_event() == &inner);
    assert(time_travel_del_event(&inner) && time_travel_del_event(&outer));
    /* A synchronous jump must pass ordinary periodic/poll timer events.
     * Head reselection is for queue publication, NOT the jump grant. */
    reset(); __time_travel_add_event(&time_travel_timer_event, 20);
    sync_expiry = 1000; time_travel_update_time(S64_MAX, true);
    assert(time_travel_time == 1000 && requested == 1000 && calls == 1 && waits == 1);
    invariant(&time_travel_timer_event);
    /* The existing unknown gate still forces event-by-event progression. */
    reset(); __time_travel_add_event(&time_travel_timer_event, 20);
    sync_expiry = 1000; tt_unknown_waiters = 1;
    time_travel_update_time(S64_MAX, true);
    assert(time_travel_time == 20 && calls == 1 && waits == 1);
    /* The RUN wait allows ingress; newly inserted current-cut events remain
     * reachable while the outer loop reselects its head. */
    reset(); __time_travel_add_event(&time_travel_timer_event, 20);
    irq_during_wait = 1; time_travel_update_time(50, false);
    invariant(&ubd); invariant(&time_travel_timer_event);
    assert(time_travel_time == 50 && irq_calls == 1);
    deliver_time_travel_irqs(); assert(calls == 2);
    puts("24 deterministic actual-SIGIO queue cases passed; callbacks/RUN unlocked; jump and unknown gates preserved");
    return 0;
}
'''


def check(source: Path):
    text = source.read_text()
    names = [
        "time_travel_ext_update_request", "time_travel_first_event",
        "time_travel_events_lock", "time_travel_events_unlock",
        "time_travel_clamp_overdue", "__time_travel_add_event",
        "deliver_time_travel_irqs", "time_travel_take_event",
        "time_travel_deliver_event", "time_travel_del_event",
        "time_travel_expire_due_events",
    ]
    code = PREFIX + "\n".join(function(text, name) for name in names)
    code += WAIT + function(text, "time_travel_update_time") + MAIN
    with tempfile.TemporaryDirectory(prefix="lw-event-queue-") as temporary:
        folder = Path(temporary)
        source_file, binary = folder / "probe.c", folder / "probe"
        source_file.write_text(code)
        subprocess.run(["cc", "-std=gnu11", "-O2", "-Wall", "-Wextra", "-Werror",
                        str(source_file), "-o", str(binary)], check=True)
        subprocess.run([str(binary)], check=True, timeout=25)
        # Negative control: retain the real queue algorithm, but emulate the
        # old logical-IRQ-only lock. The first interrupt must now violate the
        # reachability invariant; do not count a missing-guard assertion as
        # evidence of the actual list corruption.
        negative = code.replace(
            function(text, "time_travel_events_lock"),
            "static unsigned long time_travel_events_lock(void) {\n"
            " unsigned long flags; local_irq_save(flags); return flags;\n}\n",
        ).replace(
            function(text, "time_travel_events_unlock"),
            "static void time_travel_events_unlock(unsigned long flags) {\n"
            " local_irq_restore(flags);\n}\n",
        ).replace(
            "assert(hard > 0); /* Every list write must be serialized against SIGIO. */",
            "/* Negative control deliberately allows nested SIGIO here. */",
        )
        source_file.write_text(negative)
        subprocess.run(["cc", "-std=gnu11", "-O2", "-Wall", "-Wextra", "-Werror",
                        str(source_file), "-o", str(binary)], check=True)
        result = subprocess.run(
            [str(binary)], capture_output=True, text=True, timeout=25,
            preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_CORE, (0, 0)),
        )
        if result.returncode != -6 or "invariant" not in result.stderr:
            raise AssertionError("logical-IRQ-only negative control did not expose list corruption")
        print("negative control reproduced the pending/reachability violation")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    check(parser.parse_args().source)
