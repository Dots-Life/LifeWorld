"""Host observations of Codex errors; never changes its requests or retries."""

from copy import deepcopy
import time


class CodexFailureObserver:
    def __init__(self, model):
        self.model = model
        self.turns = {}
        self.terminal_events = {}
        self.last_unmatched_error_at = None

    def observe(self, event):
        observed_at = time.time()
        params = event.get("params") or {}
        thread = params.get("threadId")
        turn = params.get("turnId") or (params.get("turn") or {}).get("id")
        key = thread, turn
        if event.get("method") == "turn/started" and thread and turn:
            ambiguous = bool(self.turns)
            for current in self.turns.values():
                current["ambiguous"] = True
            self.turns[key] = {
                "harness": "codex",
                "thread_id": thread,
                "turn_id": turn,
                "model": self.model,
                "started_at": observed_at,
                "errors": [],
                "ambiguous": ambiguous,
            }
        elif event.get("method") == "error":
            current = self.turns.get(key)
            if current is None:
                self.last_unmatched_error_at = observed_at
                for current in self.turns.values():
                    current["ambiguous"] = True
                return
            if current["errors"] and current["errors"][-1]["will_retry"] is False:
                current["ambiguous"] = True
            current["errors"].append(
                {
                    "observed_at": observed_at,
                    "will_retry": params.get("willRetry"),
                    "error": deepcopy(params.get("error")),
                }
            )
            if params.get("willRetry") is False:
                self.terminal_events[id(event)] = current
        elif event.get("method") == "turn/completed":
            current = self.turns.get(key)
            if current is not None:
                status = (params.get("turn") or {}).get("status")
                self.turns.pop(key)
                if status == "failed":
                    for identity, owner in self.terminal_events.items():
                        if owner is current:
                            self.terminal_events[identity] = deepcopy(current)
                else:
                    self.terminal_events = {
                        identity: owner
                        for identity, owner in self.terminal_events.items()
                        if owner is not current
                    }

    def failure(self, event, *, observation_closed=False):
        current = self.terminal_events.get(id(event))
        if current is None:
            return None
        value = deepcopy(current)
        value["observation_closed"] = observation_closed
        if (
            self.last_unmatched_error_at is not None
            and self.last_unmatched_error_at >= value["started_at"]
        ):
            value["ambiguous"] = True
        return value
