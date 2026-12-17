#!/usr/bin/env bash
# Run one LifeWorld trial on this machine (single-machine mode).
#
#   sudo bash scripts/run_local_trial.sh TRIAL_CONFIG.json MODELS.yaml CREDENTIALS.env
#
# The controller runs in a privileged ubuntu:22.04 container (guest binaries
# need glibc >= 2.34 and network namespaces), drives this host's Docker daemon
# for the World Engine, and starts the native guest locally.
#
# MODELS.yaml is a LiteLLM model_list (see scripts/models.example.yaml); it must
# define every model the trial config names (agent, actor, judge). Each api_key
# is an os.environ/NAME reference resolved from CREDENTIALS.env (chmod 600).
# A local model gateway serves these models to the agent, the user simulator
# and the judge; upstream keys never reach the guest.
#
# State: /var/lib/lifeworld (controller venv, trials, task artifacts) and
# /var/lib/computer (guest bundle cache and per-run directories).
#
# A single run can hit a transient, Harbor-classified-retryable infrastructure
# fault (e.g. one actor-model RPC transport error during a long run) that ends
# the whole trial even though nothing about the task itself failed. This script
# retries such faults automatically, up to LIFEWORLD_TRIAL_MAX_ATTEMPTS times
# (default 3; set to 1 to disable), writing each retry to Harbor's own
# attempts/attempt-NNN artifact-subdir convention so it never collides with the
# first attempt's run-plan.json. It does NOT retry a real outcome (SCORED,
# UNSCORED, AGENT_FAILED, ABANDONED, EXPIRED) or a fault Harbor did not mark
# retryable -- only repeated identical infrastructure faults waste a retry
# budget on something retrying cannot fix.
set -euo pipefail
CFG=$(realpath "$1"); MODELS=$(realpath "$2"); ENVF=$(realpath "$3")
GATEWAY_PORT=${LIFEWORLD_GATEWAY_PORT:-4000}
MAX_ATTEMPTS=${LIFEWORLD_TRIAL_MAX_ATTEMPTS:-3}
RETRY_BACKOFF_SEC=${LIFEWORLD_TRIAL_RETRY_BACKOFF_SEC:-15}
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE=${LIFEWORLD_STATE:-/var/lib/lifeworld}
DOCKER_BIN=$(command -v docker)
mkdir -p "$STATE" /var/lib/computer
chmod 700 "$STATE"
# Concurrent trials (the local platform) each get their own gateway directory.
GW=${LIFEWORLD_GATEWAY_DIR:-$STATE/model-gateway}
mkdir -p "$GW" && chmod 700 "$GW"

IMAGE=${LIFEWORLD_CONTROLLER_IMAGE:-lifeworld-controller:22.04-py313}
docker image inspect "$IMAGE" >/dev/null 2>&1 \
  || docker build -t "$IMAGE" -f "$ROOT/scripts/controller.Dockerfile" "$ROOT/scripts" >&2

# Auto-mount external paths referenced by TRIAL_CONFIG.json (compiled task dir,
# file:// native_bundle dir, and custom trials_dir) when they lie outside the
# default mounts ($ROOT, $STATE, $GW, /var/lib/computer, dirname($CFG)).
EXTRA_MOUNTS=()
if command -v python3 >/dev/null 2>&1; then
  while IFS=$'\t' read -r mode host_dir; do
    [[ -n "$host_dir" ]] || continue
    if [[ "$mode" == "rw" ]]; then
      mkdir -p "$host_dir"
      EXTRA_MOUNTS+=(-v "$host_dir:$host_dir")
    else
      EXTRA_MOUNTS+=(-v "$host_dir:$host_dir:ro")
    fi
  done < <(python3 - "$CFG" "$ROOT" "$STATE" "$GW" "/var/lib/computer" "$(dirname "$CFG")" <<'PY'
import json, os, sys
from pathlib import Path
from urllib.parse import unquote, urlparse

cfg_path = Path(sys.argv[1])
covered = [Path(p).resolve() for p in sys.argv[2:]]

def is_covered(path: Path) -> bool:
    for base in covered:
        try:
            path.relative_to(base)
            return True
        except ValueError:
            continue
    return False

text = cfg_path.read_text(encoding="utf-8")
try:
    cfg = json.loads(text)
except ValueError:
    try:
        import yaml
        cfg = yaml.safe_load(text) or {}
    except Exception:
        cfg = {}

if not isinstance(cfg, dict):
    sys.exit(0)

candidates = []
task_path = (cfg.get("task") or {}).get("path")
if isinstance(task_path, str) and task_path:
    p = Path(task_path).resolve()
    if p.exists():
        candidates.append(("ro", p if p.is_dir() else p.parent))

bundle_url = ((cfg.get("environment") or {}).get("kwargs") or {}).get("native_bundle")
if isinstance(bundle_url, dict):
    url = bundle_url.get("url") or ""
    if isinstance(url, str) and url.startswith("file://"):
        bp = Path(unquote(urlparse(url).path)).resolve()
        if bp.exists():
            candidates.append(("ro", bp if bp.is_dir() else bp.parent))

trials_dir = cfg.get("trials_dir")
if isinstance(trials_dir, str) and trials_dir:
    tp = Path(os.path.abspath(trials_dir))
    candidates.append(("rw", tp))

seen = set()
for mode, path in candidates:
    if is_covered(path) or str(path) in seen:
        continue
    seen.add(str(path))
    print(f"{mode}\t{path}")
PY
  )
