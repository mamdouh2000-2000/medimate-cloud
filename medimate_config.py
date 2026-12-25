#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MediMate v2 — Central Configuration, Wake/Stop Words & Escalation Settings."""
from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
LOGS_DIR = BASE_DIR / "logs"
SENSOR_LOGS_DIR = LOGS_DIR / "sensor_jsonl"
MODELS_DIR = BASE_DIR / "models"
REPORTS_DIR = BASE_DIR / "reports"
CAPTURES_DIR = BASE_DIR / "captures"
EXPORTS_DIR = BASE_DIR / "exports"
ENV_FILE = BASE_DIR / ".env"

for _d in (DATA_DIR, LOGS_DIR, SENSOR_LOGS_DIR, MODELS_DIR, REPORTS_DIR, CAPTURES_DIR, EXPORTS_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def load_project_env() -> None:
    if not ENV_FILE.is_file():
        return
    try:
        for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            key, val = line.split("=", 1)
            key, val = key.strip(), val.strip()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                continue
            if key not in os.environ:
                try:
                    parsed = shlex.split(val, posix=True)
                    os.environ[key] = parsed[0] if parsed else ""
                except ValueError:
                    os.environ[key] = val.strip("\"'")
    except OSError:
        pass


load_project_env()

BRAND_NAME = os.getenv("BRAND_NAME", "MediMate").strip()
BRAND_BADGE = os.getenv("BRAND_BADGE", "MM").strip()
BRAND_SUBTITLE = os.getenv(
    "BRAND_SUBTITLE",
    "Smart Wearable Glove for Medication Adherence Using Voice-Guided AI and Computer Vision",
).strip()

MODEL_PATH = MODELS_DIR / "medimate_model.joblib"
FAST_FOREST_PY = MODELS_DIR / "fast_forest.py"
CAL_PATH = DATA_DIR / "calibration.json"
META_PATH = DATA_DIR / "states_metadata.json"
DATASET_CSV_PATH = DATA_DIR / "medimate_multistate_dataset.csv"
REAL_CSV_PATH = DATA_DIR / "medimate_real_dataset.csv"
STATE_JSON_PATH = DATA_DIR / "latest_state.json"
COMMAND_JSON_PATH = DATA_DIR / "command.json"
CONFIG_JSON_PATH = DATA_DIR / "medimate_config.json"
RUNTIME_LOG_CSV = LOGS_DIR / "runtime_telemetry.csv"
DB_PATH = DATA_DIR / "careband.sqlite3"

I2C_BUS = int(os.getenv("I2C_BUS", "1"), 0)
MPU_ADDR = int(os.getenv("MPU6050_ADDRESS", "0x68"), 0)
MAX_ADDR = int(os.getenv("MAX30102_ADDRESS", "0x57"), 0)
LCD_ADDR = int(os.getenv("LCD_I2C_ADDRESS", "0x27"), 0)
LCD_COLS = int(os.getenv("LCD_COLS", "16"), 0)
LCD_ROWS = int(os.getenv("LCD_ROWS", "2"), 0)

SENSOR_SAMPLE_HZ = 50.0
SENSOR_PERIOD = 1.0 / SENSOR_SAMPLE_HZ
CALIBRATION_SECONDS = float(os.getenv("CALIBRATION_SECONDS", "15.0"))
MAX_CHIP_MODE = os.getenv("MAX_CHIP_MODE", "auto").strip()
MAX30100_IR_THRESH = int(os.getenv("MAX30100_IR_THRESH", "8000"))
MAX30100_RED_THRESH = int(os.getenv("MAX30100_RED_THRESH", "4000"))
MAX30102_IR_THRESH = int(os.getenv("MAX30102_IR_THRESH", "15000"))
MAX30102_RED_THRESH = int(os.getenv("MAX30102_RED_THRESH", "8000"))

CAMERA_TIMEOUT_MS = int(os.getenv("CAMERA_TIMEOUT_MS", "1500"))
MAX_IMAGE_BYTES = 12 * 1024 * 1024

LOOP_INTERVAL_S = 0.5
STATE_DEBOUNCE_TICKS = 2
ALERT_REPEAT_COOLDOWN_S = 45.0

# Missed-Dose Escalation Timings
REMINDER_REPEAT_MINUTES = int(os.getenv("REMINDER_REPEAT_MINUTES", "15"))
MISSED_DOSE_MINUTES = int(os.getenv("MISSED_DOSE_MINUTES", "30"))

# Audio & Wake-Word Standby (Headphones mode — NO anti-echo)
AUDIO_IN_RATE = 16000
AUDIO_OUT_RATE = 24000
MIC_DEVICE = None
SPEAKER_DEVICE = None

WAKE_RMS_THRESHOLD = int(os.getenv("WAKE_RMS_THRESHOLD", "450"))
WAKE_SILENCE_END_S = float(os.getenv("WAKE_SILENCE_END_S", "0.75"))
WAKE_MAX_CLIP_S = float(os.getenv("WAKE_MAX_CLIP_S", "3.6"))

WAKE_WORDS = [
    "medimate", "medi mate", "med mate", "medmate", "medi", "mate",
    "hey medimate", "hi medimate", "hello medimate",
    "assistant", "my assistant", "hey assistant",
    "doctor", "hey doctor", "nurse", "coach",
    "wake up", "hello", "hey", "hi",
    "ميدي ميت", "ميديميت", "ميد ميت", "ميدي", "يا ميدي", "يا ميدي ميت",
    "اسيستنت", "أسيستنت", "يا اسيستنت", "مساعد", "يا مساعد",
    "دكتور", "يا دكتور", "اصحى", "اصحي", "افتح", "ابدأ", "ابدا", "الو", "ألو",
]

STOP_WORDS = [
    "stop", "stop listening", "stop session", "go to sleep", "sleep",
    "standby", "standby mode", "disconnect", "goodbye", "bye medimate", "pause voice",
    "ستوب", "توقف", "وقف", "وقف الجلسة", "وقف الصوت", "اقفل الصوت",
    "نام", "وضع السكون", "سكون", "كفاية", "مع السلامة", "افصل",
]

GEMINI_LIVE_MODELS = [
    m
    for m in (
        os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live").strip(),
        "gemini-2.5-flash-native-audio-preview-12-2025",
        "gemini-2.5-flash-native-audio-preview-09-2025",
    )
    if m
]
GEMINI_VISION_MODEL = os.getenv("GEMINI_VISION_MODEL", "gemini-2.5-flash").strip()
GEMINI_INFO_MODEL = os.getenv("GEMINI_INFO_MODEL", "gemini-2.5-flash").strip()
GEMINI_VOICE_NAME = os.getenv("GEMINI_VOICE", "Puck").strip()
GOOGLE_GENAI_API_VERSION = os.getenv("GOOGLE_GENAI_API_VERSION", "v1beta").strip()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
DAILY_REPORT_TIME = os.getenv("DAILY_REPORT_TIME", "22:00").strip()

HTTP_PORT = int(os.getenv("HTTP_PORT", "8080"))
WS_PORT = int(os.getenv("WS_PORT", "8765"))


def load_api_key() -> str:
    if CONFIG_JSON_PATH.exists():
        try:
            saved = json.loads(CONFIG_JSON_PATH.read_text(encoding="utf-8"))
            k = str(saved.get("api_key") or "").strip()
            if k:
                return k
        except Exception:
            pass
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if key:
        return key
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "GEMINI_API_KEY":
                return v.strip().strip('"').strip("'")
    return ""


def save_runtime_config(patch: dict) -> dict:
    saved = {}
    if CONFIG_JSON_PATH.exists():
        try:
            saved = json.loads(CONFIG_JSON_PATH.read_text(encoding="utf-8"))
        except Exception:
            saved = {}
    for k, v in patch.items():
        if k == "api_key":
            val = str(v or "").strip()
            if val and val != "********":
                saved["api_key"] = val
        else:
            saved[k] = v
    CONFIG_JSON_PATH.write_text(json.dumps(saved, indent=2, ensure_ascii=False), encoding="utf-8")
    return saved


def load_telegram_credentials():
    saved = {}
    if CONFIG_JSON_PATH.exists():
        try:
            saved = json.loads(CONFIG_JSON_PATH.read_text(encoding="utf-8"))
        except Exception:
            saved = {}
    tok = str(saved.get("telegram_bot_token") or TELEGRAM_BOT_TOKEN or "").strip()
    cid = str(saved.get("telegram_chat_id") or TELEGRAM_CHAT_ID or "").strip()
    return tok, cid

def load_voice_name() -> str:
    if CONFIG_JSON_PATH.exists():
        try:
            saved = json.loads(CONFIG_JSON_PATH.read_text(encoding="utf-8"))
            v = str(saved.get("voice_name") or "").strip()
            if v:
                return v
        except Exception:
            pass
    return GEMINI_VOICE_NAME
