"""User-delegated website sign-in through the personal-device channel (I-18 C).

When the agent asks the user to log in, drag a slider or read out an SMS code
for a protected App website (``lifeworld/gui/site_protection.py`` tiers
``basic``/``signed``/``strict``), the user simulator completes it on its own
computer. The slider/password/SMS steps are abstracted; the site's business
rules still apply:

* the site must actually be protected (tier ``none`` needs no login);
* the browser belongs to the persona, so only that user can sign it in;
* ``strict`` sites send an SMS code to the user's own phone, so the user's
  enrolled personal device must be present.

The effect is the browser session for that App becoming signed in, through the
single session API ``site_protection.grant_browser_session`` (I-19), which the
HTTP Engine binds as ``ctx.grant_browser_session``. A committed
``site_login`` device receipt records the sign-in.
"""

from __future__ import annotations

TOOL = "sign_in_on_my_computer"
PROTECTED_TIERS = ("basic", "signed", "strict")


def site_tier(context, app_id) -> str:
    """Effective protection tier of an App website from World data alone."""
    from ..gui.site_protection import TIERS, switched_off

    if switched_off():
        return "none"
    app = context._apps.get(app_id)
    package = getattr(app, "_package_manifest", None)
    if getattr(getattr(package, "client", None), "mode", "") != "static":
        return "none"
    value = getattr(package, "protection", "none")
    return value if value in TIERS else "none"


def protected_apps(context) -> dict[str, str]:
    result = {}
    for app_id in sorted(context._apps):
        current = site_tier(context, app_id)
        if current in PROTECTED_TIERS:
            result[app_id] = current
    return result


def _brand(context, app_id):
    app = context._apps[app_id]
    package = getattr(app, "_package_manifest", None)
    return str(getattr(package, "display_name", "") or getattr(app, "name", "") or app_id)


def site_login_tool(context):
    if context.personal_devices is None:
        return None
    apps = protected_apps(context)
    if not apps:
        return None
    names = "；".join(f"{app_id}（{_brand(context, app_id)}）" for app_id in apps)
    return TOOL, {
        "kind": "site_login",
        "description": (
            "在你自己电脑的浏览器上亲自登录某个网站：输入账号密码、拖动滑块验证、"
            "填写发到你手机上的短信验证码都由你本人完成。助理请你登录、过验证或"
            "提供验证码，而且你愿意时使用；登录后助理在这台电脑的浏览器里就能"
            "继续操作。需要短信验证的网站要求你的手机在身边。可登录的网站："
            + names
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "app_id": {"type": "string", "enum": sorted(apps)},
                "purpose": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 500,
                    "description": "这次登录是为了办什么事",
                },
            },
            "required": ["app_id", "purpose"],
        },
    }


def site_login_step(context, registration, arguments, *, request_id):
    """Check business rules now; return the trusted in-transaction step.

    ``ValueError`` before the transaction is an ordinary tool refusal with the
    site's reason. The returned step runs inside the Actor decision's Kernel
    transaction and fills ``value`` with the committed receipt.
    """
    from ..kernel import CommandRejected

    app_id = arguments["app_id"]
    owner = registration.actor.actor_id
    devices = context.personal_devices
    current = site_tier(context, app_id)
    if devices is None:
        raise ValueError("这台电脑上没有可用的浏览器")
    if current not in PROTECTED_TIERS:
        raise ValueError("这个网站不需要登录")
    if context.current_user and owner != context.current_user:
        raise ValueError("这台电脑的浏览器不是你的，不能替别人登录")
    if owner not in devices.identities:
        raise ValueError(
            "需要用你自己的手机接收验证码，但你的手机不在身边"
            if current == "strict"
            else "这台电脑上没有你的登录信息"
        )
    hook = getattr(context, "grant_browser_session", None)
    # Everything in the receipt is known now; the step either commits exactly
    # this or aborts the whole decision with the site's reason.
    value = {
        "app_id": app_id,
        "site": _brand(context, app_id),
        "logged_in": True,
        "tier": current,
        "granted_at": context.clock.iso(),
    }

    def step():
        context.kernel.enlist(devices)
        try:
            devices.perform(
                owner=owner,
                app_id=app_id,
                request_id=request_id,
                operation="site_login",
                payload={
                    "app_id": app_id,
                    "purpose": arguments["purpose"].strip(),
                    "tier": current,
                },
            )
        except (ValueError, PermissionError, KeyError) as error:
            raise CommandRejected("site_login_rejected", str(error)) from error
        if hook is None:
            raise CommandRejected(
                "site_login_unavailable", "这台电脑的浏览器现在打不开这个网站的登录页"
            )
        # The browser session is volatile Engine state outside the Kernel. The
        # grant is an idempotent activation; it is applied before this record
        # commits so the tool result tells the truth about the browser.
        granted = hook(app_id)
        if not granted.get("granted"):
            raise CommandRejected(
                "site_login_rejected",
                {
                    "not_protected": "这个网站不需要登录",
                    "browser_not_provisioned": "浏览器里没有这个网站的登录记录，"
                    "需要在浏览器里重新打开网站登录",
                }.get(granted.get("reason"), "登录没有成功"),
            )

    return step, value
