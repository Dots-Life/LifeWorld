"""Read-only ``GET /quiescence`` (I-17 condition 3).

Kept outside ``http_api.py`` so the route registration there is one line.
The request holds the World lifecycle gate, materializes the current cut
(``state.sync()`` persists it when needed), and computes the proof from the
durable state captured under that same gate. It never starts Actor inference
or touches the guest.
"""

from __future__ import annotations

import time
from urllib.parse import parse_qs, urlparse


def _deadline_sec(world, query):
    values = query.get("deadline")
    if values is None:
        return None
    if len(values) != 1 or not values[0]:
        raise ValueError("deadline must occur once")
    from lifeworld.core.clock import parse_world_datetime

    return world.clock.sec_of(parse_world_datetime(values[0], label="deadline"))


def serve(handler, state):
    from lifeworld.actors.quiescence import quiescence_response

    started = time.perf_counter_ns()
    try:
        query = parse_qs(urlparse(handler.path).query, keep_blank_values=True)
        with state.coordinator.lifecycle("http:quiescence"):
            state.world.kernel.ensure_healthy()
            state.sync()
            store = state._durable_state
            # The proof must read the live owners' current cut, not an older
            # one: persist any owner or clock change before reading it.
            if store.needs_semantic_save(state.world) or store.needs_clock_save(
                state.world
            ):
                state._save()
            runtime = state.world.actor_runtime
            inflight = ()
            if runtime is not None:
                with runtime._runtime_lock:
                    inflight = tuple(
                        "|".join(key)
                        for key in (
                            *runtime._inflight,
                            *(key for key, _ in runtime._ready),
                        )
                    )
            result = quiescence_response(
                state._durable_state,
                deadline_sec=_deadline_sec(state.world, query),
                inflight_actor_keys=inflight,
            )
        result["engine_cost_ns"] = time.perf_counter_ns() - started
        handler._json(result)
    except ValueError as error:
        handler._json({"error": str(error), "code": "quiescence_invalid"}, 400)
    except Exception as error:
        handler._json({"error": f"{type(error).__name__}: {error}"}, 500)


def serve_wait(handler, state):
    """Block (without the World gate) until a newer durable cut exists.

    ``GET /quiescence/wait?event_offset=N&actor_revision=R&wait_seconds=S``
    returns ``{"changed": bool, "cut": {...}}`` as soon as a saved cut differs
    in either counter, or after ``S`` (<= 25) seconds. Clock-only saves do not
    wake it. This is a controller long-poll on the Engine host; it never
    touches the guest and never settles the World.
    """
    try:
        query = parse_qs(urlparse(handler.path).query, keep_blank_values=True)

        def one(name, *, minimum=-1):
            values = query.get(name)
            if values is None or len(values) != 1:
                raise ValueError(f"{name} must occur once")
            value = int(values[0])
            if value < minimum:
                raise ValueError(f"{name} is out of range")
            return value

        offset = one("event_offset")
        revision = one("actor_revision")
        wait = min(25, max(0, one("wait_seconds", minimum=0)))
        store = state._durable_state

        def current():
            cut = store._state
            return (
                cut["kernel"]["event_offset"],
                (cut["actors"] or {}).get("persistence_revision", -1),
                cut["world_sec"],
            )

        deadline = time.monotonic() + wait
        with store.changed:
            while True:
                event_offset, actor_revision, world_sec = current()
                changed = (event_offset, actor_revision) != (offset, revision)
                remaining = deadline - time.monotonic()
                if changed or remaining <= 0:
                    break
                store.changed.wait(remaining)
        handler._json(
            {
                "changed": changed,
                "cut": {
                    "event_offset": event_offset,
                    "actor_revision": actor_revision,
                    "world_sec": world_sec,
                },
            }
        )
    except ValueError as error:
        handler._json({"error": str(error), "code": "quiescence_invalid"}, 400)
    except Exception as error:
        handler._json({"error": f"{type(error).__name__}: {error}"}, 500)


def route(handler, state):
    if urlparse(handler.path).path.rstrip("/") == "/quiescence/wait":
        return serve_wait(handler, state)
    return serve(handler, state)
