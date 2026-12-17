"""One native session for an entire CUA conversation, including user followups."""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from harbor.models.trial.outcome import (
    ClassifiedTrialError,
    EvaluatorFaultError,
    EvidenceFaultError,
)
from harbor_cua.explicit_turn import InterimDelivery, SilentTurn, is_silent_delivery
from harbor_cua.native_final import NativeFinalTextProtocol
from harbor_cua.native_rpc import NativeProtocolError
from harbor_cua.native_user_input import NativeUserInput
from harbor_cua.user_interaction import user_interaction


@dataclass(frozen=True)
class NativeTurnResult:
    session_id: str
    turn_id: str
    message: str | None


async def _record_terminal_result(
    environment, action: str, result: NativeTurnResult, *, session=None
):
    """Fence a terminal native result before any transport cleanup begins."""
    # Close admission synchronously, before the durable commit can yield to
    # the inbox poller. A terminal reply must never start another user turn.
    if session is not None:
        inbox = getattr(session, "inbox", None)
        if inbox is not None:
            inbox.close()
    commit = getattr(environment, "record_agent_termination_with_message", None)
    if callable(commit):
        await commit(action, result.message)
    else:
        # Keep the generic CUA protocol usable with test and non-LifeWorld
        # environments that only expose the original action receipt.
        await environment.record_agent_termination(action)
    if session is not None:
        session._terminal_result_fenced = True


async def _open_lifecycle(session):
    """Run a session-owned opener when the adapter has one.

    Claude's native client and transport are opened by its enclosing agent,
    while the Codex/OpenCode/OpenHands sessions own their connections.
    """

    start = getattr(session, "start", None)
    if callable(start):
        await start()


async def _close_lifecycle(session, *, force=False):
    """Close only connections owned by the adapter session."""

    close = getattr(session, "close", None)
    if callable(close):
        await close(force=force)


async def _wait_for_native_event(session, environment, *, on_activity=None):
    """Fast-forward guest time while waiting for a harness-owned request.

    The controller never submits a continuation. The ``None`` argument asks the
    adapter to consume its native event stream without starting a turn. If the
    harness or one of its background processes delivers a new request, the
    normal native turn loop produces the next result. Cancelling the guest
    ``sleep`` at that point stops time acceleration without changing the event.
    """

    fast_forward = getattr(environment, "fast_forward_idle_world", None)
    if not callable(fast_forward):
        raise TypeError("native input waiting requires a World fast-forward port")
    activity = asyncio.Event()
    try:
        async with asyncio.TaskGroup() as group:
            sleep_task = group.create_task(fast_forward())

            async def stop_fast_forward_on_activity():
                await activity.wait()
                if callable(on_activity):
                    on_activity()
                sleep_task.cancel()

            activity_task = group.create_task(stop_fast_forward_on_activity())
            try:
                return await session.execute_turn(None, on_activity=activity.set)
            finally:
                activity_task.cancel()
                sleep_task.cancel()
    except BaseExceptionGroup as error:
        if len(error.exceptions) == 1:
            raise error.exceptions[0]
        raise


async def _wait_for_native_delivery(
    session,
    environment,
    result: NativeTurnResult,
    *,
    logs_dir: Path,
) -> NativeTurnResult:
    """Keep empty turns idle until real input arrives or the budget expires."""
    while True:
        if result.session_id != session.session_id:
            raise NativeProtocolError("native session changed within an episode")
        if result.message is not None and not isinstance(result.message, str):
            raise NativeProtocolError("native turn returned an invalid final message")
        if isinstance(result.message, str) and not is_silent_delivery(result.message):
            return result
        _record_silent_turn(logs_dir, result)
        result = await _wait_for_native_event(session, environment)


def _record_silent_turn(logs_dir, result):
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        with (logs_dir / "native-empty-turns.jsonl").open("a") as output:
            output.write(
                json.dumps(
                    {
                        "session_id": result.session_id,
                        "turn_id": result.turn_id,
                        "message": result.message,
                        "reason": "empty_final_text",
                        "state": "WAITING_NATIVE_INPUT",
                        "host_observed_at": datetime.now(UTC).isoformat(),
                    }
                )
                + "\n"
            )
    except OSError as error:
        raise EvidenceFaultError(
            "Empty native turn evidence could not be persisted", phase="native_input"
        ) from error


