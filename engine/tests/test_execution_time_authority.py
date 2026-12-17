"""Native owner cuts, tree reduction and handoff fencing; no traffic/process scan."""

import unittest

from lifeworld.time_runtime.execution_authority import (
    Activity as A,
    Source as S,
    Owner,
    Wait,
    ExecutionAuthority,
    assess,
)


def timer(identity, deadline):
    return Owner(identity, A.WAITING, (Wait(S.VIRTUAL, deadline_ns=deadline),))


def delegated(identity, *children):
    return Owner(
        identity,
        A.WAITING,
        tuple(Wait(S.CHILD, child=c.identity) for c in children),
        children,
    )


class EligibilityTests(unittest.TestCase):
    def test_child_sleep_does_not_override_runnable_parent(self):
        root = Owner("harness", A.RUNNABLE, children=(timer("poller", 600),))
        result = assess(root, now_ns=0)
        self.assertFalse(result.may_jump)
        self.assertEqual(result.blocked_by, ("harness",))

    def test_waitpid_and_tool_result_chain_can_advance(self):
        root = delegated("harness", delegated("shell", timer("sleep", 600)))
        result = assess(root, now_ns=0)
        self.assertTrue(result.may_jump)
        self.assertEqual(result.deadline_ns, 600)

    def test_mixed_timer_and_real_io_never_authorizes_a_jump(self):
        root = Owner(
            "harness", A.WAITING, (Wait(S.VIRTUAL, deadline_ns=60), Wait(S.EXTERNAL))
        )
        self.assertFalse(assess(root, now_ns=0).may_jump)

    def test_timerfd_and_passive_listeners_can_advance(self):
        root = Owner(
            "event-loop", A.WAITING, (Wait(S.VIRTUAL, deadline_ns=60), Wait(S.PASSIVE))
        )
        self.assertTrue(assess(root, now_ns=0).may_jump)

    def test_worker_thread_or_surviving_grandchild_still_contributes(self):
        for parent in [A.COMPLETE, A.WAITING]:
            root = Owner(
                "root",
                parent,
                (Wait(S.PASSIVE),) if parent is A.WAITING else (),
                (Owner("worker", A.RUNNABLE),),
            )
            self.assertFalse(assess(root, now_ns=0).may_jump)

    def test_unknown_source_or_due_timer_blocks(self):
        self.assertFalse(
            assess(Owner("root", A.WAITING, (Wait(S.UNKNOWN),)), now_ns=0).may_jump
        )
        self.assertFalse(assess(timer("root", 60), now_ns=60).may_jump)

    def test_child_completion_requires_parent_to_observe_return(self):
        root = delegated("root", Owner("child", A.COMPLETE))
        self.assertFalse(assess(root, now_ns=0).may_jump)

    def test_invalid_ownership_or_deadline_fails_closed(self):
        for root in [
            Owner("root", A.WAITING, (Wait(S.CHILD, child="absent"),)),
            Owner("root", A.COMPLETE, children=(timer("same", 1), timer("same", 1))),
            timer("root", 0),
        ]:
            with self.assertRaises(ValueError):
                assess(root, now_ns=1)


