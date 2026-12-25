#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NEXTRONIC CareBand — Complete Medication, Vitals, Vision, Voice & Telegram System.

Combines:
1. Fault-tolerant I2C sensors (MPU6050/6500 motion + 20s auto-calibration & MAX30102 optical pulse)
2. 16x2 I2C LCD live status & medication alerts
3. Raspberry Pi Camera + CodeCraft Vision for medication box/blister identification
4. Gemini Live (gemini-3.8-live) Egyptian Arabic voice companion with function tools
5. Full Medication Scheduler & Adherence Tracker (SQLite + Voice + Telegram)
6. Two-way Telegram Bot (replaces NFC) with inline buttons & automated daily Excel reports
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import math
import mimetypes
import os
import queue
import re
import shlex
import shutil
import sqlite3
import statistics
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import requests
import xlsxwriter
from smbus2 import SMBus, i2c_msg

from app.storage import CareStore

# ============================================================
# 1. CONFIGURATION & ENVIRONMENT
# ============================================================
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CAPTURE_DIR = BASE_DIR / "captures"
EXPORT_DIR = BASE_DIR / "exports"
LOG_DIR = BASE_DIR / "logs"
SENSOR_LOGS_DIR = LOG_DIR / "sensor_jsonl"


def load_project_env() -> None:
    """Load .env variables safely without overriding existing shell variables."""
    env_file = BASE_DIR / ".env"
    if not env_file.is_file():
        return
    try:
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                continue
            if key not in os.environ:
                try:
                    parsed = shlex.split(value, posix=True)
                    os.environ[key] = parsed[0] if parsed else ""
                except ValueError:
                    os.environ[key] = value.strip("\"'")
    except OSError as exc:
        print(f"[Config warning] Could not read .env: {exc}", flush=True)


load_project_env()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_LIVE_MODEL = os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live").strip()
GEMINI_VOICE = os.getenv("GEMINI_VOICE", "Puck").strip()
GOOGLE_API_VERSION = os.getenv("GOOGLE_GENAI_API_VERSION", "v1beta").strip()

CODECRAFT_API_KEY = os.getenv("CODECRAFT_API_KEY", "").strip()
CODECRAFT_BASE_URL = os.getenv("CODECRAFT_BASE_URL", "https://codecraftapi.com/v1").rstrip("/")
CODECRAFT_VISION_MODEL = os.getenv("CODECRAFT_VISION_MODEL", "gpt-5.6-luna").strip()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
DAILY_REPORT_TIME = os.getenv("DAILY_REPORT_TIME", "22:00").strip()

I2C_BUS = int(os.getenv("I2C_BUS", "1"), 0)
MPU6050_ADDRESS = int(os.getenv("MPU6050_ADDRESS", "0x68"), 0)
MAX30102_ADDRESS = int(os.getenv("MAX30102_ADDRESS", "0x57"), 0)
LCD_ADDRESS = int(os.getenv("LCD_I2C_ADDRESS", "0x27"), 0)
LCD_COLS = int(os.getenv("LCD_COLS", "16"), 0)
LCD_ROWS = int(os.getenv("LCD_ROWS", "2"), 0)

CALIBRATION_SECONDS = float(os.getenv("CALIBRATION_SECONDS", "20.0"))
SENSOR_SAMPLE_HZ = 50.0
SENSOR_PERIOD = 1.0 / SENSOR_SAMPLE_HZ
PHOTO_DELAY_SECONDS = max(0, int(os.getenv("PHOTO_DELAY_SECONDS", "3")))
MAX_IMAGE_BYTES = 5 * 1024 * 1024

LCD_LOCK = threading.RLock()


# ============================================================
# 2. I2C LCD DRIVER (SAFE & NON-BLOCKING)
# ============================================================
class I2CLCD:
    ROW_OFFSETS = {
        2: (0x00, 0x40),
        4: (0x00, 0x40, 0x14, 0x54),
    }

    def __init__(self, address: int = LCD_ADDRESS, bus_number: int = I2C_BUS):
        if LCD_ROWS not in self.ROW_OFFSETS:
            raise ValueError("LCD_ROWS must be 2 or 4.")
        if LCD_COLS not in (16, 20):
            raise ValueError("LCD_COLS must be 16 or 20.")
        self.address = address
        self.bus_number = bus_number
        self.rows = LCD_ROWS
        self.cols = LCD_COLS
        self.offsets = self.ROW_OFFSETS[self.rows]
        self.bus: SMBus | None = None
        self.backlight = 0x08
        self.available = False
        self._override_until = 0.0
        self._connect()

    def _connect(self) -> bool:
        try:
            if self.bus:
                try:
                    self.bus.close()
                except Exception:
                    pass
            self.bus = SMBus(self.bus_number)
            time.sleep(0.05)
            self._write_nibble(0x30)
            time.sleep(0.005)
            self._write_nibble(0x30)
            time.sleep(0.001)
            self._write_nibble(0x30)
            self._write_nibble(0x20)
            self.command(0x28 if self.rows > 1 else 0x20)
            self.command(0x0C)
            self.command(0x06)
            self.clear()
            self.available = True
            return True
        except Exception:
            self.available = False
            if self.bus:
                try:
                    self.bus.close()
                except Exception:
                    pass
                self.bus = None
            return False

    def _write(self, value: int) -> None:
        if self.bus is None:
            raise OSError("LCD bus closed")
        self.bus.write_byte(self.address, value | self.backlight)

    def _pulse(self, value: int) -> None:
        self._write(value | 0x04)
        time.sleep(0.0005)
        self._write(value & ~0x04)
        time.sleep(0.0001)

    def _write_nibble(self, nibble: int, rs: int = 0) -> None:
        value = (nibble & 0xF0) | rs
        self._write(value)
        self._pulse(value)

    def _send(self, value: int, rs: int = 0) -> None:
        self._write_nibble(value & 0xF0, rs)
        self._write_nibble((value << 4) & 0xF0, rs)

    def command(self, value: int) -> None:
        self._send(value, 0)
        time.sleep(0.002)

    def write_char(self, value: int) -> None:
        self._send(value, 0x01)

    def clear(self) -> None:
        self.command(0x01)
        time.sleep(0.003)

    @staticmethod
    def _lcd_text(text: Any) -> str:
        return str(text).encode("ascii", errors="replace").decode("ascii")

    def show(self, lines: list[str] | tuple[str, ...], priority_seconds: float = 0.0) -> bool:
        with LCD_LOCK:
            now = time.monotonic()
            if priority_seconds <= 0.0 and now < self._override_until:
                return self.available
            if priority_seconds > 0.0:
                self._override_until = now + priority_seconds

            if not self.available and not self._connect():
                return False
            try:
                for row in range(self.rows):
                    text = self._lcd_text(lines[row] if row < len(lines) else "")
                    text = text[: self.cols].ljust(self.cols)
                    self.command(0x80 | self.offsets[row])
                    for char in text:
                        self.write_char(ord(char))
                return True
            except Exception:
                self.available = False
                return False

    def close(self) -> None:
        with LCD_LOCK:
            if self.bus:
                try:
                    self.clear()
                    self._write(0x00)
                except Exception:
                    pass
                try:
                    self.bus.close()
                except Exception:
                    pass
                self.bus = None
            self.available = False