fi

exec docker run --rm ${LIFEWORLD_CONTROLLER_NAME:+--name "$LIFEWORLD_CONTROLLER_NAME"} --privileged --network host --pid host --shm-size=64g \
  -v "$ROOT:$ROOT:ro" -v "$STATE:$STATE" -v "$GW:$GW" -v /var/lib/computer:/var/lib/computer \
  -v "$(dirname "$CFG"):$(dirname "$CFG")" -v "$ENVF:$ENVF:ro" -v "$MODELS:$MODELS:ro" \
  "${EXTRA_MOUNTS[@]}" \
  -v /var/run/docker.sock:/var/run/docker.sock -v "$DOCKER_BIN:/usr/bin/docker:ro" \
  -e HOME=/root -e PYTHONDONTWRITEBYTECODE=1 \
  ${PIP_INDEX_URL:+-e PIP_INDEX_URL="$PIP_INDEX_URL"} \
  -e LIFEWORLD_TRIAL_MAX_ATTEMPTS="$MAX_ATTEMPTS" -e LIFEWORLD_TRIAL_RETRY_BACKOFF_SEC="$RETRY_BACKOFF_SEC" \
  "$IMAGE" bash -euc "
    # UML maps guest memory from /dev/shm with PROT_EXEC.
    mount -o remount,exec /dev/shm
    # Pre-create enough loop device nodes inside the controller container so
    # concurrent trials finishing at the same time never hit mount exit 32 when
    # /dev/loop-control allocates a new loop index not present in container /dev.
    for i in \$(seq 0 31); do [ -e \"/dev/loop\$i\" ] || mknod -m 660 \"/dev/loop\$i\" b 7 \"\$i\" 2>/dev/null || true; done
    # Concurrent trials share the venvs; build them once.
    exec 9>$STATE/.install.lock; flock 9
    if [ ! -x $STATE/venv/bin/harbor ]; then
      rm -rf $STATE/venv && python3.13 -m venv $STATE/venv
      $STATE/venv/bin/pip install -q -U pip
      # The repository is mounted read-only; build from a scratch copy.
      rm -rf /tmp/lifeworld-harbor-src && cp -r $ROOT/harbor /tmp/lifeworld-harbor-src
      $STATE/venv/bin/pip install -q /tmp/lifeworld-harbor-src/packages/harbor-cua /tmp/lifeworld-harbor-src/packages/cc-tito-trajectory '/tmp/lifeworld-harbor-src[lifeworld]'
    fi
    # The model gateway runs the vendored LiteLLM fork (../litellm) in its own
    # environment: the LiteLLM proxy extra pins dependencies (e.g. rich<14)
    # that Harbor cannot share.
    if [ ! -x $STATE/gateway-venv/bin/litellm ] || ! $STATE/gateway-venv/bin/python -c \"import litellm.responses.litellm_completion_transformation.namespace_tools; from litellm.llms.anthropic.experimental_pass_through.adapters.transformation import synthesize_thinking_signature\" 2>/dev/null; then
      rm -rf $STATE/gateway-venv && python3.13 -m venv $STATE/gateway-venv
      $STATE/gateway-venv/bin/pip install -q -U pip
      rm -rf /tmp/lifeworld-litellm-src && cp -r $ROOT/litellm /tmp/lifeworld-litellm-src
      $STATE/gateway-venv/bin/pip install -q '/tmp/lifeworld-litellm-src[proxy]' -r $ROOT/scripts/gateway-requirements.txt
    fi
    flock -u 9
    export PYTHONPATH=$ROOT/harbor/src:$ROOT/harbor/packages/harbor-cua/src:$ROOT/harbor/packages/cc-tito-trajectory:$ROOT/engine
    # Local model gateway (LiteLLM) for the agent, user simulator and judge.
    # Bound to every interface, not just the host's own loopback: the Actor
    # runs inside the World Engine's own Docker container (its own bridge
    # network, not this host's), and reaches the gateway through the
    # docker0 bridge IP via host.docker.internal (see docker_engine_runtime.py
    # --add-host and environment.py's _actor_model_env base_url rewrite) --
    # a gateway listening on 127.0.0.1 only refuses that connection outright.
    # Every request still requires its per-trial bearer token
    # (lifeworld.model_service.dump.register_identity); the bridge network is
    # host-local, not reachable from outside this machine.
    mkdir -p $GW && chmod 700 $GW
    PYTHONPATH=$ROOT/litellm:\$PYTHONPATH $STATE/gateway-venv/bin/python -m lifeworld.model_service.local_gateway \
      --models $MODELS --credentials $ENVF --state $GW --host 0.0.0.0 --port $GATEWAY_PORT \
      > $GW/ready.json 2> $GW/launcher.log &
    GATEWAY=\$!
    # Give any trailing HTTP call the post-agent cleanup phase still makes
    # (e.g. a final trajectory sync) a moment to land before the gateway
    # disappears underneath it, instead of killing it the instant harbor
    # trials start -- or the retry wrapper around it -- returns.
    trap \"sleep 5; kill \$GATEWAY 2>/dev/null; wait \$GATEWAY 2>/dev/null\" EXIT
    for i in \$(seq 1 600); do
      [ -s $GW/ready.json ] && break
      kill -0 \$GATEWAY 2>/dev/null || { cat $GW/launcher.log >&2; exit 1; }
      sleep 1
    done
    cat $GW/ready.json >&2
    export LIFEWORLD_MODEL_GATEWAY_STATE=$GW
    export LIFEWORLD_MODEL_BASE_URL=http://127.0.0.1:$GATEWAY_PORT
    export LIFEWORLD_MODEL_API_KEY=gateway-issues-per-trial-identities
    # Native participant harness sidecar (lifeworld/model_service/participant_server.py:
    # \"Trusted Harbor-runtime sidecar for native participant sessions\"). In
    # Kubernetes this is a routine the trusted controller runs in its own Pod;
    # here it is the one process missing from a plain venv + gateway setup --
    # without it, every Actor turn 503s against participants.sock and the
    # Trial fails no matter how the gateway network is reachable. Runs from
    # the controller venv (needs harbor_cua's Claude SDK), not the gateway's.
    $STATE/venv/bin/python3.13 -m lifeworld.model_service.participant_harness \
      --state $GW \
      > $GW/participant-harness.json 2> $GW/participant-harness.log &
    PARTICIPANT_HARNESS=\$!
    trap \"sleep 5; kill \$GATEWAY \$PARTICIPANT_HARNESS 2>/dev/null; wait \$GATEWAY \$PARTICIPANT_HARNESS 2>/dev/null\" EXIT
    for i in \$(seq 1 60); do
      [ -S $GW/participants.sock ] && break
      kill -0 \$PARTICIPANT_HARNESS 2>/dev/null || { cat $GW/participant-harness.log >&2; exit 1; }
      sleep 1
    done
    cd $STATE && python3.13 $ROOT/scripts/retry_trial.py $CFG $STATE/venv/bin/harbor \
      --max-attempts $MAX_ATTEMPTS --backoff-sec $RETRY_BACKOFF_SEC"
