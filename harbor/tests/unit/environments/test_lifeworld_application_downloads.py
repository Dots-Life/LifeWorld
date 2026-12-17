import base64
import json
import shlex

import pytest

from harbor.environments.lifeworld.browser_policy import (
    application_download_policy,
    install_command,
)


def test_download_exceptions_are_exact_installed_hosts():
    assert application_download_policy(["notes.app", "bank.cn", "notes.app"]) == {
        "InsecureContentAllowedForUrls": ["http://bank.cn", "http://notes.app"]
    }
    assert application_download_policy([]) == {"InsecureContentAllowedForUrls": []}


@pytest.mark.parametrize(
    "domain", ["*", "*.example.com", "https://x.cn", "localhost", "x.cn;id", "x..cn"]
)
def test_download_policy_rejects_broad_or_malformed_hosts(domain):
    with pytest.raises(ValueError):
        application_download_policy([domain])


def test_policy_installation_keeps_other_browser_security_settings():
    cmd = install_command(["notes.app"], "google-chrome")
    script = shlex.split(cmd)[-1]
    payload = shlex.split(script.split("printf %s ")[1])[0]
    assert list(json.loads(base64.b64decode(payload))) == [
        "InsecureContentAllowedForUrls"
    ]
    assert "/etc/opt/chrome/policies/managed/desktop-sites.json" in script
