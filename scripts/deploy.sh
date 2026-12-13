#!/usr/bin/env bash
# Usage:
#   scripts/deploy.sh local          install into ~/homebrew/plugins/bt-autoconnect (uses sudo)
#   scripts/deploy.sh user@host      install over ssh into /home/deck/homebrew/plugins/bt-autoconnect
#
# Environment:
#   DECKY_HOME   remote Decky home (default: /home/deck/homebrew)
#
# For a remote target the ssh user must be root or have passwordless sudo, since
# the plugins directory is root-owned and plugin_loader is restarted via systemctl.
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
  echo "Do not run this as root; the script asks for sudo when it needs it." >&2
  exit 1
fi

TARGET="${1:-}"
if [ -z "$TARGET" ]; then
  echo "Usage: $0 <local|user@host>" >&2
  exit 2
fi

cd "$(dirname "$0")/.."
pnpm build

rm -rf out/bt-autoconnect
mkdir -p out/bt-autoconnect
cp -r plugin.json package.json main.py dist py_modules out/bt-autoconnect/
find out/bt-autoconnect -name __pycache__ -type d -prune -exec rm -rf {} +

printf 'This restarts the Steam UI on %s. Continue? [y/N] ' "$TARGET"
read -r ans
[ "$ans" = "y" ] || { echo "Cancelled."; exit 1; }

if [ "$TARGET" = "local" ]; then
  DEST="$HOME/homebrew/plugins/bt-autoconnect/"
  sudo rsync -a --delete out/bt-autoconnect/ "$DEST"
  sudo systemctl restart plugin_loader
else
  REMOTE_HOME="${DECKY_HOME:-/home/deck/homebrew}"
  DEST="$REMOTE_HOME/plugins/bt-autoconnect/"
  RSYNC_PATH="rsync"
  RUN=""
  if [ "${TARGET%%@*}" != "root" ]; then
    RSYNC_PATH="sudo rsync"
    RUN="sudo "
  fi
  rsync -a --delete --rsync-path="$RSYNC_PATH" out/bt-autoconnect/ "$TARGET:$DEST"
  ssh "$TARGET" "${RUN}systemctl restart plugin_loader"
fi
