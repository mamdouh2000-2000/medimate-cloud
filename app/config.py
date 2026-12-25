from __future__ import annotations
import os
import shlex
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]


def load_env(path: Path | None = None) -> None:
    """Tiny .env loader; existing process environment always wins."""
    env_path = path or BASE_DIR / ".env"
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        if not key.replace("_", "").isalnum() or not key:
            continue
        if key not in os.environ:
            try:
                parsed = shlex.split(value.strip(), posix=True)
                os.environ[key] = parsed[0] if parsed else ""
            except ValueError:
                os.environ[key] = value.strip().strip("\"'")


def env_int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)), 0)


def env_float(name: str) -> float | None:
    value = os.getenv(name, "").strip()
    return float(value) if value else None


def path_env(name: str, default: str) -> Path:
    p = Path(os.getenv(name, default))
    return p if p.is_absolute() else BASE_DIR / p


load_env()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_LIVE_MODEL = os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live").strip()
GEMINI_VOICE = os.getenv("GEMINI_VOICE", "Puck").strip()
CODECRAFT_API_KEY = os.getenv("CODECRAFT_API_KEY", "").strip()
CODECRAFT_BASE_URL = os.getenv("CODECRAFT_BASE_URL", "https://codecraftapi.com/v1").rstrip("/")
CODECRAFT_VISION_MODEL = os.getenv("CODECRAFT_VISION_MODEL", "gpt-5.6-luna").strip()
I2C_BUS = env_int("I2C_BUS", 1)
MPU6050_ADDRESS = env_int("MPU6050_ADDRESS", 0x68)
MAX30102_ADDRESS = env_int("MAX30102_ADDRESS", 0x57)
LCD_I2C_ADDRESS = env_int("LCD_I2C_ADDRESS", 0x27)
LCD_COLS = env_int("LCD_COLS", 16)
LCD_ROWS = env_int("LCD_ROWS", 2)
NFC_DRIVER = os.getenv("NFC_DRIVER", "pn532_i2c").strip().lower()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
ALERTS_ENABLED = os.getenv("ALERTS_ENABLED", "false").lower() in {"1", "true", "yes"}
SAVE_TRANSCRIPTS = os.getenv("SAVE_TRANSCRIPTS", "false").lower() in {"1", "true", "yes"}
DATA_DIR = path_env("DATA_DIR", "data")
CAPTURE_DIR = path_env("CAPTURE_DIR", "captures")
LOG_DIR = path_env("LOG_DIR", "logs")
EXPORT_DIR = path_env("EXPORT_DIR", "exports")
DB_PATH = DATA_DIR / "careband.sqlite3"
SECRET_DIR = BASE_DIR / ".secrets"
