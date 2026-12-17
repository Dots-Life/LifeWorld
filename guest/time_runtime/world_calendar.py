"""Explicit probe adapter to the real World coordinator and communication owner."""

import asyncio
from datetime import datetime, timezone
from lifeworld.core.native_time import NativeWorldTime

from lifeworld.apps.kernel_protocol import KernelCapabilityGrant, KernelQuery
from lifeworld.core.clock import MODE_FROZEN
from lifeworld.core.runtime_coordinator import WorldRuntimeCoordinator
from lifeworld.core.world import World
from lifeworld.domain.communication import CommunicationSystem
from lifeworld.kernel import CommandEnvelope


class WorldCalendar:
    def __init__(self, epoch_ns):
        self.world = World(
            epoch=datetime.fromtimestamp(epoch_ns / 1e9, timezone.utc), mode=MODE_FROZEN
        )
        self.world.register_system(CommunicationSystem(self.world.ctx))
        self.coordinator = WorldRuntimeCoordinator(self.world)
        self.events = []
        self._observed = False
        result = self.world.kernel.execute_batch(
            (
                CommandEnvelope(
                    "communication.message.send",
                    {
                        "message_id": "time-probe-mail",
                        "recipient_ref": "resident",
                        "body": "Your application receipt is ready.",
                        "delivery_delay_sec": 180,
                    },
                    actor_ref="case-officer",
                    source="app:mail",
                    aggregate_ref="message:time-probe-mail",
                ),
            )
        )
        if not result.ok:
            raise RuntimeError("cannot initialize the explicit World mail fixture")
        if self.inbox():
            raise AssertionError("queued mail was visible before delivery")
        self.native = NativeWorldTime(self.coordinator)
        self.native.bind("explicit-native-probe")
        self.request_sequence = 0

    def inbox(self):
        result = self.world.kernel.query(
            KernelQuery(
                "mail",
                "resident",
                "communication.inbox.read",
                {"unread_only": False, "include_sent": False},
                resource_ref="communication-mailbox:resident",
            ),
            KernelCapabilityGrant("communication.inbox.read"),
        )
        if not result.ok:
            raise RuntimeError("World public mailbox query failed")
        return result.result["messages"]

    async def next_event(self):
        state = await asyncio.to_thread(self.native.state, "explicit-native-probe")
        return state["next_event_ns"]

    async def settle(self, target_ns, minimum_ns):
        result = await asyncio.to_thread(
            self.native.settle,
            "explicit-native-probe",
            request_sequence=self.request_sequence + 1,
            relative_ns=target_ns,
            minimum_ns=minimum_ns,
        )
        self.request_sequence = result["request_sequence"]
        actual = result["relative_ns"]

        def inspect():
            with self.coordinator.lifecycle("native-probe:inspect-committed-mail"):
                messages = self.inbox()
                if actual < 180_000_000_000 and messages:
                    raise AssertionError("mailbox exposed future delivery")
                if actual >= 180_000_000_000:
                    if len(messages) != 1 or messages[0]["status"] != "delivered":
                        raise AssertionError(
                            "World delivery did not precede native grant"
                        )
                    if not self._observed:
                        self.events.append(
                            {
                                "kind": "WorldCommunicationMessageDelivered",
                                "at_ns": 180_000_000_000,
                                "observed_at_ns": actual,
                                "message_id": messages[0]["message_id"],
                            }
                        )
                        self._observed = True

        await asyncio.to_thread(inspect)
        return actual
