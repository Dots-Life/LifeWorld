"""Declared business-calendar scheduling for installed App backends."""

from ..kernel import CommandRejected
from ..worldgen.scheduling import business_reply


class AppSchedulingPort:
    def __init__(self, context):
        self._context = context

    def business_reply(self, rng, start, days):
        ctx = self._context
        profiles = ctx._world_context.get_system("world_data").model("temporal")[
            "reply_schedules"
        ]
        profile = profiles.get(ctx._permissions.app_id)
        if profile is None:
            raise CommandRejected(
                "business_schedule_missing",
                "the App requires a declared reply schedule",
            )
        result = ctx.kernel_port.query(
            "temporal.calendar.read",
            {"calendar_ref": profile["calendar_ref"]},
            resource_ref=profile["calendar_ref"],
        )
        if not result.ok:
            raise CommandRejected(
                result.error_code, result.result.get("message", "calendar unavailable")
            )
        return business_reply(
            rng,
            start,
            days,
            spread=profile["spread"],
            calendar=result.result["calendar"],
            opening_hours=profile["opening_hours"],
        )
