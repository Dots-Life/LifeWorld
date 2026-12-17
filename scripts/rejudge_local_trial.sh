#!/usr/bin/env bash
# Resume pending Judge scoring on a Trial's frozen evidence (no Agent or World Engine).
#
#   sudo bash scripts/rejudge_local_trial.sh TRIAL_DIR MODELS.yaml CREDENTIALS.env
set -euo pipefail
TRIAL_DIR=$(realpath "$1")
MODELS=$(realpath "$2")
ENVF=$(realpath "$3")
GATEWAY_PORT=${LIFEWORLD_GATEWAY_PORT:-4000}
REJUDGE_TIMEOUT=${LIFEWORLD_REJUDGE_TIMEOUT_SEC:-1200}
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE=${LIFEWORLD_STATE:-/var/lib/lifeworld}
GW=${LIFEWORLD_GATEWAY_DIR:-$STATE/model-gateway}
mkdir -p "$STATE" "$GW"
chmod 700 "$STATE" "$GW"

IMAGE=${LIFEWORLD_CONTROLLER_IMAGE:-lifeworld-controller:22.04-py313}
docker image inspect "$IMAGE" >/dev/null 2>&1 \
  || docker build -t "$IMAGE" -f "$ROOT/scripts/controller.Dockerfile" "$ROOT/scripts" >&2

EXTRA_MOUNT=()
case "$TRIAL_DIR" in
  "$STATE"|"$STATE"/*|"$ROOT"|"$ROOT"/*) ;;
  *) EXTRA_MOUNT=(-v "$TRIAL_DIR:$TRIAL_DIR") ;;
esac

exec docker run --rm ${LIFEWORLD_CONTROLLER_NAME:+--name "$LIFEWORLD_CONTROLLER_NAME"} --network host \
  -v "$ROOT:$ROOT:ro" -v "$STATE:$STATE" -v "$GW:$GW" \
  -v "$ENVF:$ENVF:ro" -v "$MODELS:$MODELS:ro" "${EXTRA_MOUNT[@]}" \
  -e HOME=/root -e PYTHONDONTWRITEBYTECODE=1 \
  "$IMAGE" bash -euc "
    exec 9>$STATE/.install.lock; flock 9
    if [ ! -x $STATE/venv/bin/harbor ]; then
      rm -rf $STATE/venv && python3.13 -m venv $STATE/venv
      $STATE/venv/bin/pip install -q -U pip
      rm -rf /tmp/lifeworld-harbor-src && cp -r $ROOT/harbor /tmp/lifeworld-harbor-src
      $STATE/venv/bin/pip install -q /tmp/lifeworld-harbor-src/packages/harbor-cua /tmp/lifeworld-harbor-src/packages/cc-tito-trajectory '/tmp/lifeworld-harbor-src[lifeworld]'
    fi
    if [ ! -x $STATE/gateway-venv/bin/litellm ] || ! $STATE/gateway-venv/bin/python -c \"import litellm.responses.litellm_completion_transformation.namespace_tools; from litellm.llms.anthropic.experimental_pass_through.adapters.transformation import synthesize_thinking_signature\" 2>/dev/null; then
      rm -rf $STATE/gateway-venv && python3.13 -m venv $STATE/gateway-venv
      $STATE/gateway-venv/bin/pip install -q -U pip
      rm -rf /tmp/lifeworld-litellm-src && cp -r $ROOT/litellm /tmp/lifeworld-litellm-src
      $STATE/gateway-venv/bin/pip install -q '/tmp/lifeworld-litellm-src[proxy]' -r $ROOT/scripts/gateway-requirements.txt
    fi
    flock -u 9
    export PYTHONPATH=$ROOT/harbor/src:$ROOT/harbor/packages/harbor-cua/src:$ROOT/harbor/packages/cc-tito-trajectory:$ROOT/engine
    mkdir -p $GW && chmod 700 $GW
    PYTHONPATH=$ROOT/litellm:\$PYTHONPATH $STATE/gateway-venv/bin/python -m lifeworld.model_service.local_gateway \
      --models $MODELS --credentials $ENVF --state $GW --host 0.0.0.0 --port $GATEWAY_PORT \
      > $GW/ready.json 2> $GW/launcher.log &
    GATEWAY=\$!
    trap \"sleep 2; kill \$GATEWAY 2>/dev/null; wait \$GATEWAY 2>/dev/null\" EXIT
    for i in \$(seq 1 300); do
      [ -s $GW/ready.json ] && break
      kill -0 \$GATEWAY 2>/dev/null || { cat $GW/launcher.log >&2; exit 1; }
      sleep 1
    done
    cat $GW/ready.json >&2
    export LIFEWORLD_MODEL_GATEWAY_STATE=$GW
    export LIFEWORLD_MODEL_BASE_URL=http://127.0.0.1:$GATEWAY_PORT
    export LIFEWORLD_MODEL_API_KEY=gateway-issues-per-trial-identities
    $STATE/venv/bin/python3.13 -m harbor.platform.rejudge $(printf '%q' "$TRIAL_DIR") \
      --gateway-port $GATEWAY_PORT --timeout $REJUDGE_TIMEOUT
  "
