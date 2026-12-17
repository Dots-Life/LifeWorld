#!/usr/bin/env bash
# Download or install LifeWorld's external runtime assets into $LIFEWORLD_STATE
# (default /var/lib/lifeworld):
#
#   1. Guest Desktop Runtime Bundle (<sha256>.tar.zst, ~1.75 GB)
#        -> $LIFEWORLD_STATE/bundles/<sha256>.tar.zst
#      Contains the patched Linux 6.16 UML kernel, Ubuntu 22.04 desktop rootfs
#      (Chromium, LibreOffice, CUA MCP, and preinstalled agent harnesses), host
#      virtio devices, and portable Python host_daemon.
#
#   2. Benchmark Task Registry (lifeworld-en-compliance.tar.zst, 21 tasks)
#        -> $LIFEWORLD_STATE/content/lifeworld-en-compliance/
#      Contains 21 long-horizon benchmark tasks, self-hosted web/desktop apps,
#      personas, worlds, desktop data, and verifiers.
#
# Usage:
#   # From a Hugging Face dataset repository:
#   sudo bash scripts/download_assets.sh \
#     --hf-repo Dots-Life/LifeWorld \
#     --bundle-name d84d0945c4fc46c7d427412b5ce7c5b35d75d50c0fa34cd74af05f8da91a1a04.tar.zst \
#     [--tasks-name lifeworld-en-compliance.tar.zst]
#
#   # From direct HTTP(S) URLs (GitHub Releases, S3, or internal mirror):
#   sudo bash scripts/download_assets.sh \
#     --bundle-url https://.../d84d0945c4fc46c7d427412b5ce7c5b35d75d50c0fa34cd74af05f8da91a1a04.tar.zst \
#     --tasks-url  https://.../lifeworld-en-compliance.tar.zst
#
#   # From local files or directories already copied onto this machine:
#   sudo bash scripts/download_assets.sh \
#     --local-bundle /path/to/d84d0945c4fc46c7d427412b5ce7c5b35d75d50c0fa34cd74af05f8da91a1a04.tar.zst \
#     --local-tasks  /path/to/lifeworld-en-compliance[.tar.zst]
set -euo pipefail

STATE=${LIFEWORLD_STATE:-/var/lib/lifeworld}
HF_REPO=""
HF_ENDPOINT=${HF_ENDPOINT:-https://huggingface.co}
BUNDLE_NAME=""
TASKS_NAME="lifeworld-en-compliance.tar.zst"
BUNDLE_URL=""
TASKS_URL=""
LOCAL_BUNDLE=""
LOCAL_TASKS=""
SKIP_VERIFY=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --state) STATE=$2; shift 2 ;;
    --hf-repo) HF_REPO=$2; shift 2 ;;
    --hf-endpoint) HF_ENDPOINT=$2; shift 2 ;;
    --bundle-name) BUNDLE_NAME=$2; shift 2 ;;
    --tasks-name) TASKS_NAME=$2; shift 2 ;;
    --bundle-url) BUNDLE_URL=$2; shift 2 ;;
    --tasks-url) TASKS_URL=$2; shift 2 ;;
    --local-bundle) LOCAL_BUNDLE=$2; shift 2 ;;
    --local-tasks) LOCAL_TASKS=$2; shift 2 ;;
    --skip-verify) SKIP_VERIFY=1; shift ;;
    -h|--help) sed -n 2,33p "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