# ============================================================
# 3. MEDICATION DATABASE & ADHERENCE MANAGER
# ============================================================
class MedicationManager:
    """SQLite-backed medication schedule and dose-tracking manager."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_tables()

    def _init_tables(self) -> None:
        with self.lock, self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS medications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    dosage TEXT NOT NULL DEFAULT '',
                    times_json TEXT NOT NULL DEFAULT '[]',
                    notes TEXT NOT NULL DEFAULT '',
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS medication_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    med_id INTEGER,
                    med_name TEXT NOT NULL,
                    scheduled_day TEXT NOT NULL,
                    scheduled_time TEXT NOT NULL,
                    status TEXT NOT NULL,
                    logged_at TEXT NOT NULL,
                    method TEXT NOT NULL DEFAULT 'manual'
                );
                CREATE INDEX IF NOT EXISTS idx_med_logs_day ON medication_logs(scheduled_day);
                """
            )

    @staticmethod
    def normalize_times(raw_times: str | list[str]) -> list[str]:
        if isinstance(raw_times, list):
            items = raw_times
        else:
            items = re.split(r"[,;\s]+", str(raw_times or "").strip())
        valid: list[str] = []
        for item in items:
            m = re.fullmatch(r"(\d{1,2}):(\d{2})", item.strip())
            if not m:
                continue
            hh, mm = int(m.group(1)), int(m.group(2))
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                formatted = f"{hh:02d}:{mm:02d}"
                if formatted not in valid:
                    valid.append(formatted)
        return sorted(valid)

    def add_medication(self, name: str, dosage: str, times: str | list[str], notes: str = "") -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Medication name cannot be empty.")
        parsed_times = self.normalize_times(times)
        if not parsed_times:
            raise ValueError("Provide at least one valid time in HH:MM format (e.g., 08:00, 20:00).")
        now = datetime.now().isoformat(timespec="seconds")
        with self.lock, self.conn:
            cur = self.conn.execute(
                "INSERT INTO medications(name, dosage, times_json, notes, active, created_at) VALUES(?,?,?,?,1,?)",
                (clean_name, dosage.strip(), json.dumps(parsed_times), notes.strip(), now),
            )
            med_id = int(cur.lastrowid)
        return {
            "id": med_id,
            "name": clean_name,
            "dosage": dosage.strip(),
            "times": parsed_times,
            "notes": notes.strip(),
        }

    def list_medications(self, active_only: bool = True) -> list[dict[str, Any]]:
        query = "SELECT * FROM medications"
        if active_only:
            query += " WHERE active = 1"
        query += " ORDER BY id ASC"
        with self.lock:
            rows = self.conn.execute(query).fetchall()
        result = []
        for r in rows:
            result.append(
                {
                    "id": r["id"],
                    "name": r["name"],
                    "dosage": r["dosage"],
                    "times": json.loads(r["times_json"] or "[]"),
                    "notes": r["notes"],
                    "active": bool(r["active"]),
                }
            )
        return result

    def remove_medication(self, identifier: str) -> bool:
        target = identifier.strip().lower()
        if not target:
            return False
        with self.lock, self.conn:
            if target.isdigit():
                cur = self.conn.execute("UPDATE medications SET active = 0 WHERE id = ? AND active = 1", (int(target),))
                return cur.rowcount > 0
            cur = self.conn.execute(
                "UPDATE medications SET active = 0 WHERE lower(name) LIKE ? AND active = 1",
                (f"%{target}%",),
            )
            return cur.rowcount > 0

    def has_log_for_slot(self, med_id: int, day_str: str, time_str: str, status: str | None = None) -> bool:
        with self.lock:
            if status:
                row = self.conn.execute(
                    "SELECT 1 FROM medication_logs WHERE med_id=? AND scheduled_day=? AND scheduled_time=? AND status=? LIMIT 1",
                    (med_id, day_str, time_str, status),
                ).fetchone()
            else:
                row = self.conn.execute(
                    "SELECT 1 FROM medication_logs WHERE med_id=? AND scheduled_day=? AND scheduled_time=? LIMIT 1",
                    (med_id, day_str, time_str),
                ).fetchone()
        return row is not None

    def record_reminder(self, med: dict[str, Any], day_str: str, time_str: str) -> None:
        if self.has_log_for_slot(med["id"], day_str, time_str):
            return
        now = datetime.now().isoformat(timespec="seconds")
        with self.lock, self.conn:
            self.conn.execute(
                "INSERT INTO medication_logs(med_id, med_name, scheduled_day, scheduled_time, status, logged_at, method) "
                "VALUES(?,?,?,?,?,?,?)",
                (med["id"], med["name"], day_str, time_str, "reminded", now, "scheduler"),
            )

    def mark_taken(self, med_query: str = "", method: str = "manual") -> dict[str, Any] | None:
        """Mark a specific medication or the most recently reminded/upcoming medication as taken."""
        today = date.today().isoformat()
        now_str = datetime.now().isoformat(timespec="seconds")
        q = med_query.strip().lower()

        with self.lock, self.conn:
            # 1. If a specific medication name or ID was given
            if q:
                meds = self.list_medications(active_only=True)
                matched = None
                for m in meds:
                    if (q.isdigit() and m["id"] == int(q)) or (q in m["name"].lower()):
                        matched = m
                        break
                if matched:
                    # Update any open 'reminded' entry for today first
                    open_log = self.conn.execute(
                        "SELECT id, scheduled_time FROM medication_logs "
                        "WHERE med_id=? AND scheduled_day=? AND status='reminded' ORDER BY id DESC LIMIT 1",
                        (matched["id"], today),
                    ).fetchone()
                    if open_log:
                        self.conn.execute(
                            "UPDATE medication_logs SET status='taken', logged_at=?, method=? WHERE id=?",
                            (now_str, method, open_log["id"]),
                        )
                        slot = open_log["scheduled_time"]
                    else:
                        slot = datetime.now().strftime("%H:%M")
                        self.conn.execute(
                            "INSERT INTO medication_logs(med_id, med_name, scheduled_day, scheduled_time, status, logged_at, method) "
                            "VALUES(?,?,?,?,?,?,?)",
                            (matched["id"], matched["name"], today, slot, "taken", now_str, method),
                        )
                    return {"med_name": matched["name"], "dosage": matched["dosage"], "time": slot, "logged_at": now_str}

            # 2. Otherwise find the latest unconfirmed 'reminded' dose today
            open_any = self.conn.execute(
                "SELECT id, med_id, med_name, scheduled_time FROM medication_logs "
                "WHERE scheduled_day=? AND status='reminded' ORDER BY id DESC LIMIT 1",
                (today,),
            ).fetchone()
            if open_any:
                self.conn.execute(
                    "UPDATE medication_logs SET status='taken', logged_at=?, method=? WHERE id=?",
                    (now_str, method, open_any["id"]),
                )
                return {
                    "med_name": open_any["med_name"],
                    "dosage": "",
                    "time": open_any["scheduled_time"],
                    "logged_at": now_str,
                }

            # 3. Fallback: if only 1 medication exists in schedule, log it
            meds = self.list_medications(active_only=True)
            if len(meds) == 1:
                m = meds[0]
                slot = datetime.now().strftime("%H:%M")
                self.conn.execute(
                    "INSERT INTO medication_logs(med_id, med_name, scheduled_day, scheduled_time, status, logged_at, method) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (m["id"], m["name"], today, slot, "taken", now_str, method),
                )
                return {"med_name": m["name"], "dosage": m["dosage"], "time": slot, "logged_at": now_str}

        return None

    def next_upcoming_dose(self) -> tuple[str, str] | None:
        now_hhmm = datetime.now().strftime("%H:%M")
        candidates: list[tuple[str, str]] = []
        for m in self.list_medications(active_only=True):
            for t in m["times"]:
                if t >= now_hhmm:
                    candidates.append((t, m["name"]))
        if candidates:
            candidates.sort(key=lambda x: x[0])
            return candidates[0]
        # Wrap to earliest tomorrow
        all_times: list[tuple[str, str]] = []
        for m in self.list_medications(active_only=True):
            for t in m["times"]:
                all_times.append((t, m["name"]))
        if all_times:
            all_times.sort(key=lambda x: x[0])
            return all_times[0]
        return None

    def logs_for_day(self, day_str: str) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM medication_logs WHERE scheduled_day=? ORDER BY scheduled_time ASC, id ASC",
                (day_str,),
            ).fetchall()
        return [dict(r) for r in rows]

    def summary_text(self) -> str:
        meds = self.list_medications(active_only=True)
        today = date.today().isoformat()
        logs = self.logs_for_day(today)
        if not meds:
            return "لا توجد أدوية مسجلة حالياً في الجدول."
        lines = ["💊 جدول الأدوية المسجلة:"]
        for m in meds:
            times_str = ", ".join(m["times"])
            note_part = f" ({m['notes']})" if m["notes"] else ""
            lines.append(f"• [{m['id']}] {m['name']} — {m['dosage']} | المواعيد: {times_str}{note_part}")
        if logs:
            lines.append(f"\n📋 سجل جرعات اليوم ({today}):")
            for lg in logs:
                icon = "✅" if lg["status"] == "taken" else "⏰"
                lines.append(f"{icon} {lg['med_name']} ({lg['scheduled_time']}) — {lg['status']} @ {lg['logged_at'][11:16]}")
        else:
            lines.append(f"\n📋 لم يتم تسجيل جرعات بعد اليوم ({today}).")
        return "\n".join(lines)

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass


