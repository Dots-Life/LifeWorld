#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ICON_ROOT="/usr/local/share/icons/hicolor/scalable/apps"

# Apply to vendor launchers so reopening Chrome from its ordinary icon,
# xdg-open, or the command line keeps the image-managed update policy.
python3 "$ROOT/browser_policy.py"
APP_IDS=(
  bank
  docs
  fabric
  factory
  food
  gov
  insurance
  maps
  medical
  reno
  shop
  studio
  taxi
  travel
  ugc
  visa
)

install -d -o root -g root -m 0755 "$ICON_ROOT"
for app_id in "${APP_IDS[@]}"; do
  source_icon="$ROOT/icons/$app_id.svg"
  if [[ ! -f "$source_icon" ]]; then
    echo "missing desktop application icon: $source_icon" >&2
    exit 1
  fi
  install -o root -g root -m 0644 "$source_icon" "$ICON_ROOT/application-$app_id.svg"
done

if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t /usr/local/share/icons/hicolor >/dev/null 2>&1 || true
fi

# Product clients have explicit runtime ABIs and no per-Trial pip/npm downloads.
# These dependencies are installed only while constructing the desktop image.
if [[ "$(uname -sm)" != "Linux x86_64" ]]; then
  echo "product clients require Linux x86_64" >&2
  exit 1
fi
case "${1:-}" in
  --image-build)
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3.10 python3-tk python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1
    ;;
  "") ;;
  *) echo "unsupported installation option" >&2; exit 1 ;;
esac
CLIENT_RUNTIME=/usr/local/lib/product-clients
install -d -o root -g root -m 0755 "$CLIENT_RUNTIME"
for file in client_runtime.py product_client.py install_client.py; do
  install -o root -g root -m 0644 "$ROOT/$file" "$CLIENT_RUNTIME/$file"
done
if [[ "${1:-}" == --image-build ]]; then
  /usr/bin/python3 "$CLIENT_RUNTIME/client_runtime.py" --probe python-tk
  /usr/bin/python3 "$CLIENT_RUNTIME/client_runtime.py" --probe gtk-webkit
fi
