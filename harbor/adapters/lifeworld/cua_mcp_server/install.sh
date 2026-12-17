#!/usr/bin/env bash
# Image-build entry point. Runtime processes remain ordinary user processes.
set -euo pipefail
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR=/usr/local/libexec/xdg-desktop-bridge
[[ "$(id -u)" == 0 ]]
install -d -o root -g root -m 0755 "$INSTALL_DIR" "$INSTALL_DIR/src"
install -o root -g root -m 0644 "$SOURCE_DIR/package.json" "$SOURCE_DIR/package-lock.json" "$INSTALL_DIR/"
install -o root -g root -m 0644 "$SOURCE_DIR"/src/*.js "$INSTALL_DIR/src/"
npm --prefix "$INSTALL_DIR" ci --omit=dev --ignore-scripts
launcher_binary="$(mktemp)"
trap 'rm -f "$launcher_binary"' EXIT
cc -O2 -Wall -Wextra -Werror "$SOURCE_DIR/desktop_control_mcp.c" -o "$launcher_binary"
install -o root -g root -m 0755 "$launcher_binary" /usr/local/bin/xdg-desktop-bridge
