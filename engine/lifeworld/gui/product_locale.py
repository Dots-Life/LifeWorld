"""Language selection for Engine-owned product UI, from the installed desktop."""

ENGLISH_MESSAGES = {
    "账号未登录": "Not signed in",
    "账号未登录，请重新登录": "Please sign in again",
    "登录已超时": "Session expired",
    "登录已超时，请重新登录": "Your session has expired. Please sign in again",
    "请使用浏览器登录": "Please sign in using your browser",
    "请求被拦截": "Request blocked",
    "请完成安全验证": "Please complete the security check",
    "操作过于频繁，请完成安全验证": "Too many requests. Please complete the security check",
    "验证失败，请重试": "Verification failed. Please try again",
    "验证已过期，请刷新页面": "Verification expired. Please refresh the page",
    "验证码错误或已过期": "The verification code is incorrect or has expired",
    "页面配置需由当前产品页面读取": "Open this configuration from the product page",
}


def language(state) -> str:
    """Use the existing environment locale; this does not affect authorization."""
    environment = getattr(state, "environment_package", None)
    desktop = getattr(environment, "desktop", {})
    locale = desktop.get("locale", "")
    return "en" if str(locale).lower().startswith("en") else "zh-CN"


def public_message(value, lang: str):
    """Translate only platform-owned message fields, never user/product content."""
    if lang != "en":
        return value
    return {
        key: ENGLISH_MESSAGES.get(item, item)
        if key in {"message", "error"} and isinstance(item, str)
        else item
        for key, item in value.items()
    }
