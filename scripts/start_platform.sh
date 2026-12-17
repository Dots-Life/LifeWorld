#!/usr/bin/env bash
# Start the local LifeWorld platform (one machine, one user).
#
#   sudo bash scripts/start_platform.sh [--bundle /path/<sha256>.tar.zst] [--port 8900] [--host 127.0.0.1]
#                                      [--content-root DIR ...] [--engine-image IMAGE]
#
# Pages: 实验与运行 · 评测看板 · 模型配置, served at
# http://HOST:PORT/ (default 127.0.0.1:8900; there are no accounts, so keep
# it on loopback and use `ssh -L 8900:127.0.0.1:8900 HOST` from your laptop).
#
# Requirements are the single-machine ones (see README): x86_64 Linux with
# root and Docker, and the guest runtime bundle. Everything else -- the World
# Engine image, the controller image and its Python environments -- is built
# on first start. State lives in $LIFEWORLD_STATE (default /var/lib/lifeworld):
#   models.yaml / credentials.env   model list and API keys (edit on 模型配置)
#   trials/                         every trial's evidence
#   platform/                       experiment groups and compiled tasks
#
# Options may also be set as environment variables: LIFEWORLD_BUNDLE,
# LIFEWORLD_PLATFORM_PORT, LIFEWORLD_PLATFORM_HOST, LIFEWORLD_ENGINE_IMAGE.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE=${LIFEWORLD_STATE:-/var/lib/lifeworld}
BUNDLE=${LIFEWORLD_BUNDLE:-}
PORT=${LIFEWORLD_PLATFORM_PORT:-8900}
HOST=${LIFEWORLD_PLATFORM_HOST:-127.0.0.1}
ENGINE_IMAGE=${LIFEWORLD_ENGINE_IMAGE:-}
MAX_CONCURRENT_TRIALS=${LIFEWORLD_MAX_CONCURRENT_TRIALS:-}
CONTENT_ROOTS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --bundle) BUNDLE=$2; shift 2 ;;
    --port) PORT=$2; shift 2 ;;
    --host) HOST=$2; shift 2 ;;
    --engine-image) ENGINE_IMAGE=$2; shift 2 ;;
    --max-concurrent-trials) MAX_CONCURRENT_TRIALS=$2; shift 2 ;;
    --content-root) CONTENT_ROOTS+=("$(realpath "$2")"); shift 2 ;;
    -h|--help) sed -n 2,20p "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