async def run_native_conversation(
    session, environment, instruction: str, *, logs_dir: Path, turn_protocol=None
) -> NativeTurnResult:
    """Transport acceptance and business conversation termination are separate."""
    cancelled = False
    completed = False
    primary_error = None
    quiescence_mode = None
    try:
        if turn_protocol is not NativeFinalTextProtocol:
            # I-17: choose the completion contract before any adapter can see
            # the protocol (adapters fence markers via session.turn_protocol).
            turn_protocol, quiescence_mode = _select_completion(
                turn_protocol, environment
            )
        session.turn_protocol = turn_protocol
        instructions = getattr(turn_protocol, "instructions", None)
        if isinstance(instructions, str):
            session.system_instructions = instructions
        session.native_question_enabled = bool(
            getattr(turn_protocol, "native_question", False)
        )
        if turn_protocol is NativeFinalTextProtocol:
            session.system_instructions = turn_protocol.instructions
            session.final_text_ends_episode = True
        await _open_lifecycle(session)
        notify = getattr(environment, "native_session_started", None)
        if callable(notify):
            await notify(
                session.HARNESS,
                session.session_id,
                resumed=bool(getattr(session, "resume_session_id", None)),
            )
        if turn_protocol is NativeFinalTextProtocol:
            result = await run_final_text_conversation(
                session, environment, instruction, logs_dir=logs_dir
            )
        else:
            completion_request = getattr(turn_protocol, "completion_request", None)
            if isinstance(completion_request, str) and not getattr(
                session, "resume_session_id", None
            ):
                # v3.6 F-9: the completion rule is the user's own request at
                # the end of their first message, not a system instruction.
                from harbor_cua.explicit_turn import with_completion_request

                instruction = with_completion_request(instruction)
            result = await _run_connected_conversation(
                session,
                environment,
                instruction,
                logs_dir=logs_dir,
                turn_protocol=turn_protocol,
                quiescence_mode=quiescence_mode,
            )
        completed = True
        return result
    except asyncio.CancelledError as error:
        cancelled = True
        primary_error = error
        raise
    except Exception as error:
        primary_error = error
        raise
    finally:
        # Cancellation is the controller's decision to stop evaluated work.
        # In particular the world deadline has already fenced user processes;
        # asking that frozen harness to acknowledge shutdown cannot succeed.
        # Freeze/kill through the provider and retain its actual exit/output
        # receipts rather than spending another application shutdown window.
        try:
            shutdown_receipt = getattr(
                environment, "record_native_session_shutdown", None
            )
            terminal = bool(getattr(session, "_terminal_result_fenced", False)) or bool(
                getattr(session, "_quiescence_settled", False)
            )
            if terminal and callable(shutdown_receipt):
                await shutdown_receipt(session.session_id, joined=False)
            if cancelled or (
                turn_protocol is NativeFinalTextProtocol
                and not getattr(environment, "persistent_workspace", False)
            ):
                await _close_lifecycle(session, force=True)
            else:
                await _close_lifecycle(session)
            if terminal and callable(shutdown_receipt):
                await shutdown_receipt(session.session_id, joined=True)
        except Exception as error:
            if primary_error is not None:
                # The native failure owns this attempt. Retain the cleanup
                # failure as secondary evidence instead of replacing its cause.
                primary_error.add_note(
                    f"Native session cleanup also failed: {type(error).__name__}: {error}"
                )
                try:
                    logs_dir.mkdir(parents=True, exist_ok=True)
                    (logs_dir / "native-cleanup-failure.json").write_text(
                        json.dumps(
                            {"type": type(error).__name__, "message": str(error)}
                        )
                    )
                except OSError as evidence_error:
                    primary_error.add_note(
                        f"Cleanup evidence write failed: {evidence_error}"
                    )
            elif isinstance(error, ClassifiedTrialError):
                raise
            elif not completed:
                raise
            # The native result has already passed the completion protocol.
            # Closing its controller-owned transport cannot retroactively be
            # an agent capability failure or suppress infrastructure retries.
            else:
                raise EvaluatorFaultError(
                    f"Native session cleanup failed after completion: {type(error).__name__}: {error}",
                    code="native_session_close_timeout"
                    if isinstance(error, TimeoutError)
                    else "native_session_close_failed",
                    phase="post_agent_environment",
                ) from error


