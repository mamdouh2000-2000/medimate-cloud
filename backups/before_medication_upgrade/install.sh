#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

if [[ "${EUID}" -eq 0 ]]; then
  echo "Run this script as the normal Raspberry Pi user, not with sudo."
  exit 1
fi

sudo apt-get update
sudo apt-get install -y python3-full python3-venv python3-dev i2c-tools \
  libportaudio2 portaudio19-dev rpicam-apps

sudo usermod -aG i2c,video,audio "$USER" || true

python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip wheel
.venv/bin/pip install -r requirements-pi.txt

if [[ ! -f .env ]]; then
  cp .env.example .env
  chmod 600 .env
  echo "Created .env. Add your API keys locally: nano .env"
fi

mkdir -p data captures exports logs backups .secrets
chmod 700 .secrets data captures exports logs backups
.venv/bin/python - <<'PY'
from app.storage import CareStore
CareStore().close()
print("Local encrypted database initialized.")
PY

cat <<'MSG'

Installation finished. You may need to log out/in or reboot for i2c/video/audio group permissions.
Next:
  1) Enable I2C with: sudo raspi-config
  2) Confirm your board wiring in hardware/README_WIRING_AR.md
  3) Edit API keys: nano .env
  4) Run diagnostics: .venv/bin/python main.py --test all
  5) Start local monitoring: .venv/bin/python main.py --run
  6) Start with Gemini Live too: .venv/bin/python main.py --run --voice

No sensor has been physically validated by this installer.
MSG
