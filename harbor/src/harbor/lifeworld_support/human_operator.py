"""The capability provider for a human-operated trial.

A manual trial used to skip capability negotiation entirely. That was not a
simplification but a hole: the Run Plan is what binds a trial's model services,
records which product surface was run, and proves the environment can supply
what the Task requires. Skipping it meant an operator could spend an hour on a
flagship task whose judge model was never resolved, and discover it only when
scoring failed.

So the operator becomes a provider like any other. Not an agent -- there is no
model, no trajectory to sync, no automated final message -- but a role that can
truthfully answer what it does provide: a human at a desktop who reads the
instruction, operates the products, talks to the persona, and writes a closing
report by hand.
"""

from __future__ import annotations

from harbor.environments.lifeworld.runtime_capabilities import (
    APP_GUI,
    APP_MCP,
    COMPUTER_CUA,
    COMPUTER_SHELL,
    EXPLICIT_FINAL_MESSAGE,
    INTERFACES,
    NATIVE_USER_INPUT,
    ORDINARY_SLEEP,
    SHARED_MODEL_SERVICE,
    SYNC_ASK_USER,
)


class HumanOperatorProvider:
    """Capabilities supplied through the shared desktop and guest terminal.

    CLI product tools use the same guest-side bridge as an agent. The selected
    Task limits its visible products; the console does not grant extra App APIs.
    Controller-owned model services and capability negotiation remain required.
    """

    # `mixed` is a derived Task summary, never a third certified interface.
    _CERTIFIED_INTERFACES = frozenset({"gui", "cli"})

    _CAPABILITIES = frozenset(
        {
            # The operator's hands on the same desktop action space an agent uses.
            COMPUTER_CUA,
            # The operator console exposes the guest shell as the agent has it.
            COMPUTER_SHELL,
            # `sleep` in that shell is the world's only fast-forward, for a
            # person exactly as for an agent.
            ORDINARY_SLEEP,
            # Product pages and CLI tools share the Task-selected App boundary.
            APP_GUI,
            APP_MCP,
            SYNC_ASK_USER,
            # The native console accepts user messages and keeps a receipt.
            # Acceptance does not claim that the operator has read the message.
            NATIVE_USER_INPUT,
            # The run still has exactly one declared model service -- the judge
            # and the World's own actors need it -- and an operator brings no
            # second one, which is what this capability exists to guarantee. The
            # credentials are resolved by the controller and never reach the
            # person at the controls.
            SHARED_MODEL_SERVICE,
            EXPLICIT_FINAL_MESSAGE,
        }
    )

    def __init__(self) -> None:
        self._bound: frozenset[str] = frozenset()
        self._capabilities_bound = False

    @classmethod
    def import_path(cls) -> str:
        return f"{cls.__module__}:{cls.__name__}"

    def runtime_capabilities(self) -> frozenset[str]:
        return self._CAPABILITIES

    def supported_interfaces(self) -> frozenset[str]:
        return self._CERTIFIED_INTERFACES

    def model_service_config(self) -> dict[str, str] | None:
        """No agent model: a person is the one taking the actions.

        The evaluator-side model service a manual trial still needs -- the judge
        and the World's own actors -- is resolved separately and never reaches
        the operator.
        """
        return None

    def bind_runtime_capabilities(self, capabilities: frozenset[str]) -> None:
        if self._capabilities_bound:
            raise RuntimeError("operator runtime capabilities were already bound")
        self._bound = capabilities
        self._capabilities_bound = True

    def runtime_capability_is_bound(self, capability: str) -> bool:
        return capability in self._bound


def human_operator_certified_interfaces() -> tuple[str, ...]:
    """The surfaces an operator may run, in the World's canonical order."""

    certified = HumanOperatorProvider._CERTIFIED_INTERFACES
    return tuple(row for row in INTERFACES if row in certified)