# ============================================================
# 4. SENSOR MONITOR (MPU6050 + MAX30102 + 20s CALIBRATION)
# ============================================================
class SensorMonitor:
    """Fault-tolerant MPU6050/6500 & MAX30102 reader with 20s automatic calibration."""

    def __init__(self, store: CareStore, record_interval: float = 2.0):
        self.store = store
        self.record_interval = record_interval
        self.stop_event = threading.Event()
        self.calibration_requested = threading.Event()
        self.calibration_done = threading.Event()
        self.thread: threading.Thread | None = None
        self.lock = threading.RLock()

        self.mpu_devices: list[dict[str, Any]] = []
        self.max_connected = False
        self.max_chip = "MAX30102"
        self._ppg_fs = 100.0
        self.status_text = "initializing"
        self.calibrating = False
        self.calibration_remaining = 0

        self.calibration: dict[str, Any] = {
            "status": "pending",
            "valid": False,
            "duration_seconds": 0.0,
            "gyro_bias_dps": [0.0, 0.0, 0.0],
            "gravity_reference_g": [0.0, 0.0, 1.0],
            "gyro_noise_rms_dps": None,
            "accel_noise_rms_g": None,
        }
        self._gravity = np.array([0.0, 0.0, 1.0], dtype=np.float64)
        self._gyro_bias = np.zeros(3, dtype=np.float64)
        self._gyro_lowpass = np.zeros(3, dtype=np.float64)
        self._last_sample_mono: float | None = None
        self._last_motion_eval = 0.0
        self._candidate_state = "unknown"
        self._candidate_count = 0
        self.motion_window: deque[dict[str, Any]] = deque(maxlen=250)
        self.motion_state = "waiting"
        self.motion_metrics: dict[str, Any] = {}
        self.latest_temp_c: float | None = None
        self.latest_accel: list[float] | None = None
        self.latest_gyro: list[float] | None = None

        # MAX30102 optical PPG state
        self._ppg_index = 0
        self._ppg_baseline: float | None = None
        self._ppg_smooth = 0.0
        self._ppg_envelope = 0.0
        self._ppg_prev2 = 0.0
        self._ppg_prev1 = 0.0
        self._ppg_last_peak: int | None = None
        self._ppg_intervals: deque[float] = deque(maxlen=6)
        self.latest_bpm: float | None = None
        self.ppg_quality = "sensor not connected"
        self.latest_red: int | None = None
        self.latest_ir: int | None = None
        self.sample_count = 0

        SENSOR_LOGS_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.jsonl_path = SENSOR_LOGS_DIR / f"careband_sensors_{stamp}.jsonl"

    @staticmethod
    def _signed16(high: int, low: int) -> int:
        val = (high << 8) | low
        return val - 65536 if val >= 32768 else val

    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, name="careband-sensors", daemon=True)
        self.thread.start()

    def request_calibration(self) -> None:
        self.calibration_done.clear()
        self.calibration_requested.set()

    def wait_for_initial_calibration(self, timeout: float = 24.0) -> dict[str, Any]:
        self.calibration_done.wait(timeout=timeout)
        with self.lock:
            return dict(self.calibration)

    def _detect_hardware(self, bus: SMBus) -> tuple[list[dict[str, Any]], bool]:
        mpus: list[dict[str, Any]] = []
        for addr in (MPU6050_ADDRESS, 0x69):
            if any(d["address"] == addr for d in mpus):
                continue
            try:
                chip_id = bus.read_byte_data(addr, 0x75)
                if chip_id in (0x68, 0x70):
                    bus.write_byte_data(addr, 0x6B, 0x01)
                    bus.write_byte_data(addr, 0x1A, 0x03)
                    bus.write_byte_data(addr, 0x19, 0x13)  # 50 Hz
                    bus.write_byte_data(addr, 0x1B, 0x00)
                    bus.write_byte_data(addr, 0x1C, 0x00)
                    mpus.append({"address": addr, "id": chip_id})
            except OSError:
                continue

        max_ok = False
        max_chip = "UNKNOWN"
        ppg_fs = 100.0
        try:
            part_id = bus.read_byte_data(MAX30102_ADDRESS, 0xFF)
            if part_id == 0x15:
                bus.write_byte_data(MAX30102_ADDRESS, 0x09, 0x40)
                time.sleep(0.12)
                for reg in (0x04, 0x05, 0x06):
                    bus.write_byte_data(MAX30102_ADDRESS, reg, 0)
                bus.write_byte_data(MAX30102_ADDRESS, 0x08, 0x10)
                bus.write_byte_data(MAX30102_ADDRESS, 0x0A, 0x27)
                bus.write_byte_data(MAX30102_ADDRESS, 0x0C, 0x24)
                bus.write_byte_data(MAX30102_ADDRESS, 0x0D, 0x24)
                bus.write_byte_data(MAX30102_ADDRESS, 0x09, 0x03)
                max_ok = True
                max_chip = "MAX30102"
                ppg_fs = 100.0
            elif part_id == 0x11:
                bus.write_byte_data(MAX30102_ADDRESS, 0x06, 0x40)
                time.sleep(0.10)
                for reg in (0x01, 0x02, 0x03, 0x04):
                    bus.write_byte_data(MAX30102_ADDRESS, reg, 0)
                bus.write_byte_data(MAX30102_ADDRESS, 0x07, 0x43)
                bus.write_byte_data(MAX30102_ADDRESS, 0x09, 0x24)
                bus.write_byte_data(MAX30102_ADDRESS, 0x06, 0x03)
                max_ok = True
                max_chip = "MAX30100"
                ppg_fs = 50.0
        except OSError:
            max_ok = False

        with self.lock:
            self.mpu_devices = mpus
            self.max_connected = max_ok
            if max_ok:
                self.max_chip = max_chip
                self._ppg_fs = ppg_fs
        print(f"[Sensors] Detected: MPU={[hex(d['address']) for d in mpus] or 'NONE'} | MAX={max_chip if max_ok else 'NONE'}", flush=True)
            if not max_ok:
                self.ppg_quality = "MAX30102 not detected on I2C"
            elif self.ppg_quality == "MAX30102 not detected on I2C":
                self.ppg_quality = "waiting for finger contact"
            if not mpus:
                self.motion_state = "not_connected"

        return mpus, max_ok

    def _read_mpu(self, bus: SMBus, dev: dict[str, Any]) -> tuple[np.ndarray, np.ndarray, float]:
        raw = bus.read_i2c_block_data(dev["address"], 0x3B, 14)
        vals = [self._signed16(raw[i], raw[i + 1]) for i in (0, 2, 4, 6, 8, 10, 12)]
        accel = np.array([v / 16384.0 for v in vals[:3]], dtype=np.float64)
        gyro = np.array([v / 131.0 for v in vals[4:7]], dtype=np.float64)
        temp_c = vals[3] / 333.87 + 21.0 if dev["id"] == 0x70 else vals[3] / 340.0 + 36.53
        return accel, gyro, float(temp_c)

    def _calibrate_20s(self, bus: SMBus, dev: dict[str, Any], seconds: float = CALIBRATION_SECONDS) -> None:
        count = max(100, int(SENSOR_SAMPLE_HZ * seconds))
        accel_rows: list[np.ndarray] = []
        gyro_rows: list[np.ndarray] = []
        with self.lock:
            self.calibrating = True
            self.calibration_remaining = int(seconds)
            self.motion_state = "calibrating"
            self.status_text = f"calibrating MPU ({int(seconds)}s)"

        print(f"[Calibration] Starting {seconds:.0f}-second automatic sensor calibration. Keep sensor steady...", flush=True)
        t0 = time.monotonic()
        for i in range(count):
            if self.stop_event.is_set():
                break
            rem = max(0, int(math.ceil(seconds - (i / SENSOR_SAMPLE_HZ))))
            with self.lock:
                self.calibration_remaining = rem
            try:
                accel, gyro, _ = self._read_mpu(bus, dev)
                accel_rows.append(accel)
                gyro_rows.append(gyro)
            except OSError:
                break
            target = t0 + (i + 1) / SENSOR_SAMPLE_HZ
            time.sleep(max(0.0, target - time.monotonic()))

        with self.lock:
            self.calibrating = False
            self.calibration_remaining = 0
            if len(accel_rows) < count * 0.6:
                self.calibration = {
                    "status": "incomplete",
                    "valid": False,
                    "duration_seconds": round(len(accel_rows) / SENSOR_SAMPLE_HZ, 1),
                    "gyro_bias_dps": [0.0, 0.0, 0.0],
                    "gravity_reference_g": [0.0, 0.0, 1.0],
                    "gyro_noise_rms_dps": None,
                    "accel_noise_rms_g": None,
                }
                self.motion_state = "uncalibrated"
            else:
                a = np.vstack(accel_rows)
                g = np.vstack(gyro_rows)
                gyro_bias = np.mean(g, axis=0)
                gravity = np.mean(a, axis=0)
                gyro_noise = float(np.sqrt(np.mean(np.sum((g - gyro_bias) ** 2, axis=1))))
                accel_noise = float(np.sqrt(np.mean(np.sum((a - gravity) ** 2, axis=1))))
                grav_mag = float(np.linalg.norm(gravity))
                stable = 0.75 <= grav_mag <= 1.25 and gyro_noise <= 6.0 and accel_noise <= 0.10
                self._gyro_bias = gyro_bias
                self._gravity = gravity.copy()
                self._gyro_lowpass = np.zeros(3, dtype=np.float64)
                self.motion_window.clear()
                self.motion_state = "steady" if stable else "calibration_uncertain"
                self.calibration = {
                    "status": "calibrated" if stable else "low_confidence",
                    "valid": bool(stable),
                    "duration_seconds": round(len(a) / SENSOR_SAMPLE_HZ, 1),
                    "gyro_bias_dps": [round(float(x), 4) for x in gyro_bias],
                    "gravity_reference_g": [round(float(x), 4) for x in gravity],
                    "gyro_noise_rms_dps": round(gyro_noise, 4),
                    "accel_noise_rms_g": round(accel_noise, 4),
                }
            self.calibration_done.set()
            print(f"[Calibration] Done: {json.dumps(self.calibration)}", flush=True)

    def _process_motion(self, accel: np.ndarray, gyro: np.ndarray, mono: float) -> tuple[np.ndarray, np.ndarray]:
        dt = SENSOR_PERIOD if self._last_sample_mono is None else max(0.001, min(0.1, mono - self._last_sample_mono))
        self._last_sample_mono = mono
        gyro_corr = gyro - self._gyro_bias
        if float(np.linalg.norm(gyro_corr)) < 25.0:
            alpha = 1.0 - math.exp(-dt / 3.0)
            self._gravity += alpha * (accel - self._gravity)
        dyn_accel = accel - self._gravity
        lp_alpha = math.exp(-2.0 * math.pi * 2.0 * dt)
        self._gyro_lowpass = lp_alpha * self._gyro_lowpass + (1.0 - lp_alpha) * gyro_corr
        gyro_hp = gyro_corr - self._gyro_lowpass

        self.motion_window.append(
            {
                "mono": mono,
                "gyro_dps": gyro_corr.copy(),
                "dynamic_accel_g": dyn_accel.copy(),
                "gyro_highpass_dps": gyro_hp.copy(),
            }
        )
        if mono - self._last_motion_eval >= 1.0 and len(self.motion_window) >= 75:
            self._last_motion_eval = mono
            self._evaluate_motion()
        return gyro_corr, dyn_accel

    def _evaluate_motion(self) -> None:
        rows = list(self.motion_window)
        g = np.vstack([r["gyro_dps"] for r in rows])
        a = np.vstack([r["dynamic_accel_g"] for r in rows])
        hp = np.vstack([r["gyro_highpass_dps"] for r in rows])
        gyro_rms = float(np.sqrt(np.mean(np.sum(g * g, axis=1))))
        accel_rms = float(np.sqrt(np.mean(np.sum(a * a, axis=1))))
        hp_rms = float(np.sqrt(np.mean(np.sum(hp * hp, axis=1))))
        axis = int(np.argmax(np.var(hp, axis=0)))
        sig = hp[:, axis] - float(np.mean(hp[:, axis]))
        crossings = int(np.sum(np.sign(sig[1:]) * np.sign(sig[:-1]) < 0))
        duration = max(0.02, rows[-1]["mono"] - rows[0]["mono"])
        freq_hz = crossings / (2.0 * duration)

        gyro_noise = float(self.calibration.get("gyro_noise_rms_dps") or 0.0)
        accel_noise = float(self.calibration.get("accel_noise_rms_g") or 0.0)
        if bool(self.calibration.get("valid")) and 3.0 <= freq_hz <= 12.0 and hp_rms >= max(2.0, gyro_noise * 3.5):
            cand = "tremor_or_shake"
        elif gyro_rms >= max(10.0, gyro_noise * 5.0) or accel_rms >= max(0.14, accel_noise * 4.0):
            cand = "moving"
        elif gyro_rms <= max(4.0, gyro_noise * 3.0) and accel_rms <= max(0.06, accel_noise * 3.0):
            cand = "steady"
        else:
            cand = "small_motion"

        if cand == self._candidate_state:
            self._candidate_count += 1
        else:
            self._candidate_state = cand
            self._candidate_count = 1

        if self._candidate_count >= 2:
            self.motion_state = cand
        self.motion_metrics = {
            "state": self.motion_state,
            "gyro_rms_dps": round(gyro_rms, 3),
            "dynamic_accel_rms_g": round(accel_rms, 4),
            "oscillation_hz": round(freq_hz, 2),
        }

    def _read_max_fifo(self, bus: SMBus) -> None:
        if self.max_chip == "MAX30100":
            ovf = bus.read_byte_data(MAX30102_ADDRESS, 0x03) & 0x0F
            wr = bus.read_byte_data(MAX30102_ADDRESS, 0x02) & 0x0F
            rd = bus.read_byte_data(MAX30102_ADDRESS, 0x04) & 0x0F
            avail = (wr - rd) & 0x0F
            if ovf > 0 or avail >= 15:
                for reg in (0x02, 0x03, 0x04):
                    bus.write_byte_data(MAX30102_ADDRESS, reg, 0)
                return
            for _ in range(min(avail, 6)):
                d = bus.read_i2c_block_data(MAX30102_ADDRESS, 0x05, 4)
                ir = (d[0] << 8) | d[1]
                red = (d[2] << 8) | d[3]
                self._process_ppg(red, ir)
        else:
            wr = bus.read_byte_data(MAX30102_ADDRESS, 0x04) & 0x1F
            rd = bus.read_byte_data(MAX30102_ADDRESS, 0x06) & 0x1F
            avail = (wr - rd) & 0x1F
            for _ in range(min(avail, 8)):
                msg = i2c_msg.read(MAX30102_ADDRESS, 6)
                bus.i2c_rdwr(i2c_msg.write(MAX30102_ADDRESS, [0x07]), msg)
                data = list(msg)
                red = ((data[0] & 0x03) << 16) | (data[1] << 8) | data[2]
                ir = ((data[3] & 0x03) << 16) | (data[4] << 8) | data[5]
                self._process_ppg(red, ir)

    def _process_ppg(self, red: int, ir: int) -> None:
        self.latest_red, self.latest_ir = int(red), int(ir)
        self._ppg_index += 1
        fs = self._ppg_fs or 50.0
        if self._ppg_baseline is None:
            self._ppg_baseline = float(ir)
            return
        self._ppg_baseline += 0.02 * (ir - self._ppg_baseline)
        pulse = float(ir) - self._ppg_baseline
        self._ppg_smooth = 0.25 * pulse + 0.75 * self._ppg_smooth
        self._ppg_envelope += 0.04 * (abs(self._ppg_smooth) - self._ppg_envelope)
        ir_thresh = 8000 if self.max_chip == "MAX30100" else 5000
        if ir < ir_thresh:
            self.latest_bpm = None
            self._ppg_intervals.clear()
            self._ppg_last_peak = None
            self.ppg_quality = "no finger on sensor"
            self._ppg_prev2, self._ppg_prev1 = self._ppg_prev1, self._ppg_smooth
            return
        thresh = max(8.0, self._ppg_envelope * 0.50)
        warmup = int(fs * 1.2)
        min_gap = int(fs * 0.34)
        peak = (
            self._ppg_index > warmup
            and self._ppg_prev2 < self._ppg_prev1
            and self._ppg_prev1 >= self._ppg_smooth
            and self._ppg_prev1 > thresh
        )
        if peak and (self._ppg_last_peak is None or self._ppg_index - self._ppg_last_peak >= min_gap):
            if self._ppg_last_peak is not None:
                bpm = (60.0 * fs) / (self._ppg_index - self._ppg_last_peak)
                if 42.0 <= bpm <= 185.0:
                    self._ppg_intervals.append(bpm)
            self._ppg_last_peak = self._ppg_index
        self._ppg_prev2, self._ppg_prev1 = self._ppg_prev1, self._ppg_smooth
        if len(self._ppg_intervals) >= 3:
            vals = list(self._ppg_intervals)
            mean = statistics.mean(vals)
            cv = statistics.pstdev(vals) / mean if mean else 1.0
            if cv <= 0.25 and self._ppg_envelope >= 8.0:
                self.latest_bpm = round(statistics.median(vals), 1)
                self.ppg_quality = "usable experimental pulse"
            else:
                self.latest_bpm = None
                self.ppg_quality = "unstable optical signal"
        else:
            self.latest_bpm = None
            self.ppg_quality = "measuring pulse..."

    def _run(self) -> None:
        last_db_save = 0.0
        last_warn = 0.0
        initial_cal_attempted = False

        with open(self.jsonl_path, "a", encoding="utf-8") as jsonl_file:
            while not self.stop_event.is_set():
                try:
                    with SMBus(I2C_BUS) as bus:
                        mpus, max_ok = self._detect_hardware(bus)
                        if not mpus and not max_ok:
                            self.status_text = "no I2C sensors detected (standalone mode)"
                            if not initial_cal_attempted:
                                self.calibration_done.set()
                                initial_cal_attempted = True
                            now = time.monotonic()
                            if now - last_warn > 30.0:
                                print("[Sensors] No MPU6050 or MAX30102 on I2C; running in standalone mode.", flush=True)
                                last_warn = now
                            self.stop_event.wait(5.0)
                            continue

                        if mpus and not initial_cal_attempted:
                            self._calibrate_20s(bus, mpus[0], CALIBRATION_SECONDS)
                            initial_cal_attempted = True
                        elif not initial_cal_attempted:
                            self.calibration_done.set()
                            initial_cal_attempted = True

                        target = time.monotonic()
                        while not self.stop_event.is_set():
                            if self.calibration_requested.is_set():
                                self.calibration_requested.clear()
                                if mpus:
                                    self._calibrate_20s(bus, mpus[0], CALIBRATION_SECONDS)

                            target += SENSOR_PERIOD
                            mono = time.monotonic()
                            payload: dict[str, Any] = {
                                "recorded_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")
                            }

                            if mpus:
                                accel, gyro, temp_c = self._read_mpu(bus, mpus[0])
                                gyro_corr, _ = self._process_motion(accel, gyro, mono)
                                with self.lock:
                                    self.latest_temp_c = round(temp_c, 2)
                                    self.latest_accel = [round(float(x), 4) for x in accel]
                                    self.latest_gyro = [round(float(x), 3) for x in gyro_corr]
                                payload["mpu6050"] = {
                                    "accel_g": self.latest_accel,
                                    "gyro_dps": self.latest_gyro,
                                    "board_temp_c": self.latest_temp_c,
                                    "motion_state": self.motion_state,
                                }

                            if max_ok:
                                try:
                                    self._read_max_fifo(bus)
                                except OSError:
                                    max_ok = False
                                    with self.lock:
                                        self.max_connected = False
                                        self.ppg_quality = "MAX30102 disconnected"
                                payload["max30102"] = {
                                    "red_raw": self.latest_red,
                                    "ir_raw": self.latest_ir,
                                    "pulse_bpm_experimental": self.latest_bpm,
                                    "signal_quality": self.ppg_quality,
                                }

                            with self.lock:
                                self.sample_count += 1
                                parts = []
                                if mpus:
                                    parts.append(f"MPU:{self.motion_state}")
                                if max_ok:
                                    parts.append(f"MAX:{self.latest_bpm or '--'}bpm")
                                self.status_text = " | ".join(parts) if parts else "active"

                            now = time.monotonic()
                            if now - last_db_save >= self.record_interval and len(payload) > 1:
                                self.store.add_sensor_record(payload)
                                jsonl_file.write(json.dumps(payload, ensure_ascii=False) + "\n")
                                jsonl_file.flush()
                                last_db_save = now

                            time.sleep(max(0.0, target - time.monotonic()))
                except OSError as exc:
                    with self.lock:
                        self.status_text = f"I2C standby ({exc})"
                    if not initial_cal_attempted:
                        self.calibration_done.set()
                        initial_cal_attempted = True
                    self.stop_event.wait(3.0)
                except Exception as exc:
                    with self.lock:
                        self.status_text = f"sensor standby ({type(exc).__name__})"
                    if not initial_cal_attempted:
                        self.calibration_done.set()
                        initial_cal_attempted = True
                    self.stop_event.wait(3.0)

    def snapshot_dict(self) -> dict[str, Any]:
        with self.lock:
            return {
                "status": self.status_text,
                "mpu_connected": len(self.mpu_devices) > 0,
                "max30102_connected": self.max_connected,
                "calibration_valid": bool(self.calibration.get("valid")),
                "motion_state": self.motion_state,
                "motion_metrics": dict(self.motion_metrics),
                "board_temp_c": self.latest_temp_c,
                "pulse_bpm_experimental": self.latest_bpm,
                "ppg_quality": self.ppg_quality,
                "red_raw": self.latest_red,
                "ir_raw": self.latest_ir,
                "sample_count": self.sample_count,
            }

    def snapshot_text(self) -> str:
        s = self.snapshot_dict()
        bpm_str = f"{s['pulse_bpm_experimental']} BPM (تقديري)" if s["pulse_bpm_experimental"] else f"غير متاح ({s['ppg_quality']})"
        mpu_str = f"{s['motion_state']} | حرارة البوردة: {s['board_temp_c']}°C" if s["mpu_connected"] else "غير متصل"
        return (
            f"💓 النبض (MAX30102): {bpm_str}\n"
            f"🖐️ الحركة (MPU6050): {mpu_str}\n"
            f"📈 عدد العينات المسجلة: {s['sample_count']}\n"
            f"⚙️ حالة الحساسات: {s['status']}"
        )

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=4)


