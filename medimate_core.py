#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MediMate v2 — Single-MPU + MAX30100/102 + LCD + Vision Verification + Drug Profile Lookup + Fast-Forest ML + Telegram."""
from __future__ import annotations

import csv
import json
import math
import mimetypes
import random
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import requests

import medimate_config as cfg
import medimate_storage as db

try:
    from smbus2 import SMBus, i2c_msg
except Exception:
    SMBus = i2c_msg = None

try:
    from google import genai
    from google.genai import types
except Exception:
    genai = types = None


STATE_GUIDANCE = {
    0: {"level": "CALM", "is_alert": False, "steps": ["Hand posture and resting optical pulse are calm and steady.", "Ideal baseline for taking medications or measuring optical vitals."], "tip": "Keep your wrist relaxed and follow your scheduled MediMate reminders."},
    1: {"level": "POSITIVE", "is_alert": False, "steps": ["Smooth deliberate hand motion (0.4-2.3 Hz) detected, such as reaching for a pill bottle or glass.", "Normal voluntary activity — no tremor indicators present."], "tip": "Confirm your dose via voice ('أخدت الدواء'), Web Dashboard, or Telegram."},
    2: {"level": "ADVISORY", "is_alert": True, "steps": ["Brisk non-tremor arm movement detected.", "Keep your hand still for 5 seconds if you want a clean optical pulse reading."], "tip": "Motion artifacts can affect optical pulse estimation; pause briefly to measure."},
    3: {"level": "CAUTION", "is_alert": True, "steps": ["Mild repetitive 3-9 Hz wrist oscillation detected above calibrated baseline.", "Rest your forearm comfortably on a table and relax your grip."], "tip": "If holding pills or water, use both hands or a stable surface."},
    4: {"level": "ADVISORY", "is_alert": True, "steps": ["Experimental optical heart rate estimate is elevated while hands remain calm.", "Sit comfortably, breathe slowly (4s inhale / 4s exhale), and re-check after resting."], "tip": "Experimental wellness estimate only — verify with a certified medical monitor if you feel unwell."},
    5: {"level": "HIGH", "is_alert": True, "steps": ["Experimental optical SpO2 estimate dipped below 93%.", "Ensure finger is warm and gently resting over the MAX30100/102 LED without pressing hard."], "tip": "Prototype optical estimate only — verify with a clinical pulse oximeter if symptoms occur."},
    6: {"level": "HIGH", "is_alert": True, "steps": ["Sustained rapid hand shaking (4-12 Hz) paired with elevated optical pulse.", "Pause activity, sit safely, lower your shoulders, and rest both hands."], "tip": "Caregiver notification can be sent via Telegram if this persists."},
    7: {"level": "CRITICAL", "is_alert": True, "steps": ["Combined biometric alert: intense rapid shake/jolt with high pulse and dipped SpO2 estimate.", "Stop immediately, sit or lie down safely, and alert a family member or caregiver."], "tip": "MediMate is an educational wearable prototype, not an emergency medical device — seek qualified care if unwell."},
}

MEDICATION_VISION_PROMPT = """
You are MediMate Vision, an expert AI medication-identification and adherence verification assistant
for the MediMate Smart Wearable Glove in Egypt.
Inspect the image carefully AND compare any detected medicine against the patient's medication schedule provided in the prompt.

Return STRICT JSON ONLY with this exact schema:
{
  "drug_name": "English brand/generic name (empty if no medicine visible)",
  "active_ingredient": "Active ingredient(s)",
  "strength": "e.g., 5 mg or 500 mg (or 'غير واضح')",
  "dosage_form": "tablets / capsules / syrup / drops / etc.",
  "expiry_date": "Printed expiry date or 'غير واضح' (NEVER guess)",
  "benefits": "المميزات والاستخدامات الشائعة باختصار بالعربي المصري",
  "side_effects": "الأعراض الجانبية الشائعة وأهم التحذيرات بالعربي المصري",
  "approx_price_egp": "السعر التقريبي في مصر بالجنيه مع ملاحظة 'تقريبي — يُرجى مراجعة الصيدلية'",
  "alternatives": "أقرب البدائل/المثائل بنفس المادة الفعالة مع تنبيه عدم التبديل إلا بمراجعة الطبيب أو الصيدلي",
  "suggested_dosage": "e.g., 1 tablet",
  "suggested_frequency_per_day": 1,
  "suggested_times": "e.g., 08:00 or 08:00,20:00",
  "verification_status": "MATCH_DUE | MATCH_NOT_DUE | MISMATCH | NOT_IN_SCHEDULE | NO_MEDICINE",
  "matched_med_id": null,
  "verification_message": "رسالة واضحة ومباشرة باللهجة المصرية تطابق الدواء مع جدول المريض والجرعة الحالية",
  "report_ar": "تقرير كامل ومنسق ومريح للقراءة باللهجة المصرية يشمل: نتيجة المطابقة مع الجدول، اسم الدواء والمادة الفعالة والتركيز، الصلاحية، المميزات والاستخدام، الأعراض الجانبية، السعر التقريبي، أقرب البدائل، وتنبيه الالتزام بروشتة الطبيب."
}

VERIFICATION RULES:
- MATCH_DUE: The scanned drug matches a medication in the patient's schedule that is currently due, has an open/missed reminder, or is the next upcoming dose within ~90 minutes.
- MATCH_NOT_DUE: The scanned drug is in the patient's schedule, but its scheduled time is not right now (state its exact scheduled time!).
- MISMATCH: The patient has a pending/due medication right now, and the scanned medicine is a DIFFERENT drug! Warn them clearly and tell them the right medicine name.
- NOT_IN_SCHEDULE: Valid medicine identified, no urgent mismatch, and it is not yet in the schedule.
- NO_MEDICINE: No medicine box, strip, or bottle is visible.
Never invent unreadable expiry dates or prescribe doses — always remind the user to follow their doctor's prescription.
""".strip()

MEDICATION_LOOKUP_PROMPT = """
You are MediMate Drug Info Assistant in Egypt.
Given a medication name, return STRICT JSON ONLY with helpful educational information in Egyptian Arabic (keeping English drug names/ingredients clear):
{
  "drug_name": "Standardized English name",
  "active_ingredient": "Active ingredient(s)",
  "benefits": "الاستخدامات والمميزات الشائعة بالعربي المصري",
  "side_effects": "أشهر الأعراض الجانبية والتحذيرات بالعربي المصري",
  "approx_price_egp": "السعر التقريبي في مصر بالجنيه (مع ملاحظة 'تقريبي وقد يتغير في الصيدلية')",
  "alternatives": "أقرب 2-3 بدائل/مثائل بنفس المادة الفعالة في السوق المصري (مع تنبيه استشارة الطبيب أو الصيدلي قبل التبديل)",
  "typical_frequency_per_day": 1,
  "typical_times": "08:00",
  "notes": "نصيحة عامة مثل بعد الأكل أو قبل الأكل + تنبيه الالتزام بتعليمات الطبيب"
}
""".strip()


