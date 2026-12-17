"""Exercise the actual kernel diagnostic policy beyond a full wall-clock day.

No simulated World time is substituted: the host-time policy is compiled with
an explicit deterministic clock. Real kernel probes complement these checks.
"""

import argparse
from pathlib import Path
import subprocess
import tempfile


def function(source: str, name: str) -> str:
    position = 0
    while True:
        found = source.index(name + "(", position)
        brace = source.index("{", found)
        if ";" not in source[found:brace]:
            break
        position = found + len(name)
    start = source.rfind("\n", 0, found) + 1
    depth = 1
    end = brace + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]


def check(root: Path):
    policy = (root / "arch/um/kernel/ttdiag_policy.h").read_text()
    source = (root / "arch/um/kernel/time.c").read_text()
    header = (root / "include/linux/um_time_source.h").read_text()
    assert "TTDIAG_MAX_RECORDS" not in source
    assert "logging_stopped=1" not in source
    assert "task->tt_diag_observed_at = now;" in function(source, "ttdiag_transition")
    assert "ttdiag_offer(selected, &count" in function(source, "ttdiag_snapshot")
    assert "owners_total=" in function(source, "ttdiag_snapshot")
    assert "owners_omitted=" in function(source, "ttdiag_snapshot")
    assert "now, ub || eb" in function(source, "ttdiag_snapshot")
    for name in ("uml_tt_block", "uml_tt_wake", "ttdiag_snapshot"):
        assert "UML_TT_UNKNOWN | UML_TT_EXTERNAL" in function(source, name)
    assert "symbols_truncated=" in function(source, "ttdiag_stack")
    assert "addresses=%s" in function(source, "ttdiag_stack")
    code = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
typedef unsigned long long u64;
#define UML_TT_UNKNOWN 1U
#define UML_TT_EXTERNAL 2U
#define TASK_COMM_LEN 16
#define READ_ONCE(x) (x)
static unsigned long fake_irqs = 1;
#define local_irq_save(flags) do { (flags) = fake_irqs; fake_irqs = 0; } while (0)
#define local_irq_restore(flags) do { fake_irqs = (flags); } while (0)
struct sigbits { unsigned long sig[1]; };
struct signal_state { struct { struct sigbits signal; } shared_pending; };
struct task_struct {
 unsigned int tt_wait_source, tt_blocked_source;
 u64 tt_diag_blocked_since, tt_diag_observed_at;
 unsigned int tt_diag_signal_wait;
 unsigned long tt_diag_signal_mask;
 unsigned int tt_diag_lock_kind, tt_diag_lock_device;
 u64 tt_diag_lock_inode;
 unsigned long tt_diag_lock_blocker;
 int pid, tgid;
 u64 start_time;
 char comm[16];
 struct { struct sigbits signal; } pending;
 struct signal_state *signal;
 struct sigbits blocked;
};
struct inode { struct { unsigned int s_dev; } *i_sb; unsigned long i_ino; };
struct file_lock {
 struct { void *flc_blocker; int flc_pid; unsigned int flc_flags, flc_type; } c;
 long long fl_start, fl_end;
};
static struct task_struct task;
static struct task_struct *current = &task;
static struct task_struct *diagnostic_tasks[3];
static unsigned int diagnostic_count, held_count, captured_owners;
static int tt_unknown_waiters, tt_external_waiters;
#define atomic_read(value) (*(value))
#define rcu_read_lock() ((void)0)
#define rcu_read_unlock() ((void)0)
#define for_each_process_thread(group,task) \
 for(unsigned int fixture_i=0; fixture_i<diagnostic_count && \
     ((group=task=diagnostic_tasks[fixture_i])!=NULL) && group; fixture_i++)
static bool ttdiag_enabled = true;
static u64 fake_ns, ttdiag_write_failures, ttdiag_lost_bytes, ttdiag_reentrant;
static unsigned int summaries;
static u64 os_nsecs(void) { return fake_ns; }
static void ttdiag_emit(const char *format, ...) {
 assert(!fake_irqs);
 if (!strncmp(format, "event=window ", 13)) summaries++;
 if (!strncmp(format, "event=snapshot_end ", 19)) {
  va_list args; va_start(args,format); captured_owners=va_arg(args,unsigned int);
  va_end(args);
 }
}
static void ttdiag_task(const char *event, struct task_struct *value,
                       unsigned int source, int ub, int eb) {
 (void)event; (void)ub; (void)eb;
 assert(value && (source & (UML_TT_UNKNOWN|UML_TT_EXTERNAL))); held_count++;
}
static void ttdiag_stack(const char *reason, struct task_struct *value) {
 (void)reason; assert(value);
}
"""
    code += policy.replace("#include <linux/types.h>", "")
    code += "\nstatic struct ttdiag_policy ttdiag_policy;\n"
    for name in (
        "ttdiag_window",
        "ttdiag_comm",
        "uml_tt_diag_signal",
        "uml_tt_diag_lock",
        "uml_tt_diag_lock_end",
    ):
        code += function(source, name) + "\n"
    code += function(header, "uml_tt_fork") + "\n"
    code += function(source, "ttdiag_snapshot") + "\n"
    code += r"""