# ============================================================
# 5. CAMERA & CODECRAFT VISION (MEDICATION IDENTIFICATION)
# ============================================================
MEDICATION_VISION_PROMPT = """
You are the visual medication-identification assistant for NEXTRONIC CareBand.
Inspect the camera image carefully and identify any visible medication box,
blister pack, pill bottle, syrup bottle, or pharmacy label.
Report clearly in Egyptian Arabic (keeping English brand/generic drug names and
strengths in English):
1. Drug Name & Active Ingredient (if visible on the package).
2. Strength / Concentration (e.g., 500 mg, 5 mg) and dosage form (tablets, capsules, syrup).
3. Visible usage or expiry date printed on the box/strip (mark as 'غير واضح' if unreadable; NEVER guess).
4. General common purpose of this medication in simple language, with a clear note
   to follow the doctor's prescription and verify before taking.
If no medication is visible in the frame, state clearly that no medicine package is visible
and ask the user to hold the box closer to the camera in good lighting.
""".strip()


def capture_photo(prefix: str = "med") -> Path:
    executable = shutil.which("rpicam-still") or shutil.which("libcamera-still")
    if not executable:
        raise RuntimeError("rpicam-still is not installed on this Raspberry Pi.")
    CAPTURE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output = CAPTURE_DIR / f"{prefix}_{stamp}.jpg"
    cmd = [
        executable,
        "--nopreview",
        "--timeout", "1500",
        "--width", "1280",
        "--height", "720",
        "--quality", "85",
        "-o", str(output),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=35)
    if res.returncode != 0 or not output.is_file() or output.stat().st_size < 1000:
        err = (res.stderr or res.stdout or "No camera detected").strip()
        raise RuntimeError(err)
    return output


def analyze_medication_image(image_path: Path) -> str:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is missing in .env")
    if not image_path.is_file():
        raise FileNotFoundError(image_path)
    if image_path.stat().st_size > MAX_IMAGE_BYTES:
        raise RuntimeError("Image exceeds 5 MB limit.")

    from google import genai
    from google.genai import types

    mime_type = mimetypes.guess_type(str(image_path))[0] or "image/jpeg"
    client = genai.Client(api_key=GEMINI_API_KEY)
    try:
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[
                types.Part.from_bytes(data=image_path.read_bytes(), mime_type=mime_type),
                "Identify the medication box or strip shown in this photo for the patient.",
            ],
            config=types.GenerateContentConfig(
                system_instruction=MEDICATION_VISION_PROMPT,
                temperature=0.15,
                max_output_tokens=1000,
            ),
        )
        report = (response.text or "").strip()
        if not report:
            raise RuntimeError("Gemini Vision returned an empty report.")
        return report
    finally:
        try:
            client.close()
        except Exception:
            pass


