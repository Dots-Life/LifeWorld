"""The per-interface part of preparing a LifeWorld guest computer.

Almost everything about a LifeWorld trial is the same whichever product surface
it runs: one Engine Pod holds the world, one persona owns the files, ordinary
``sleep`` advances simulated time, and the verifier reads a frozen evidence cut.
What differs is only what the agent can see and touch -- a real desktop with
graphical applications, or a terminal with the applications' product tools.

This module names that difference and nothing else. The environment keeps
owning the Engine, the persona, the time bridge, and the evidence boundary; a
``GuestRuntime`` owns the handful of steps that only make sense for one surface.
Keeping the seam this narrow is deliberate: two full environments would drift,
and the drift would be invisible until a trial produced a score that could not
be compared with the other surface's.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class GuestRuntime(Protocol):
    """The surface-specific preparation steps for one guest computer.

    Implementations receive the environment itself, because the work they do is
    against a guest the environment already owns -- they add no state and hold
    no lifecycle of their own. Anything an implementation needs that both
    surfaces share belongs on the environment, not here.
    """

    interface: str

    async def prepare_product_surface(self, environment: Any) -> None:
        """Make the installed applications reachable the way this surface does.

        For a desktop that means launchers and a browser; for a terminal it
        means registering the applications' product tools. Called after the
        Engine is reachable and the persona is selected, before the final guest
        boundary is sealed. User-visible files must belong to that persona.
        """

    async def assert_surface_ready(self, environment: Any) -> None:
        """Refuse to start the agent unless this surface is genuinely usable.

        A trial that begins on a broken surface does not fail cleanly: the agent
        flails, the trajectory fills with retries, and the result looks like an
        agent that could not do the task. So the checks here are hard failures
        before the agent runs, not warnings.
        """

    async def present_to_agent(self, environment: Any) -> None:
        """Leave the guest in the state the agent should first observe.

        The agent starts on an ordinary desktop with no setup browser left open,
        or at a shell in the persona's working directory.
        """


class CuaGuestRuntime:
    """A full Linux desktop with the applications installed as real products.

    Public products are registered for the persona and are discoverable through
    ordinary application launchers and saved browser websites.
    """

    interface = "gui"

    async def prepare_product_surface(self, environment: Any) -> None:
        await environment._install_app_launchers()

    async def assert_surface_ready(self, environment: Any) -> None:
        await environment._assert_cua_display()
        await environment._assert_cua_bridge()
        await environment._assert_desktop_clients_ready()

    async def present_to_agent(self, environment: Any) -> None:
        await environment._configure_desktop_appearance()
        # The browser cold start is paid here rather than on the agent's first
        # click, so a slow first page load is not charged to the agent's work.
        await environment._prewarm_browser()


class CliGuestRuntime:
    """A terminal with the applications installed as callable product tools.

    Everything about the world is the same as on the desktop -- the same Engine,
    the same persona files, the same ordinary ``sleep`` advancing simulated time,
    the same frozen evidence cut. What changes is that the applications answer
    tool calls instead of rendering pages, so this runtime installs the sealed
    product bridge and starts no desktop at all.

    Nothing is presented to the agent: it begins at a shell in the persona's
    working directory, which is where a person sitting down at that computer
    would begin. Opening something for it would tell it where to look.
    """

    interface = "cli"

    async def prepare_product_surface(self, environment: Any) -> None:
        await environment._install_app_product_bridge()

    async def assert_surface_ready(self, environment: Any) -> None:
        await environment._assert_app_product_bridge()

    async def present_to_agent(self, environment: Any) -> None:
        return None


class MixedGuestRuntime:
    """Prepare both selected surfaces against one world and persona."""

    interface = "mixed"

    async def prepare_product_surface(self, environment: Any) -> None:
        await CuaGuestRuntime().prepare_product_surface(environment)
        await CliGuestRuntime().prepare_product_surface(environment)

    async def assert_surface_ready(self, environment: Any) -> None:
        await CuaGuestRuntime().assert_surface_ready(environment)
        await CliGuestRuntime().assert_surface_ready(environment)

    async def present_to_agent(self, environment: Any) -> None:
        await CuaGuestRuntime().present_to_agent(environment)


# The summary is derived from Task App selections, never a launch override.
GUEST_RUNTIMES: dict[str, GuestRuntime] = {
    "gui": CuaGuestRuntime(),
    "cli": CliGuestRuntime(),
    "mixed": MixedGuestRuntime(),
}


def guest_runtime_for(interface: str) -> GuestRuntime:
    """Return the guest runtime that owns one product surface."""

    try:
        return GUEST_RUNTIMES[interface]
    except KeyError as error:
        raise ValueError(
            f"unknown interaction interface: {interface!r}; "
            f"expected one of {sorted(GUEST_RUNTIMES)}"
        ) from error
