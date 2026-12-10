#!/usr/bin/env bash
# Remove workstation-suite integration. Data is kept unless --purge.
set -euo pipefail

HOME_DIR="${HOME:?HOME is not set}"
BIN_DIR="$HOME_DIR/.local/bin"
SYSTEMD_DIR="$HOME_DIR/.config/systemd/user"
EXT_DIR="$HOME_DIR/.local/share/gnome-shell/extensions"
CONF_DIR="$HOME_DIR/.config/workstation-suite"
STATE_DIR="${XDG_STATE_HOME:-$HOME_DIR/.local/state}/workstation-suite"
DATA_DIR="${XDG_DATA_HOME:-$HOME_DIR/.local/share}/workstation-suite"

PURGE=0
YES=0
for arg in "$@"; do
  case "$arg" in
    --purge) PURGE=1 ;;
    --yes|-y) YES=1 ;;
    -h|--help) echo "usage: bash uninstall.sh [--purge] [--yes]"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

if [ "${EUID:-$(id -u)}" -eq 0 ]; then
  echo "run uninstall.sh as your user, not root." >&2
  exit 1
fi

if [ "$PURGE" -eq 1 ] && [ "$YES" -eq 0 ]; then
  printf 'Delete all workstation-suite config, state, reports, snapshots and honeytokens? [y/N] '
  read -r answer
  case "$answer" in
    y|Y|yes|YES) ;;
    *) echo "keeping data"; PURGE=0 ;;
  esac
fi

if command -v systemctl >/dev/null 2>&1; then
  for unit in workstation-guardian.service workstation-netrec.service workstation-honey.service workstation-khonshu.service; do
    systemctl --user stop "$unit" >/dev/null 2>&1 || true
    systemctl --user disable "$unit" >/dev/null 2>&1 || true
    rm -f "$SYSTEMD_DIR/$unit"
  done
  systemctl --user daemon-reload || true
  echo "✓ services removed"
fi

if command -v gnome-extensions >/dev/null 2>&1; then
  gnome-extensions disable guardian@chiragk >/dev/null 2>&1 || true
  gnome-extensions disable context-workspaces@chiragk >/dev/null 2>&1 || true
  gnome-extensions disable khonshu@chiragk >/dev/null 2>&1 || true
fi
if command -v python3 >/dev/null 2>&1 && python3 -c 'import gi' >/dev/null 2>&1; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  python3 "$SCRIPT_DIR/scripts/enable-extensions.py" --remove >/dev/null 2>&1 || true
  python3 "$SCRIPT_DIR/scripts/install-keybindings.py" --remove >/dev/null 2>&1 || true
fi
rm -rf "$EXT_DIR/guardian@chiragk" "$EXT_DIR/context-workspaces@chiragk" "$EXT_DIR/khonshu@chiragk"
echo "✓ GNOME extensions removed (panel icons disappear on next login)"
rm -f "$HOME_DIR/.local/share/applications/org.chiragk.Khonshu.desktop"
rm -f "$HOME_DIR/.local/share/icons/hicolor/scalable/apps/org.chiragk.Khonshu.svg"
echo "✓ desktop entry + icon removed"

ZSHRC="$HOME_DIR/.zshrc"
if [ -f "$ZSHRC" ] && grep -q 'workstation-suite' "$ZSHRC"; then
  cp "$ZSHRC" "$ZSHRC.ws-uninstall-backup"
  tmp="$(mktemp)"
  grep -v -e 'workstation-suite shell integration' \
          -e 'workstation-suite/ws\.zsh' "$ZSHRC" > "$tmp" || true
  mv "$tmp" "$ZSHRC"
  echo "✓ zsh hooks removed (backup: $ZSHRC.ws-uninstall-backup)"
fi
rm -f "$CONF_DIR/ws.zsh"

rm -f "$BIN_DIR/ws"
echo "✓ ws launcher removed"

if [ "$PURGE" -eq 1 ]; then
  rm -rf "$CONF_DIR" "$STATE_DIR" "$DATA_DIR"
  echo "✓ config, state, reports, snapshots and honeytokens deleted"
else
  echo "  data kept in:"
  echo "    $CONF_DIR"
  echo "    $STATE_DIR"
  echo "    $DATA_DIR"
  echo "  rerun with --purge to delete it"
fi

echo "✓ uninstalled (the project checkout was not touched)"