class HandoffTests(unittest.TestCase):
    def test_repeated_assessment_tracks_due_time_and_new_external_work(self):
        authority = ExecutionAuthority(timer("root", 600))
        self.assertTrue(authority.inspect()[1].may_jump)
        permit = authority.reserve(revision=0, next_world_ns=600)
        _, revision = authority.finish(permit, committed=True)
        self.assertEqual(authority.inspect()[1].blocked_by, ("native_handoff_pending",))
        authority.publish(timer("root", 600), revision=revision)
        revision, state = authority.inspect()
        self.assertFalse(state.may_jump)  # The same timer is now due.
        due = authority.reserve(revision=revision, next_world_ns=700)
        self.assertEqual(due.at_ns, 600)  # Zero advance may deliver due work.
        _, revision = authority.finish(due, committed=True)
        authority.publish(
            Owner("root", A.WAITING, (Wait(S.VIRTUAL, 900), Wait(S.EXTERNAL))),
            revision=revision,
        )
        revision, state = authority.inspect()
        self.assertFalse(state.may_jump)
        self.assertIsNone(authority.reserve(revision=revision, next_world_ns=900))

    def test_publication_at_reserved_upper_bound_can_finish_at_earlier_world_cut(self):
        authority = ExecutionAuthority(timer("root", 600))
        permit = authority.reserve(revision=0, next_world_ns=600)
        authority.publish(timer("root", 600), revision=0)
        # At the reservation the new timer is due; at current time it is not.
        self.assertTrue(authority.inspect()[1].may_jump)
        _, revision = authority.finish(permit, committed=True, actual_ns=180)
        self.assertFalse(authority.inspect()[1].may_jump)
        authority.publish(timer("root", 600), revision=revision)
        revision, state = authority.inspect()
        self.assertTrue(state.may_jump)
        self.assertEqual(
            authority.reserve(revision=revision, next_world_ns=360).at_ns, 360
        )

    def test_stale_approval_after_new_work_is_rejected(self):
        authority = ExecutionAuthority(timer("root", 600))
        old, _ = authority.inspect()
        authority.publish(Owner("root", A.RUNNABLE), revision=old)
        self.assertIsNone(authority.reserve(revision=old, next_world_ns=180))
        with self.assertRaisesRegex(ValueError, "stale"):
            authority.publish(timer("root", 600), revision=old)

    def test_atomic_parent_child_handoff_has_no_empty_gap(self):
        authority = ExecutionAuthority(Owner("root", A.RUNNABLE))
        authority.publish(delegated("root", Owner("shell", A.RUNNABLE)), revision=0)
        self.assertFalse(authority.inspect()[1].may_jump)
        authority.publish(delegated("root", timer("shell", 600)), revision=1)
        self.assertTrue(authority.inspect()[1].may_jump)

    def test_world_notification_requires_new_native_cut_before_next_jump(self):
        root = delegated("root", timer("sleep", 600))
        authority = ExecutionAuthority(root)
        permit = authority.reserve(revision=0, next_world_ns=180)
        self.assertEqual(permit.at_ns, 180)
        _, revision = authority.finish(permit, committed=True)
        self.assertFalse(authority.inspect()[1].may_jump)
        self.assertIsNone(authority.reserve(revision=revision, next_world_ns=None))
        authority.publish(
            Owner("root", A.RUNNABLE, children=(timer("sleep", 600),)),
            revision=revision,
        )
        revision, state = authority.inspect()
        self.assertFalse(state.may_jump)
        self.assertIsNone(authority.reserve(revision=revision, next_world_ns=None))

    def test_new_work_during_settlement_is_admitted_at_reserved_cut_and_parked(self):
        authority = ExecutionAuthority(timer("root", 600))
        permit = authority.reserve(revision=0, next_world_ns=180)
        at, runnable = authority.publish(Owner("root", A.RUNNABLE), revision=0)
        self.assertEqual((at, runnable), (180, False))
        now, revision = authority.finish(permit, committed=True)
        self.assertEqual(now, 180)
        authority.publish(Owner("root", A.RUNNABLE), revision=revision)
        self.assertFalse(authority.inspect()[1].may_jump)
        with self.assertRaisesRegex(ValueError, "consumed"):
            authority.finish(permit, committed=True)

    def test_idle_without_future_events_does_not_invent_time(self):
        authority = ExecutionAuthority(Owner("root", A.WAITING, (Wait(S.PASSIVE),)))
        self.assertIsNone(authority.reserve(revision=0, next_world_ns=None))

    def test_live_detached_work_cannot_disappear_from_ownership(self):
        authority = ExecutionAuthority(
            delegated("root", timer("native-child-incarnation-1", 600))
        )
        with self.assertRaisesRegex(ValueError, "disappeared"):
            authority.publish(Owner("root", A.WAITING, (Wait(S.PASSIVE),)), revision=0)
        self.assertTrue(authority.inspect()[1].may_jump)

    def test_completed_episode_cannot_advance_world_events(self):
        authority = ExecutionAuthority(Owner("root", A.COMPLETE))
        self.assertIsNone(authority.reserve(revision=0, next_world_ns=180))

    def test_failed_world_commit_cannot_resume_or_reauthorize(self):
        authority = ExecutionAuthority(timer("root", 600))
        permit = authority.reserve(revision=0, next_world_ns=180)
        with self.assertRaisesRegex(RuntimeError, "stays parked"):
            authority.finish(permit, committed=False)
        with self.assertRaisesRegex(RuntimeError, "stopped"):
            authority.inspect()


if __name__ == "__main__":
    unittest.main()