async def run_final_text_conversation(session, environment, instruction, *, logs_dir):
    """The native main-session final reply ends Life execution without an Actor vote."""
    source = callable(getattr(environment, "pending_user_messages", None))
    receipt = callable(getattr(environment, "acknowledge_native_user_message", None))
    if source != receipt:
        raise TypeError("native user input requires source and acceptance ports")
    inbox = (
        NativeUserInput(
            environment=environment,
            session_id=session.session_id,
            submit=session.submit,
            path=logs_dir / "native-user-delivery.jsonl",
            native_message_id_factory=session.message_id,
            final_result_ends_episode=True,
        )
        if source
        else None
    )
    session.inbox = inbox
    session.input_logs_dir = logs_dir
    try:
        async with asyncio.TaskGroup() as group:
            inbox_task = None
            if inbox is not None:
                inbox_task = group.create_task(inbox.run())
            try:
                result = await session.execute_turn(instruction)
                result = await _fence_result_if_terminal(
                    session, environment, result, NativeFinalTextProtocol
                )
                result = await _wait_for_native_delivery(
                    session,
                    environment,
                    result,
                    logs_dir=logs_dir,
                )
                if not getattr(session, "_terminal_result_fenced", False):
                    await _record_terminal_result(
                        environment, "DONE", result, session=session
                    )
                return result
            finally:
                if inbox is not None:
                    inbox.close()
                if inbox_task is not None:
                    inbox_task.cancel()
    except BaseExceptionGroup as error:
        if len(error.exceptions) == 1:
            raise error.exceptions[0]
        raise
    finally:
        session.inbox = None


async def _fence_result_if_terminal(session, environment, result, turn_protocol):
    """Commit a terminal result immediately after a native adapter returns it."""
    if getattr(session, "_terminal_result_fenced", False):
        return result
    if not isinstance(result.message, str) or not result.message.strip():
        return result
    action = None
    if turn_protocol is NativeFinalTextProtocol:
        action = "DONE"
    else:
        terminal_action = getattr(turn_protocol, "terminal_action", None)
        if callable(terminal_action):
            action = terminal_action(result.message)
    if action is not None:
        await _record_terminal_result(environment, action, result, session=session)
    return result


def _select_completion(turn_protocol, environment):
    """Return ``(protocol, quiescence_mode)`` for an explicit-turn protocol.

    ``quiescence_mode`` is ``None`` (historical marker contract only),
    ``"shadow"`` (marker contract, quiescence verdicts recorded) or
    ``"quiescence"`` (no marker convention; settle by session quiescence).
    An environment without the completion port keeps the marker contract.
    """
    from harbor_cua import quiescence as q
    from harbor_cua.explicit_turn import quiescence_protocol

    if turn_protocol is None or not callable(
        getattr(turn_protocol, "terminal_action", None)
    ):
        return turn_protocol, None
    completion = getattr(environment, "session_completion", None)
    mode = completion() if callable(completion) else "marker"
    if mode == "quiescence":
        return quiescence_protocol(turn_protocol), "quiescence"
    if mode != "marker":
        raise ValueError("unknown session completion mode")
    ports = callable(getattr(environment, "quiescence_world", None))
    return turn_protocol, ("shadow" if ports and q.shadow_enabled() else None)


async def _resolve_delivery(environment, resolver, text, quiescence_mode):
    """Simulator reply and its structured outcome for one agent delivery.

    Quiescence mode asks the World for the explicit outcome. Marker and
    shadow modes keep the historical request byte-for-byte; shadow derives
    the outcome conservatively from the reply (an acknowledgement counts as
    ``continue``), so shadow can only under-report quiescence.
    """
    if quiescence_mode == "quiescence":
        return await environment.resolve_user_turn_outcome(text)
    reply = await resolver(text)
    return reply, ("no_reply" if reply is None else "continue")


def _close_admission(session):
    inbox = getattr(session, "inbox", None)
    if inbox is not None:
        inbox.close()
    session._quiescence_settled = True


async def _release_previous_turn(session):
    """Release the evaluated turn's native frames before a long idle wait.

    v3.6 I-22: the wait below consumes native events in a child task, so the
    previous turn's frames (owned by this task) would otherwise stay leased
    for the whole wait and keep the World clock from jumping. The ``[DONE]``
    path releases them implicitly by reading its next event in this task.
    """
    release = getattr(session, "release_turn", None)
    if callable(release):
        await release()


def _adopt_child_turn(session, task):
    adopt = getattr(session, "adopt_turn", None)
    if callable(adopt):
        adopt(task)


