#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NEXTRONIC CareBand — Interactive Step-by-Step Calibration & Telegram Excel Reporter.

Features:
- Interactive Enter-key confirmation before every single step (Rest 20s, +X, -X, +Y, -Y, +Z, -Z, MAX30100/30102 20s)
- Auto-detects both MAX30100 (PART_ID=0x11) and MAX30102 (PART_ID=0x15) on 0x57
- Auto-detects MPU6050 (0x68) and MPU6500 (0x70) on 0x68/0x69
- Computes Absolute Error, % Error, Offset, Noise RMS, and Perfusion Index against standard references
- Builds a 5-sheet styled Excel workbook (.xlsx) with native charts and uploads it directly to Telegram
"""
from __future__ import annotations

import argparse
import math
import os
import re
import shlex
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import openpyxl
import requests
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from smbus2 import SMBus, i2c_msg

# ============================================================
# 1. ENVIRONMENT & CREDENTIALS
# ============================================================
BASE_DIR = Path(__file__).resolve().parent
REPORT_DIR = BASE_DIR / "calibration_reports"


def load_env() -> None:
    env_file = BASE_DIR / ".env"
    if not env_file.is_file():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) and k not in os.environ:
            try:
                parsed = shlex.split(v, posix=True)
                os.environ[k] = parsed[0] if parsed else ""
            except ValueError:
                os.environ[k] = v.strip("\"'")


load_env()

TELEGRAM_BOT_TOKEN = os.getenv(
    "TELEGRAM_BOT_TOKEN", "9258759417:AAHchpUeU6GfKt0xjanxKC5dVcHW0psCdaw"
).strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "5212000359").strip()

I2C_BUS = int(os.getenv("I2C_BUS", "1"), 0)
MPU_ADDR = int(os.getenv("MPU6050_ADDRESS", "0x68"), 0)
MAX_ADDR = int(os.getenv("MAX30102_ADDRESS", "0x57"), 0)
LCD_ADDR = int(os.getenv("LCD_I2C_ADDRESS", "0x27"), 0)

STD_GRAVITY_G = 1.0000
STD_GRAVITY_MS2 = 9.80665
STD_GYRO_REST_DPS = 0.0000


# ============================================================
# 2. I2C LCD HELPER
# ============================================================
class MiniLCD:
    def __init__(self, bus: SMBus, addr: int = LCD_ADDR):
        self.bus = bus
        self.addr = addr
        self.ok = False
        try:
            self.bus.write_quick(self.addr)
            for nib in (0x30, 0x30, 0x30, 0x20):
                self._nibble(nib)
                time.sleep(0.003)
            self._cmd(0x28)
            self._cmd(0x0C)
            self._cmd(0x06)
            self._cmd(0x01)
            time.sleep(0.003)
            self.ok = True
        except Exception:
            self.ok = False

    def _raw(self, val: int) -> None:
        self.bus.write_byte(self.addr, val | 0x08)

    def _nibble(self, nib: int, rs: int = 0) -> None:
        v = (nib & 0xF0) | rs
        self._raw(v)
        self._raw(v | 0x04)
        time.sleep(0.0004)
        self._raw(v & ~0x04)

    def _cmd(self, c: int) -> None:
        self._nibble(c & 0xF0, 0)
        self._nibble((c << 4) & 0xF0, 0)

    def show(self, line1: str, line2: str = "") -> None:
        if not self.ok:
            return
        try:
            for idx, txt in enumerate((line1, line2)):
                clean = txt.encode("ascii", "replace").decode("ascii")[:16].ljust(16)
                self._cmd(0x80 | (0x00 if idx == 0 else 0x40))
                for ch in clean:
                    self._nibble(ord(ch) & 0xF0, 1)
                    self._nibble((ord(ch) << 4) & 0xF0, 1)
        except Exception:
            self.ok = False


# ============================================================
# 3. DUAL-SENSOR DRIVERS (MPU6050/6500 & MAX30100/MAX30102)
# ============================================================
def s16(hi: int, lo: int) -> int:
    v = (hi << 8) | lo
    return v - 65536 if v >= 32768 else v


def init_mpu(bus: SMBus) -> dict[str, Any] | None:
    for addr in (MPU_ADDR, 0x69):
        try:
            who = bus.read_byte_data(addr, 0x75)
            if who in (0x68, 0x70, 0x71):
                bus.write_byte_data(addr, 0x6B, 0x01)
                time.sleep(0.05)
                bus.write_byte_data(addr, 0x1A, 0x03)  # DLPF 44Hz
                bus.write_byte_data(addr, 0x19, 0x13)  # 50 Hz
                bus.write_byte_data(addr, 0x1B, 0x00)  # +-250 dps
                bus.write_byte_data(addr, 0x1C, 0x00)  # +-2g
                chip = "MPU6500" if who == 0x70 else ("MPU9250" if who == 0x71 else "MPU6050")
                return {"address": addr, "who_am_i": who, "name": chip}
        except OSError:
            continue
    return None


_LAST_MPU_READING: tuple[np.ndarray, np.ndarray, float] = (
    np.array([0.0, 0.0, 1.0], dtype=np.float64),
    np.zeros(3, dtype=np.float64),
    24.0,
)


def read_mpu(bus: SMBus, dev: dict[str, Any]) -> tuple[np.ndarray, np.ndarray, float]:
    global _LAST_MPU_READING
    for attempt in range(5):
        try:
            raw = bus.read_i2c_block_data(dev["address"], 0x3B, 14)
            vals = [s16(raw[i], raw[i + 1]) for i in range(0, 14, 2)]
            accel_g = np.array([vals[0] / 16384.0, vals[1] / 16384.0, vals[2] / 16384.0], dtype=np.float64)
            gyro_dps = np.array([vals[4] / 131.0, vals[5] / 131.0, vals[6] / 131.0], dtype=np.float64)
            temp_c = (vals[3] / 333.87 + 21.0) if dev["who_am_i"] in (0x70, 0x71) else (vals[3] / 340.0 + 36.53)
            _LAST_MPU_READING = (accel_g, gyro_dps, float(temp_c))
            return _LAST_MPU_READING
        except OSError:
            time.sleep(0.01)
            try:
                bus.write_byte_data(dev["address"], 0x6B, 0x01)
            except OSError:
                pass
    return _LAST_MPU_READING


def init_max_oximeter(bus: SMBus) -> dict[str, Any] | None:
    """Auto-detects MAX30100 (PART_ID=0x11) or MAX30102 (PART_ID=0x15)."""
    try:
        part_id = bus.read_byte_data(MAX_ADDR, 0xFF)
        if part_id == 0x15:
            # MAX30102 initialization
            bus.write_byte_data(MAX_ADDR, 0x09, 0x40)
            time.sleep(0.12)
            for reg in (0x04, 0x05, 0x06):
                bus.write_byte_data(MAX_ADDR, reg, 0x00)
            bus.write_byte_data(MAX_ADDR, 0x08, 0x4F)
            bus.write_byte_data(MAX_ADDR, 0x0A, 0x27)
            bus.write_byte_data(MAX_ADDR, 0x0C, 0x24)
            bus.write_byte_data(MAX_ADDR, 0x0D, 0x24)
            bus.write_byte_data(MAX_ADDR, 0x09, 0x03)
            return {"name": "MAX30102", "part_id": 0x15, "address": MAX_ADDR}

        if part_id == 0x11:
            # MAX30100 initialization
            bus.write_byte_data(MAX_ADDR, 0x06, 0x40)  # Reset
            time.sleep(0.12)
            for reg in (0x02, 0x03, 0x04):
                bus.write_byte_data(MAX_ADDR, reg, 0x00)
            bus.write_byte_data(MAX_ADDR, 0x07, 0x47)  # Hi-Res + 100Hz + 1600us PW
            bus.write_byte_data(MAX_ADDR, 0x09, 0x77)  # Red 24mA + IR 24mA
            bus.write_byte_data(MAX_ADDR, 0x06, 0x03)  # SpO2 mode (Red + IR)
            return {"name": "MAX30100", "part_id": 0x11, "address": MAX_ADDR}
    except OSError:
        pass
    return None


def read_max_temp(bus: SMBus, max_dev: dict[str, Any]) -> float | None:
    try:
        if max_dev["part_id"] == 0x15:
            bus.write_byte_data(MAX_ADDR, 0x21, 0x01)
            for _ in range(15):
                time.sleep(0.01)
                if (bus.read_byte_data(MAX_ADDR, 0x21) & 0x01) == 0:
                    break
            t_int = bus.read_byte_data(MAX_ADDR, 0x1F)
            if t_int >= 128:
                t_int -= 256
            t_frac = bus.read_byte_data(MAX_ADDR, 0x20) & 0x0F
            return round(float(t_int) + float(t_frac) * 0.0625, 2)
        else:
            # MAX30100 die temperature via Mode Config 0x06 bit 3 (TEMP_EN)
            bus.write_byte_data(MAX_ADDR, 0x06, 0x0B)
            for _ in range(15):
                time.sleep(0.01)
                if (bus.read_byte_data(MAX_ADDR, 0x06) & 0x08) == 0:
                    break
            t_int = bus.read_byte_data(MAX_ADDR, 0x16)
            if t_int >= 128:
                t_int -= 256
            t_frac = bus.read_byte_data(MAX_ADDR, 0x17) & 0x0F
            return round(float(t_int) + float(t_frac) * 0.0625, 2)
    except OSError:
        return None


def read_max_fifo(bus: SMBus, max_dev: dict[str, Any]) -> list[tuple[int, int]]:
    try:
        return _read_max_fifo_inner(bus, max_dev)
    except OSError:
        time.sleep(0.01)
        return []


def _read_max_fifo_inner(bus: SMBus, max_dev: dict[str, Any]) -> list[tuple[int, int]]:
    samples: list[tuple[int, int]] = []
    if max_dev["part_id"] == 0x15:
        wr = bus.read_byte_data(MAX_ADDR, 0x04) & 0x1F
        rd = bus.read_byte_data(MAX_ADDR, 0x06) & 0x1F
        avail = (wr - rd) & 0x1F
        for _ in range(min(avail, 16)):
            msg = i2c_msg.read(MAX_ADDR, 6)
            bus.i2c_rdwr(i2c_msg.write(MAX_ADDR, [0x07]), msg)
            d = list(msg)
            red = ((d[0] & 0x03) << 16) | (d[1] << 8) | d[2]
            ir = ((d[3] & 0x03) << 16) | (d[4] << 8) | d[5]
            samples.append((int(red), int(ir)))
    else:
        # MAX30100: 16-sample FIFO, 4 bytes per sample (IR[15:0], Red[15:0])
        wr = bus.read_byte_data(MAX_ADDR, 0x02) & 0x0F
        ovf = bus.read_byte_data(MAX_ADDR, 0x03) & 0x0F
        rd = bus.read_byte_data(MAX_ADDR, 0x04) & 0x0F
        avail = 16 if (wr == rd and ovf > 0) else ((wr - rd) & 0x0F)
        for _ in range(min(avail, 16)):
            msg = i2c_msg.read(MAX_ADDR, 4)
            bus.i2c_rdwr(i2c_msg.write(MAX_ADDR, [0x05]), msg)
            d = list(msg)
            ir = (d[0] << 8) | d[1]
            red = (d[2] << 8) | d[3]
            samples.append((int(red), int(ir)))
    return samples


def calc_error_metrics(measured: float | None, standard: float) -> dict[str, Any]:
    if measured is None or math.isnan(measured):
        return {
            "measured": None,
            "standard": round(standard, 4),
            "abs_error": None,
            "pct_error": None,
            "offset": None,
            "status": "NO DATA",
        }
    offset = measured - standard
    abs_err = abs(offset)
    pct_err = (abs_err / abs(standard) * 100.0) if abs(standard) > 1e-9 else (abs_err * 100.0)
    if abs(standard) <= 1e-9:
        status = "EXCELLENT" if abs_err <= 1.5 else ("ACCEPTABLE" if abs_err <= 4.0 else "RECALIBRATE")
    else:
        status = "EXCELLENT" if pct_err <= 5.0 else ("ACCEPTABLE" if pct_err <= 10.0 else "RECALIBRATE")
    return {
        "measured": round(measured, 4),
        "standard": round(standard, 4),
        "abs_error": round(abs_err, 4),
        "pct_error": round(pct_err, 2),
        "offset": round(offset, 4),
        "status": status,
    }


def analyze_ppg_signals(red_arr: np.ndarray, ir_arr: np.ndarray, fs: float) -> dict[str, Any]:
    if ir_arr.size < 30 or float(np.mean(ir_arr)) < 6000:
        return {
            "finger_detected": False,
            "bpm": None,
            "spo2": None,
            "perfusion_index_pct": 0.0,
            "red_dc": round(float(np.mean(red_arr)), 1) if red_arr.size else 0.0,
            "ir_dc": round(float(np.mean(ir_arr)), 1) if ir_arr.size else 0.0,
            "red_ac": 0.0,
            "ir_ac": 0.0,
            "r_ratio": None,
            "quality": "No finger detected on sensor",
        }

    trim = min(int(fs * 1.2), len(ir_arr) // 5)
    red = red_arr[trim:].astype(np.float64)
    ir = ir_arr[trim:].astype(np.float64)

    win = max(5, int(fs * 0.75))
    kernel = np.ones(win) / win
    ir_base = np.convolve(ir, kernel, mode="same")
    red_base = np.convolve(red, kernel, mode="same")

    ir_ac_sig = ir - ir_base
    red_ac_sig = red - red_base

    smooth_k = np.ones(5) / 5.0
    ir_smooth = np.convolve(ir_ac_sig, smooth_k, mode="same")
    red_smooth = np.convolve(red_ac_sig, smooth_k, mode="same")

    ir_dc = float(np.mean(ir))
    red_dc = float(np.mean(red))
    ir_ac_rms = float(np.sqrt(np.mean(ir_smooth ** 2))) * 2.828
    red_ac_rms = float(np.sqrt(np.mean(red_smooth ** 2))) * 2.828

    pi_pct = (ir_ac_rms / ir_dc) * 100.0 if ir_dc > 0 else 0.0

    min_dist = max(4, int(fs * 0.35))
    thresh = max(8.0, float(np.std(ir_smooth)) * 0.60)
    peaks: list[int] = []
    for i in range(1, len(ir_smooth) - 1):
        if ir_smooth[i] > thresh and ir_smooth[i] >= ir_smooth[i - 1] and ir_smooth[i] >= ir_smooth[i + 1]:
            if not peaks or (i - peaks[-1]) >= min_dist:
                peaks.append(i)

    bpm: float | None = None
    if len(peaks) >= 3:
        intervals_s = np.diff(peaks) / fs
        inst_bpms = 60.0 / intervals_s
        valid_bpms = inst_bpms[(inst_bpms >= 42.0) & (inst_bpms <= 175.0)]
        if valid_bpms.size >= 2:
            bpm = round(float(np.median(valid_bpms)), 1)

    r_ratio = None
    spo2 = None
    if ir_ac_rms > 3.0 and red_dc > 0 and ir_dc > 0:
        r_ratio = (red_ac_rms / red_dc) / (ir_ac_rms / ir_dc)
        spo2_raw = 104.0 - 17.0 * r_ratio if r_ratio < 0.7 else (110.0 - 25.0 * r_ratio)
        spo2 = round(float(np.clip(spo2_raw, 80.0, 99.8)), 1)

    quality = "Good Optical Signal" if (bpm is not None and pi_pct >= 0.10) else "Weak / Motion-Affected Signal"
    return {
        "finger_detected": True,
        "bpm": bpm,
        "spo2": spo2,
        "perfusion_index_pct": round(pi_pct, 3),
        "red_dc": round(red_dc, 1),
        "ir_dc": round(ir_dc, 1),
        "red_ac": round(red_ac_rms, 2),
        "ir_ac": round(ir_ac_rms, 2),
        "r_ratio": round(float(r_ratio), 4) if r_ratio is not None else None,
        "quality": quality,
    }


def wait_for_enter(prompt_ar: str, lcd: MiniLCD | None = None, lcd_l1: str = "", lcd_l2: str = "PRESS ENTER") -> None:
    if lcd:
        lcd.show(lcd_l1, lcd_l2)
    input(f"\n👉 {prompt_ar}\n   [اضغط Enter من الكيبورد للبدء...] ")


# ============================================================
# 4. INTERACTIVE STEP-BY-STEP CALIBRATION WORKFLOW
# ============================================================
def run_interactive_calibration(
    rest_sec: float = 20.0,
    dir_sec: float = 4.0,
    ppg_sec: float = 20.0,
    ref_bpm: float = 75.0,
    ref_spo2: float = 98.0,
    ref_temp: float | None = None,
) -> dict[str, Any]:
    print("=" * 72)
    print("NEXTRONIC CAREBAND — INTERACTIVE STEP-BY-STEP SENSOR CALIBRATION")
    print("=" * 72)

    with SMBus(I2C_BUS) as bus:
        lcd = MiniLCD(bus)
        mpu = init_mpu(bus)
        max_dev = init_max_oximeter(bus)

        mpu_label = f"{mpu['name']} @ 0x{mpu['address']:02X}" if mpu else "NOT DETECTED"
        max_label = f"{max_dev['name']} @ 0x{max_dev['address']:02X} (ID=0x{max_dev['part_id']:02X})" if max_dev else "NOT DETECTED"

        print(f"[Hardware] Motion Sensor : {mpu_label}")
        print(f"[Hardware] Pulse/SpO2    : {max_label}")
        print(f"[Hardware] I2C LCD       : {'CONNECTED @ 0x{:02X}'.format(LCD_ADDR) if lcd.ok else 'NOT DETECTED'}")
        print("-" * 72)

        raw_rows: list[dict[str, Any]] = []
        rest_accel_list: list[np.ndarray] = []
        rest_gyro_list: list[np.ndarray] = []
        mpu_temps: list[float] = []
        t_global_start = time.monotonic()

        # --------------------------------------------------------
        # STEP 1: 20s STATIONARY CALIBRATION
        # --------------------------------------------------------
        if mpu:
            wait_for_enter(
                f"الخطوة 1/3: معايرة الثبات والسكون لمدة {int(rest_sec)} ثانية.\n   حط الحساس ثابت على سطح مستوي ومتحركوش خالص.",
                lcd,
                "STEP 1: REST CAL",
                "PRESS ENTER",
            )
            lcd.show("CALIBRATING...", f"KEEP STILL {int(rest_sec)}S")
            t0 = time.monotonic()
            count = 0
            while time.monotonic() - t0 < rest_sec:
                loop_s = time.monotonic()
                accel, gyro, temp_c = read_mpu(bus, mpu)
                rest_accel_list.append(accel)
                rest_gyro_list.append(gyro)
                mpu_temps.append(temp_c)
                raw_rows.append(
                    {
                        "phase": "1_Rest_Cal",
                        "t_sec": round(loop_s - t_global_start, 3),
                        "ax_g": round(float(accel[0]), 4),
                        "ay_g": round(float(accel[1]), 4),
                        "az_g": round(float(accel[2]), 4),
                        "amag_g": round(float(np.linalg.norm(accel)), 4),
                        "gx_dps": round(float(gyro[0]), 3),
                        "gy_dps": round(float(gyro[1]), 3),
                        "gz_dps": round(float(gyro[2]), 3),
                        "mpu_temp_c": round(temp_c, 2),
                        "red_raw": None,
                        "ir_raw": None,
                    }
                )
                count += 1
                if count % 100 == 0:
                    rem = max(0, int(rest_sec - (time.monotonic() - t0)))
                    print(f"   [Rest] Samples: {count} | Gravity: {np.linalg.norm(accel):.4f}g | Temp: {temp_c:.2f}C | {rem}s left")
                time.sleep(max(0.0, 0.02 - (time.monotonic() - loop_s)))
            print("✅ تم الانتهاء من معايرة الثبات بنجاح!")

        if rest_accel_list:
            ra = np.vstack(rest_accel_list)
            rg = np.vstack(rest_gyro_list)
            gyro_bias = np.mean(rg, axis=0)
            gravity_vec = np.mean(ra, axis=0)
            gravity_mag = float(np.linalg.norm(gravity_vec))
            accel_scale_factor = STD_GRAVITY_G / gravity_mag if gravity_mag > 0.1 else 1.0
            gyro_noise_rms = float(np.sqrt(np.mean(np.sum((rg - gyro_bias) ** 2, axis=1))))
            accel_noise_rms = float(np.sqrt(np.mean(np.sum((ra - gravity_vec) ** 2, axis=1))))
            pitch_deg = math.degrees(math.atan2(gravity_vec[0], math.sqrt(gravity_vec[1] ** 2 + gravity_vec[2] ** 2)))
            roll_deg = math.degrees(math.atan2(gravity_vec[1], gravity_vec[2]))
            mpu_temp_mean = float(np.mean(mpu_temps))
        else:
            gyro_bias = np.zeros(3)
            gravity_vec = np.array([0.0, 0.0, 1.0])
            gravity_mag = None
            accel_scale_factor = 1.0
            gyro_noise_rms = None
            accel_noise_rms = None
            pitch_deg = None
            roll_deg = None
            mpu_temp_mean = None

        # --------------------------------------------------------
        # STEP 2: 6-DIRECTION INTERACTIVE MOTION TESTS (ENTER PER AXIS)
        # --------------------------------------------------------
        directions_summary: list[dict[str, Any]] = []
        total_motion_samples = 0
        if mpu:
            print("\n" + "=" * 72)
            print("الخطوة 2/3: اختبار التسارع والحركة في الـ 6 اتجاهات (كل اتجاه بزر Enter لوحده)")
            print("=" * 72)

            dir_tests = [
                ("+X (Right / يمين)", "1/6: حرك أو ميل الحساس ناحية اليمين (+X)", 0, True, "MOVE +X RIGHT"),
                ("-X (Left / شمال)", "2/6: حرك أو ميل الحساس ناحية الشمال (-X)", 0, False, "MOVE -X LEFT"),
                ("+Y (Forward / للأمام)", "3/6: حرك أو ميل الحساس للأمام (+Y)", 1, True, "MOVE +Y FORWARD"),
                ("-Y (Backward / للخلف)", "4/6: حرك أو ميل الحساس للخلف (-Y)", 1, False, "MOVE -Y BACK"),
                ("+Z (Upward / لأعلى)", "5/6: ارفع الحساس لأعلى أو لفه (+Z)", 2, True, "MOVE +Z UP"),
                ("-Z (Downward / لأسفل)", "6/6: نزّل الحساس لأسفل أو لفه عكس (-Z)", 2, False, "MOVE -Z DOWN"),
            ]

            cal_grav_vec = gravity_vec * accel_scale_factor
            for label, prompt_txt, axis_idx, is_pos, lcd_msg in dir_tests:
                wait_for_enter(
                    f"{prompt_txt} — أول ما تدوس Enter معاك {dir_sec:.0f} ثواني تحركه في الاتجاه ده.",
                    lcd,
                    lcd_msg,
                    "PRESS ENTER",
                )
                lcd.show(lcd_msg, f"MOVING {int(dir_sec)}S...")
                t0 = time.monotonic()
                seg_dyn_a: list[np.ndarray] = []
                seg_gyro: list[np.ndarray] = []
                while time.monotonic() - t0 < dir_sec:
                    loop_s = time.monotonic()
                    accel, gyro, temp_c = read_mpu(bus, mpu)
                    cal_a = accel * accel_scale_factor
                    cal_g = gyro - gyro_bias
                    dyn_a = cal_a - cal_grav_vec
                    seg_dyn_a.append(dyn_a)
                    seg_gyro.append(cal_g)
                    total_motion_samples += 1
                    raw_rows.append(
                        {
                            "phase": f"2_Dir_{label.split()[0]}",
                            "t_sec": round(loop_s - t_global_start, 3),
                            "ax_g": round(float(cal_a[0]), 4),
                            "ay_g": round(float(cal_a[1]), 4),
                            "az_g": round(float(cal_a[2]), 4),
                            "amag_g": round(float(np.linalg.norm(cal_a)), 4),
                            "gx_dps": round(float(cal_g[0]), 3),
                            "gy_dps": round(float(cal_g[1]), 3),
                            "gz_dps": round(float(cal_g[2]), 3),
                            "mpu_temp_c": round(temp_c, 2),
                            "red_raw": None,
                            "ir_raw": None,
                        }
                    )
                    time.sleep(max(0.0, 0.02 - (time.monotonic() - loop_s)))

                arr_a = np.vstack(seg_dyn_a)
                arr_g = np.vstack(seg_gyro)
                a_col = arr_a[:, axis_idx]
                g_col = arr_g[:, axis_idx]
                peak_a = float(np.max(a_col)) if is_pos else float(abs(np.min(a_col)))
                peak_g = float(np.max(g_col)) if is_pos else float(abs(np.min(g_col)))
                rms_a = float(np.sqrt(np.mean(a_col ** 2)))
                detected = peak_a >= 0.12 or peak_g >= 20.0
                print(
                    f"   -> النتيجة [{label}]: أقصى تسارع = {peak_a:.4f}g ({peak_a * STD_GRAVITY_MS2:.2f} m/s2) | "
                    f"أقصى سرعة زاوية = {peak_g:.1f} dps | {'✅ DETECTED' if detected else '⚠️ LOW MOTION'}"
                )
                directions_summary.append(
                    {
                        "direction": label,
                        "peak_dyn_accel_g": round(peak_a, 4),
                        "peak_dyn_accel_ms2": round(peak_a * STD_GRAVITY_MS2, 3),
                        "peak_gyro_dps": round(peak_g, 2),
                        "axis_rms_g": round(rms_a, 4),
                        "detected": "DETECTED" if detected else "LOW MOTION",
                    }
                )

        # --------------------------------------------------------
        # STEP 3: MAX30100 / MAX30102 OPTICAL VITALS (20s)
        # --------------------------------------------------------
        red_samples: list[int] = []
        ir_samples: list[int] = []
        max_temps: list[float] = []
        actual_ppg_fs = 25.0

        if max_dev:
            wait_for_enter(
                f"الخطوة 3/3: قياس النبض والأكسجين والحرارة ({max_dev['name']}) لمدة {int(ppg_sec)} ثانية.\n"
                f"   حط صباعك بهدوء على الحساس (من غير ضغط جامد)، وبعدين اضغط Enter للبدء.",
                lcd,
                "STEP 3: VITALS",
                "FINGER + ENTER",
            )
            lcd.show("MEASURING PPG...", f"KEEP FINGER {int(ppg_sec)}S")
            # Reset FIFO pointers cleanly right before starting
            if max_dev["part_id"] == 0x11:
                for reg in (0x02, 0x03, 0x04):
                    bus.write_byte_data(MAX_ADDR, reg, 0x00)
                bus.write_byte_data(MAX_ADDR, 0x09, 0x44)
            else:
                for reg in (0x04, 0x05, 0x06):
                    bus.write_byte_data(MAX_ADDR, reg, 0x00)
            t0 = time.monotonic()
            last_print = 0.0
            while time.monotonic() - t0 < ppg_sec:
                elapsed = time.monotonic() - t0
                fifo = read_max_fifo(bus, max_dev)
                for r_val, ir_val in fifo:
                    red_samples.append(r_val)
                    ir_samples.append(ir_val)
                    raw_rows.append(
                        {
                            "phase": f"3_{max_dev['name']}_PPG",
                            "t_sec": round(time.monotonic() - t_global_start, 3),
                            "ax_g": None,
                            "ay_g": None,
                            "az_g": None,
                            "amag_g": None,
                            "gx_dps": None,
                            "gy_dps": None,
                            "gz_dps": None,
                            "mpu_temp_c": None,
                            "red_raw": r_val,
                            "ir_raw": ir_val,
                        }
                    )
                if elapsed - last_print >= 4.0:
                    last_print = elapsed
                    t_die = read_max_temp(bus, max_dev)
                    if t_die is not None:
                        max_temps.append(t_die)
                    cur_ir = ir_samples[-1] if ir_samples else 0
                    ftxt = "FINGER OK" if cur_ir > 6000 else "NO FINGER"
                    print(f"   [PPG] Samples: {len(ir_samples)} | IR: {cur_ir} ({ftxt}) | Die Temp: {t_die}C")
                    lcd.show(f"{max_dev['name']} {ftxt}", f"IR:{cur_ir}")
                time.sleep(0.025)

            elapsed_total = max(1.0, time.monotonic() - t0)
            if len(ir_samples) >= 20:
                actual_ppg_fs = len(ir_samples) / elapsed_total
            print(f"✅ تم الانتهاء من قياس {max_dev['name']} (معدل العينات الفعلي: {actual_ppg_fs:.1f} Hz)!")

        ppg_res = analyze_ppg_signals(np.array(red_samples), np.array(ir_samples), fs=actual_ppg_fs)
        valid_t = [t for t in max_temps if t > 1.0] or max_temps
        max_temp_mean = round(float(np.mean(valid_t)), 2) if valid_t else None
        max_sensor_name = max_dev["name"] if max_dev else "MAX3010x"

        if ref_temp is not None:
            temp_std = float(ref_temp)
        elif mpu_temp_mean is not None and max_temp_mean is not None:
            temp_std = round((mpu_temp_mean + max_temp_mean) / 2.0, 2)
        else:
            temp_std = 25.0

        error_table = [
            {
                "parameter": "MPU6050/6500 Gravity Magnitude",
                "sensor": mpu["name"] if mpu else "MPU6050",
                "unit": "g",
                **calc_error_metrics(gravity_mag, STD_GRAVITY_G),
            },
            {
                "parameter": "MPU6050/6500 Gravity Acceleration",
                "sensor": mpu["name"] if mpu else "MPU6050",
                "unit": "m/s2",
                **calc_error_metrics(gravity_mag * STD_GRAVITY_MS2 if gravity_mag else None, STD_GRAVITY_MS2),
            },
            {
                "parameter": "Gyroscope Rest Drift (X-Axis)",
                "sensor": mpu["name"] if mpu else "MPU6050",
                "unit": "dps",
                **calc_error_metrics(float(gyro_bias[0]) if mpu else None, STD_GYRO_REST_DPS),
            },
            {
                "parameter": "Gyroscope Rest Drift (Y-Axis)",
                "sensor": mpu["name"] if mpu else "MPU6050",
                "unit": "dps",
                **calc_error_metrics(float(gyro_bias[1]) if mpu else None, STD_GYRO_REST_DPS),
            },
            {
                "parameter": "Gyroscope Rest Drift (Z-Axis)",
                "sensor": mpu["name"] if mpu else "MPU6050",
                "unit": "dps",
                **calc_error_metrics(float(gyro_bias[2]) if mpu else None, STD_GYRO_REST_DPS),
            },
            {
                "parameter": "Motion Sensor Internal Temperature",
                "sensor": mpu["name"] if mpu else "MPU6050",
                "unit": "C",
                **calc_error_metrics(mpu_temp_mean, temp_std),
            },
            {
                "parameter": f"{max_sensor_name} Heart Rate (Pulse)",
                "sensor": max_sensor_name,
                "unit": "BPM",
                **calc_error_metrics(ppg_res["bpm"], ref_bpm),
            },
            {
                "parameter": f"{max_sensor_name} Oxygen Saturation (SpO2)",
                "sensor": max_sensor_name,
                "unit": "%",
                **calc_error_metrics(ppg_res["spo2"], ref_spo2),
            },
            {
                "parameter": f"{max_sensor_name} Die Temperature",
                "sensor": max_sensor_name,
                "unit": "C",
                **calc_error_metrics(max_temp_mean, temp_std),
            },
        ]

        lcd.show("CALIBRATION DONE", "SENDING TELEGRAM")

    return {
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "mpu_connected": bool(mpu),
        "mpu_info": mpu or {},
        "max_connected": bool(max_dev),
        "max_info": max_dev or {},
        "mpu_calibration": {
            "rest_samples": len(rest_accel_list),
            "motion_samples": total_motion_samples,
            "gyro_bias_dps": [round(float(x), 4) for x in gyro_bias],
            "gravity_vector_g": [round(float(x), 4) for x in gravity_vec],
            "gravity_magnitude_g": round(gravity_mag, 4) if gravity_mag is not None else None,
            "accel_scale_factor": round(accel_scale_factor, 5),
            "gyro_noise_rms_dps": round(gyro_noise_rms, 4) if gyro_noise_rms is not None else None,
            "accel_noise_rms_g": round(accel_noise_rms, 4) if accel_noise_rms is not None else None,
            "static_pitch_deg": round(pitch_deg, 2) if pitch_deg is not None else None,
            "static_roll_deg": round(roll_deg, 2) if roll_deg is not None else None,
            "mpu_temp_c": round(mpu_temp_mean, 2) if mpu_temp_mean is not None else None,
        },
        "directions_summary": directions_summary,
        "max_calibration": {
            "sensor_name": max_sensor_name,
            "ppg_samples": len(ir_samples),
            "sample_rate_hz": round(actual_ppg_fs, 1),
            "max_temp_c": max_temp_mean,
            **ppg_res,
        },
        "error_table": error_table,
        "raw_rows": raw_rows,
    }


# ============================================================
# 5. MASTERPIECE EXCEL REPORT GENERATOR (OPENPYXL + CHARTS)
# ============================================================
def build_excel_report(results: dict[str, Any]) -> Path:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = REPORT_DIR / f"CareBand_Calibration_Report_{stamp}.xlsx"

    wb = openpyxl.Workbook()

    c_navy = "14324A"
    c_teal = "1F6E8C"
    c_sub = "E8F1F5"
    c_zebra = "F7FAFC"
    c_border = "CBD5E1"
    c_ok_bg = "D1FAE5"
    c_ok_fg = "065F46"
    c_warn_bg = "FEF3C7"
    c_warn_fg = "92400E"
    c_bad_bg = "FEE2E2"
    c_bad_fg = "991B1B"

    thin = Side(border_style="thin", color=c_border)
    grid_border = Border(left=thin, right=thin, top=thin, bottom=thin)

    title_font = Font(name="Calibri", size=15, bold=True, color="FFFFFF")
    subtitle_font = Font(name="Calibri", size=10, italic=True, color="1E293B")
    hdr_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    sec_font = Font(name="Calibri", size=12, bold=True, color=c_navy)
    body_font = Font(name="Calibri", size=10, color="0F172A")
    bold_font = Font(name="Calibri", size=10, bold=True, color="0F172A")

    title_fill = PatternFill("solid", fgColor=c_navy)
    hdr_fill = PatternFill("solid", fgColor=c_teal)
    sub_fill = PatternFill("solid", fgColor=c_sub)
    zebra_fill = PatternFill("solid", fgColor=c_zebra)

    def style_status_cell(cell, status_val: str) -> None:
        s = str(status_val).upper()
        if any(k in s for k in ("EXCELLENT", "DETECTED", "CONNECTED", "GOOD")):
            cell.fill = PatternFill("solid", fgColor=c_ok_bg)
            cell.font = Font(name="Calibri", size=10, bold=True, color=c_ok_fg)
        elif any(k in s for k in ("ACCEPTABLE", "LOW", "WEAK")):
            cell.fill = PatternFill("solid", fgColor=c_warn_bg)
            cell.font = Font(name="Calibri", size=10, bold=True, color=c_warn_fg)
        else:
            cell.fill = PatternFill("solid", fgColor=c_bad_bg)
            cell.font = Font(name="Calibri", size=10, bold=True, color=c_bad_fg)

    # ------------------------------------------------------------
    # SHEET 1: EXECUTIVE DASHBOARD
    # ------------------------------------------------------------
    ws1 = wb.active
    ws1.title = "Executive Dashboard"
    ws1.views.sheetView[0].showGridLines = True

    ws1.merge_cells("A1:I1")
    ws1["A1"] = "NEXTRONIC CareBand — Dual-Sensor Calibration & Error Benchmark Report"
    ws1["A1"].font = title_font
    ws1["A1"].fill = title_fill
    ws1["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws1.row_dimensions[1].height = 30

    mpu_name = results["mpu_info"].get("name", "Not Connected") if results["mpu_connected"] else "Not Connected"
    max_name = results["max_info"].get("name", "Not Connected") if results["max_connected"] else "Not Connected"
    ws1.merge_cells("A2:I2")
    ws1["A2"] = f"Generated: {results['timestamp']} | I2C Bus: {I2C_BUS} | Motion: {mpu_name} | Oximeter: {max_name}"
    ws1["A2"].font = subtitle_font
    ws1["A2"].fill = sub_fill
    ws1["A2"].alignment = Alignment(horizontal="center", vertical="center")
    ws1.row_dimensions[2].height = 20

    mpu_c = results["mpu_calibration"]
    max_c = results["max_calibration"]
    kpis = [
        ("Gravity Magnitude", f"{mpu_c['gravity_magnitude_g'] or 'N/A'} g (Std: 1.000g)"),
        ("Accel Scale Factor", f"{mpu_c['accel_scale_factor']} x"),
        ("Pulse Rate (BPM)", f"{max_c['bpm'] or 'N/A'} BPM"),
        ("Oxygen (SpO2 %)", f"{max_c['spo2'] or 'N/A'} %"),
    ]
    for idx, (label, val) in enumerate(kpis):
        c1 = idx * 2 + 1
        c2 = c1 + 1
        ws1.merge_cells(start_row=4, start_column=c1, end_row=4, end_column=c2)
        ws1.merge_cells(start_row=5, start_column=c1, end_row=5, end_column=c2)
        top_cell = ws1.cell(4, c1, label)
        bot_cell = ws1.cell(5, c1, val)
        top_cell.font = hdr_font
        top_cell.fill = hdr_fill
        top_cell.alignment = Alignment(horizontal="center", vertical="center")
        bot_cell.font = Font(name="Calibri", size=12, bold=True, color=c_navy)
        bot_cell.fill = sub_fill
        bot_cell.alignment = Alignment(horizontal="center", vertical="center")
    ws1.row_dimensions[4].height = 20
    ws1.row_dimensions[5].height = 24

    ws1["A7"] = "1. Standard Reference vs. Measured Sensor Error Benchmark"
    ws1["A7"].font = sec_font

    headers1 = [
        "Parameter",
        "Sensor",
        "Unit",
        "Measured Value",
        "Standard Reference",
        "Calibration Offset",
        "Absolute Error",
        "Percentage Error (%)",
        "Calibration Status",
    ]
    for col_i, h in enumerate(headers1, start=1):
        cell = ws1.cell(8, col_i, h)
        cell.font = hdr_font
        cell.fill = hdr_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = grid_border
    ws1.row_dimensions[8].height = 26

    for r_offset, item in enumerate(results["error_table"]):
        r_num = 9 + r_offset
        vals = [
            item["parameter"],
            item["sensor"],
            item["unit"],
            item["measured"] if item["measured"] is not None else "N/A",
            item["standard"],
            item["offset"] if item["offset"] is not None else "N/A",
            item["abs_error"] if item["abs_error"] is not None else "N/A",
            item["pct_error"] if item["pct_error"] is not None else "N/A",
            item["status"],
        ]
        for c_i, v in enumerate(vals, start=1):
            cell = ws1.cell(r_num, c_i, v)
            cell.font = bold_font if c_i == 1 else body_font
            cell.border = grid_border
            if r_offset % 2 == 1:
                cell.fill = zebra_fill
            cell.alignment = Alignment(horizontal="left" if c_i == 1 else "center", vertical="center")
            if c_i in (4, 5, 6, 7) and isinstance(v, (int, float)):
                cell.number_format = "0.0000"
            elif c_i == 8 and isinstance(v, (int, float)):
                cell.number_format = '0.00"%"'
            if c_i == 9:
                style_status_cell(cell, v)
        ws1.row_dimensions[r_num].height = 20

    chart1 = BarChart()
    chart1.type = "col"
    chart1.style = 10
    chart1.grouping = "clustered"
    chart1.title = "Measured Value vs. Standard Reference"
    chart1.y_axis.title = "Value"
    chart1.x_axis.title = "Sensor Parameter"
    data_ref1 = Reference(ws1, min_col=4, max_col=5, min_row=8, max_row=8 + len(results["error_table"]))
    cats_ref1 = Reference(ws1, min_col=1, min_row=9, max_row=8 + len(results["error_table"]))
    chart1.add_data(data_ref1, titles_from_data=True)
    chart1.set_categories(cats_ref1)
    chart1.width = 24
    chart1.height = 11
    ws1.add_chart(chart1, "A20")

    # ------------------------------------------------------------
    # SHEET 2: MPU6050/6500 CALIBRATION
    # ------------------------------------------------------------
    ws2 = wb.create_sheet("Motion Sensor Calibration")
    ws2.merge_cells("A1:D1")
    ws2["A1"] = f"{mpu_name} Accelerometer, Gyroscope & Temperature Calibration"
    ws2["A1"].font = title_font
    ws2["A1"].fill = title_fill
    ws2["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws2.row_dimensions[1].height = 28

    mpu_rows = [
        ("Chip Detected", mpu_name, "I2C Address", hex(results["mpu_info"].get("address", 0)) if results["mpu_connected"] else "N/A"),
        ("Gyro Bias X (dps)", mpu_c["gyro_bias_dps"][0], "Accel Gravity X (g)", mpu_c["gravity_vector_g"][0]),
        ("Gyro Bias Y (dps)", mpu_c["gyro_bias_dps"][1], "Accel Gravity Y (g)", mpu_c["gravity_vector_g"][1]),
        ("Gyro Bias Z (dps)", mpu_c["gyro_bias_dps"][2], "Accel Gravity Z (g)", mpu_c["gravity_vector_g"][2]),
        ("Gyro Noise RMS (dps)", mpu_c["gyro_noise_rms_dps"], "Accel Noise RMS (g)", mpu_c["accel_noise_rms_g"]),
        ("Static Pitch Angle (deg)", mpu_c["static_pitch_deg"], "Static Roll Angle (deg)", mpu_c["static_roll_deg"]),
        ("MPU Die Temp (C)", mpu_c["mpu_temp_c"], "Rest / Motion Samples", f"{mpu_c['rest_samples']} / {mpu_c['motion_samples']}"),
    ]
    for idx, rdata in enumerate(mpu_rows, start=3):
        for c_i, val in enumerate(rdata, start=1):
            cell = ws2.cell(idx, c_i, val if val is not None else "N/A")
            cell.border = grid_border
            if c_i in (1, 3):
                cell.font = bold_font
                cell.fill = sub_fill
            else:
                cell.font = body_font
                cell.alignment = Alignment(horizontal="center")

    # ------------------------------------------------------------
    # SHEET 3: 3D DIRECTIONAL MOTION
    # ------------------------------------------------------------
    ws3 = wb.create_sheet("3D Directional Motion")
    ws3.merge_cells("A1:F1")
    ws3["A1"] = "3D Multi-Directional Motion & Sensitivity Verification (±X, ±Y, ±Z)"
    ws3["A1"].font = title_font
    ws3["A1"].fill = title_fill
    ws3["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws3.row_dimensions[1].height = 28

    dir_headers = [
        "Movement Direction",
        "Peak Dynamic Accel (g)",
        "Peak Dynamic Accel (m/s2)",
        "Peak Angular Rate (dps)",
        "Axis RMS Accel (g)",
        "Direction Verification",
    ]
    for c_i, h in enumerate(dir_headers, start=1):
        cell = ws3.cell(3, c_i, h)
        cell.font = hdr_font
        cell.fill = hdr_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = grid_border

    for r_i, drow in enumerate(results["directions_summary"], start=4):
        vals = [
            drow["direction"],
            drow["peak_dyn_accel_g"],
            drow["peak_dyn_accel_ms2"],
            drow["peak_gyro_dps"],
            drow["axis_rms_g"],
            drow["detected"],
        ]
        for c_i, v in enumerate(vals, start=1):
            cell = ws3.cell(r_i, c_i, v)
            cell.border = grid_border
            cell.font = bold_font if c_i == 1 else body_font
            cell.alignment = Alignment(horizontal="left" if c_i == 1 else "center")
            if c_i == 6:
                style_status_cell(cell, v)

    if results["directions_summary"]:
        dchart = BarChart()
        dchart.type = "col"
        dchart.style = 11
        dchart.title = "Peak Acceleration & Angular Velocity Across 6 Directions"
        d_data = Reference(ws3, min_col=2, max_col=4, min_row=3, max_row=3 + len(results["directions_summary"]))
        d_cats = Reference(ws3, min_col=1, min_row=4, max_row=3 + len(results["directions_summary"]))
        dchart.add_data(d_data, titles_from_data=True)
        dchart.set_categories(d_cats)
        dchart.width = 22
        dchart.height = 10
        ws3.add_chart(dchart, "A12")

    # ------------------------------------------------------------
    # SHEET 4: MAX30100/30102 VITALS & ERROR
    # ------------------------------------------------------------
    ws4 = wb.create_sheet("Pulse & SpO2 Calibration")
    ws4.merge_cells("A1:D1")
    ws4["A1"] = f"{max_c['sensor_name']} Pulse Oximeter, Heart Rate & Die Temperature Calibration"
    ws4["A1"].font = title_font
    ws4["A1"].fill = title_fill
    ws4["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws4.row_dimensions[1].height = 28

    max_items = [
        ("Sensor Model & Address", f"{max_c['sensor_name']} @ 0x57" if results["max_connected"] else "Not Connected"),
        ("Finger Contact", "Detected" if max_c["finger_detected"] else "No Finger Detected"),
        ("Signal Quality", max_c["quality"]),
        ("Measured Heart Rate (BPM)", max_c["bpm"] if max_c["bpm"] is not None else "N/A"),
        ("Measured SpO2 (%)", max_c["spo2"] if max_c["spo2"] is not None else "N/A"),
        ("Perfusion Index (PI %)", max_c["perfusion_index_pct"]),
        ("Red DC / AC Counts", f"{max_c['red_dc']} / {max_c['red_ac']}"),
        ("IR DC / AC Counts", f"{max_c['ir_dc']} / {max_c['ir_ac']}"),
        ("Ratio-of-Ratios (R)", max_c["r_ratio"] if max_c["r_ratio"] is not None else "N/A"),
        ("Sensor Die Temp (C)", max_c["max_temp_c"] if max_c["max_temp_c"] is not None else "N/A"),
        ("Optical Samples / Rate", f"{max_c['ppg_samples']} samples @ {max_c['sample_rate_hz']} Hz"),
    ]
    for idx, (k, v) in enumerate(max_items, start=3):
        c_k = ws4.cell(idx, 1, k)
        c_v = ws4.cell(idx, 2, v)
        c_k.font = bold_font
        c_k.fill = sub_fill
        c_k.border = grid_border
        c_v.font = body_font
        c_v.border = grid_border
        c_v.alignment = Alignment(horizontal="center")

    # ------------------------------------------------------------
    # SHEET 5: RAW CALIBRATED DATA
    # ------------------------------------------------------------
    ws5 = wb.create_sheet("Raw Calibrated Data")
    raw_headers = [
        "Phase",
        "Time (s)",
        "Accel X (g)",
        "Accel Y (g)",
        "Accel Z (g)",
        "Accel Mag (g)",
        "Gyro X (dps)",
        "Gyro Y (dps)",
        "Gyro Z (dps)",
        "MPU Temp (C)",
        "Red Raw",
        "IR Raw",
    ]
    for c_i, h in enumerate(raw_headers, start=1):
        cell = ws5.cell(1, c_i, h)
        cell.font = hdr_font
        cell.fill = hdr_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = grid_border
    ws5.freeze_panes = "A2"

    for r_i, row in enumerate(results["raw_rows"], start=2):
        vals = [
            row["phase"],
            row["t_sec"],
            row["ax_g"],
            row["ay_g"],
            row["az_g"],
            row["amag_g"],
            row["gx_dps"],
            row["gy_dps"],
            row["gz_dps"],
            row["mpu_temp_c"],
            row["red_raw"],
            row["ir_raw"],
        ]
        for c_i, v in enumerate(vals, start=1):
            cell = ws5.cell(r_i, c_i, v if v is not None else "")
            cell.font = body_font
            cell.alignment = Alignment(horizontal="center")
            if r_i % 2 == 1:
                cell.fill = zebra_fill

    mpu_count = mpu_c["rest_samples"] + mpu_c["motion_samples"]
    if mpu_count > 10:
        lchart = LineChart()
        lchart.style = 10
        lchart.title = f"{mpu_name} 3-Axis Calibrated Acceleration Over Time (g)"
        lchart.y_axis.title = "Acceleration (g)"
        lchart.x_axis.title = "Sample #"
        ldata = Reference(ws5, min_col=3, max_col=5, min_row=1, max_row=min(mpu_count + 1, 900))
        lchart.add_data(ldata, titles_from_data=True)
        lchart.width = 24
        lchart.height = 10
        ws2.add_chart(lchart, "A12")

    # Add PPG waveform chart on Sheet 4 if PPG samples exist
    if max_c["ppg_samples"] > 20:
        ppg_start = mpu_count + 2
        ppg_end = min(ppg_start + max_c["ppg_samples"] - 1, ppg_start + 500)
        pchart = LineChart()
        pchart.style = 12
        pchart.title = f"{max_c['sensor_name']} Optical PPG Waveform (Red & IR)"
        pchart.y_axis.title = "ADC Counts"
        pchart.x_axis.title = "Sample #"
        pdata = Reference(ws5, min_col=11, max_col=12, min_row=ppg_start, max_row=ppg_end)
        pchart.add_data(pdata, titles_from_data=False)
        from openpyxl.chart.series import SeriesLabel
        if len(pchart.series) >= 2:
            pchart.series[0].title = SeriesLabel(v="Red Raw")
            pchart.series[1].title = SeriesLabel(v="IR Raw")
        pchart.width = 24
        pchart.height = 10
        ws4.add_chart(pchart, "A16")

    for sheet in wb.worksheets:
        for col in sheet.columns:
            col_letter = get_column_letter(col[0].column)
            max_len = 13
            for cell in col:
                if cell.row == 1:
                    continue
                val_str = str(cell.value or "")
                if len(val_str) > max_len:
                    max_len = min(len(val_str) + 4, 38)
            sheet.column_dimensions[col_letter].width = max_len

    wb.save(str(out_path))
    return out_path


# ============================================================
# 6. TELEGRAM UPLOADER
# ============================================================
def send_calibration_to_telegram(results: dict[str, Any], xlsx_path: Path) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[Telegram] Missing token or chat_id; skipping upload.")
        return

    mpu_c = results["mpu_calibration"]
    max_c = results["max_calibration"]
    mpu_name = results["mpu_info"].get("name", "MPU6050")
    max_name = max_c["sensor_name"]

    lines = [
        "🧪 *تقرير معايرة الحساسات — NEXTRONIC CareBand*",
        f"🕒 التوقيت: `{results['timestamp']}`",
        "",
        f"📐 *1. حساس الحركة والتسارع ({mpu_name}):*",
        f"• الحالة: `{'متصل' if results['mpu_connected'] else 'غير متصل'}`",
        f"• الجاذبية المقاسة: `{mpu_c['gravity_magnitude_g']} g` (القياسي: `1.0000 g`)",
        f"• معامل تصحيح التسارع: `{mpu_c['accel_scale_factor']}x`",
        f"• انحراف الجايروسكوب (Bias): `{mpu_c['gyro_bias_dps']} dps`",
        f"• حرارة {mpu_name}: `{mpu_c['mpu_temp_c']} °C`",
        "",
        f"❤️ *2. حساس النبض والأكسجين ({max_name}):*",
        f"• الحالة: `{'متصل' if results['max_connected'] else 'غير متصل'}`",
        f"• النبض (Heart Rate): `{max_c['bpm'] or 'غير متاح'} BPM`",
        f"• الأكسجين (SpO2): `{max_c['spo2'] or 'غير متاح'} %`",
        f"• نسبة التروية (PI): `{max_c['perfusion_index_pct']} %`",
        f"• حرارة {max_name}: `{max_c['max_temp_c'] or 'غير متاح'} °C`",
        "",
        "📊 *3. ملخص نسب الخطأ (Error vs Standard):*",
    ]

    for row in results["error_table"]:
        if row["measured"] is not None:
            icon = "✅" if row["status"] == "EXCELLENT" else ("⚠️" if row["status"] == "ACCEPTABLE" else "❌")
            lines.append(
                f"{icon} *{row['parameter']}*: `{row['measured']}` vs `{row['standard']}` (خطأ: `{row['pct_error']}%`)"
            )

    summary_text = "\n".join(lines)[:4000]
    base_api = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"

    r1 = requests.post(
        f"{base_api}/sendMessage",
        json={"chat_id": TELEGRAM_CHAT_ID, "text": summary_text, "parse_mode": "Markdown"},
        timeout=20,
    )
    print(f"[Telegram] Summary message sent: {r1.ok}")

    with open(xlsx_path, "rb") as f:
        r2 = requests.post(
            f"{base_api}/sendDocument",
            data={
                "chat_id": TELEGRAM_CHAT_ID,
                "caption": "📁 ملف Excel الكامل للمعايرة وتحليل الـ 6 اتجاهات والأخطاء (5 شيتات + رسوم بيانية)",
            },
            files={"document": f},
            timeout=30,
        )
    print(f"[Telegram] Excel file uploaded: {r2.ok} ({xlsx_path.name})")


def main() -> int:
    parser = argparse.ArgumentParser(description="NEXTRONIC CareBand Interactive Dual-Sensor Calibration")
    parser.add_argument("--rest", type=float, default=20.0, help="Stationary rest calibration seconds (default: 20)")
    parser.add_argument("--dir-sec", type=float, default=4.0, help="Seconds per direction (+X,-X,+Y,-Y,+Z,-Z) (default: 4)")
    parser.add_argument("--ppg", type=float, default=20.0, help="MAX30100/30102 optical vitals seconds (default: 20)")
    parser.add_argument("--ref-bpm", type=float, default=75.0, help="Reference standard Heart Rate BPM (default: 75)")
    parser.add_argument("--ref-spo2", type=float, default=98.0, help="Reference standard SpO2 % (default: 98)")
    parser.add_argument("--ref-temp", type=float, default=None, help="Optional reference thermometer temperature (C)")
    args = parser.parse_args()

    results = run_interactive_calibration(
        rest_sec=args.rest,
        dir_sec=args.dir_sec,
        ppg_sec=args.ppg,
        ref_bpm=args.ref_bpm,
        ref_spo2=args.ref_spo2,
        ref_temp=args.ref_temp,
    )
    xlsx_path = build_excel_report(results)
    print(f"\n[Excel] Masterpiece report saved at: {xlsx_path}")
    send_calibration_to_telegram(results, xlsx_path)
    print("[Done] Calibration & Telegram reporting finished successfully!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