def _parse_json_object(raw_text: str) -> dict[str, Any]:
    txt = (raw_text or "").strip()
    s, e = txt.find("{"), txt.rfind("}")
    if s >= 0 and e > s:
        try:
            obj = json.loads(txt[s : e + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return {}


class I2CLCD:
    ROW_OFFSETS = {2: (0x00, 0x40), 4: (0x00, 0x40, 0x14, 0x54)}

    def __init__(self, address: int = cfg.LCD_ADDR, bus_number: int = cfg.I2C_BUS):
        self.address = address
        self.bus_number = bus_number
        self.rows = cfg.LCD_ROWS if cfg.LCD_ROWS in self.ROW_OFFSETS else 2
        self.cols = cfg.LCD_COLS if cfg.LCD_COLS in (16, 20) else 16
        self.offsets = self.ROW_OFFSETS[self.rows]
        self.bus = None
        self.backlight = 0x08
        self.available = False
        self._lock = threading.RLock()
        self._override_until = 0.0
        self._connect()

    def _connect(self) -> bool:
        if SMBus is None:
            return False
        try:
            if self.bus:
                try: self.bus.close()
                except Exception: pass
            self.bus = SMBus(self.bus_number)
            time.sleep(0.05)
            self._write_nibble(0x30); time.sleep(0.005)
            self._write_nibble(0x30); time.sleep(0.001)
            self._write_nibble(0x30); self._write_nibble(0x20)
            self.command(0x28 if self.rows > 1 else 0x20)
            self.command(0x0C); self.command(0x06); self.clear()
            self.available = True
            return True
        except Exception:
            self.available = False
            if self.bus:
                try: self.bus.close()
                except Exception: pass
                self.bus = None
            return False

    def _write(self, val: int) -> None:
        if self.bus is None: raise OSError("LCD closed")
        self.bus.write_byte(self.address, val | self.backlight)

    def _pulse(self, val: int) -> None:
        self._write(val | 0x04); time.sleep(0.0005)
        self._write(val & ~0x04); time.sleep(0.0001)

    def _write_nibble(self, nib: int, rs: int = 0) -> None:
        v = (nib & 0xF0) | rs; self._write(v); self._pulse(v)

    def _send(self, val: int, rs: int = 0) -> None:
        self._write_nibble(val & 0xF0, rs); self._write_nibble((val << 4) & 0xF0, rs)

    def command(self, val: int) -> None:
        self._send(val, 0); time.sleep(0.002)

    def write_char(self, val: int) -> None:
        self._send(val, 0x01)

    def clear(self) -> None:
        self.command(0x01); time.sleep(0.003)

    def show(self, lines: list[str] | tuple[str, ...], priority_seconds: float = 0.0) -> bool:
        with self._lock:
            now = time.monotonic()
            if priority_seconds <= 0.0 and now < self._override_until:
                return self.available
            if priority_seconds > 0.0:
                self._override_until = now + priority_seconds
            if not self.available and not self._connect():
                return False
            try:
                for row in range(self.rows):
                    txt = str(lines[row] if row < len(lines) else "").encode("ascii", errors="replace").decode("ascii")
                    txt = txt[: self.cols].ljust(self.cols)
                    self.command(0x80 | self.offsets[row])
                    for ch in txt:
                        self.write_char(ord(ch))
                return True
            except Exception:
                self.available = False
                return False

    def close(self) -> None:
        with self._lock:
            if self.bus:
                try: self.clear(); self._write(0x00)
                except Exception: pass
                try: self.bus.close()
                except Exception: pass
                self.bus = None
            self.available = False


def check_pi_camera() -> tuple[bool, str]:
    exe = shutil.which("rpicam-still") or shutil.which("libcamera-still")
    if not exe:
        return False, "rpicam-still not installed"
    try:
        res = subprocess.run([exe, "--list-cameras"], capture_output=True, text=True, timeout=6)
        out = (res.stdout or "") + "\n" + (res.stderr or "")
        for ln in out.splitlines():
            s = ln.strip()
            if s.startswith("0 :"):
                return True, s[:72]
        return False, ("No CSI camera detected" if "no cameras available" in out.lower() else "Camera unavailable")
    except Exception as exc:
        return False, str(exc)[:60]


def capture_pi_photo(prefix: str = "med_pi") -> Path:
    exe = shutil.which("rpicam-still") or shutil.which("libcamera-still")
    if not exe:
        raise RuntimeError("rpicam-still is not installed on this Raspberry Pi.")
    cfg.CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
    out = cfg.CAPTURES_DIR / f"{prefix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg"
    res = subprocess.run(
        [exe, "--nopreview", "--timeout", str(cfg.CAMERA_TIMEOUT_MS), "--width", "1280", "--height", "720", "--quality", "85", "-o", str(out)],
        capture_output=True, text=True, timeout=35,
    )
    if res.returncode != 0 or not out.is_file() or out.stat().st_size < 1000:
        raise RuntimeError((res.stderr or res.stdout or "Camera capture failed").strip())
    return out


def _build_schedule_context_for_vision() -> str:
    payload = {
        "current_local_time": datetime.now().strftime("%H:%M"),
        "active_medications": [
            {"id": m["id"], "name": m["name"], "dosage": m["dosage"], "times": m["times"], "doctor_name": m["doctor_name"], "notes": m["notes"]}
            for m in db.list_medications(active_only=True)
        ],
        "open_unconfirmed_reminders_today": [
            {"med_id": r["med_id"], "med_name": r["med_name"], "scheduled_time": r["scheduled_time"]}
            for r in db.get_open_reminders()
        ],
        "next_upcoming_dose": db.next_upcoming_dose(),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def analyze_medication_image(image_path: Path) -> tuple[str, dict[str, Any]]:
    api_key = cfg.load_api_key()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is missing. Set it in .env or save it from the dashboard.")
    if genai is None:
        raise RuntimeError("google-genai package is not installed.")
    if not image_path.is_file():
        raise FileNotFoundError(image_path)
    if image_path.stat().st_size > cfg.MAX_IMAGE_BYTES:
        raise RuntimeError("Image exceeds 12 MB limit.")

    mime = mimetypes.guess_type(str(image_path))[0] or "image/jpeg"
    sched_ctx = _build_schedule_context_for_vision()
    client = genai.Client(api_key=api_key)
    try:
        resp = client.models.generate_content(
            model=cfg.GEMINI_VISION_MODEL,
            contents=[
                types.Part.from_bytes(data=image_path.read_bytes(), mime_type=mime),
                (
                    "Identify the medication box/strip in this image, provide its benefits, common side effects, "
                    "approximate Egypt price, and alternatives, AND verify it against the patient's schedule below.\n\n"
                    f"PATIENT SCHEDULE CONTEXT:\n{sched_ctx}"
                ),
            ],
            config=types.GenerateContentConfig(
                system_instruction=MEDICATION_VISION_PROMPT,
                response_mime_type="application/json",
                temperature=0.15,
                max_output_tokens=1600,
            ),
        )
        raw = (resp.text or "").strip()
        if not raw:
            raise RuntimeError("Gemini Vision returned an empty response.")
        parsed = _parse_json_object(raw)
        if parsed:
            report_ar = str(parsed.get("report_ar") or "").strip()
            if not report_ar:
                lines = []
                if parsed.get("verification_message"): lines.append(f"🔎 المطابقة مع الجدول: {parsed['verification_message']}")
                if parsed.get("drug_name"): lines.append(f"💊 الدواء: {parsed['drug_name']} ({parsed.get('strength', '')}) — {parsed.get('active_ingredient', '')}")
                if parsed.get("expiry_date"): lines.append(f"📅 الصلاحية: {parsed['expiry_date']}")
                if parsed.get("benefits"): lines.append(f"✨ الاستخدام والمميزات: {parsed['benefits']}")
                if parsed.get("side_effects"): lines.append(f"⚠️ الأعراض الجانبية: {parsed['side_effects']}")
                if parsed.get("approx_price_egp"): lines.append(f"💰 السعر التقريبي: {parsed['approx_price_egp']}")
                if parsed.get("alternatives"): lines.append(f"🔄 أقرب البدائل: {parsed['alternatives']}")
                report_ar = "\n".join(lines) or raw
            return report_ar, parsed
        return raw, {"verification_status": "NOT_IN_SCHEDULE", "verification_message": ""}
    finally:
        try: client.close()
        except Exception: pass


def lookup_medication_profile(drug_name: str) -> dict[str, Any]:
    name = str(drug_name or "").strip()
    if not name:
        raise ValueError("Drug name is required.")
    api_key = cfg.load_api_key()
    if not api_key or genai is None:
        raise RuntimeError("GEMINI_API_KEY or google-genai is missing.")
    client = genai.Client(api_key=api_key)
    try:
        resp = client.models.generate_content(
            model=cfg.GEMINI_INFO_MODEL,
            contents=f"Provide the complete educational profile in Egyptian Arabic for medication: {name}",
            config=types.GenerateContentConfig(
                system_instruction=MEDICATION_LOOKUP_PROMPT,
                response_mime_type="application/json",
                temperature=0.15,
                max_output_tokens=1100,
            ),
        )
        parsed = _parse_json_object(resp.text or "")
        if not parsed:
            raise RuntimeError("Could not parse drug profile JSON.")
        return parsed
    finally:
        try: client.close()
        except Exception: pass


class MediMateEngine:
    def __init__(self, enable_sensors: bool = True, lcd: I2CLCD | None = None):
        self.enable_sensors = enable_sensors
        self.lcd = lcd
        self.lock = threading.RLock()
        self.running = False
        self._thread = None
        self._sensor_thread = None

        self.model = None; self.fast_fn = None; self.fast_forest = None
        self.model_features = ["gyro_rms_dps", "gyro_hp_rms_dps", "dyn_accel_rms_g", "dominant_freq_hz", "tremor_band_ratio", "bpm", "spo2_pct"]
        self.last_inference_ms = 0.0
        self.cal: dict[str, Any] = {}; self.meta: dict[str, Any] = {}; self.state_name_to_id: dict[str, int] = {}

        self.mpu_online = False; self.mpu_who = None; self.mpu_temp_c = None
        self.max_online = False; self.max_chip = "AUTO"; self.max_part_id = None; self.finger_present = False
        self.camera_online = False; self.camera_info = "Checking..."
        self.mic_online = False; self.speaker_online = False
        self.mic_name = "Not connected"; self.speaker_name = "Not connected"; self.voice_stream_active = False

        self.mpu_win = deque(maxlen=150)
        self.mpu_cal = {"status": "pending", "valid": False, "gyro_bias_dps": [0.0, 0.0, 0.0], "gyro_noise_rms_dps": None, "accel_noise_rms_g": None}
        self.calibrating = False; self.cal_remaining = 0
        self.cal_requested = threading.Event(); self.cal_done = threading.Event()

        self.live_ir = 0; self.live_red = 0; self.live_bpm = None; self.live_spo2 = None
        self.ppg_quality = "sensor standby"; self.ppg_wave = deque(maxlen=40)

        self.current_state_id = 0; self.pending_state_id = 0; self.pending_ticks = 0
        self.sim_state_id = None; self.sim_until = 0.0; self.sim_rng = random.Random()
        self.manual_override = None

        self._csv_ready = False; self.latest_snapshot: dict[str, Any] = {}
        self.on_event = None; self.on_state_recorded = None
        self.jsonl_path = cfg.SENSOR_LOGS_DIR / f"medimate_sensors_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl"

    def load_artifacts(self) -> None:
        self.cal = json.loads(cfg.CAL_PATH.read_text(encoding="utf-8")) if cfg.CAL_PATH.exists() else {"gyro_rms_base": 0.45, "gyro_hp_base": 0.25, "dyn_accel_base": 0.0085, "bpm_base": 75.0, "spo2_base": 98.0}
        if not cfg.META_PATH.exists():
            raise FileNotFoundError(f"Missing {cfg.META_PATH}. Run medimate_generate_dataset.py first!")
        self.meta = json.loads(cfg.META_PATH.read_text(encoding="utf-8"))
        for sid_s, info in self.meta.items():
            sid = int(sid_s)
            self.state_name_to_id[info["state_name"].upper()] = sid
            self.state_name_to_id[info["display_name"].upper()] = sid

        if cfg.FAST_FOREST_PY.is_file():
            try:
                ns: dict[str, Any] = {}
                exec(compile(cfg.FAST_FOREST_PY.read_text(encoding="utf-8"), str(cfg.FAST_FOREST_PY), "exec"), ns)
                self.fast_fn = ns["fast_predict_proba"]
                print(f"[OK] Loaded Compiled Fast-Forest ({cfg.FAST_FOREST_PY.name}) — sub-millisecond edge inference active!", flush=True)
            except Exception as exc:
                print(f"[WARN] Fast-forest compile skipped: {exc}", flush=True)

        if cfg.MODEL_PATH.exists():
            try:
                bundle = joblib.load(cfg.MODEL_PATH)
                self.model = bundle["model"]; self.fast_forest = bundle.get("fast_forest"); self.model_features = bundle.get("features", self.model_features)
                print(f"[OK] Loaded AI model: {cfg.MODEL_PATH.name}", flush=True)
            except Exception as exc:
                if self.fast_fn is None: raise RuntimeError(f"Could not load {cfg.MODEL_PATH}: {exc}") from exc
                print(f"[WARN] Skipped joblib load ({exc}); using Compiled Fast-Forest directly.", flush=True)
        elif self.fast_fn is None:
            raise FileNotFoundError(f"Missing {cfg.MODEL_PATH}. Run medimate_train_model.py first!")

    def _predict_probs(self, x_vals: tuple[float, ...]) -> tuple[list[float], float]:
        t0 = time.perf_counter()
        if self.fast_fn is not None:
            probs = list(self.fast_fn(x_vals))
        elif self.fast_forest is not None:
            totals = [0.0] * len(self.meta)
            for node in self.fast_forest:
                while len(node) == 4 and isinstance(node[0], int):
                    node = node[2] if x_vals[node[0]] <= node[1] else node[3]
                for ci, p in node: totals[ci] += p
            inv = 1.0 / len(self.fast_forest)
            probs = [v * inv for v in totals]
        else:
            probs = [float(p) for p in self.model.predict_proba(np.array([x_vals], dtype=np.float32))[0]]
        lat_ms = round((time.perf_counter() - t0) * 1000.0, 4)
        self.last_inference_ms = lat_ms
        return probs, lat_ms

    @staticmethod
    def _s16(hi: int, lo: int) -> int:
        v = (hi << 8) | lo
        return v - 65536 if v >= 32768 else v

    def _sensor_loop(self) -> None:
        if SMBus is None or not self.enable_sensors:
            self.cal_done.set(); return
        bus = None; last_probe = 0.0; last_jsonl = 0.0; bias = np.zeros(3, dtype=np.float64); who_id = 0x68
        ppg_base = None; ppg_sm = 0.0; ppg_env = 0.0; p2 = p1 = 0.0; ppg_idx = 0; last_pk = None
        rr_ms: deque[float] = deque(maxlen=8); ir_buf: deque[int] = deque(maxlen=150); red_buf: deque[int] = deque(maxlen=150)
        initial_cal_done = False

        def probe_mpu() -> bool:
            nonlocal who_id
            try:
                who = bus.read_byte_data(cfg.MPU_ADDR, 0x75)
                if who not in (0x68, 0x69, 0x70, 0x71, 0x73): return False
                who_id = who; self.mpu_who = f"0x{who:02X}"
                bus.write_byte_data(cfg.MPU_ADDR, 0x6B, 0x01); time.sleep(0.02)
                bus.write_byte_data(cfg.MPU_ADDR, 0x1A, 0x03); bus.write_byte_data(cfg.MPU_ADDR, 0x19, 0x13)
                bus.write_byte_data(cfg.MPU_ADDR, 0x1B, 0x00); bus.write_byte_data(cfg.MPU_ADDR, 0x1C, 0x00)
                return True
            except Exception:
                return False

        def probe_max() -> bool:
            try:
                pid = bus.read_byte_data(cfg.MAX_ADDR, 0xFF); self.max_part_id = f"0x{pid:02X}"
                if cfg.MAX_CHIP_MODE == "MAX30100" or (cfg.MAX_CHIP_MODE == "auto" and pid == 0x11):
                    bus.write_byte_data(cfg.MAX_ADDR, 0x06, 0x40); time.sleep(0.08)
                    for r in (0x01, 0x02, 0x03, 0x04): bus.write_byte_data(cfg.MAX_ADDR, r, 0)
                    bus.write_byte_data(cfg.MAX_ADDR, 0x07, 0x43); bus.write_byte_data(cfg.MAX_ADDR, 0x09, 0x24); bus.write_byte_data(cfg.MAX_ADDR, 0x06, 0x03)
                    self.max_chip = "MAX30100"; return True
                if cfg.MAX_CHIP_MODE == "MAX30102" or (cfg.MAX_CHIP_MODE == "auto" and pid == 0x15):
                    bus.write_byte_data(cfg.MAX_ADDR, 0x09, 0x40); time.sleep(0.08)
                    for r in (0x04, 0x05, 0x06): bus.write_byte_data(cfg.MAX_ADDR, r, 0)
                    bus.write_byte_data(cfg.MAX_ADDR, 0x08, 0x4F); bus.write_byte_data(cfg.MAX_ADDR, 0x0A, 0x27)
                    bus.write_byte_data(cfg.MAX_ADDR, 0x0C, 0x24); bus.write_byte_data(cfg.MAX_ADDR, 0x0D, 0x24); bus.write_byte_data(cfg.MAX_ADDR, 0x09, 0x03)
                    self.max_chip = "MAX30102"; return True
            except Exception:
                pass
            return False

        def read_mpu(cur_bias):
            raw = bus.read_i2c_block_data(cfg.MPU_ADDR, 0x3B, 14)
            vals = [self._s16(raw[i], raw[i + 1]) for i in (0, 2, 4, 6, 8, 10, 12)]
            a = np.array([v / 16384.0 for v in vals[:3]], dtype=np.float64)
            g = np.array([v / 131.0 for v in vals[4:7]], dtype=np.float64) - cur_bias
            tc = vals[3] / 333.87 + 21.0 if who_id == 0x70 else vals[3] / 340.0 + 36.53
            return a, g, round(float(tc), 2)

        def calibrate_now(duration_s: float):
            nonlocal bias
            if not self.mpu_online: self.cal_done.set(); return
            self.calibrating = True; n_samp = max(50, int(duration_s * cfg.SENSOR_SAMPLE_HZ)); as_, gs_ = [], []
            print(f"[Calibration] Calibrating MPU ({duration_s:.0f}s) — keep glove steady...", flush=True)
            t_start = time.monotonic()
            for idx in range(n_samp):
                if not self.running: break
                self.cal_remaining = max(0, int(math.ceil(duration_s - idx / cfg.SENSOR_SAMPLE_HZ)))
                try: a, g, _ = read_mpu(np.zeros(3)); as_.append(a); gs_.append(g)
                except OSError: break
                time.sleep(max(0.0, t_start + (idx + 1) * cfg.SENSOR_PERIOD - time.monotonic()))
            self.calibrating = False; self.cal_remaining = 0
            if len(gs_) >= 40:
                ga, aa = np.vstack(gs_), np.vstack(as_); mb = np.mean(ga, axis=0)
                gn = float(np.sqrt(np.mean(np.sum((ga - mb) ** 2, axis=1))))
                an = float(np.sqrt(np.mean(np.sum((aa - np.mean(aa, axis=0)) ** 2, axis=1))))
                bias = mb
                self.mpu_cal = {"status": "calibrated" if gn <= 6.0 and an <= 0.10 else "low_confidence", "valid": bool(gn <= 6.0 and an <= 0.10), "gyro_bias_dps": [round(float(x), 4) for x in mb], "gyro_noise_rms_dps": round(gn, 4), "accel_noise_rms_g": round(an, 4)}
                print(f"[Calibration] Done: {json.dumps(self.mpu_cal)}", flush=True)
            self.cal_done.set()

        with self.jsonl_path.open("a", encoding="utf-8") as jf:
            while self.running:
                try:
                    if bus is None: bus = SMBus(cfg.I2C_BUS); last_probe = 0.0
                    now = time.monotonic()
                    if self.cal_requested.is_set():
                        self.cal_requested.clear(); calibrate_now(min(10.0, cfg.CALIBRATION_SECONDS))
                    if (now - last_probe) >= 3.0:
                        last_probe = now
                        was_m, was_x = self.mpu_online, self.max_online
                        if not self.mpu_online: self.mpu_online = probe_mpu()
                        if not self.max_online: self.max_online = probe_max()
                        if (self.mpu_online != was_m) or (self.max_online != was_x):
                            print(f"[Sensors] I2C Hardware: MPU={'OK ('+str(self.mpu_who)+')' if self.mpu_online else 'OFFLINE'} | MAX={self.max_chip+' ('+str(self.max_part_id)+')' if self.max_online else 'OFFLINE'}", flush=True)
                        if not initial_cal_done:
                            initial_cal_done = True
                            if self.mpu_online: calibrate_now(cfg.CALIBRATION_SECONDS)
                            else: self.cal_done.set()

                    cur_a = cur_g = None
                    if self.mpu_online:
                        try:
                            a, g, tc = read_mpu(bias); cur_a, cur_g = a, g
                            with self.lock: self.mpu_temp_c = tc; self.mpu_win.append((now, a, g))
                        except OSError: self.mpu_online = False

                    if self.max_online:
                        try:
                            samples = []
                            if self.max_chip == "MAX30100":
                                ovf = bus.read_byte_data(cfg.MAX_ADDR, 0x03) & 0x0F
                                wr = bus.read_byte_data(cfg.MAX_ADDR, 0x02) & 0x0F
                                rd = bus.read_byte_data(cfg.MAX_ADDR, 0x04) & 0x0F
                                n = (wr - rd) & 0x0F
                                if ovf > 0 or n >= 15:
                                    for r in (0x02, 0x03, 0x04): bus.write_byte_data(cfg.MAX_ADDR, r, 0)
                                else:
                                    for _ in range(min(n, 6)):
                                        d = bus.read_i2c_block_data(cfg.MAX_ADDR, 0x05, 4)
                                        samples.append((((d[2] << 8) | d[3]), ((d[0] << 8) | d[1]), 50.0))
                            else:
                                ovf = bus.read_byte_data(cfg.MAX_ADDR, 0x05) & 0x1F
                                wr = bus.read_byte_data(cfg.MAX_ADDR, 0x04) & 0x1F
                                rd = bus.read_byte_data(cfg.MAX_ADDR, 0x06) & 0x1F
                                n = (wr - rd) & 0x1F
                                if ovf >= 31:
                                    for r in (0x04, 0x05, 0x06): bus.write_byte_data(cfg.MAX_ADDR, r, 0)
                                else:
                                    for _ in range(min(n, 8)):
                                        d = bus.read_i2c_block_data(cfg.MAX_ADDR, 0x07, 6)
                                        samples.append(((((d[0] & 0x03) << 16) | (d[1] << 8) | d[2]), (((d[3] & 0x03) << 16) | (d[4] << 8) | d[5]), 100.0))

                            for red, ir, fs_p in samples:
                                self.live_red, self.live_ir = int(red), int(ir)
                                ir_buf.append(ir); red_buf.append(red); ppg_idx += 1
                                if ppg_base is None: ppg_base = float(ir); continue
                                ppg_base += 0.02 * (ir - ppg_base)
                                ppg_sm = 0.25 * (ir - ppg_base) + 0.75 * ppg_sm
                                ppg_env += 0.04 * (abs(ppg_sm) - ppg_env)
                                self.ppg_wave.append(round(ppg_sm, 2))
                                ok = (ir > cfg.MAX30100_IR_THRESH or red > cfg.MAX30100_RED_THRESH) if self.max_chip == "MAX30100" else (ir > cfg.MAX30102_IR_THRESH and red > cfg.MAX30102_RED_THRESH)
                                self.finger_present = bool(ok)
                                if not ok:
                                    self.live_bpm = None; self.live_spo2 = None; rr_ms.clear(); last_pk = None
                                    self.ppg_quality = "no finger on sensor"; p2, p1 = p1, ppg_sm; continue
                                if ppg_idx > int(fs_p * 1.2) and p2 < p1 and p1 >= ppg_sm and p1 > max(6.0, ppg_env * 0.48):
                                    if last_pk is None or (ppg_idx - last_pk) >= int(fs_p * 0.34):
                                        if last_pk is not None:
                                            dt_s = (ppg_idx - last_pk) / fs_p
                                            if 42.0 <= (60.0 / dt_s) <= 185.0: rr_ms.append(dt_s * 1000.0)
                                        last_pk = ppg_idx
                                p2, p1 = p1, ppg_sm
                                if len(rr_ms) >= 3:
                                    bpms = 60000.0 / np.array(rr_ms, dtype=np.float64)
                                    if float(np.std(bpms) / (np.mean(bpms) + 1e-6)) <= 0.28:
                                        self.live_bpm = round(float(np.median(bpms)), 1); self.ppg_quality = "usable experimental pulse"
                                    else: self.ppg_quality = "stabilizing pulse..."
                                else: self.ppg_quality = "measuring pulse..."
                                if len(ir_buf) >= 50:
                                    ia = np.array(list(ir_buf)[-100:], dtype=np.float64); ra = np.array(list(red_buf)[-100:], dtype=np.float64)
                                    iac, rac = float(np.std(ia)), float(np.std(ra))
                                    if iac > 1.0 and rac > 0.5:
                                        r_val = (rac / (float(np.mean(ra)) + 1e-6)) / (iac / (float(np.mean(ia)) + 1e-6))
                                        self.live_spo2 = round(float(max(86.0, min(100.0, 108.0 - 18.0 * r_val))), 1)
                        except OSError:
                            self.max_online = False; self.finger_present = False; self.live_bpm = None; self.live_spo2 = None; self.ppg_quality = "MAX disconnected"

                    if (now - last_jsonl) >= 2.0 and (cur_a is not None or self.max_online):
                        last_jsonl = now
                        rec: dict[str, Any] = {"recorded_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), "time": time.time()}
                        if cur_a is not None and cur_g is not None:
                            rec["mpu6050"] = {"accel_g": [round(float(x), 4) for x in cur_a], "gyro_dps": [round(float(x), 3) for x in cur_g], "board_temp_c": self.mpu_temp_c}
                        if self.max_online:
                            rec["max30102"] = {"chip": self.max_chip, "red_raw": self.live_red, "ir_raw": self.live_ir, "pulse_bpm_experimental": self.live_bpm, "spo2_experimental": self.live_spo2, "signal_quality": self.ppg_quality}
                        try: jf.write(json.dumps(rec) + "\n"); jf.flush()
                        except OSError: pass

                    time.sleep(cfg.SENSOR_PERIOD)
                except OSError:
                    if bus is not None:
                        try: bus.close()
                        except Exception: pass
                        bus = None
                    if not initial_cal_done: initial_cal_done = True; self.cal_done.set()
                    time.sleep(2.5)
                except Exception:
                    time.sleep(0.5)
        if bus is not None:
            try: bus.close()
            except Exception: pass

    def _compute_imu_features(self):
        if len(self.mpu_win) < 25: return None
        t = np.array([r[0] for r in self.mpu_win], dtype=np.float64)
        a = np.vstack([r[1] for r in self.mpu_win]); g = np.vstack([r[2] for r in self.mpu_win])
        fs = max(10.0, len(t) / max(0.2, float(t[-1] - t[0])))
        dyn_a = a - np.mean(a, axis=0, keepdims=True)
        alpha = math.exp(-2.0 * math.pi * 2.0 / fs)
        lp = np.zeros_like(g); lp[0] = g[0]
        for i in range(1, len(g)): lp[i] = alpha * lp[i - 1] + (1.0 - alpha) * g[i]
        hp = g - lp
        gm = np.linalg.norm(g, axis=1); dm = np.linalg.norm(dyn_a, axis=1); hm = np.linalg.norm(hp, axis=1)
        axis = int(np.argmax(np.var(g, axis=0))); sig = g[:, axis] - float(np.mean(g[:, axis]))
        spec = np.abs(np.fft.rfft(sig * np.hanning(len(sig)))) ** 2
        freqs = np.fft.rfftfreq(len(sig), d=1.0 / fs)
        tp = float(np.sum(spec[1:])) + 1e-9; tm = (freqs >= 3.0) & (freqs <= 12.0)
        t_rat = float(min(1.0, max(0.0, np.sum(spec[tm]) / tp)))
        dom_f = float(freqs[tm][int(np.argmax(spec[tm]))]) if (np.any(tm) and t_rat > 0.25 and float(np.max(spec[tm])) > 1e-6) else (float(freqs[1:][int(np.argmax(spec[1:]))]) if len(freqs) > 1 else 0.0)
        return round(float(np.sqrt(np.mean(gm ** 2))), 3), round(float(np.sqrt(np.mean(hm ** 2))), 3), round(float(np.sqrt(np.mean(dm ** 2))), 4), round(dom_f, 2), round(t_rat, 3)

    def resolve_state_id(self, q) -> int | None:
        if isinstance(q, int) and str(q) in self.meta: return q
        s = str(q).strip().upper().replace("-", "_").replace(" ", "_")
        if s.isdigit() and s in self.meta: return int(s)
        aliases = {"NORMAL": 0, "CALM": 0, "RESTING": 0, "STEADY": 0, "REACH": 1, "PILL": 1, "GESTURE": 1, "ACTIVE": 2, "MOVING": 2, "MILD": 3, "TREMOR": 3, "PULSE": 4, "BPM": 4, "SPO2": 5, "LOW_SPO2": 5, "SHAKE": 6, "SEVERE": 6, "CRITICAL": 7, "DISTRESS": 7}
        if s in aliases: return aliases[s]
        for k, v in self.state_name_to_id.items():
            if s in k: return v
        return None

    def list_states(self) -> list[dict[str, Any]]:
        return [{"state_id": int(k), "state_name": v["state_name"], "display_name": v["display_name"], "alert_level": v["alert_level"], "advice": v["advice"], "level": STATE_GUIDANCE.get(int(k), STATE_GUIDANCE[0])["level"]} for k, v in sorted(self.meta.items(), key=lambda kv: int(kv[0]))]

    def _draw_simulated(self, sid: int):
        info = self.meta[str(sid)]
        def mid(pair, dec=3): lo, hi = pair; sp = hi - lo; return round(self.sim_rng.uniform(lo + 0.22 * sp, hi - 0.22 * sp), dec)
        g_rms = mid(info["gyro_rms_range"], 3); hp_rms = min(g_rms * 0.92, mid(info["gyro_hp_rms_range"], 3))
        return g_rms, hp_rms, mid(info["dyn_accel_range"], 4), mid(info["dominant_freq_range"], 2), mid(info["tremor_ratio_range"], 3), mid(info["bpm_range"], 1), mid(info["spo2_range"], 1)

    def evaluate_manual_readings(self, params: dict) -> dict:
        x = (float(params.get("gyro_rms_dps", 0.45)), float(params.get("gyro_hp_rms_dps", 0.25)), float(params.get("dyn_accel_rms_g", 0.008)), float(params.get("dominant_freq_hz", 1.2)), float(params.get("tremor_band_ratio", 0.18)), float(params.get("bpm", 75.0)), float(params.get("spo2_pct", 98.0)))
        probs, lat_ms = self._predict_probs(x); sid = int(np.argmax(probs)); info = self.meta[str(sid)]; g = STATE_GUIDANCE.get(sid, STATE_GUIDANCE[0])
        return {"ok": True, "dry_run": True, "state_id": sid, "state_name": info["state_name"], "display_name": info["display_name"], "confidence": round(float(probs[sid]), 4), "inference_ms": lat_ms, "level": g["level"], "is_alert": g["is_alert"], "safety_steps": g["steps"], "tip": g["tip"], "advice": info["advice"], "class_probabilities": {self.meta[str(i)]["state_name"]: round(float(probs[i]) * 100.0, 2) for i in range(len(probs))}, "readings": dict(zip(self.model_features, x))}

    def inject_manual_readings(self, params: dict, duration_s: int = 60) -> dict:
        with self.lock:
            self.sim_state_id = None; self.sim_until = 0.0
            self.manual_override = {"gyro_rms_dps": float(params.get("gyro_rms_dps", 0.45)), "gyro_hp_rms_dps": float(params.get("gyro_hp_rms_dps", 0.25)), "dyn_accel_rms_g": float(params.get("dyn_accel_rms_g", 0.008)), "dominant_freq_hz": float(params.get("dominant_freq_hz", 1.2)), "tremor_band_ratio": float(params.get("tremor_band_ratio", 0.18)), "bpm": float(params.get("bpm", 75.0)), "spo2_pct": float(params.get("spo2_pct", 98.0)), "until": time.monotonic() + max(10, min(300, int(duration_s)))}
        return {"ok": True, "injected": True, "snapshot": self.step_once(force_emit=True)}

    def start_simulation(self, state_query, duration_s: int = 60) -> dict:
        sid = self.resolve_state_id(state_query)
        if sid is None: return {"ok": False, "error": f"Unknown state '{state_query}'"}
        with self.lock:
            self.manual_override = None; self.sim_state_id = sid; self.sim_until = time.monotonic() + max(10, min(300, int(duration_s)))
            self.current_state_id = sid; self.pending_state_id = sid; self.pending_ticks = cfg.STATE_DEBOUNCE_TICKS
        snap = self.step_once(force_emit=True)
        return {"ok": True, "simulation_active": True, "state_id": sid, "state_name": snap["state_name"], "display_name": snap["display_name"], "snapshot": snap}

    def stop_simulation(self) -> dict:
        with self.lock: self.sim_state_id = None; self.sim_until = 0.0; self.manual_override = None; self.pending_ticks = 0
        snap = self.step_once()
        return {"ok": True, "simulation_active": False, "live_state": snap.get("state_name", "RESTING_STEADY")}

    def request_calibration(self) -> dict:
        self.cal_done.clear(); self.cal_requested.set()
        return {"ok": True, "message": "MPU calibration triggered — keep glove still briefly."}

    def get_snapshot(self) -> dict[str, Any]:
        with self.lock: return dict(self.latest_snapshot)

    def snapshot_text_ar(self) -> str:
        s = self.get_snapshot()
        bpm_str = f"{s['bpm_display']} BPM (تقديري)" if s.get("bpm_is_real") else f"غير متاح ({s.get('ppg_quality', 'لا يوجد إصبع')})"
        spo2_str = f"{s['spo2_display']}%" if s.get("spo2_is_real") else "--"
        mpu_str = f"{s.get('display_name')} | Gyro: {s.get('gyro_rms_dps')} dps | حرارة: {s.get('board_temp_c')}°C" if s.get("mpu_online") else "غير متصل"
        return (
            f"💓 النبض ({s.get('max_chip', 'MAX')}): {bpm_str} | SpO2: {spo2_str}\n"
            f"🧤 القفاز (MPU): {mpu_str}\n"
            f"🧠 حالة الذكاء الاصطناعي: {s.get('state_name')} ({round(float(s.get('confidence', 0))*100, 1)}% · {s.get('inference_ms')} ms)\n"
            f"📷 الكاميرا: {'متصلة' if s.get('camera_online') else 'غير متصلة'} | 📺 LCD: {'متصلة' if s.get('lcd_online') else 'غير متصلة'}"
        )

    def step_once(self, force_emit: bool = False) -> dict[str, Any]:
        now = time.monotonic(); event_to_emit = None; record_src = None
        with self.lock:
            if self.sim_state_id is not None and now >= self.sim_until: self.sim_state_id = None; self.sim_until = 0.0; self.pending_ticks = 0
            if self.manual_override is not None and now >= self.manual_override["until"]: self.manual_override = None; self.pending_ticks = 0
            manual_active = self.manual_override is not None; sim_active = self.sim_state_id is not None; override = manual_active or sim_active
            if manual_active:
                mo = self.manual_override; g_rms, hp_rms, a_rms, freq, t_rat, bpm, spo2 = mo["gyro_rms_dps"], mo["gyro_hp_rms_dps"], mo["dyn_accel_rms_g"], mo["dominant_freq_hz"], mo["tremor_band_ratio"], mo["bpm"], mo["spo2_pct"]
                imu_real = bpm_real = spo2_real = True; rem = max(0, int(mo["until"] - now))
            elif sim_active:
                g_rms, hp_rms, a_rms, freq, t_rat, bpm, spo2 = self._draw_simulated(self.sim_state_id); imu_real = bpm_real = spo2_real = True; rem = max(0, int(self.sim_until - now))
            else:
                feats = self._compute_imu_features() if self.mpu_online else None
                if feats is not None: g_rms, hp_rms, a_rms, freq, t_rat = feats; imu_real = True
                else: g_rms, hp_rms, a_rms, freq, t_rat = float(self.cal.get("gyro_rms_base", 0.45)), float(self.cal.get("gyro_hp_base", 0.25)), float(self.cal.get("dyn_accel_base", 0.0085)), 1.0, 0.15; imu_real = False
                bpm_real = bool(self.max_online and self.finger_present and self.live_bpm is not None)
                spo2_real = bool(self.max_online and self.finger_present and self.live_spo2 is not None)
                bpm = float(self.live_bpm) if bpm_real else float(self.cal.get("bpm_base", 75.0))
                spo2 = float(self.live_spo2) if spo2_real else float(self.cal.get("spo2_base", 98.0)); rem = 0

            probs, inf_ms = self._predict_probs((g_rms, hp_rms, a_rms, freq, t_rat, bpm, spo2))
            raw_sid = int(np.argmax(probs)); conf = round(float(probs[raw_sid]), 4); prev_sid = self.current_state_id
            if override: self.current_state_id = raw_sid; self.pending_state_id = raw_sid; self.pending_ticks = cfg.STATE_DEBOUNCE_TICKS
            else:
                if raw_sid == self.pending_state_id: self.pending_ticks += 1
                else: self.pending_state_id = raw_sid; self.pending_ticks = 1
                if self.pending_ticks >= cfg.STATE_DEBOUNCE_TICKS: self.current_state_id = raw_sid

            info = self.meta[str(self.current_state_id)]; guid = STATE_GUIDANCE.get(self.current_state_id, STATE_GUIDANCE[0])
            tremor_risk = round(min(100.0, probs[3] * 48.0 + probs[6] * 85.0 + probs[7] * 100.0), 1)
            steadiness = round(max(0.0, min(100.0, 100.0 - tremor_risk * 0.85)), 1)
            prob_map = {self.meta[str(i)]["state_name"]: round(float(probs[i]) * 100.0, 1) for i in range(len(probs))}
            wave_pt = round(math.sin(now * 2.0 * math.pi * (bpm / 60.0)) * 26.0, 2) if override else (list(self.ppg_wave)[-1] if (self.max_online and self.finger_present and self.ppg_wave) else 0.0)

            snap = {
                "timestamp": datetime.now().isoformat(timespec="seconds"), "simulation_active": sim_active, "manual_active": manual_active, "remaining_s": rem,
                "state_id": self.current_state_id, "state_name": info["state_name"], "display_name": info["display_name"],
                "alert_level": info["alert_level"], "level": guid["level"], "is_alert": guid["is_alert"],
                "confidence": conf, "inference_ms": inf_ms, "class_probabilities": prob_map, "advice": info["advice"], "safety_steps": guid["steps"], "tip": guid["tip"],
                "gyro_rms_dps": round(g_rms, 2), "gyro_hp_rms_dps": round(hp_rms, 2), "dyn_accel_rms_g": round(a_rms, 4), "dominant_freq_hz": round(freq, 2),
                "tremor_band_ratio": round(t_rat, 3), "board_temp_c": self.mpu_temp_c,
                "bpm": round(bpm, 1), "spo2_pct": round(spo2, 1), "bpm_display": round(bpm, 1) if bpm_real else None, "spo2_display": round(spo2, 1) if spo2_real else None,
                "imu_is_real": bool(imu_real), "bpm_is_real": bool(bpm_real), "spo2_is_real": bool(spo2_real),
                "ppg_wave": wave_pt, "ppg_quality": self.ppg_quality, "hand_steadiness": steadiness, "tremor_risk_pct": tremor_risk,
                "mpu_online": bool(self.mpu_online), "mpu_addr": f"0x{cfg.MPU_ADDR:02X}", "mpu_who": self.mpu_who, "mpu_cal": self.mpu_cal.get("status", "pending"),
                "calibrating": bool(self.calibrating), "cal_remaining": int(self.cal_remaining),
                "max_online": bool(self.max_online), "max_addr": f"0x{cfg.MAX_ADDR:02X}", "max_chip": self.max_chip, "max_part_id": self.max_part_id,
                "finger_present": bool(self.finger_present), "live_ir": int(self.live_ir) if self.max_online else 0, "live_red": int(self.live_red) if self.max_online else 0,
                "lcd_online": bool(self.lcd.available) if self.lcd else False, "camera_online": bool(self.camera_online), "camera_info": self.camera_info,
                "mic_online": bool(self.mic_online), "speaker_online": bool(self.speaker_online), "mic_name": self.mic_name, "speaker_name": self.speaker_name, "voice_stream_active": bool(self.voice_stream_active),
            }
            self.latest_snapshot = snap
            if force_emit and self.current_state_id >= 2: event_to_emit = ("SIM_STARTED", dict(snap))
            elif (not override) and self.current_state_id != prev_sid:
                if self.current_state_id >= 2: event_to_emit = ("STATE_ALERT", dict(snap))
                elif prev_sid >= 2: event_to_emit = ("RETURN_CALM", dict(snap))
            record_src = ("MANUAL" if manual_active else "SIMULATION") if force_emit else ("LIVE" if self.current_state_id != prev_sid else None)

        try:
            tmp = cfg.STATE_JSON_PATH.with_suffix(".tmp"); tmp.write_text(json.dumps(snap, indent=2), encoding="utf-8"); tmp.replace(cfg.STATE_JSON_PATH)
        except OSError: pass
        if record_src and callable(self.on_state_recorded):
            try: self.on_state_recorded(dict(snap), record_src)
            except Exception: pass
        if event_to_emit and callable(self.on_event):
            try: self.on_event(event_to_emit[0], event_to_emit[1])
            except Exception: pass
        return snap

    def _poll_command_file(self) -> None:
        if not cfg.COMMAND_JSON_PATH.exists(): return
        try: cmd = json.loads(cfg.COMMAND_JSON_PATH.read_text(encoding="utf-8"))
        except Exception: cmd = {}
        finally: cfg.COMMAND_JSON_PATH.unlink(missing_ok=True)
        act = str(cmd.get("action") or "").lower()
        if act == "simulate": self.start_simulation(cmd.get("state", 0), cmd.get("duration", 60))
        elif act == "stop_simulation": self.stop_simulation()

    def _loop(self) -> None:
        tick = 0
        while self.running:
            t0 = time.monotonic(); self._poll_command_file(); snap = self.step_once(); tick += 1
            if tick % 10 == 0:
                try:
                    fields = ["timestamp", "state_name", "confidence", "inference_ms", "gyro_rms_dps", "gyro_hp_rms_dps", "dyn_accel_rms_g", "dominant_freq_hz", "bpm_display", "spo2_display", "hand_steadiness", "tremor_risk_pct"]
                    need_hdr = not self._csv_ready and not cfg.RUNTIME_LOG_CSV.exists()
                    with cfg.RUNTIME_LOG_CSV.open("a", newline="", encoding="utf-8") as f:
                        w = csv.DictWriter(f, fieldnames=fields)
                        if need_hdr: w.writeheader()
                        w.writerow({k: snap.get(k, "") for k in fields})
                    self._csv_ready = True
                except OSError: pass
            time.sleep(max(0.05, cfg.LOOP_INTERVAL_S - (time.monotonic() - t0)))

    def start(self) -> None:
        self.load_artifacts()
        self.camera_online, self.camera_info = check_pi_camera()
        print(f"[Camera] {'READY: ' + self.camera_info if self.camera_online else self.camera_info}", flush=True)
        self.running = True
        if self.enable_sensors and SMBus is not None:
            self._sensor_thread = threading.Thread(target=self._sensor_loop, name="MediMateI2C", daemon=True)
            self._sensor_thread.start()
        else:
            self.cal_done.set()
        self.step_once()
        self._thread = threading.Thread(target=self._loop, name="MediMateML", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.running = False
        for th in (self._thread, self._sensor_thread):
            if th and th.is_alive(): th.join(timeout=2.5)


class TelegramBotManager:
    def __init__(self, app):
        self.app = app; self.token = cfg.TELEGRAM_BOT_TOKEN; self.chat_id = cfg.TELEGRAM_CHAT_ID
        self.enabled = bool(self.token and self.chat_id); self.stop_event = threading.Event(); self.thread = None; self._offset = 0

    def _url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.token}/{method}"

    def send_message(self, text: str, reply_markup: dict | None = None) -> bool:
        if not self.enabled: return False
        payload: dict[str, Any] = {"chat_id": self.chat_id, "text": text[:4000]}
        if reply_markup: payload["reply_markup"] = reply_markup
        try: r = requests.post(self._url("sendMessage"), json=payload, timeout=12); return bool(r.ok and r.json().get("ok"))
        except Exception as exc: print(f"[Telegram warn] {exc}", flush=True); return False

    def send_photo(self, image_path: Path, caption: str) -> bool:
        if not self.enabled or not image_path.is_file(): return False
        try:
            with image_path.open("rb") as img:
                r = requests.post(self._url("sendPhoto"), data={"chat_id": self.chat_id, "caption": caption[:1024]}, files={"photo": img}, timeout=30)
            return bool(r.ok and r.json().get("ok"))
        except Exception as exc: print(f"[Telegram photo warn] {exc}", flush=True); return False

    def send_document(self, file_path: Path, caption: str = "") -> bool:
        if not self.enabled or not file_path.is_file(): return False
        try:
            with file_path.open("rb") as doc:
                r = requests.post(self._url("sendDocument"), data={"chat_id": self.chat_id, "caption": caption[:1024]}, files={"document": doc}, timeout=30)
            return bool(r.ok and r.json().get("ok"))
        except Exception as exc: print(f"[Telegram doc warn] {exc}", flush=True); return False

    def main_menu(self) -> dict:
        return {"inline_keyboard": [
            [{"text": "📊 الحالة الحيوية", "callback_data": "cmd_status"}, {"text": "💊 جدول الأدوية", "callback_data": "cmd_meds"}],
            [{"text": "✅ تأكيد أخذ الدواء", "callback_data": "cmd_taken"}, {"text": "📁 تقرير Excel اليوم", "callback_data": "cmd_report"}],
            [{"text": "📷 تصوير ومطابقة دواء", "callback_data": "cmd_scan"}, {"text": "🔄 معايرة القفاز", "callback_data": "cmd_calibrate"}],
        ]}

    def send_excel_report(self, day_str: str | None = None) -> Path:
        from medimate_web import build_excel_bytes
        fname, raw = build_excel_bytes(self.app, day_str)
        out = cfg.EXPORTS_DIR / fname; out.write_bytes(raw)
        caption = f"📊 تقرير {cfg.BRAND_NAME} اليومي ({day_str or date.today().isoformat()})\n{self.app.engine.snapshot_text_ar()}\n\n{db.medications_summary_text()}"
        if not self.send_document(out, caption=caption): self.send_message(caption)
        return out

    def _handle_command(self, text: str) -> None:
        raw = text.strip(); low = raw.lower()
        if low in ("/start", "/help", "start", "مساعدة", "القائمة"):
            self.send_message(
                f"🧤 أهلاً بك في {cfg.BRAND_NAME} — {cfg.BRAND_SUBTITLE}\n\n"
                "• /status — قراءة الحساسات والذكاء الاصطناعي الآن\n• /meds — عرض جدول الأدوية وسجل اليوم\n"
                "• /addmed الاسم | الجرعة | المواعيد | الدكتور | ملاحظات\n• /info اسم_الدواء — مميزات، أعراض جانبية، سعر تقريبي، بدائل\n"
                "• /taken أو /taken اسم_الدواء — تأكيد الجرعة\n• /delmed الرقم_أو_الاسم — حذف دواء\n"
                "• /scan — تصوير علبة دواء ومطابقتها مع الجدول\n• /report — تقرير Excel كامل\n• /calibrate — معايرة القفاز",
                reply_markup=self.main_menu(),
            )
        elif low in ("/status", "حالة", "الحالة"):
            self.send_message(f"📡 حالة {cfg.BRAND_NAME} الآن:\n\n{self.app.engine.snapshot_text_ar()}", reply_markup=self.main_menu())
        elif low in ("/meds", "ادوية", "أدوية"):
            self.send_message(db.medications_summary_text(), reply_markup=self.main_menu())
        elif low.startswith("/info"):
            drug = raw[5:].strip()
            if not drug: self.send_message("⚠️ اكتب اسم الدواء مثل: /info Concor 5mg"); return
            self.send_message(f"🔎 جاري جلب تفاصيل {drug}...")
            try:
                p = lookup_medication_profile(drug)
                self.send_message(f"💊 {p.get('drug_name', drug)} ({p.get('active_ingredient', '')})\n\n✨ المميزات والاستخدام:\n{p.get('benefits', '')}\n\n⚠️ الأعراض الجانبية:\n{p.get('side_effects', '')}\n\n💰 السعر التقريبي: {p.get('approx_price_egp', '')}\n🔄 أقرب البدائل: {p.get('alternatives', '')}\n📝 {p.get('notes', '')}", reply_markup=self.main_menu())
            except Exception as exc: self.send_message(f"❌ خطأ: {exc}")
        elif low.startswith("/addmed"):
            parts = [p.strip() for p in raw[7:].strip().split("|")]
            if len(parts) < 3: self.send_message("⚠️ الصيغة:\n/addmed الاسم | الجرعة | 08:00,20:00 | اسم الدكتور | ملاحظات"); return
            try:
                added = db.add_medication(parts[0], parts[1], parts[2], doctor_name=parts[3] if len(parts) >= 4 else "", notes=parts[4] if len(parts) >= 5 else "")
                db.log_event("med_added", json.dumps(added, ensure_ascii=False)); self.app.broadcast_data_update()
                doc_txt = f"\n👨‍⚕️ الدكتور: {added['doctor_name']}" if added["doctor_name"] else ""
                self.send_message(f"✅ تم إضافة الدواء:\n💊 {added['name']} ({added['dosage']})\n⏰ {added['frequency_per_day']}x: {', '.join(added['times'])}{doc_txt}", reply_markup=self.main_menu())
            except Exception as exc: self.send_message(f"❌ خطأ: {exc}")
        elif low.startswith("/delmed"):
            tgt = raw[7:].strip()
            if db.remove_medication(tgt): self.app.broadcast_data_update(); self.send_message(f"🗑️ تم حذف الدواء ({tgt}).", reply_markup=self.main_menu())
            else: self.send_message("⚠️ لم يتم العثور على الدواء.")
        elif low.startswith("/taken") or low in ("تم", "اخدت الدواء", "أخذت الدواء", "taken"):
            res = db.mark_taken(raw[6:].strip() if low.startswith("/taken") else "", method="telegram")
            if res:
                if self.app.lcd: self.app.lcd.show(["DOSE CONFIRMED!", res["med_name"][:16]], priority_seconds=6.0)
                db.log_event("med_taken", json.dumps(res, ensure_ascii=False)); self.app.broadcast_data_update()
                self.send_message(f"✅ تم تأكيد الجرعة:\n💊 {res['med_name']} — الساعة {res['logged_at'][11:16]}", reply_markup=self.main_menu())
            else: self.send_message("⚠️ لا توجد جرعة معلقة حالياً. اكتب: /taken اسم_الدواء")
        elif low.startswith("/report") or low in ("تقرير", "التقرير"):
            self.send_message("⏳ جاري تجهيز تقرير Excel الكامل...")
            try: self.send_excel_report((raw[7:].strip() if low.startswith("/report") else "") or None)
            except Exception as exc: self.send_message(f"❌ تعذر إنشاء التقرير: {exc}")
        elif low in ("/scan", "صور", "تصوير"):
            self.send_message("📷 جاري التقاط صورة من كاميرا MediMate ومطابقة الدواء مع الجدول...")
            try: self.app.run_pi_vision_scan()
            except Exception as exc: self.send_message(f"❌ تعذر التصوير: {exc}")
        elif low in ("/calibrate", "معايرة"):
            self.app.engine.request_calibration(); self.send_message("🔄 بدأت معايرة الحساسات — برجاء إبقاء القفاز ثابتاً لثوانٍ.")
        else:
            self.send_message("اختر أمراً من القائمة:", reply_markup=self.main_menu())

    def _poll_loop(self) -> None:
        try:
            init_r = requests.get(self._url("getUpdates"), params={"timeout": 1}, timeout=8).json()
            for u in init_r.get("result", []): self._offset = max(self._offset, int(u["update_id"]) + 1)
        except Exception: pass
        while not self.stop_event.is_set():
            try:
                resp = requests.get(self._url("getUpdates"), params={"offset": self._offset, "timeout": 6}, timeout=10).json()
                for upd in resp.get("result", []):
                    self._offset = int(upd["update_id"]) + 1
                    if "callback_query" in upd:
                        cb = upd["callback_query"]
                        if str((cb.get("from") or {}).get("id", "")) != self.chat_id: continue
                        try: requests.post(self._url("answerCallbackQuery"), json={"callback_query_id": cb["id"]}, timeout=5)
                        except Exception: pass
                        data = cb.get("data", ""); mp = {"cmd_status": "/status", "cmd_meds": "/meds", "cmd_taken": "/taken", "cmd_report": "/report", "cmd_scan": "/scan", "cmd_calibrate": "/calibrate"}
                        if data in mp: self._handle_command(mp[data])
                        elif data.startswith("taken_"): self._handle_command("/taken " + data[6:])
                    elif "message" in upd:
                        msg = upd["message"]
                        if str((msg.get("chat") or {}).get("id", "")) == self.chat_id and msg.get("text"):
                            self._handle_command(msg["text"])
            except Exception:
                self.stop_event.wait(2.5)

    def start(self) -> None:
        if not self.enabled: print("[Telegram] Disabled (missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID in .env).", flush=True); return
        self.thread = threading.Thread(target=self._poll_loop, name="MediMateTelegram", daemon=True); self.thread.start()
        self.send_message(f"🟢 تم تشغيل نظام {cfg.BRAND_NAME} بنجاح!\nالحساسات، والمطابقة الذكية للأدوية، ومتابعة الجرعات الفائتة (15/30 دقيقة)، والمساعد الصوتي جاهزة الآن.", reply_markup=self.main_menu())

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread and self.thread.is_alive(): self.thread.join(timeout=2.5)
