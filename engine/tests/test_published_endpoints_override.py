"""R193: a frozen config's literal URLs must not override this host's endpoints.

On a second DSW the bootstrap re-sourced a config frozen on production, so the
validation platform's Trials were sent to production's model gateway (HTTP 401)
and runtime ingress. The supervisor's published endpoints must win.
"""
import json
import os
from pathlib import Path
import re
import subprocess

SCRIPT = Path(__file__).resolve().parents[1] / "harbor/scripts/run_human_ops_pool.sh"


def _config_block():
    text = SCRIPT.read_text()
    start = text.index('set -a\n# shellcheck disable=SC1090\nsource "$CONFIG"')
    end = text.index("export LIFEWORLD_PLATFORM_LOG_DIR", start)
    return text[start:end]


def _run(tmp_path, published):
    config = tmp_path / "frozen.env"
    config.write_text(
        "export LIFEWORLD_MODEL_PUBLIC_URL=http://203.0.113.240:30996\n"
        "export LIFEWORLD_RUNTIME_INGRESS_URL=http://203.0.113.240:30367/runtime\n"
        "export LIFEWORLD_PLATFORM_PUBLIC_URL=http://203.0.113.240:30154\n"
        "export UNRELATED=kept\n"
    )
    script = (
        "set -euo pipefail\nCONFIG=" + str(config) + "\n" + _config_block()
        + 'printf "%s\\n" "$LIFEWORLD_MODEL_PUBLIC_URL" "$LIFEWORLD_RUNTIME_INGRESS_URL" '
        '"$LIFEWORLD_PLATFORM_PUBLIC_URL" "$UNRELATED"\n'
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("LIFEWORLD_")}
    if published is not None:
        env["LIFEWORLD_PUBLISHED_ENDPOINTS_JSON"] = json.dumps(published)
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)


def test_published_endpoints_win_over_frozen_literals(tmp_path):
    result = _run(tmp_path, {
        "LIFEWORLD_MODEL_PUBLIC_URL": "http://203.0.113.164:31975",
        "LIFEWORLD_RUNTIME_INGRESS_URL": "http://203.0.113.164:30410/runtime",
        "LIFEWORLD_PLATFORM_PUBLIC_URL": "http://203.0.113.164:30649",
    })
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == [
        "http://203.0.113.164:31975", "http://203.0.113.164:30410/runtime",
        "http://203.0.113.164:30649", "kept",
    ]


def test_without_cluster_owner_the_config_is_unchanged(tmp_path):
    result = _run(tmp_path, None)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split()[0] == "http://203.0.113.240:30996"


def test_published_keys_are_restricted(tmp_path):
    result = _run(tmp_path, {"PATH": "/evil"})
    assert result.returncode != 0


def test_supervisor_publishes_every_overridden_endpoint():
    source = (SCRIPT.parents[2] / "lifeworld/platform_service/supervisor.py").read_text()
    block = source[source.index("published = {"): source.index("LIFEWORLD_PUBLISHED_ENDPOINTS_JSON")]
    assert set(re.findall(r'"(LIFEWORLD_[A-Z_]+)"', block)) == {
        "LIFEWORLD_MODEL_PUBLIC_URL", "LIFEWORLD_RUNTIME_INGRESS_URL",
        "LIFEWORLD_PLATFORM_RUNTIME_URL", "LIFEWORLD_PLATFORM_PUBLIC_URL",
    }
