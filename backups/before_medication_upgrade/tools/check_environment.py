#!/usr/bin/env python3
from __future__ import annotations
import importlib.util
import shutil
import sys
from pathlib import Path
BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))
from app.config import GEMINI_API_KEY, CODECRAFT_API_KEY

mods = ["numpy", "sounddevice", "google.genai", "smbus2", "cryptography", "xlsxwriter", "adafruit_pn532.i2c", "board"]
for mod in mods:
    try:
        found = importlib.util.find_spec(mod) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        found = False
    print(f"{'OK' if found else 'MISSING'}  {mod}")
for cmd in ["rpicam-still", "i2cdetect", "arecord", "aplay", "lsblk", "df"]:
    print(f"{'OK' if shutil.which(cmd) else 'MISSING'}  {cmd}")
print("GEMINI_API_KEY:", "configured" if GEMINI_API_KEY else "missing")
print("CODECRAFT_API_KEY:", "configured" if CODECRAFT_API_KEY else "missing")
print("Project:", BASE_DIR)

print("\nStorage devices (lsblk):")
if shutil.which("lsblk"):
    import subprocess
    result = subprocess.run(["lsblk", "-o", "NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT"], capture_output=True, text=True, timeout=10)
    print(result.stdout.strip() or result.stderr.strip())