async def _await_quiescence_or_event(session, environment, controller, record):
    """Fast-forward until native input arrives or the session is quiescent.

    Returns the next native turn result, or ``None`` after settlement.
    Settlement is fenced against native activity: the watcher re-evaluates
    only on events and settles only if no agent activity has been observed
    since the wait began, with no await between that check and closing input
    admission.
    """
    activity = asyncio.Event()

    def observed():
        activity.set()
        controller.agent_turn_started()

    await _release_previous_turn(session)

    native = asyncio.create_task(
        _wait_for_native_event(session, environment, on_activity=observed)
    )

    async def watch(record):
        while True:
            point = await controller.wait_for_event(record)
            if activity.is_set():
                return None
            record = await controller.evaluate("event:" + point)
            if record["quiescent"] and not activity.is_set():
                _close_admission(session)
                await controller.settle(record)
                return record

    watcher = asyncio.create_task(watch(record))
    try:
        done, _ = await asyncio.wait(
            {native, watcher}, return_when=asyncio.FIRST_COMPLETED
        )
        if watcher in done and watcher.result() is not None:
            native.cancel()
            await asyncio.gather(native, return_exceptions=True)
            return None
        if watcher in done:
            # The watcher yielded to observed activity; the native turn owns it.
            return await native
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        return native.result()
    except BaseException:
        native.cancel()
        watcher.cancel()
        await asyncio.gather(native, watcher, return_exceptions=True)
        raise
    finally:
        # The next turn is processed here; its frames move with it.
        _adopt_child_turn(session, native)


def _turn_had_tool_calls(environment, result):
    """``True``/``False`` from the harness-neutral observation stream, or
    ``None`` when it cannot be established (the ack rule then stays open)."""
    probe = getattr(environment, "agent_turn_activity", None)
    if not callable(probe):
        return None
    calls = probe(result.message or "")["tool_calls"]
    return None if calls is None else calls > 0


