from __future__ import annotations
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from app.config import CAPTURE_DIR


def capture_photo(prefix: str = "device") -> Path:
    executable = shutil.which("rpicam-still") or shutil.which("libcamera-still")
    if not executable:
        raise RuntimeError("Camera command not found. Install rpicam-apps and check the camera cable/module.")
    CAPTURE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output = CAPTURE_DIR / f"{prefix}_{stamp}.jpg"
    result = subprocess.run([
        executable, "--nopreview", "--immediate", "--timeout", "500",
        "--width", "1280", "--height", "720", "--quality", "85", "-o", str(output)
    ], capture_output=True, text=True, timeout=35)
    if result.returncode or not output.exists() or output.stat().st_size < 1000:
        raise RuntimeError((result.stderr or result.stdout or "Camera capture failed").strip())
    return output
