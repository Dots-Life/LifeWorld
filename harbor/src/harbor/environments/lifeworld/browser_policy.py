"""Browser policy for the exact application sites installed on this desktop."""

import base64
import json
import re
import shlex


def application_download_policy(domains: list[str]) -> dict[str, list[str]]:
    for domain in domains:
        if (
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", domain)
            or "." not in domain
            or ".." in domain
        ):
            raise ValueError("Application download policy requires exact DNS hosts")
    # Chrome blocks ordinary documents downloaded from HTTP sites by default.
    # Grant only these installed sites, never a wildcard or a global override.
    return {
        "InsecureContentAllowedForUrls": [
            "http://" + host for host in sorted(set(domains))
        ]
    }


def install_command(domains: list[str], browser: str) -> str:
    if browser not in {
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
    }:
        raise ValueError("Unsupported desktop browser")
    parent = (
        "/etc/chromium/policies/managed"
        if browser.startswith("chromium")
        else "/etc/opt/chrome/policies/managed"
    )
    payload = base64.b64encode(
        json.dumps(application_download_policy(domains)).encode()
    ).decode()
    script = (
        "install -d -m 0755 "
        + parent
        + "; printf %s "
        + shlex.quote(payload)
        + " | base64 -d > "
        + parent
        + "/desktop-sites.json; chmod 0644 "
        + parent
        + "/desktop-sites.json"
    )
    return "sudo -n bash -e -c " + shlex.quote(script)
