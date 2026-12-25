#!/usr/bin/env bash
set -euo pipefail
mkdir -p "$HOME/.config/systemd/user"
cp -v "$HOME/NEXTRONIC_CareBand/medimate.service" "$HOME/.config/systemd/user/medimate.service"
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now medimate.service
echo ""
echo "[OK] MediMate auto-start service installed & running!"
echo "Check status : systemctl --user status medimate.service"
echo "Live logs    : journalctl --user -u medimate.service -f"
echo "Stop service : systemctl --user stop medimate.service"