say() { printf '==> %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "run as root (the controller needs privileged containers and /var/lib/computer)"
command -v docker >/dev/null || die "Docker is not installed"
docker info >/dev/null 2>&1 || die "Docker daemon is not reachable"
mkdir -p "$STATE" "$STATE/bundles" "$STATE/content" /var/lib/computer && chmod 700 "$STATE"

# Guest runtime bundle: an explicit path, or the single bundle found in $STATE/bundles.
FOUND_BUNDLES=()
if [[ -z "$BUNDLE" ]]; then
  shopt -s nullglob; FOUND_BUNDLES=("$STATE"/bundles/*.tar.zst); shopt -u nullglob
  [[ ${#FOUND_BUNDLES[@]} -eq 1 ]] && BUNDLE=${FOUND_BUNDLES[0]}
fi
if [[ -n "$BUNDLE" ]]; then
  BUNDLE=$(realpath "$BUNDLE")
  [[ -f "$BUNDLE" ]] || die "bundle not found: $BUNDLE"
  [[ $(basename "$BUNDLE") =~ ^[0-9a-f]{64}\.tar\.zst$ ]] || die "bundle must be named <sha256>.tar.zst"
elif [[ ${#FOUND_BUNDLES[@]} -gt 1 ]]; then
  say "Multiple guest runtime bundles found in $STATE/bundles (${#FOUND_BUNDLES[@]} files): pass --bundle PATH (or keep only one file there); trials cannot start without --bundle"
else
  say "No guest runtime bundle (--bundle or $STATE/bundles/<sha256>.tar.zst): pages work, trials cannot start"
fi

# First start: starter model list and an empty 0600 credentials file.
if [[ ! -f "$STATE/models.yaml" ]]; then
  cp "$ROOT/scripts/models.example.yaml" "$STATE/models.yaml"
  say "Created $STATE/models.yaml from the example; register your models on Model Config (/models)"
fi
if [[ ! -f "$STATE/credentials.env" ]]; then
  install -m 600 /dev/null "$STATE/credentials.env"
fi
chmod 600 "$STATE/credentials.env"

# World Engine image (built once per engine/ source revision).
if [[ -z "$ENGINE_IMAGE" ]]; then
  say "Checking the World Engine image (first build takes a while)"
  ENGINE_IMAGE=$(bash "$ROOT/scripts/build_engine_image.sh" | tail -1)
fi
say "World Engine image: $ENGINE_IMAGE"

IMAGE=${LIFEWORLD_CONTROLLER_IMAGE:-lifeworld-controller:22.04-py313}
docker image inspect "$IMAGE" >/dev/null 2>&1 \
  || { say "Building the controller image"; docker build -t "$IMAGE" -f "$ROOT/scripts/controller.Dockerfile" "$ROOT/scripts" >&2; }

NAME=lifeworld-platform
if docker ps -q -f name="^${NAME}$" | grep -q .; then
  say "Stopping the running platform"
  docker rm -f "$NAME" >/dev/null
fi
docker rm -f "$NAME" >/dev/null 2>&1 || true

DOCKER_BIN=$(command -v docker)
BUNDLE_ARGS=()
if [[ -n "$BUNDLE" ]]; then
  BUNDLE_DIR="$(dirname "$BUNDLE")"
  [[ "$BUNDLE_DIR" == "$STATE" || "$BUNDLE_DIR" == "$STATE/"* ]] || BUNDLE_ARGS=(-v "$BUNDLE_DIR:$BUNDLE_DIR:ro")
fi
CONTENT_MOUNTS=(); CONTENT_FLAGS=""
for dir in "${CONTENT_ROOTS[@]}"; do
  [[ "$dir" == "$STATE" || "$dir" == "$STATE/"* || "$dir" == "$ROOT" || "$dir" == "$ROOT/"* ]] || CONTENT_MOUNTS+=(-v "$dir:$dir:ro")
  CONTENT_FLAGS+=" --content-root $(printf '%q' "$dir")"
done

# The platform runs in the controller image (Python 3.13 + Harbor) on the host
# network. It starts each trial with scripts/run_local_trial.sh through the
# host Docker daemon, so every path it hands out must mean the same thing on
# the host: the repository, $STATE and the bundle are mounted at their own paths.
docker run -d --name "$NAME" --restart unless-stopped --network host \
  -v "$ROOT:$ROOT:ro" -v "$STATE:$STATE" "${BUNDLE_ARGS[@]}" "${CONTENT_MOUNTS[@]}" \
  -v /var/run/docker.sock:/var/run/docker.sock -v "$DOCKER_BIN:/usr/bin/docker:ro" \
  -e HOME=/root -e PYTHONDONTWRITEBYTECODE=1 -e LIFEWORLD_STATE="$STATE" \
  ${PIP_INDEX_URL:+-e PIP_INDEX_URL="$PIP_INDEX_URL"} \
  "$IMAGE" bash -euc "
    exec 9>$STATE/.install.lock; flock 9
    if [ ! -x $STATE/venv/bin/harbor ]; then
      echo 'Installing the Harbor environment (first start only)'
      rm -rf $STATE/venv && python3.13 -m venv $STATE/venv
      $STATE/venv/bin/pip install -q -U pip
      rm -rf /tmp/lifeworld-harbor-src && cp -r $ROOT/harbor /tmp/lifeworld-harbor-src
      $STATE/venv/bin/pip install -q /tmp/lifeworld-harbor-src/packages/harbor-cua /tmp/lifeworld-harbor-src/packages/cc-tito-trajectory '/tmp/lifeworld-harbor-src[lifeworld]'
    fi
    flock -u 9
    export PYTHONPATH=$ROOT/harbor/src:$ROOT/harbor/packages/harbor-cua/src:$ROOT/harbor/packages/cc-tito-trajectory:$ROOT/engine
    exec $STATE/venv/bin/python -m harbor.platform --repo $ROOT --state $STATE \
      --models $STATE/models.yaml --credentials $STATE/credentials.env \
      ${BUNDLE:+--bundle $(printf '%q' "$BUNDLE")} --engine-image $(printf '%q' "$ENGINE_IMAGE") ${MAX_CONCURRENT_TRIALS:+--max-concurrent-trials $(printf '%q' "$MAX_CONCURRENT_TRIALS")} --host $(printf '%q' "$HOST") --port $(printf '%q' "$PORT")$CONTENT_FLAGS
  " >/dev/null

say "Waiting for the platform (first start installs Python packages)"
CHECK_HOST="$HOST"
[[ "$CHECK_HOST" == "0.0.0.0" ]] && CHECK_HOST="127.0.0.1"
for _ in $(seq 1 900); do
  if curl -fsS -o /dev/null "http://$CHECK_HOST:$PORT/runs" 2>/dev/null; then
    say "LifeWorld platform is running: http://$HOST:$PORT/"
    [[ "$HOST" == 127.0.0.1 ]] && say "From another machine: ssh -L $PORT:127.0.0.1:$PORT root@$(hostname -I | awk '{print $1}')"
    say "Logs: docker logs -f $NAME   Stop: docker rm -f $NAME"
    exit 0
  fi
  docker ps -q -f name="^${NAME}$" | grep -q . || { docker logs "$NAME" 2>&1 | tail -30 >&2; die "the platform exited"; }
  sleep 2
done
docker logs "$NAME" 2>&1 | tail -30 >&2
die "the platform did not answer on port $PORT"