# ============================================================
# 6. FULL EXCEL REPORT GENERATOR (VITALS + MEDICATIONS)
# ============================================================
def export_full_careband_xlsx(store: CareStore, med_mgr: MedicationManager, day: str | None = None) -> Path:
    day = day or date.today().isoformat()
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    output = EXPORT_DIR / f"CareBand_Report_{day}.xlsx"

    sensors = store.sensor_records_for_day(day)
    events = store.events_for_day(day)
    meds = med_mgr.list_medications(active_only=False)
    med_logs = med_mgr.logs_for_day(day)

    wb = xlsxwriter.Workbook(str(output))
    title_fmt = wb.add_format({"bold": True, "font_size": 14, "font_color": "#FFFFFF", "bg_color": "#14324A"})
    hdr_fmt = wb.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": "#276678", "text_wrap": True})
    ok_fmt = wb.add_format({"font_color": "#0F5132", "bg_color": "#D1E7DD"})
    warn_fmt = wb.add_format({"font_color": "#842029", "bg_color": "#F8D7DA"})

    # Sheet 1: Daily Overview
    s1 = wb.add_worksheet("Daily Overview")
    s1.merge_range("A1:E1", f"NEXTRONIC CareBand — Daily Health & Medication Report ({day})", title_fmt)
    s1.write("A3", "Report Date"); s1.write("B3", day)
    s1.write("A4", "Vital Samples Recorded"); s1.write_number("B4", len(sensors))
    s1.write("A5", "Registered Medications"); s1.write_number("B5", len([m for m in meds if m["active"]]))
    s1.write("A6", "Doses Logged Today"); s1.write_number("B6", len([l for l in med_logs if l["status"] == "taken"]))

    bpms = [
        float((r.get("max30102") or {}).get("pulse_bpm_experimental"))
        for r in sensors
        if (r.get("max30102") or {}).get("pulse_bpm_experimental") is not None
    ]
    temps = [
        float((r.get("mpu6050") or {}).get("board_temp_c"))
        for r in sensors
        if (r.get("mpu6050") or {}).get("board_temp_c") is not None
    ]
    s1.write("A8", "Metric", hdr_fmt); s1.write("B8", "Daily Value", hdr_fmt)
    s1.write("A9", "Average Experimental Pulse (BPM)")
    s1.write("B9", round(sum(bpms) / len(bpms), 1) if bpms else "No valid pulse samples")
    s1.write("A10", "Average Sensor Temperature (C)")
    s1.write("B10", round(sum(temps) / len(temps), 2) if temps else "No MPU samples")
    s1.set_column("A:A", 36); s1.set_column("B:E", 24)

    # Sheet 2: Medication Schedule & Adherence
    s2 = wb.add_worksheet("Medications & Adherence")
    s2.write_row(0, 0, ["Med ID", "Medication Name", "Dosage", "Scheduled Times", "Notes", "Status"], hdr_fmt)
    for idx, m in enumerate(meds, start=1):
        s2.write_row(
            idx, 0,
            [m["id"], m["name"], m["dosage"], ", ".join(m["times"]), m["notes"], "Active" if m["active"] else "Inactive"],
        )

    log_start = len(meds) + 3
    s2.write_row(log_start, 0, ["Log ID", "Medication", "Scheduled Time", "Status", "Logged At", "Confirmation Method"], hdr_fmt)
    for idx, lg in enumerate(med_logs, start=log_start + 1):
        fmt = ok_fmt if lg["status"] == "taken" else warn_fmt
        s2.write_row(
            idx, 0,
            [lg["id"], lg["med_name"], lg["scheduled_time"], lg["status"], lg["logged_at"], lg["method"]],
            fmt,
        )
    s2.set_column("A:F", 22)

    # Sheet 3: Vital Sensor Readings
    s3 = wb.add_worksheet("Vital Sensor Readings")
    heads = [
        "Recorded UTC", "Accel X (g)", "Accel Y (g)", "Accel Z (g)",
        "Gyro X (dps)", "Gyro Y (dps)", "Gyro Z (dps)", "Temp (C)",
        "Motion State", "MAX RED", "MAX IR", "Pulse BPM (Exp)", "Signal Quality",
    ]
    s3.write_row(0, 0, heads, hdr_fmt)
    for idx, rec in enumerate(sensors, start=1):
        mpu = rec.get("mpu6050") or {}
        ppg = rec.get("max30102") or {}
        accel = mpu.get("accel_g") or [None, None, None]
        gyro = mpu.get("gyro_dps") or [None, None, None]
        s3.write_row(
            idx, 0,
            [
                rec.get("recorded_utc") or rec.get("recorded_at"),
                *accel, *gyro, mpu.get("board_temp_c"), mpu.get("motion_state"),
                ppg.get("red_raw"), ppg.get("ir_raw"), ppg.get("pulse_bpm_experimental"), ppg.get("signal_quality"),
            ],
        )
    s3.set_column("A:M", 18)

    # Sheet 4: System Events
    s4 = wb.add_worksheet("System Events")
    s4.write_row(0, 0, ["Recorded UTC", "Event Type", "Message"], hdr_fmt)
    for idx, ev in enumerate(events, start=1):
        s4.write_row(idx, 0, [ev["recorded_at"], ev["event_type"], ev["message"]])
    s4.set_column("A:A", 24); s4.set_column("B:B", 22); s4.set_column("C:C", 55)

    wb.close()
    return output


