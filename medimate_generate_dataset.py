#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MediMate — 8-State Wearable Glove Dataset Generator (Single MPU + MAX30100/102).

Default: 10,000 rows x 8 states = 80,000 synthetic rows (tuned for Raspberry Pi Zero 2 W),
plus automatic ingestion of real hardware windows from logs/sensor_jsonl/*.jsonl
and data/medimate_real_dataset.csv (strictly held out for real-hardware validation).
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

import medimate_config as cfg

HEADERS = [
    "timestamp", "data_source", "state_id", "state_name", "label",
    "alert_level", "tone",
    "gyro_rms_dps", "gyro_hp_rms_dps", "dyn_accel_rms_g",
    "dominant_freq_hz", "tremor_band_ratio", "bpm", "spo2_pct",
]

# 8 Logical MediMate Wearable Glove States (1 Normal + 7 distinct states)
# Binary label: 0 = Normal / Safe Hand Motion (states 0, 1)
#               1 = Coaching / Biometric Alert Needed (states 2..7)
# alert_level:  0 = None, 1 = Advisory, 2 = Urgent Caregiver Alert
# Tuple: (id, state_name, binary_label, alert_lvl, tone,
#         gyro_rms, hp_rms, dyn_acc, dom_freq, tremor_ratio,
#         bpm, spo2, display_name, advice)
STATES = [
    (
        0, "RESTING_STEADY", 0, 0, "calm",
        (0.10, 2.50), (0.05, 1.40), (0.002, 0.028), (0.20, 4.50), (0.06, 0.36),
        (60.0, 92.0), (96.0, 99.8),
        "Calm & Resting",
        "Steady hand posture and balanced resting optical pulse. Ready for medication check-ins.",
    ),
    (
        1, "PILL_REACH_GESTURE", 0, 0, "calm",
        (6.0, 26.0), (0.9, 4.2), (0.05, 0.19), (0.40, 2.30), (0.05, 0.28),
        (64.0, 96.0), (95.8, 99.8),
        "Deliberate Hand Reach",
        "Smooth, purposeful hand movement (0.4-2.3 Hz) typical of reaching for a pill bottle or glass of water.",
    ),
    (
        2, "ACTIVE_MOVEMENT", 1, 1, "advisory",
        (30.0, 82.0), (3.5, 11.0), (0.16, 0.45), (0.80, 2.90), (0.10, 0.34),
        (72.0, 102.0), (95.0, 99.5),
        "Brisk Arm Movement",
        "Wide or fast everyday arm motion detected (non-tremor). Pause briefly before taking an optical pulse reading.",
    ),
    (
        3, "MILD_HAND_TREMOR", 1, 1, "advisory",
        (4.5, 17.0), (3.0, 10.5), (0.025, 0.115), (3.20, 8.80), (0.46, 0.82),
        (68.0, 102.0), (95.2, 99.6),
        "Mild Hand Tremor",
        "Mild repetitive 3-9 Hz wrist oscillation detected above baseline. Rest your forearm gently on a table.",
    ),
    (
        4, "ELEVATED_PULSE", 1, 1, "advisory",
        (0.20, 6.50), (0.10, 2.50), (0.003, 0.055), (0.30, 3.80), (0.08, 0.36),
        (106.0, 142.0), (95.0, 99.5),
        "Elevated Heart Rate",
        "Experimental optical pulse estimate is elevated while hands remain calm. Sit comfortably and take slow breaths.",
    ),
    (
        5, "LOW_SPO2_ALERT", 1, 2, "urgent",
        (0.20, 6.50), (0.10, 2.60), (0.003, 0.060), (0.30, 3.80), (0.08, 0.36),
        (65.0, 110.0), (86.5, 92.8),
        "Low Optical SpO2 Est.",
        "Experimental optical SpO2 estimate dipped below 93%. Re-check finger placement and verify with a certified pulse oximeter.",
    ),
    (
        6, "SEVERE_TREMOR_SHAKE", 1, 2, "urgent",
        (18.0, 56.0), (12.0, 36.0), (0.11, 0.38), (3.80, 11.80), (0.58, 0.94),
        (96.0, 136.0), (94.0, 99.2),
        "Rapid Hand Shaking",
        "Sustained rapid hand oscillation (4-12 Hz) paired with elevated pulse. Sit down, rest both hands, and notify a caregiver if needed.",
    ),
    (
        7, "COMBINED_DISTRESS_ALERT", 1, 2, "urgent",
        (38.0, 108.0), (26.0, 70.0), (0.28, 0.78), (4.20, 12.40), (0.65, 0.98),
        (128.0, 174.0), (86.0, 93.0),
        "Combined Biometric Alert",
        "High-intensity shake/motion combined with very high pulse and dipped optical SpO2. Stop activity, rest safely, and contact caregiver.",
    ),
]


def clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else (hi if x > hi else x)


def draw(rng: random.Random, lo: float, hi: float, abs_lo: float, abs_hi: float) -> float:
    if rng.random() < 0.87:
        val = rng.uniform(lo, hi)
    else:
        val = rng.gauss(0.5 * (lo + hi), max(0.005, 0.32 * (hi - lo)))
    return clamp(val, abs_lo, abs_hi)


def extract_window_feats(times, accels, gyros, bpms=None) -> dict:
    t = np.asarray(times, dtype=np.float64)
    a = np.asarray(accels, dtype=np.float64)
    g = np.asarray(gyros, dtype=np.float64)
    dur = max(0.2, float(t[-1] - t[0]))
    fs = max(10.0, len(t) / dur)
    dyn_a = a - np.mean(a, axis=0, keepdims=True)
    g_corr = g - np.median(g, axis=0, keepdims=True) if float(np.linalg.norm(np.mean(g, axis=0))) < 5.0 else g

    dt = 1.0 / fs
    lp_alpha = math.exp(-2.0 * math.pi * 2.0 * dt)
    lp = np.zeros_like(g_corr)
    lp[0] = g_corr[0]
    for i in range(1, len(g_corr)):
        lp[i] = lp_alpha * lp[i - 1] + (1.0 - lp_alpha) * g_corr[i]
    hp = g_corr - lp

    gyro_mag = np.linalg.norm(g_corr, axis=1)
    dyn_mag = np.linalg.norm(dyn_a, axis=1)
    hp_mag = np.linalg.norm(hp, axis=1)

    axis = int(np.argmax(np.var(g_corr, axis=0)))
    sig = g_corr[:, axis] - float(np.mean(g_corr[:, axis]))
    spec = np.abs(np.fft.rfft(sig * np.hanning(len(sig)))) ** 2
    freqs = np.fft.rfftfreq(len(sig), d=1.0 / fs)
    total_pwr = float(np.sum(spec[1:])) + 1e-9
    t_mask = (freqs >= 3.0) & (freqs <= 12.0)
    t_ratio = float(min(1.0, max(0.0, np.sum(spec[t_mask]) / total_pwr)))
    if np.any(t_mask) and t_ratio > 0.25 and float(np.max(spec[t_mask])) > 1e-6:
        dom_f = float(freqs[t_mask][int(np.argmax(spec[t_mask]))])
    elif len(freqs) > 1:
        dom_f = float(freqs[1:][int(np.argmax(spec[1:]))])
    else:
        dom_f = 0.0

    valid_bpm = [float(b) for b in (bpms or []) if b is not None and 42.0 <= float(b) <= 185.0]
    return {
        "gyro_rms_dps": round(float(np.sqrt(np.mean(gyro_mag ** 2))), 4),
        "gyro_hp_rms_dps": round(float(np.sqrt(np.mean(hp_mag ** 2))), 4),
        "dyn_accel_rms_g": round(float(np.sqrt(np.mean(dyn_mag ** 2))), 5),
        "dominant_freq_hz": round(dom_f, 3),
        "tremor_band_ratio": round(t_ratio, 4),
        "bpm": round(float(np.median(valid_bpm)), 1) if valid_bpm else None,
    }


def load_real_jsonl_windows(logs_dir: Path, window_samples: int = 20) -> list[dict]:
    """Read CareBand/MediMate sensor_jsonl logs (recorded every ~2s or 50Hz)."""
    real_rows: list[dict] = []
    if not logs_dir.is_dir():
        return real_rows
    for jf in sorted(logs_dir.glob("*.jsonl")):
        try:
            lines = [json.loads(ln) for ln in jf.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        except Exception:
            continue
        if len(lines) < window_samples:
            continue
        for start in range(0, len(lines) - window_samples + 1, window_samples):
            chunk = lines[start : start + window_samples]
            accels, gyros, bpms, times = [], [], [], []
            for idx, c in enumerate(chunk):
                mpu = c.get("mpu6050") or c
                if isinstance(mpu, dict) and "accel_g" in mpu and "gyro_dps" in mpu and mpu["accel_g"] and mpu["gyro_dps"]:
                    accels.append(mpu["accel_g"])
                    gyros.append(mpu["gyro_dps"])
                    t_val = c.get("time")
                    if t_val is not None:
                        times.append(float(t_val))
                    else:
                        times.append(idx * 0.02)
                    ppg = c.get("max30102") or {}
                    b_val = ppg.get("pulse_bpm_experimental") if isinstance(ppg, dict) else c.get("bpm")
                    bpms.append(b_val)
            if len(accels) < window_samples:
                continue
            wf = extract_window_feats(times, accels, gyros, bpms)
            wf["timestamp"] = str(chunk[0].get("recorded_utc") or datetime.now().isoformat(timespec="milliseconds"))
            real_rows.append(wf)
    return real_rows


def main() -> None:
    ap = argparse.ArgumentParser(description="MediMate 8-State Wearable Glove Dataset Builder")
    ap.add_argument("--per-class", type=int, default=10000, help="Synthetic rows per state (10000 x 8 = 80000, ideal for Pi Zero 2 W)")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--skip-real", action="store_true", help="Skip merging real sensor_jsonl windows")
    args = ap.parse_args()

    cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
    rng = random.Random(args.seed)

    meta = {
        str(s[0]): {
            "state_id": s[0],
            "state_name": s[1],
            "binary_label": s[2],
            "alert_level": s[3],
            "tone": s[4],
            "gyro_rms_range": list(s[5]),
            "gyro_hp_rms_range": list(s[6]),
            "dyn_accel_range": list(s[7]),
            "dominant_freq_range": list(s[8]),
            "tremor_ratio_range": list(s[9]),
            "bpm_range": list(s[10]),
            "spo2_range": list(s[11]),
            "display_name": s[12],
            "advice": s[13],
        }
        for s in STATES
    }
    cfg.META_PATH.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    real_wins = [] if args.skip_real else load_real_jsonl_windows(cfg.SENSOR_LOGS_DIR, window_samples=20)
    steady_real = [w for w in real_wins if w["gyro_rms_dps"] < 3.0 and w["dyn_accel_rms_g"] < 0.035]
    if steady_real:
        cal = {
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "normal_windows": len(steady_real),
            "gyro_rms_base": round(float(np.mean([w["gyro_rms_dps"] for w in steady_real])), 4),
            "gyro_hp_base": round(float(np.mean([w["gyro_hp_rms_dps"] for w in steady_real])), 4),
            "dyn_accel_base": round(float(np.mean([w["dyn_accel_rms_g"] for w in steady_real])), 5),
            "bpm_base": 75.0,
            "spo2_base": 98.0,
        }
    else:
        cal = {
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "normal_windows": 0,
            "gyro_rms_base": 0.45,
            "gyro_hp_base": 0.25,
            "dyn_accel_base": 0.0085,
            "bpm_base": 75.0,
            "spo2_base": 98.0,
        }
    cfg.CAL_PATH.write_text(json.dumps(cal, indent=2), encoding="utf-8")

    counts: dict[str, int] = {}
    t0 = datetime(2026, 12, 22, 0, 0, 0)
    tick = 0

    with cfg.DATASET_CSV_PATH.open("w", encoding="utf-8", newline="", buffering=1024 * 1024) as f:
        w = csv.writer(f)
        w.writerow(HEADERS)

        # 1) Real hardware windows from logs/sensor_jsonl/*.jsonl (strictly held out from training)
        n_real_steady = 0
        n_real_tremor = 0
        for rw in real_wins:
            g_rms = rw["gyro_rms_dps"]
            hp_rms = rw["gyro_hp_rms_dps"]
            a_rms = rw["dyn_accel_rms_g"]
            freq = rw["dominant_freq_hz"]
            t_rat = rw["tremor_band_ratio"]

            if g_rms < 2.6 and a_rms < 0.03:
                if rw["bpm"] is not None and rw["bpm"] >= 106.0:
                    sid, sname, lbl, alvl, tone = 4, "ELEVATED_PULSE", 1, 1, "advisory"
                    bpm = rw["bpm"]
                    tag = "real_imu_high_bpm"
                else:
                    sid, sname, lbl, alvl, tone = 0, "RESTING_STEADY", 0, 0, "calm"
                    bpm = rw["bpm"] if rw["bpm"] is not None else round(clamp(rng.gauss(75.0, 5.0), 62.0, 88.0), 1)
                    tag = "real_imu_steady" if rw["bpm"] is not None else "hybrid_real_imu"
                n_real_steady += 1
            elif hp_rms >= 12.0 and a_rms >= 0.11 and t_rat >= 0.48:
                sid, sname, lbl, alvl, tone = 6, "SEVERE_TREMOR_SHAKE", 1, 2, "urgent"
                bpm = rw["bpm"] if rw["bpm"] is not None else round(clamp(rng.gauss(112.0, 7.0), 96.0, 134.0), 1)
                tag = "hybrid_real_shake"
                n_real_tremor += 1
            elif hp_rms >= 3.2 and a_rms >= 0.025 and t_rat >= 0.42:
                sid, sname, lbl, alvl, tone = 3, "MILD_HAND_TREMOR", 1, 1, "advisory"
                bpm = rw["bpm"] if rw["bpm"] is not None else round(clamp(rng.gauss(82.0, 6.0), 68.0, 98.0), 1)
                tag = "hybrid_real_tremor"
                n_real_tremor += 1
            else:
                continue

            spo2 = round(clamp(rng.gauss(98.0, 0.7), 96.0, 99.8), 1)
            w.writerow([rw["timestamp"], tag, sid, sname, lbl, alvl, tone, g_rms, hp_rms, a_rms, freq, t_rat, bpm, spo2])

        if n_real_steady:
            counts["REAL_HYBRID_STEADY"] = n_real_steady
        if n_real_tremor:
            counts["REAL_HYBRID_TREMOR"] = n_real_tremor

        # 2) Any explicitly collected rows from medimate_collect_data.py
        if not args.skip_real and cfg.REAL_CSV_PATH.exists():
            n_col = 0
            with cfg.REAL_CSV_PATH.open("r", encoding="utf-8-sig", newline="") as rf:
                for r in csv.DictReader(rf):
                    try:
                        sid = int(r["state_id"])
                        info = meta[str(sid)]
                        w.writerow([
                            r.get("timestamp", ""), "real", sid, info["state_name"],
                            info["binary_label"], info["alert_level"], info["tone"],
                            r["gyro_rms_dps"], r["gyro_hp_rms_dps"], r["dyn_accel_rms_g"],
                            r["dominant_freq_hz"], r["tremor_band_ratio"],
                            r.get("bpm") or 75.0, r.get("spo2_pct") or 98.0,
                        ])
                        n_col += 1
                    except Exception:
                        continue
            if n_col:
                counts["REAL_COLLECTED_CSV"] = n_col

        # 3) Synthetic 8-state wearable glove benchmark
        for s in STATES:
            sid, sname, lbl, alvl, tone, g_rng, hp_rng, a_rng, f_rng, tr_rng, b_rng, sp_rng, _, _ = s
            for _ in range(args.per_class):
                g_rms = round(draw(rng, g_rng[0], g_rng[1], 0.05, 130.0), 3)
                hp_rms = round(draw(rng, hp_rng[0], hp_rng[1], 0.03, 95.0), 3)
                if hp_rms > g_rms:
                    hp_rms = round(g_rms * rng.uniform(0.55, 0.92), 3)
                a_rms = round(draw(rng, a_rng[0], a_rng[1], 0.001, 0.95), 4)
                freq = round(draw(rng, f_rng[0], f_rng[1], 0.15, 15.0), 2)
                t_rat = round(draw(rng, tr_rng[0], tr_rng[1], 0.01, 0.99), 3)
                bpm = round(draw(rng, b_rng[0], b_rng[1], 45.0, 185.0), 1)
                spo2 = round(draw(rng, sp_rng[0], sp_rng[1], 84.0, 100.0), 1)
                ts = (t0 + timedelta(milliseconds=tick * 200)).isoformat(timespec="milliseconds")
                tick += 1
                w.writerow([ts, "synthetic", sid, sname, lbl, alvl, tone, g_rms, hp_rms, a_rms, freq, t_rat, bpm, spo2])
            counts[sname] = args.per_class

    size_mb = cfg.DATASET_CSV_PATH.stat().st_size / (1024 * 1024)
    print(f"[OK] Saved dataset : {cfg.DATASET_CSV_PATH} ({size_mb:.1f} MB)")
    print(f"[OK] Saved metadata: {cfg.META_PATH}")
    print(f"[OK] Saved calib   : {cfg.CAL_PATH}")
    print(f"Total rows: {sum(counts.values()):,} | Breakdown: {counts}")


if __name__ == "__main__":
    main()