int main(void) {
 struct ttdiag_policy active = {0}, quiet = {0};
 unsigned int second, i, k, active_count=0, quiet_count=0, renewals=0;
 for (second=0; second<=25*3600; second++) {
  fake_ns = 1 + (u64)second*1000000000ULL;
  ttdiag_window(fake_ns);
  if (second%60==0) {
   renewals++;
   for (k=0; k<TTDIAG_BUDGETS; k++) assert(ttdiag_take(&ttdiag_policy,k));
  }
  for (k=0; k<TTDIAG_BUDGETS; k++)
   for (i=0; i<100; i++) (void)ttdiag_take(&ttdiag_policy,k);
  for (k=0; k<TTDIAG_BUDGETS; k++) assert(ttdiag_policy.suppressed[k]);
  active_count += ttdiag_snapshot_due(&active,fake_ns,1);
  quiet_count += ttdiag_snapshot_due(&quiet,fake_ns,0);
 }
 assert(renewals==1501 && summaries==1500);
 assert(active_count==9001 && quiet_count==1501);
 assert(ttdiag_policy.emitted[TTDIAG_TRANSITION]==TTDIAG_TRANSITIONS);
 assert(ttdiag_policy.emitted[TTDIAG_DETAIL]==TTDIAG_DETAILS);
 assert(ttdiag_policy.emitted[TTDIAG_BLOCK_STACK]==TTDIAG_BLOCK_STACKS);
 /* Recovery snapshot happens within active cadence; no lifetime shutdown. */
 assert(!ttdiag_snapshot_due(&active,fake_ns+TTDIAG_ACTIVE_NS-1,0));
 assert(ttdiag_snapshot_due(&active,fake_ns+TTDIAG_ACTIVE_NS,0));
 assert(!ttdiag_snapshot_due(&active,fake_ns+TTDIAG_ACTIVE_NS+1,0));
 char safe_name[TASK_COMM_LEN];
 assert(!strcmp(ttdiag_comm(safe_name,"bad\n\"name\\"),"bad??name?"));
 /* The actual saved-context hooks work even with detail budget exhausted. */
 struct signal_state signals = {0}; task.signal=&signals;
 uml_tt_diag_signal("signal_wait_enter",&task,0,0x200,100000000000LL);
 assert(task.tt_diag_signal_wait==3 && task.tt_diag_signal_mask==0x200);
 struct task_struct child=task; uml_tt_fork(&child);
 assert(child.tt_diag_signal_wait==0 && child.tt_diag_signal_mask==0);
 assert(child.tt_diag_blocked_since==0 && child.tt_diag_observed_at==0);
 assert(child.tt_wait_source==UML_TT_UNKNOWN && child.tt_blocked_source==0);
 uml_tt_diag_signal("signal_wait_exit",&task,10,0x200,10);
 assert(!task.tt_diag_signal_wait && !task.tt_diag_signal_mask);
 uml_tt_diag_signal("pause_enter",&task,0,0x100,0);
 assert(task.tt_diag_signal_wait==1 && task.tt_diag_signal_mask==0x100);
 uml_tt_diag_signal("pause_exit",&task,0,0x100,-1);
 assert(!task.tt_diag_signal_wait && !task.tt_diag_signal_mask);
 uml_tt_diag_signal("sigsuspend_enter",&task,0,0x400,0);
 assert(task.tt_diag_signal_wait==2 && task.tt_diag_signal_mask==0x400);
 uml_tt_diag_signal("sigsuspend_exit",&task,0,0x400,-1);
 assert(!task.tt_diag_signal_wait && !task.tt_diag_signal_mask);
 struct inode inode = {.i_ino=1234567};
 typeof(*inode.i_sb) sb = {.s_dev=55}; inode.i_sb=&sb;
 struct file_lock lock = {.c.flc_blocker=(void *)0x1234};
 uml_tt_diag_lock("flock_wait",&inode,&lock);
 assert(task.tt_diag_lock_kind==1 && task.tt_diag_lock_inode==1234567);
 assert(task.tt_diag_lock_device==55 && task.tt_diag_lock_blocker==0x1234);
 child=task; uml_tt_fork(&child);
 assert(!child.tt_diag_lock_kind && !child.tt_diag_lock_inode);
 assert(!child.tt_diag_lock_device && !child.tt_diag_lock_blocker);
 uml_tt_diag_lock_end();
 assert(!task.tt_diag_lock_kind && !task.tt_diag_lock_inode);
 assert(!task.tt_diag_lock_device && !task.tt_diag_lock_blocker);
 /* 64 persistent owners, 32 newly blocked owners at every snapshot. Actual
  * selection must cover every persistent owner repeatedly, regardless of
  * reverse traversal order and fresh churn. */
 struct task_struct persistent[64]={0}, churn[32]={0};
 unsigned int observations[64]={0}; u64 last[64]={0};
 for(i=0;i<64;i++) persistent[i].tt_diag_observed_at=1;
 for(second=10;second<=25*3600;second+=10) {
  struct ttdiag_candidate selected[TTDIAG_OWNERS]; unsigned int count=0;
  fake_ns=1+(u64)second*1000000000ULL;
  for(i=0;i<32;i++) {
   churn[i].tt_diag_observed_at=fake_ns;
   ttdiag_offer(selected,&count,(struct ttdiag_candidate){fake_ns,1000+i,&churn[i]});
  }
  for(i=64;i-->0;) ttdiag_offer(selected,&count,(struct ttdiag_candidate){
    persistent[i].tt_diag_observed_at,100+i,&persistent[i]});
  assert(count==TTDIAG_OWNERS);
  for(i=0;i<count;i++) {
   unsigned int id=selected[i].pid-100; assert(id<64);
   persistent[id].tt_diag_observed_at=fake_ns;
   if(last[id]) assert(fake_ns-last[id]<=80*1000000000ULL);
   last[id]=fake_ns; observations[id]++;
  }
 }
 for(i=0;i<64;i++) assert(observations[i]>=1125);
 /* EXTERNAL-only waits are blockers too. They must appear with an owner and
  * use the active snapshot cadence; controlled waits stay absent. */
 struct task_struct external={.pid=900,.tt_blocked_source=UML_TT_EXTERNAL};
 struct task_struct unknown={.pid=901,.tt_blocked_source=UML_TT_UNKNOWN};
 struct task_struct controlled={.pid=902,.tt_blocked_source=0};
 diagnostic_tasks[0]=&external; diagnostic_tasks[1]=&unknown;
 diagnostic_tasks[2]=&controlled; diagnostic_count=3;
 memset(&ttdiag_policy,0,sizeof(ttdiag_policy));
 tt_external_waiters=tt_unknown_waiters=1;
 ttdiag_snapshot(); assert(captured_owners==2 && held_count==2);
 unknown.tt_blocked_source=0; tt_unknown_waiters=0;
 fake_ns+=TTDIAG_ACTIVE_NS; held_count=0;
 ttdiag_snapshot(); assert(captured_owners==1 && held_count==1);
 assert(external.tt_diag_observed_at==fake_ns);
 external.tt_blocked_source=0; tt_external_waiters=0;
 fake_ns+=TTDIAG_QUIET_NS; held_count=0;
 ttdiag_snapshot(); assert(captured_owners==0 && held_count==0);
 u64 day_records=(86400/60+1)*(TTDIAG_TRANSITIONS+TTDIAG_DETAILS+TTDIAG_BLOCK_STACKS+1ULL)
                 +(86400/10+1)*(2+TTDIAG_OWNERS*2ULL)+1;
 printf("25h renewal, UNKNOWN/EXTERNAL snapshots, saved signal/lock context, fork reset, 64-owner fairness under churn passed; max_24h_bytes=%llu\n",day_records*TTDIAG_RECORD_BYTES);
 return 0;
}
"""
    with tempfile.TemporaryDirectory(prefix="lw-wait-diagnostics-") as directory:
        path = Path(directory)
        (path / "check.c").write_text(code)
        subprocess.run(
            [
                "cc",
                "-std=gnu11",
                "-O2",
                "-Wall",
                "-Wextra",
                "-Werror",
                str(path / "check.c"),
                "-o",
                str(path / "check"),
            ],
            check=True,
        )
        subprocess.run([str(path / "check")], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    check(parser.parse_args().root)