# ============================================================
# 7. TELEGRAM BOT MANAGER (TWO-WAY COMMANDS + REPORTS)
# ============================================================
class TelegramBotManager:
    """Handles Telegram notifications, Excel report uploads, and interactive bot commands."""

    def __init__(
        self,
        store: CareStore,
        med_mgr: MedicationManager,
        sensors: SensorMonitor,
        lcd: I2CLCD,
    ):
        self.store = store
        self.med_mgr = med_mgr
        self.sensors = sensors
        self.lcd = lcd
        self.token = TELEGRAM_BOT_TOKEN
        self.chat_id = TELEGRAM_CHAT_ID
        self.enabled = bool(self.token and self.chat_id)
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self._offset = 0

    def _api_url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.token}/{method}"

    def send_message(self, text: str, reply_markup: dict[str, Any] | None = None) -> bool:
        if not self.enabled:
            return False
        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": text[:4000],
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            r = requests.post(self._api_url("sendMessage"), json=payload, timeout=15)
            return bool(r.ok and r.json().get("ok"))
        except Exception as exc:
            print(f"[Telegram send warning] {exc}", flush=True)
            return False

    def send_photo_with_caption(self, image_path: Path, caption: str) -> bool:
        if not self.enabled or not image_path.is_file():
            return False
        try:
            with open(image_path, "rb") as img:
                r = requests.post(
                    self._api_url("sendPhoto"),
                    data={"chat_id": self.chat_id, "caption": caption[:1024]},
                    files={"photo": img},
                    timeout=30,
                )
            return bool(r.ok and r.json().get("ok"))
        except Exception as exc:
            print(f"[Telegram photo warning] {exc}", flush=True)
            return False

    def send_document(self, file_path: Path, caption: str = "") -> bool:
        if not self.enabled or not file_path.is_file():
            return False
        try:
            with open(file_path, "rb") as doc:
                r = requests.post(
                    self._api_url("sendDocument"),
                    data={"chat_id": self.chat_id, "caption": caption[:1024]},
                    files={"document": doc},
                    timeout=30,
                )
            return bool(r.ok and r.json().get("ok"))
        except Exception as exc:
            print(f"[Telegram document warning] {exc}", flush=True)
            return False

    def send_daily_report(self, day: str | None = None) -> Path:
        target_day = day or date.today().isoformat()
        xlsx_path = export_full_careband_xlsx(self.store, self.med_mgr, target_day)
        caption = (
            f"📊 تقرير NEXTRONIC CareBand اليومي ({target_day})\n"
            f"{self.sensors.snapshot_text()}\n\n"
            f"{self.med_mgr.summary_text()}"
        )
        sent = self.send_document(xlsx_path, caption=caption)
        if not sent:
            self.send_message(caption)
        return xlsx_path

    def main_menu_keyboard(self) -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {"text": "📊 الحالة الحيوية", "callback_data": "cmd_status"},
                    {"text": "💊 جدول الأدوية", "callback_data": "cmd_meds"},
                ],
                [
                    {"text": "✅ تأكيد أخذ الدواء", "callback_data": "cmd_taken"},
                    {"text": "📁 تقرير Excel اليوم", "callback_data": "cmd_report"},
                ],
                [
                    {"text": "📷 تصوير علبة دواء", "callback_data": "cmd_scan"},
                    {"text": "🔄 معايرة الحساسات (20ث)", "callback_data": "cmd_calibrate"},
                ],
            ]
        }

    def run_camera_med_scan(self) -> str:
        self.lcd.show(["CAMERA SCAN...", "HOLD MEDICINE"], priority_seconds=8.0)
        photo = capture_photo("med_scan")
        report = analyze_medication_image(photo)
        self.store.add_camera_scan(report, str(photo))
        self.lcd.show(["MED SCANNED!", "SENT TO TELEGRAM"], priority_seconds=6.0)
        self.send_photo_with_caption(photo, "📷 تم التقاط صورة الدواء — جاري تحليل التفاصيل...")
        self.send_message(f"💊 نتيجة فحص علبة الدواء بالذكاء الاصطناعي:\n\n{report}", reply_markup=self.main_menu_keyboard())
        return report

    def _handle_command(self, text: str) -> None:
        raw = text.strip()
        low = raw.lower()

        if low in ("/start", "/help", "start", "مساعدة", "القائمة"):
            welcome = (
                "🏥 أهلاً بك في نظام NEXTRONIC CareBand لمتابعة الأدوية والمؤشرات الحيوية.\n\n"
                "الأوامر المتاحة:\n"
                "• /status — قراءة الحساسات والنبض الآن\n"
                "• /meds — عرض جدول الأدوية وسجل اليوم\n"
                "• /addmed الاسم | الجرعة | المواعيد | ملاحظات\n"
                "  مثال: `/addmed Concor 5mg | قرص واحد | 08:00,20:00 | بعد الفطار`\n"
                "• /taken أو `/taken اسم_الدواء` — تأكيد أخذ الجرعة\n"
                "• /delmed الرقم_أو_الاسم — حذف دواء من الجدول\n"
                "• /scan — تصوير علبة دواء بالكاميرا والتعرف عليها\n"
                "• /report — استخراج وإرسال تقرير Excel فوراً\n"
                "• /calibrate — إعادة معايرة الحساسات لمدة 20 ثانية"
            )
            self.send_message(welcome, reply_markup=self.main_menu_keyboard())

        elif low in ("/status", "حالة", "الحالة"):
            self.send_message(f"📡 حالة الجهاز الآن:\n\n{self.sensors.snapshot_text()}", reply_markup=self.main_menu_keyboard())

        elif low in ("/meds", "ادوية", "أدوية", "الادوية"):
            self.send_message(self.med_mgr.summary_text(), reply_markup=self.main_menu_keyboard())

        elif low.startswith("/addmed"):
            body = raw[7:].strip()
            parts = [p.strip() for p in body.split("|")]
            if len(parts) < 3:
                self.send_message(
                    "⚠️ الصيغة الصحيحة لإضافة دواء:\n"
                    "/addmed الاسم | الجرعة | المواعيد | ملاحظات\n"
                    "مثال:\n/addmed Panadol | قرصين | 09:00,21:00 | بعد الأكل"
                )
                return
            try:
                added = self.med_mgr.add_medication(
                    name=parts[0],
                    dosage=parts[1],
                    times=parts[2],
                    notes=parts[3] if len(parts) > 3 else "",
                )
                self.store.log_event("med_added", json.dumps(added, ensure_ascii=False))
                self.send_message(
                    f"✅ تم إضافة الدواء بنجاح:\n"
                    f"💊 {added['name']} ({added['dosage']})\n"
                    f"⏰ المواعيد: {', '.join(added['times'])}",
                    reply_markup=self.main_menu_keyboard(),
                )
            except Exception as exc:
                self.send_message(f"❌ خطأ في إضافة الدواء: {exc}")

        elif low.startswith("/delmed"):
            target = raw[7:].strip()
            if self.med_mgr.remove_medication(target):
                self.send_message(f"🗑️ تم إيقاف/حذف الدواء ({target}) من الجدول.", reply_markup=self.main_menu_keyboard())
            else:
                self.send_message("⚠️ لم يتم العثور على دواء بهذا الاسم أو الرقم. اكتب /meds لعرض الأرقام.")

        elif low.startswith("/taken") or low in ("تم", "اخدت الدواء", "أخذت الدواء", "taken"):
            med_q = raw[6:].strip() if low.startswith("/taken") else ""
            res = self.med_mgr.mark_taken(med_q, method="telegram")
            if res:
                self.lcd.show(["DOSE CONFIRMED!", res["med_name"][:16]], priority_seconds=6.0)
                self.store.log_event("med_taken", json.dumps(res, ensure_ascii=False))
                self.send_message(
                    f"✅ تم تسجيل أخذ الجرعة بنجاح:\n💊 {res['med_name']} — الساعة {res['logged_at'][11:16]}",
                    reply_markup=self.main_menu_keyboard(),
                )
            else:
                self.send_message("⚠️ لا توجد جرعة معلقة حالياً. حدد اسم الدواء مثل: /taken Panadol")

        elif low.startswith("/report") or low in ("تقرير", "التقرير"):
            arg_day = raw[7:].strip() if low.startswith("/report") else ""
            self.send_message("⏳ جاري تجهيز ملف الـ Excel وإرساله...")
            try:
                path = self.send_daily_report(arg_day or None)
                print(f"[Telegram] Sent Excel report: {path}", flush=True)
            except Exception as exc:
                self.send_message(f"❌ تعذر إنشاء التقرير: {exc}")

        elif low in ("/scan", "صور", "تصوير"):
            self.send_message("📷 جاري التقاط صورة من كاميرا الراسبيري باي وتحليل الدواء...")
            try:
                self.run_camera_med_scan()
            except Exception as exc:
                self.send_message(f"❌ تعذر التصوير: {exc}")

        elif low in ("/calibrate", "معايرة"):
            self.sensors.request_calibration()
            self.send_message(f"🔄 بدأت معايرة الحساسات لمدة {int(CALIBRATION_SECONDS)} ثانية. برجاء إبقاء الجهاز ثابتاً.")

        else:
            self.send_message("اختر أمراً من القائمة التالية:", reply_markup=self.main_menu_keyboard())

    def _poll_loop(self) -> None:
        # Flush old pending updates on startup so we don't replay stale commands
        try:
            init_r = requests.get(self._api_url("getUpdates"), params={"timeout": 1}, timeout=10).json()
            for u in init_r.get("result", []):
                self._offset = max(self._offset, int(u["update_id"]) + 1)
        except Exception:
            pass

        while not self.stop_event.is_set():
            try:
                resp = requests.get(
                    self._api_url("getUpdates"),
                    params={"offset": self._offset, "timeout": 6},
                    timeout=10,
                ).json()
                for upd in resp.get("result", []):
                    self._offset = int(upd["update_id"]) + 1
                    if "callback_query" in upd:
                        cb = upd["callback_query"]
                        sender_id = str((cb.get("from") or {}).get("id", ""))
                        if sender_id != self.chat_id:
                            continue
                        try:
                            requests.post(
                                self._api_url("answerCallbackQuery"),
                                json={"callback_query_id": cb["id"]},
                                timeout=5,
                            )
                        except Exception:
                            pass
                        data = cb.get("data", "")
                        mapping = {
                            "cmd_status": "/status",
                            "cmd_meds": "/meds",
                            "cmd_taken": "/taken",
                            "cmd_report": "/report",
                            "cmd_scan": "/scan",
                            "cmd_calibrate": "/calibrate",
                        }
                        if data in mapping:
                            self._handle_command(mapping[data])
                        elif data.startswith("taken_"):
                            self._handle_command("/taken " + data[6:])

                    elif "message" in upd:
                        msg = upd["message"]
                        chat_id = str((msg.get("chat") or {}).get("id", ""))
                        if chat_id != self.chat_id:
                            continue
                        text = msg.get("text", "")
                        if text:
                            self._handle_command(text)
            except Exception:
                self.stop_event.wait(3.0)

    def start(self) -> None:
        if not self.enabled:
            print("[Telegram] Disabled (missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID).", flush=True)
            return
        self.thread = threading.Thread(target=self._poll_loop, name="careband-telegram", daemon=True)
        self.thread.start()
        self.send_message(
            "🟢 تم تشغيل نظام NEXTRONIC CareBand بنجاح!\n"
            "الحساسات ومتابعة الأدوية جاهزة الآن.",
            reply_markup=self.main_menu_keyboard(),
        )

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=3)


# ============================================================
# 8. GEMINI LIVE VOICE COMPANION (EGYPTIAN ARABIC + TOOLS)
# ============================================================
CAREBAND_LIVE_PROMPT = r"""
You are NEXTRONIC CareBand Assistant, a warm, supportive, smart healthcare and
medication companion running on a Raspberry Pi wearable prototype.
Speak naturally in clear, friendly Egyptian Arabic by default (keep drug names,
dosages, and sensor names clear).

YOUR CAPABILITIES & TOOLS:
1. `scan_medication`: When the user asks to scan, photograph, or identify a medicine
   box/strip in front of the camera, call `scan_medication`. Tell them briefly in
   Egyptian Arabic that you are taking a photo and checking the medicine.
2. `add_medication`: When the user asks to add or schedule a medication (name, dosage,
   and 24h times like 08:00, 20:00), call `add_medication`. If time or dosage is missing,
   ask one short question.
3. `confirm_medication_taken`: When the user says they took their medicine ("أخدت الدواء",
   "أخدت الجرعة"), call `confirm_medication_taken` so it is logged and sent to Telegram.
4. `get_health_and_meds_status`: When the user asks about their heart rate/pulse,
   hand stability/sensors, or today's medication schedule, ALWAYS call this tool first
   and report only the real readings returned. Never invent vital signs.
5. `send_telegram_report`: When the user asks to send the daily report or Excel file
   to Telegram ("ابعت التقرير على تليجرام"), call `send_telegram_report`.
6. `recalibrate_sensors`: When the user asks to calibrate the sensors, call this tool.

SAFETY:
- Remind the user gently that pulse BPM from MAX30102 is an experimental wellness
  estimate, not a clinical medical diagnosis.
- Be concise, warm, encouraging, and easy for patients or elderly users to understand.
""".strip()

CAREBAND_LIVE_TOOLS = [
    {
        "function_declarations": [
            {
                "name": "scan_medication",
                "description": "Take a photo with the Raspberry Pi camera and identify the medication box/strip using CodeCraft Vision.",
                "parameters": {"type": "OBJECT", "properties": {}, "required": []},
            },
            {
                "name": "add_medication",
                "description": "Add a medication to the patient's daily reminder schedule.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "name": {"type": "STRING", "description": "Medication name, e.g., Concor 5mg"},
                        "dosage": {"type": "STRING", "description": "Dosage, e.g., 1 tablet"},
                        "times": {"type": "STRING", "description": "Comma-separated 24-hour times, e.g., 08:00,20:00"},
                        "notes": {"type": "STRING", "description": "Optional notes like after breakfast"},
                    },
                    "required": ["name", "dosage", "times"],
                },
            },
            {
                "name": "confirm_medication_taken",
                "description": "Log that the patient has taken their scheduled medication dose.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "med_name": {"type": "STRING", "description": "Medication name if mentioned, or empty for latest reminder"},
                    },
                    "required": [],
                },
            },
            {
                "name": "get_health_and_meds_status",
                "description": "Read current vital sensor readings (pulse BPM, motion, temp) and today's medication schedule/logs.",
                "parameters": {"type": "OBJECT", "properties": {}, "required": []},
            },
            {
                "name": "send_telegram_report",
                "description": "Generate today's Excel report (vitals + medications) and send it via Telegram.",
                "parameters": {"type": "OBJECT", "properties": {}, "required": []},
            },
            {
                "name": "recalibrate_sensors",
                "description": "Start a 20-second stationary sensor calibration.",
                "parameters": {"type": "OBJECT", "properties": {}, "required": []},
            },
        ]
    }
]


