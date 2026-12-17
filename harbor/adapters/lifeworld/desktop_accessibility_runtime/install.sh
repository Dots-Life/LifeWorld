#!/usr/bin/env bash
set -euo pipefail

SOURCE_ROOT="${DESKTOP_ACCESSIBILITY_SOURCE_ROOT:-/opt/cua-server}"
INSTALL_ROOT="${DESKTOP_ACCESSIBILITY_INSTALL_ROOT:-/usr/local/libexec/desktop-accessibility-runtime}"
CONTROL_USER="${DESKTOP_ACCESSIBILITY_USER:-desktop-accessibility}"
CONTROL_GROUP="${DESKTOP_ACCESSIBILITY_GROUP:-desktop-control}"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "install.sh must run as root" >&2
  exit 1
fi
if [[ ! -d "$SOURCE_ROOT/.venv" ]]; then
  echo "desktop accessibility source venv is missing: $SOURCE_ROOT/.venv" >&2
  exit 1
fi
if ! id -u "$CONTROL_USER" >/dev/null 2>&1; then
  echo "desktop accessibility user is missing: $CONTROL_USER" >&2
  exit 1
fi
if ! getent group "$CONTROL_GROUP" >/dev/null; then
  echo "desktop accessibility group is missing: $CONTROL_GROUP" >&2
  exit 1
fi

source_python="$(readlink -f "$SOURCE_ROOT/.venv/bin/python")"
if [[ ! -x "$source_python" ]]; then
  echo "desktop accessibility source interpreter is not executable" >&2
  exit 1
fi
python_root="$(dirname "$(dirname "$source_python")")"
python_name="$(basename "$source_python")"
if [[ ! -d "$python_root/lib" || ! -x "$python_root/bin/$python_name" ]]; then
  echo "desktop accessibility Python distribution is incomplete: $python_root" >&2
  exit 1
fi

install_parent="$(dirname "$INSTALL_ROOT")"
install -d -o root -g root -m 0755 "$install_parent"
staging="$(mktemp -d "$install_parent/.desktop-accessibility-runtime.XXXXXX")"
backup="${INSTALL_ROOT}.previous"
activated=0
cleanup() {
  rm -rf "$staging"
  if [[ "$activated" -eq 1 ]]; then
    rm -rf "$INSTALL_ROOT"
    if [[ -e "$backup" ]]; then
      mv "$backup" "$INSTALL_ROOT"
    fi
  fi
}
trap cleanup EXIT

install -d -o root -g root -m 0750 "$staging/python" "$staging/server"
cp -a --reflink=auto "$python_root/." "$staging/python/"
cp -a --reflink=auto "$SOURCE_ROOT/." "$staging/server/"

for name in python python3 "$python_name"; do
  rm -f "$staging/server/.venv/bin/$name"
  ln -s "$INSTALL_ROOT/python/bin/$python_name" "$staging/server/.venv/bin/$name"
done

pyvenv="$staging/server/.venv/pyvenv.cfg"
if [[ ! -f "$pyvenv" ]]; then
  echo "desktop accessibility pyvenv.cfg is missing" >&2
  exit 1
fi
sed -i \
  -e "s|^home = .*|home = $INSTALL_ROOT/python/bin|" \
  -e "s|^executable = .*|executable = $INSTALL_ROOT/python/bin/$python_name|" \
  -e "s|^command = .*|command = $INSTALL_ROOT/python/bin/$python_name -m venv $INSTALL_ROOT/server/.venv|" \
  "$pyvenv"

while IFS= read -r -d '' script; do
  if head -n 1 "$script" | grep -Eq '^#!.*python([0-9.]*)?$'; then
    sed -i "1c#!$INSTALL_ROOT/server/.venv/bin/python" "$script"
  fi
done < <(find "$staging/server/.venv/bin" -maxdepth 1 -type f -print0)

if find "$staging" -type l -lname '/home/*' -print -quit | grep -q .; then
  echo "desktop accessibility runtime retains a user-home symlink" >&2
  exit 1
fi

chown -R root:"$CONTROL_GROUP" "$staging"
find "$staging" -type d -exec chmod u=rwx,g=rx,o= {} +
find "$staging" -type f -exec chmod u=rwX,g=rX,o= {} +
if find "$staging" -xdev ! -type l -perm /022 -print -quit | grep -q .; then
  echo "desktop accessibility runtime retains a writable artifact" >&2
  exit 1
fi

rm -rf "$backup"
if [[ -e "$INSTALL_ROOT" ]]; then
  mv "$INSTALL_ROOT" "$backup"
fi
mv "$staging" "$INSTALL_ROOT"
activated=1
runuser -u "$CONTROL_USER" -- /bin/bash -c \
  "cd '$INSTALL_ROOT/server' && exec '$INSTALL_ROOT/server/.venv/bin/python' -c 'import importlib.util; raise SystemExit(importlib.util.find_spec(\"computer_server\") is None)'"
rm -rf "$backup"
activated=0
trap - EXIT