async def _run_connected_conversation(
    session,
    environment,
    instruction,
    *,
    logs_dir,
    turn_protocol=None,
    quiescence_mode=None,
):
    session.input_logs_dir = logs_dir
    controller = None
    if quiescence_mode is not None:
        from harbor_cua.quiescence_controller import QuiescenceController

        controller = QuiescenceController(
            environment=environment,
            session=session,
            logs_dir=logs_dir,
            mode=quiescence_mode,
            harness=getattr(session, "HARNESS", None) or "claude-code",
        )
        environment.bind_quiescence_controller(controller)

    source = callable(getattr(environment, "pending_user_messages", None))
    receipt = callable(getattr(environment, "acknowledge_native_user_message", None))
    if source != receipt:
        raise TypeError("native user input requires both source and receipt ports")
    natural = callable(getattr(environment, "user_simulator_enabled", None)) and (
        environment.user_simulator_enabled()
    )
    resolver = getattr(environment, "resolve_user_turn", None)
    if natural and not callable(resolver):
        raise TypeError("natural user turns require a user resolver")
    inbox = (
        NativeUserInput(
            environment=environment,
            session_id=session.session_id,
            submit=session.submit,
            path=logs_dir / "native-user-delivery.jsonl",
            native_message_id_factory=session.message_id,
        )
        if source
        else None
    )
    session.inbox = inbox
    try:
        async with asyncio.TaskGroup() as group:
            inbox_task = None
            if inbox is not None:
                inbox_task = group.create_task(inbox.run())
            try:
                message = instruction
                input_origin = "initial_task"
                turn_index = 0
                consecutive_reminders = 0
                result = None
                while True:
                    turn_index += 1
                    if result is None:
                        session.input_origin = input_origin
                        if controller is not None:
                            controller.agent_turn_started()
                        result = await session.execute_turn(message)
                        result = await _fence_result_if_terminal(
                            session, environment, result, turn_protocol
                        )
                    if turn_protocol is None:
                        result = await _wait_for_native_delivery(
                            session,
                            environment,
                            result,
                            logs_dir=logs_dir,
                        )
                    elif result.session_id != session.session_id:
                        raise NativeProtocolError(
                            "native session changed within an episode"
                        )
                    elif result.message is None:
                        # Explicit protocols classify empty text as a silent turn.
                        result = NativeTurnResult(result.session_id, result.turn_id, "")
                    elif not isinstance(result.message, str):
                        raise NativeProtocolError(
                            "native turn returned an invalid final message"
                        )
                    question = result.message
                    if controller is not None:
                        controller.agent_turn_ended(
                            result, world_ns=environment.quiescence_world_now_ns()
                        )
                    if turn_protocol is not None:
                        action = turn_protocol.terminal_action(result.message)
                        if action is not None:
                            if controller is not None:
                                # Shadow: what quiescence would have decided at
                                # this marker. The simulator was not consulted,
                                # so condition 2 is recorded as unknown.
                                controller.marker_turn(result)
                                await controller.evaluate("marker:" + action)
                            if not getattr(session, "_terminal_result_fenced", False):
                                await _record_terminal_result(
                                    environment, action, result, session=session
                                )
                            return result
                        decision = turn_protocol.decide(
                            result.message, consecutive_reminders=consecutive_reminders
                        )
                        if isinstance(decision, SilentTurn):
                            _record_silent_turn(logs_dir, result)
                            if controller is not None:
                                controller.agent_turn_started()
                            result = await _wait_for_native_event(session, environment)
                            result = await _fence_result_if_terminal(
                                session, environment, result, turn_protocol
                            )
                            continue
                        if isinstance(decision, InterimDelivery):
                            if not callable(resolver):
                                raise TypeError(
                                    "an interim delivery requires a user simulator"
                                )
                            with user_interaction(
                                session.session_id,
                                f"phase-delivery:{result.turn_id}",
                            ):
                                reply, outcome = await _resolve_delivery(
                                    environment,
                                    resolver,
                                    decision.delivery_text,
                                    quiescence_mode,
                                )
                            if reply is not None and (
                                not isinstance(reply, str) or not reply.strip()
                            ):
                                raise RuntimeError(
                                    "user simulator returned an invalid phase reply"
                                )
                            logs_dir.mkdir(parents=True, exist_ok=True)
                            with (logs_dir / "user-turns.jsonl").open("a") as output:
                                output.write(
                                    json.dumps(
                                        {
                                            "session_id": session.session_id,
                                            "turn_id": result.turn_id,
                                            "turn_index": turn_index,
                                            "assistant": result.message,
                                            "user": reply,
                                            **(
                                                {"outcome": outcome}
                                                if controller is not None
                                                else {}
                                            ),
                                        },
                                        ensure_ascii=False,
                                    )
                                    + "\n"
                                )
                            record = None
                            if controller is not None:
                                controller.delivery_judged(
                                    result,
                                    outcome,
                                    had_tool_calls=_turn_had_tool_calls(
                                        environment, result
                                    ),
                                )
                                record = await controller.evaluate("turn_end")
                                if (
                                    quiescence_mode == "quiescence"
                                    and record["quiescent"]
                                ):
                                    _close_admission(session)
                                    await controller.settle(record)
                                    return result
                            if reply is None:
                                if quiescence_mode == "quiescence":
                                    settled = await _await_quiescence_or_event(
                                        session, environment, controller, record
                                    )
                                    if settled is None:
                                        return result
                                    result = settled
                                else:
                                    result = await _wait_for_native_event(
                                        session, environment
                                    )
                            else:
                                result = None
                                message = reply
                                input_origin = "user_turn"
                            continue
                        # v3.6 I-21: a protocol turn is either silent or an
                        # interim delivery; prose questions are deliveries.
                        raise NativeProtocolError(
                            "turn protocol returned an unknown decision"
                        )
                    elif not natural:
                        return result
                    assert callable(resolver)
                    with user_interaction(
                        session.session_id, f"native-turn:{result.turn_id}"
                    ):
                        reply = await resolver(question)
                    if turn_protocol is not None and reply is None:
                        raise RuntimeError(
                            "an explicit user question cannot terminate the episode"
                        )
                    if reply is not None and (
                        not isinstance(reply, str) or not reply.strip()
                    ):
                        raise RuntimeError("user resolver returned an empty reply")
                    logs_dir.mkdir(parents=True, exist_ok=True)
                    with (logs_dir / "user-turns.jsonl").open("a") as output:
                        output.write(
                            json.dumps(
                                {
                                    "session_id": session.session_id,
                                    "turn_id": result.turn_id,
                                    "turn_index": turn_index,
                                    "assistant": result.message,
                                    "user": reply,
                                },
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
                    if reply is None:
                        return result
                    result = None
                    message = reply
                    input_origin = "user_turn"
            finally:
                if inbox is not None:
                    inbox.close()
                if inbox_task is not None:
                    inbox_task.cancel()
    except BaseExceptionGroup as error:
        if len(error.exceptions) == 1:
            raise error.exceptions[0]
        raise
    finally:
        session.inbox = None
        if controller is not None and not getattr(
            session, "_quiescence_settled", False
        ):
            error = sys.exception()
            controller.record_unsettled(
                "agent_marker"
                if getattr(session, "_terminal_result_fenced", False)
                else "cancelled"
                if isinstance(error, asyncio.CancelledError)
                else "failed"
                if error is not None
                else "ended"
            )