def resize_pcm16(raw: bytes, input_rate: int, output_rate: int) -> bytes:
    if not raw:
        return b""
    usable = len(raw) - (len(raw) % 2)
    samples = np.frombuffer(raw[:usable], dtype="<i2")
    if samples.size == 0 or input_rate == output_rate:
        return raw[:usable]
    new_len = max(1, int(round(samples.size * output_rate / input_rate)))
    old_pos = np.arange(samples.size, dtype=np.float64)
    new_pos = np.arange(new_len, dtype=np.float64) * input_rate / output_rate
    converted = np.clip(np.rint(np.interp(new_pos, old_pos, samples.astype(np.float64))), -32768, 32767).astype("<i2")
    return converted.tobytes()


def detect_audio_devices():
    """Return (in_id, in_rate, out_id, out_rate, in_name, out_name) or None."""
    try:
        import sounddevice as sd
        devs = sd.query_devices()
        in_dev, out_dev = sd.default.device
        in_id = int(in_dev) if in_dev is not None and int(in_dev) >= 0 else None
        out_id = int(out_dev) if out_dev is not None and int(out_dev) >= 0 else None

        if in_id is not None:
            info = sd.query_devices(in_id)
            nm = str(info["name"]).lower()
            if int(info["max_input_channels"]) <= 0 or "monitor" in nm or "loopback" in nm:
                in_id = None
            elif nm.strip() in ("pipewire", "default", "pulse"):
                try:
                    dsrc = subprocess.run(["pactl", "get-default-source"], capture_output=True, text=True, timeout=2).stdout.strip().lower()
                    if not dsrc or dsrc.endswith(".monitor") or "auto_null" in dsrc or "loopback" in dsrc:
                        in_id = None
                except Exception:
                    pass
        if in_id is None:
            for idx, d in enumerate(devs):
                nm = str(d["name"]).lower()
                if int(d["max_input_channels"]) > 0 and "usb" in nm and "monitor" not in nm:
                    in_id = idx
                    break

        if out_id is not None:
            info = sd.query_devices(out_id)
            if int(info["max_output_channels"]) <= 0:
                out_id = None
        if out_id is None:
            for idx, d in enumerate(devs):
                nm = str(d["name"]).lower()
                if int(d["max_output_channels"]) > 0 and ("usb" in nm or "headphone" in nm or "pipewire" in nm):
                    out_id = idx
                    break

        if in_id is None or out_id is None:
            return None
        in_info = sd.query_devices(in_id)
        out_info = sd.query_devices(out_id)
        return (
            in_id,
            int(round(float(in_info["default_samplerate"]))),
            out_id,
            int(round(float(out_info["default_samplerate"]))),
            str(in_info["name"]),
            str(out_info["name"]),
        )
    except Exception:
        return None


async def run_gemini_live_loop(
    sensors: SensorMonitor,
    med_mgr: MedicationManager,
    tg_bot: TelegramBotManager,
    lcd: I2CLCD,
    store: CareStore,
    reminder_queue: asyncio.Queue[str],
    stop_event: threading.Event,
) -> None:
    if not GEMINI_API_KEY:
        print("[Gemini Live] GEMINI_API_KEY missing; voice assistant disabled.", flush=True)
        return

    audio_rates = detect_audio_devices()
    if audio_rates is None:
        print("[Gemini Live] No microphone/speaker pair detected; running in Sensors + Meds + Telegram mode.", flush=True)
        return

    import sounddevice as sd
    from google import genai
    from google.genai import types

    in_id, input_rate, out_id, output_rate, in_name, out_name = audio_rates
    print(f"[Gemini Live] Audio ready | Mic: {in_name} ({input_rate}Hz) | Headphones/Spk: {out_name} ({output_rate}Hz)", flush=True)
    live_models = []
    for m in (GEMINI_LIVE_MODEL, "gemini-2.5-flash-native-audio-preview-12-2025", "gemini-2.5-flash-native-audio-preview-09-2025"):
        if m and m not in live_models:
            live_models.append(m)
    model_idx = 0
    client = genai.Client(
        api_key=GEMINI_API_KEY,
        http_options=types.HttpOptions(api_version=GOOGLE_API_VERSION),
    )

    config = {
        "response_modalities": ["AUDIO"],
        "input_audio_transcription": {},
        "output_audio_transcription": {},
        "speech_config": {
            "voice_config": {"prebuilt_voice_config": {"voice_name": GEMINI_VOICE}}
        },
        "system_instruction": CAREBAND_LIVE_PROMPT,
        "tools": CAREBAND_LIVE_TOOLS,
    }

    while not stop_event.is_set():
        try:
            loop = asyncio.get_running_loop()
            mic_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=40)
            send_lock = asyncio.Lock()

            def enqueue_audio(raw: bytes) -> None:
                if mic_queue.full():
                    try:
                        mic_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    mic_queue.put_nowait(raw)
                except asyncio.QueueFull:
                    pass

            def mic_cb(indata, frames, time_info, status) -> None:
                mono = indata[:, 0].copy().astype("<i2", copy=False).tobytes()
                loop.call_soon_threadsafe(enqueue_audio, mono)

            active_model = live_models[model_idx % len(live_models)]
            spk_q: queue.Queue = queue.Queue(maxsize=220)
            spk_flush = threading.Event()
            spk_state: dict[str, Any] = {"audio": None, "pos": 0}

            def spk_cb(outdata, frames, time_info, status) -> None:
                outdata.fill(0)
                out = outdata[:, 0]
                wr = 0
                if spk_flush.is_set():
                    spk_state["audio"] = None
                    spk_state["pos"] = 0
                    while not spk_q.empty():
                        try:
                            spk_q.get_nowait()
                        except queue.Empty:
                            break
                    spk_flush.clear()
                while wr < frames:
                    cur = spk_state["audio"]
                    pos = spk_state["pos"]
                    if cur is None or pos >= len(cur):
                        try:
                            cur = spk_q.get_nowait()
                        except queue.Empty:
                            break
                        spk_state["audio"] = cur
                        spk_state["pos"] = 0
                        pos = 0
                    c = min(frames - wr, len(cur) - pos)
                    out[wr:wr + c] = cur[pos:pos + c]
                    wr += c
                    spk_state["pos"] += c

            print(f"[Gemini Live] Connecting to {active_model}...", flush=True)
            async with client.aio.live.connect(model=active_model, config=config) as session:
                print(f"[Gemini Live] Connected ({active_model}). Speak in Egyptian Arabic!", flush=True)
                async with send_lock:
                    await session.send_realtime_input(
                        text="رحب بالمريض باختصار باللهجة المصرية، وطمنه إن CareBand شغال وبيتابع أدويته ومؤشراته الحيوية."
                    )

                async def send_mic():
                    while not stop_event.is_set():
                        raw = await mic_queue.get()
                        pcm = resize_pcm16(raw, input_rate, 16000)
                        if pcm:
                            async with send_lock:
                                await session.send_realtime_input(
                                    audio=types.Blob(data=pcm, mime_type="audio/pcm;rate=16000")
                                )

                async def forward_reminders():
                    while not stop_event.is_set():
                        alert_msg = await reminder_queue.get()
                        async with send_lock:
                            await session.send_realtime_input(
                                text=f"تنبيه عاجل للمريض الآن باللهجة المصرية: {alert_msg}. نبه المريض بلطف واسأله يأكد لما ياخد الدواء."
                            )

                async def receive_live():
                    while not stop_event.is_set():
                        async for response in session.receive():
                            server = getattr(response, "server_content", None)
                            if server:
                                if getattr(server, "interrupted", False):
                                    spk_flush.set()
                                in_tr = getattr(server, "input_transcription", None)
                                if in_tr and getattr(in_tr, "text", None):
                                    t = in_tr.text.strip()
                                    print(f"[You] {t}", flush=True)
                                    store.add_voice_transcript("user", t)

                                out_tr = getattr(server, "output_transcription", None)
                                if out_tr and getattr(out_tr, "text", None):
                                    t = out_tr.text.strip()
                                    print(f"[CareBand] {t}", flush=True)
                                    store.add_voice_transcript("assistant", t)

                                turn = getattr(server, "model_turn", None)
                                if turn:
                                    for part in turn.parts:
                                        inline = getattr(part, "inline_data", None)
                                        if inline and getattr(inline, "data", None):
                                            audio_bytes = inline.data
                                            if isinstance(audio_bytes, str):
                                                audio_bytes = base64.b64decode(audio_bytes)
                                            audio_bytes = audio_bytes[: len(audio_bytes) - (len(audio_bytes) % 2)]
                                            if audio_bytes:
                                                if output_rate != 24000:
                                                    audio_bytes = resize_pcm16(audio_bytes, 24000, output_rate)
                                                samples = np.frombuffer(audio_bytes, dtype="<i2").copy()
                                                if samples.size:
                                                    try:
                                                        spk_q.put_nowait(samples)
                                                    except queue.Full:
                                                        pass

                            tool_call = getattr(response, "tool_call", None)
                            if tool_call:
                                responses = []
                                for call in getattr(tool_call, "function_calls", None) or []:
                                    fname = str(getattr(call, "name", ""))
                                    cid = getattr(call, "id", None)
                                    args = getattr(call, "args", None) or {}
                                    try:
                                        if fname == "scan_medication":
                                            report = await asyncio.to_thread(tg_bot.run_camera_med_scan)
                                            res_payload = {"status": "ok", "medication_report": report}
                                        elif fname == "add_medication":
                                            added = med_mgr.add_medication(
                                                name=str(args.get("name", "")),
                                                dosage=str(args.get("dosage", "1 dose")),
                                                times=str(args.get("times", "")),
                                                notes=str(args.get("notes", "")),
                                            )
                                            tg_bot.send_message(
                                                f"💊 تم إضافة دواء جديد صوتياً:\n{added['name']} ({added['dosage']}) — {', '.join(added['times'])}"
                                            )
                                            res_payload = {"status": "added", "medication": added}
                                        elif fname == "confirm_medication_taken":
                                            taken = med_mgr.mark_taken(str(args.get("med_name", "")), method="voice")
                                            if taken:
                                                lcd.show(["DOSE CONFIRMED!", taken["med_name"][:16]], priority_seconds=6.0)
                                                tg_bot.send_message(
                                                    f"✅ المريض أكد صوتياً أخذ الدواء:\n💊 {taken['med_name']} — {taken['logged_at'][11:16]}"
                                                )
                                                res_payload = {"status": "confirmed", "dose": taken}
                                            else:
                                                res_payload = {"status": "not_found", "message": "No pending medication dose found."}
                                        elif fname == "get_health_and_meds_status":
                                            res_payload = {
                                                "vitals": sensors.snapshot_dict(),
                                                "medications_summary": med_mgr.summary_text(),
                                            }
                                        elif fname == "send_telegram_report":
                                            path = await asyncio.to_thread(tg_bot.send_daily_report)
                                            res_payload = {"status": "sent", "file": str(path)}
                                        elif fname == "recalibrate_sensors":
                                            sensors.request_calibration()
                                            res_payload = {"status": "started", "seconds": CALIBRATION_SECONDS}
                                        else:
                                            res_payload = {"status": "unknown_tool"}
                                    except Exception as exc:
                                        res_payload = {"status": "error", "message": str(exc)}

                                    responses.append(
                                        types.FunctionResponse(name=fname, id=cid, response=res_payload)
                                    )
                                if responses:
                                    async with send_lock:
                                        await session.send_tool_response(function_responses=responses)
                        await asyncio.sleep(0.01)

                with sd.InputStream(
                    device=in_id, samplerate=input_rate, channels=1, dtype="int16", blocksize=1024, callback=mic_cb
                ), sd.OutputStream(
                    device=out_id, samplerate=output_rate, channels=1, dtype="int16", blocksize=1024, callback=spk_cb
                ):
                    await asyncio.gather(send_mic(), forward_reminders(), receive_live())
        except asyncio.CancelledError:
            break
        except Exception as exc:
            if stop_event.is_set():
                break
            print(f"[Gemini Live reconnect] ({live_models[model_idx % len(live_models)]}) {type(exc).__name__}: {exc}", flush=True)
            model_idx += 1
            await asyncio.sleep(3.0)


