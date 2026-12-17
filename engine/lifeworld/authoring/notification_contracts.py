from .schema import object_schema as obj, array_schema as arr, nullable

ID = {"type": "string", "minLength": 1}
TIME = {"type": "integer", "minimum": 0}
META = obj({}, extra=True)
RESOURCE_INPUTS = {
    "communication.notification.publish": (("recipient_ref", "notifications:"),),
    **{
        f"communication.notification.{action}": (("notification_id", "notification:"),)
        for action in ("mark_read", "read")
    },
}


def extend_notification_contracts(add):
    inputs = dict(
        notification_id=ID,
        recipient_ref=ID,
        title=ID,
        body=ID,
        kind=ID,
        reference_ref={"type": "string"},
        delivery_delay_sec={"type": "integer", "minimum": 0, "maximum": 2592000},
        expires_at_sec=nullable(TIME),
    )
    errors = (
        "invalid_notification",
        "notification_forbidden",
        "notification_exists",
        "notification_unavailable",
    )
    add(
        "communication.notification.publish",
        "command",
        "communication",
        "发布通知，送达与已读分别记录。",
        obj(inputs, inputs),
        obj(dict(notification_id=ID, status=ID), ("notification_id", "status")),
        errors,
    )
    add(
        "communication.notification.mark_read",
        "command",
        "communication",
        "收件人明确标记已送达的通知为已读。",
        obj(dict(notification_id=ID), ("notification_id",)),
        obj(dict(notification_id=ID, status=ID), ("notification_id", "status")),
        errors,
    )
    add(
        "communication.notification.read",
        "query",
        "communication",
        "读取通知的已知生命周期，不产生已读事实。",
        obj(dict(notification_id=ID), ("notification_id",)),
        obj(dict(notification=nullable(META)), ("notification",)),
    )
    add(
        "communication.notifications.read",
        "query",
        "communication",
        "读取当前用户已送达的有效通知，列表读取不等于确认已读。",
        obj(dict(unread_only={"type": "boolean"})),
        obj(dict(notifications=arr(META)), ("notifications",)),
    )
