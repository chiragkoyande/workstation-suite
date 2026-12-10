#!/usr/bin/env bash
# Install workstation-suite: CLI, shell hooks, user services, GNOME extensions.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOME_DIR="${HOME:?HOME is not set}"
BIN_DIR="$HOME_DIR/.local/bin"
SYSTEMD_DIR="$HOME_DIR/.config/systemd/user"
EXT_DIR="$HOME_DIR/.local/share/gnome-shell/extensions"
CONF_DIR="$HOME_DIR/.config/workstation-suite"

WITH_KEYBINDINGS=0
WITH_SERVICES=1
WITH_EXTENSIONS=1
WITH_SHELL=1
WITH_VOICE=0

usage() {
  cat <<'EOF'
usage: bash install.sh [options]

  --keybindings     install GNOME shortcuts (Super+Shift+V/D/G/J)
  --voice           download Khonshu local voice + whisper small.en (~530 MB)
  --no-services     skip systemd user services
  --no-extensions   skip GNOME shell extensions
  --no-shell        skip zsh integration
  -h, --help        this help
EOF
}

for arg in "$@"; do
  case "$arg" in
    --keybindings) WITH_KEYBINDINGS=1 ;;
    --voice) WITH_VOICE=1 ;;
    --no-services) WITH_SERVICES=0 ;;
    --no-extensions) WITH_EXTENSIONS=0 ;;
    --no-shell) WITH_SHELL=0 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $arg" >&2; usage; exit 2 ;;
  esac
done

if [ "${EUID:-$(id -u)}" -eq 0 ]; then
  echo "install.sh must run as your user (it installs into \$HOME)." >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 is required." >&2
  exit 1
fi

echo "== workstation-suite =="
echo "   repo: $ROOT"

mkdir -p "$BIN_DIR" "$CONF_DIR" "$EXT_DIR"
chmod +x "$ROOT/bin/ws"
ln -sfn "$ROOT/bin/ws" "$BIN_DIR/ws"
echo "✓ ws -> $BIN_DIR/ws"

# ---- initialize data/config first so services have what they need ----------
"$BIN_DIR/ws" init

# ---- Khonshu local speech models ------------------------------------------
if [ "$WITH_VOICE" -eq 1 ]; then
  echo "== Khonshu voice setup =="
  if ! "$BIN_DIR/ws" khonshu setup; then
    echo "! voice setup incomplete; run: ws khonshu setup"
  fi
fi

# ---- zsh integration -------------------------------------------------------
if [ "$WITH_SHELL" -eq 1 ]; then
  if command -v zsh >/dev/null 2>&1; then
    install -Dm644 "$ROOT/zsh/ws.zsh" "$CONF_DIR/ws.zsh"
    ZSHRC="$HOME_DIR/.zshrc"
    touch "$ZSHRC"
    if ! grep -q 'workstation-suite/ws.zsh' "$ZSHRC"; then
      {
        echo ""
        echo "# workstation-suite shell integration"
        echo '[ -f "$HOME/.config/workstation-suite/ws.zsh" ] && source "$HOME/.config/workstation-suite/ws.zsh"'
      } >> "$ZSHRC"
      echo "✓ zsh hooks added to ~/.zshrc (open a new terminal)"
    else
      echo "✓ zsh hooks already sourced in ~/.zshrc"
    fi
  else
    echo "! zsh not found; skipping shell hooks"
  fi
fi

# ---- user services ---------------------------------------------------------
if [ "$WITH_SERVICES" -eq 1 ]; then
  if command -v systemctl >/dev/null 2>&1; then
    install -Dm644 "$ROOT/systemd/"*.service "$SYSTEMD_DIR/"
    systemctl --user daemon-reload || true
    for unit in workstation-guardian.service workstation-netrec.service workstation-honey.service workstation-khonshu.service; do
      systemctl --user enable "$unit" >/dev/null 2>&1 || true
      if ! systemctl --user restart "$unit" >/dev/null 2>&1; then
        echo "! could not start $unit (check: journalctl --user -u $unit -n 30)"
      else
        echo "✓ $unit running"
      fi
    done
  else
    echo "! systemctl not found; skipping services"
  fi
fi

# ---- GNOME extensions ------------------------------------------------------
if [ "$WITH_EXTENSIONS" -eq 1 ]; then
  for ext in guardian@chiragk context-workspaces@chiragk khonshu@chiragk; do
    mkdir -p "$EXT_DIR/$ext"
    cp -f "$ROOT/gnome-extensions/$ext/metadata.json" "$EXT_DIR/$ext/"
    cp -f "$ROOT/gnome-extensions/$ext/extension.js" "$EXT_DIR/$ext/"
    if [ -f "$ROOT/gnome-extensions/$ext/stylesheet.css" ]; then
      cp -f "$ROOT/gnome-extensions/$ext/stylesheet.css" "$EXT_DIR/$ext/"
    fi
    echo "✓ extension copied: $ext"
  done
  if command -v gnome-extensions >/dev/null 2>&1; then
    gnome-extensions enable guardian@chiragk >/dev/null 2>&1 || true
    gnome-extensions enable context-workspaces@chiragk >/dev/null 2>&1 || true
    gnome-extensions enable khonshu@chiragk >/dev/null 2>&1 || true
  fi
  if python3 -c 'import gi' >/dev/null 2>&1; then
    python3 "$ROOT/scripts/enable-extensions.py" || true
  fi
  echo "! log out and back in once so GNOME loads the new extensions (Wayland)"
fi

# ---- desktop entry + icon ---------------------------------------------------
install -Dm644 "$ROOT/share/icons/hicolor/scalable/apps/org.chiragk.Khonshu.svg" \
  "$HOME_DIR/.local/share/icons/hicolor/scalable/apps/org.chiragk.Khonshu.svg"
install -Dm644 "$ROOT/share/applications/org.chiragk.Khonshu.desktop" \
  "$HOME_DIR/.local/share/applications/org.chiragk.Khonshu.desktop"
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$HOME_DIR/.local/share/applications" >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -q "$HOME_DIR/.local/share/icons/hicolor" >/dev/null 2>&1 || true
fi
echo "✓ desktop entry + icon installed"

# ---- keybindings -----------------------------------------------------------
if [ "$WITH_KEYBINDINGS" -eq 1 ]; then
  if python3 -c 'import gi' >/dev/null 2>&1; then
    python3 "$ROOT/scripts/install-keybindings.py" || echo "! keybindings failed (set them manually in Settings → Keyboard)"
  else
    echo "! PyGObject not available; skipping keybindings"
  fi
fi

cat <<EOF

== done ==
  dashboard : ws dashboard        (Super+Shift+D if keybindings enabled)
  assistant : ws khonshu status   (top-bar ☾ Khonshu)
  talk      : ws khonshu listen   (Super+Shift+V if keybindings enabled)
  health    : ws heal
  guardian  : ws guardian status
  journal   : ws journal report
  netlog    : ws netlog around $(date +%H:%M)
  services  : systemctl --user status workstation-guardian workstation-netrec workstation-honey workstation-khonshu

  Open a new terminal for aliases (??, fix, oops, report, …).
  Log out/in once for the Guardian, Context Workspaces and Khonshu panel extensions.
  If voice models are missing: ws khonshu setup
EOF