# ============================================================
# 9. BACKGROUND SCHEDULER (MEDICATIONS + LCD + DAILY REPORT)
# ============================================================
def background_coordinator(
    sensors: SensorMonitor,
    med_mgr: MedicationManager,
    tg_bot: TelegramBotManager,
    lcd: I2CLCD,
    store: CareStore,
    stop_event: threading.Event,
    loop: asyncio.AbstractEventLoop | None = None,
    reminder_queue: asyncio.Queue[str] | None = None,
) -> None:
    last_report_day = ""
    screen_idx = 0
    last_lcd_tick = 0.0

    while not stop_event.is_set():
        now = datetime.now()
        today_str = now.date().isoformat()
        hhmm = now.strftime("%H:%M")

        # 1. Check due medications
        for med in med_mgr.list_medications(active_only=True):
            if hhmm in med["times"] and not med_mgr.has_log_for_slot(med["id"], today_str, hhmm):
                med_mgr.record_reminder(med, today_str, hhmm)
                store.log_event("med_reminder", f"{med['name']} ({med['dosage']}) @ {hhmm}")
                print(f"[MED REMINDER] {med['name']} ({med['dosage']}) at {hhmm}", flush=True)

                lcd.show([f"TAKE MED: {hhmm}", med["name"][:16]], priority_seconds=20.0)
                tg_msg = (
                    f"⏰ تذكير بموعد الدواء ({hhmm}):\n"
                    f"💊 الدواء: {med['name']}\n"
                    f"💉 الجرعة: {med['dosage']}\n"
                    f"📝 ملاحظات: {med['notes'] or 'لا يوجد'}\n\n"
                    f"اضغط بالأسفل لتأكيد أخذ الجرعة:"
                )
                kb = {
                    "inline_keyboard": [
                        [{"text": f"✅ تم أخذ {med['name']}", "callback_data": f"taken_{med['id']}"}]
                    ]
                }
                tg_bot.send_message(tg_msg, reply_markup=kb)

                if loop and reminder_queue:
                    voice_note = f"حان الآن موعد دواء {med['name']}، الجرعة {med['dosage']}. {med['notes']}"
                    loop.call_soon_threadsafe(reminder_queue.put_nowait, voice_note)

        # 2. Automatic daily Excel report at configured time (default 22:00)
        if hhmm == DAILY_REPORT_TIME and last_report_day != today_str:
            last_report_day = today_str
            try:
                path = tg_bot.send_daily_report(today_str)
                print(f"[Auto Report] Daily Excel report sent: {path}", flush=True)
            except Exception as exc:
                print(f"[Auto Report warning] {exc}", flush=True)

        # 3. Rotate LCD screens every 4 seconds (unless calibrating or priority alert)
        mono = time.monotonic()
        if mono - last_lcd_tick >= 4.0:
            last_lcd_tick = mono
            snap = sensors.snapshot_dict()
            if sensors.calibrating:
                lcd.show(["CALIBRATING MPU", f"WAIT {sensors.calibration_remaining} SEC..."])
            else:
                if screen_idx == 0:
                    bpm = f"{int(snap['pulse_bpm_experimental'])}BPM" if snap["pulse_bpm_experimental"] else "NO FINGER"
                    mpu = snap["motion_state"][:10].upper() if snap["mpu_connected"] else "NO MPU"
                    lcd.show([f"HR:{bpm}", f"MOV:{mpu}"])
                elif screen_idx == 1:
                    nxt = med_mgr.next_upcoming_dose()
                    if nxt:
                        lcd.show([f"NEXT MED {nxt[0]}", nxt[1][:16]])
                    else:
                        lcd.show(["NO MEDS SET", "USE /addmed"])
                else:
                    lcd.show([f"CAREBAND {hhmm}", "TG BOT: ONLINE" if tg_bot.enabled else "LOCAL MODE"])
                screen_idx = (screen_idx + 1) % 3

        stop_event.wait(2.0)


# ============================================================
# 10. DIAGNOSTICS & MAIN ENTRYPOINT
# ============================================================
def run_diagnostics(store: CareStore, med_mgr: MedicationManager, tg_bot: TelegramBotManager) -> None:
    print("=== NEXTRONIC CAREBAND DIAGNOSTICS ===")
    print(f"1. SQLite Storage: OK ({store.db_path})")
    print(f"2. Medications Registered: {len(med_mgr.list_medications())}")

    try:
        with SMBus(I2C_BUS) as bus:
            found = []
            for addr in range(0x03, 0x78):
                try:
                    bus.write_quick(addr)
                    found.append(f"0x{addr:02X}")
                except OSError:
                    pass
            print(f"3. I2C Bus {I2C_BUS} devices: {found or 'None detected'}")
    except Exception as exc:
        print(f"3. I2C Bus error: {exc}")

    lcd = I2CLCD()
    print(f"4. LCD (0x{LCD_ADDRESS:02X}): {'CONNECTED' if lcd.available else 'Not connected / check 5V wiring'}")
    if lcd.available:
        lcd.show(["NEXTRONIC", "CareBand Ready"])
        time.sleep(1.5)
        lcd.close()

    cam_bin = shutil.which("rpicam-still") or shutil.which("libcamera-still")
    print(f"5. Camera binary: {cam_bin or 'Not installed'}")
    print(f"6. Audio devices: {'Ready' if detect_audio_devices() else 'No mic/speaker pair detected (optional)'}")
    print(f"7. Telegram Bot: {'Configured (Chat ID: ' + TELEGRAM_CHAT_ID + ')' if tg_bot.enabled else 'Missing token/chat_id'}")


def main() -> int:
    parser = argparse.ArgumentParser(description="NEXTRONIC CareBand Full System")
    parser.add_argument("--run", action="store_true", help="Start full CareBand monitoring (default if no flag)")
    parser.add_argument("--no-voice", action="store_true", help="Run without Gemini Live audio")
    parser.add_argument("--test", action="store_true", help="Run non-blocking hardware & API diagnostics")
    parser.add_argument("--scan", action="store_true", help="Capture medication photo and analyze via CodeCraft")
    parser.add_argument("--send-report", action="store_true", help="Export today's Excel report and send to Telegram")
    args = parser.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    store = CareStore()
    med_mgr = MedicationManager(store.db_path)
    lcd = I2CLCD()
    sensors = SensorMonitor(store)
    tg_bot = TelegramBotManager(store, med_mgr, sensors, lcd)

    try:
        if args.test:
            run_diagnostics(store, med_mgr, tg_bot)
            return 0

        if args.scan:
            report = tg_bot.run_camera_med_scan()
            print("\n=== MEDICATION VISION REPORT ===\n" + report)
            return 0

        if args.send_report:
            path = tg_bot.send_daily_report()
            print(f"Excel report generated & sent: {path}")
            return 0

        print("=" * 60)
        print("NEXTRONIC CAREBAND — VITALS + MEDICATIONS + AI + TELEGRAM")
        print("=" * 60)

        lcd.show(["NEXTRONIC", "CareBand Booting"])
        sensors.start()
        cal = sensors.wait_for_initial_calibration(timeout=CALIBRATION_SECONDS + 4.0)
        print(f"[Startup] Sensor status: {sensors.snapshot_dict()['status']} | Calibration: {cal['status']}", flush=True)

        tg_bot.start()
        stop_event = threading.Event()

        aud_info = None if args.no_voice else detect_audio_devices()
        print(f"[Startup] GEMINI_API_KEY: {'OK' if GEMINI_API_KEY else 'MISSING'} | Audio: {f'{aud_info[4]} / {aud_info[5]}' if aud_info else 'NOT DETECTED'}", flush=True)
        if args.no_voice or not GEMINI_API_KEY or aud_info is None:
            if not args.no_voice:
                why = "GEMINI_API_KEY missing in .env" if not GEMINI_API_KEY else "No mic+headphones detected (check pactl / USB audio)"
                print(f"[Gemini Live] Skipped: {why}", flush=True)
            coord = threading.Thread(
                target=background_coordinator,
                args=(sensors, med_mgr, tg_bot, lcd, store, stop_event),
                daemon=True,
            )
            coord.start()
            print("[CareBand] Running continuously (Sensors + Med Scheduler + Telegram Bot). Press Ctrl+C to stop.", flush=True)
            while not stop_event.is_set():
                time.sleep(1.0)
        else:
            async def async_runner():
                loop = asyncio.get_running_loop()
                rem_q: asyncio.Queue[str] = asyncio.Queue()
                coord = threading.Thread(
                    target=background_coordinator,
                    args=(sensors, med_mgr, tg_bot, lcd, store, stop_event, loop, rem_q),
                    daemon=True,
                )
                coord.start()
                await run_gemini_live_loop(sensors, med_mgr, tg_bot, lcd, store, rem_q, stop_event)

            asyncio.run(async_runner())

        return 0
    except KeyboardInterrupt:
        print("\n[CareBand] Shutting down cleanly...", flush=True)
        return 0
    finally:
        if "stop_event" in locals():
            stop_event.set()
        tg_bot.stop()
        sensors.stop()
        lcd.close()
        med_mgr.close()
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