say() { printf '==> %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

if [[ -z "$HF_REPO" && -z "$BUNDLE_URL" && -z "$TASKS_URL" && -z "$LOCAL_BUNDLE" && -z "$LOCAL_TASKS" ]]; then
  sed -n 2,33p "$0" >&2
  exit 2
fi

if [[ -n "$HF_REPO" ]]; then
  BASE="${HF_ENDPOINT%/}/datasets/${HF_REPO}/resolve/main"
  [[ -z "$BUNDLE_URL" && -n "$BUNDLE_NAME" ]] && BUNDLE_URL="${BASE}/${BUNDLE_NAME}"
  [[ -z "$TASKS_URL" && -n "$TASKS_NAME" ]] && TASKS_URL="${BASE}/${TASKS_NAME}"
fi

mkdir -p "$STATE/bundles" "$STATE/content"

download_file() {
  local url="$1" dest="$2"
  local tmp="${dest}.part"
  say "Downloading $url -> $dest"
  local auth=()
  [[ -n "${HF_TOKEN:-}" ]] && auth=(-H "Authorization: Bearer ${HF_TOKEN}")
  curl -fL --retry 3 --retry-delay 3 "${auth[@]}" -o "$tmp" "$url"
  mv -f "$tmp" "$dest"
}

verify_bundle() {
  local path="$1"
  local base
  base=$(basename "$path")
  [[ "$base" =~ ^([0-9a-f]{64})\.tar\.zst$ ]] || die "bundle must be named <sha256>.tar.zst: $base"
  local expected="${BASH_REMATCH[1]}"
  if [[ "$SKIP_VERIFY" -eq 0 ]]; then
    say "Verifying SHA-256 of $base"
    local actual
    actual=$(sha256sum "$path" | awk '{print $1}')
    [[ "$actual" == "$expected" ]] || die "SHA-256 mismatch for $path (expected $expected, got $actual)"
  fi
  say "Guest runtime bundle ready: $path"
}

# 1. Guest Desktop Runtime Bundle
if [[ -n "$LOCAL_BUNDLE" ]]; then
  [[ -f "$LOCAL_BUNDLE" ]] || die "local bundle not found: $LOCAL_BUNDLE"
  dest="$STATE/bundles/$(basename "$LOCAL_BUNDLE")"
  if [[ "$(realpath "$LOCAL_BUNDLE")" != "$(realpath -m "$dest")" ]]; then
    say "Copying $LOCAL_BUNDLE -> $dest"
    cp -f "$LOCAL_BUNDLE" "$dest"
  fi
  verify_bundle "$dest"
elif [[ -n "$BUNDLE_URL" ]]; then
  fname=$(basename "${BUNDLE_URL%%\?*}")
  dest="$STATE/bundles/$fname"
  if [[ -f "$dest" ]]; then
    say "Bundle already present: $dest"
  else
    download_file "$BUNDLE_URL" "$dest"
  fi
  verify_bundle "$dest"
fi

# 2. Example Task Registry
install_tasks_archive() {
  local archive="$1"
  command -v zstd >/dev/null 2>&1 || die "zstd is required to extract $archive (install with: apt-get install -y zstd or yum install -y zstd)"
  say "Extracting $archive -> $STATE/content/"
  zstd -dc "$archive" | tar -xf - -C "$STATE/content"
  say "Task registry installed under $STATE/content/"
}

if [[ -n "$LOCAL_TASKS" ]]; then
  if [[ -d "$LOCAL_TASKS" ]]; then
    target="$STATE/content/$(basename "$LOCAL_TASKS")"
    if [[ "$(realpath "$LOCAL_TASKS")" != "$(realpath -m "$target")" ]]; then
      say "Copying task registry directory $LOCAL_TASKS -> $target"
      rm -rf "$target"
      cp -r "$LOCAL_TASKS" "$target"
    fi
    say "Task registry ready: $target"
  elif [[ -f "$LOCAL_TASKS" ]]; then
    install_tasks_archive "$LOCAL_TASKS"
  else
    die "local tasks path not found: $LOCAL_TASKS"
  fi
elif [[ -n "$TASKS_URL" ]]; then
  tmp_archive=$(mktemp "${TMPDIR:-/tmp}/lifeworld-tasks.XXXXXX.tar.zst")
  trap 'rm -f -- "$tmp_archive"' EXIT
  download_file "$TASKS_URL" "$tmp_archive"
  install_tasks_archive "$tmp_archive"
fi

say "Done. Start the local platform with: sudo bash scripts/start_platform.sh"
