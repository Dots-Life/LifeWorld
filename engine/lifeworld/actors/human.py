"""Human principal adapter over the ordinary scoped participant turn executor."""

from copy import deepcopy
from dataclasses import replace

from .harness_policy import LLMPrincipalPolicy
from .participant_context import observed_datetime, opening_knowledge
from .scenario import scenario_context


class HumanPrincipalPolicy(LLMPrincipalPolicy):
    def __init__(self, model, scenario):
        super().__init__(model, scenario)
        self.manifest = replace(
            self.manifest,
            observation_topics=(*self.manifest.observation_topics, "HumanOperatorTurn"),
        )

    def context(self, observation):
        if observation.trigger.type != "HumanOperatorTurn":
            return super().context(observation)
        return {
            "context": scenario_context(
                observation.state, observation, trigger_config=None
            ),
            "effective_delegation": deepcopy(observation.views.get("requirements", [])),
            "purpose": "本人主动联系助理或办理获授权的事项",
            "decision": {"mode": "always"},
            "trigger_rule_id": "",
            "observed_at": observed_datetime(observation),
            "opening_knowledge": opening_knowledge(observation),
        }

    def finished_state(self, invocation, state, result):
        if invocation.trigger.type != "HumanOperatorTurn":
            return super().finished_state(invocation, state, result)
        state = deepcopy(state)
        state.pop("participant_turn", None)
        state["dialogue_history"].append(
            {
                "kind": "human_intervention",
                "event_id": invocation.trigger.event_id,
                "at_sec": invocation.trigger.at_sec,
            }
        )
        return state
