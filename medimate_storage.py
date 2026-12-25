#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MediMate v2 — Unified SQLite Storage (Rich Drug Profiles, Doctor Name, Missed-Dose Escalation & Structured Vision Scans)."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterator

import medimate_config as cfg

DB_LOCK = threading.RLock()


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def today_str() -> str:
    return date.today().isoformat()


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or cfg.DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=20, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def db_session(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    with DB_LOCK:
        conn = connect(db_path)
        try:
            with conn:
                yield conn
        finally:
            conn.close()


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db(db_path: Path | None = None) -> None:
    with db_session(db_path) as conn:
        conn.executescript(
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

            CREATE TABLE IF NOT EXISTS medimate_telemetry (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                state_id INTEGER NOT NULL DEFAULT 0,
                state_name TEXT NOT NULL DEFAULT 'RESTING_STEADY',
                confidence REAL NOT NULL DEFAULT 0,
                inference_ms REAL NOT NULL DEFAULT 0,
                gyro_rms_dps REAL NOT NULL DEFAULT 0,
                gyro_hp_rms_dps REAL NOT NULL DEFAULT 0,
                dyn_accel_rms_g REAL NOT NULL DEFAULT 0,
                dominant_freq_hz REAL NOT NULL DEFAULT 0,
                tremor_band_ratio REAL NOT NULL DEFAULT 0,
                board_temp_c REAL,
                bpm REAL,
                spo2_pct REAL,
                ir_raw INTEGER NOT NULL DEFAULT 0,
                red_raw INTEGER NOT NULL DEFAULT 0,
                hand_steadiness REAL NOT NULL DEFAULT 100,
                tremor_risk_pct REAL NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'LIVE'
            );
            CREATE INDEX IF NOT EXISTS idx_mm_tel_created ON medimate_telemetry(created_at);

            CREATE TABLE IF NOT EXISTS medimate_vision_scans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'pi_camera',
                filename TEXT NOT NULL DEFAULT '',
                image_path TEXT NOT NULL DEFAULT '',
                report TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS medimate_voice_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS medimate_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                event_type TEXT NOT NULL,
                message TEXT NOT NULL
            );
            """
        )

        _ensure_column(conn, "medications", "doctor_name", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "medications", "frequency_per_day", "INTEGER NOT NULL DEFAULT 1")
        _ensure_column(conn, "medications", "benefits", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "medications", "side_effects", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "medications", "approx_price", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "medications", "alternatives", "TEXT NOT NULL DEFAULT ''")

        _ensure_column(conn, "medication_logs", "reminder_count", "INTEGER NOT NULL DEFAULT 1")
        _ensure_column(conn, "medication_logs", "last_reminded_at", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "medimate_vision_scans", "meta_json", "TEXT NOT NULL DEFAULT '{}'")


def normalize_times(raw_times: str | list[str]) -> list[str]:
    items = raw_times if isinstance(raw_times, list) else re.split(r"[,;\s]+", str(raw_times or "").strip())
    valid: list[str] = []
    for item in items:
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", item.strip())
        if not m:
            continue
        hh, mm = int(m.group(1)), int(m.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            fmt = f"{hh:02d}:{mm:02d}"
            if fmt not in valid:
                valid.append(fmt)
    return sorted(valid)


def add_medication(
    name: str,
    dosage: str,
    times: str | list[str],
    notes: str = "",
    doctor_name: str = "",
    frequency_per_day: int | None = None,
    benefits: str = "",
    side_effects: str = "",
    approx_price: str = "",
    alternatives: str = "",
) -> dict[str, Any]:
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("Medication name cannot be empty.")
    parsed_times = normalize_times(times)
    if not parsed_times:
        raise ValueError("Provide at least one valid time in HH:MM format (e.g., 08:00, 20:00).")
    freq = int(frequency_per_day) if (frequency_per_day and int(frequency_per_day) > 0) else len(parsed_times)
    stamp = now_iso()
    with db_session() as conn:
        cur = conn.execute(
            """INSERT INTO medications(
                name, dosage, times_json, notes, active, created_at,
                doctor_name, frequency_per_day, benefits, side_effects, approx_price, alternatives
               ) VALUES(?,?,?,?,1,?,?,?,?,?,?,?)""",
            (
                clean_name, str(dosage or "1 dose").strip(), json.dumps(parsed_times),
                str(notes or "").strip(), stamp,
                str(doctor_name or "").strip()[:160], freq,
                str(benefits or "").strip()[:1200], str(side_effects or "").strip()[:1200],
                str(approx_price or "").strip()[:240], str(alternatives or "").strip()[:600],
            ),
        )
        med_id = int(cur.lastrowid)
    return {
        "id": med_id, "name": clean_name, "dosage": str(dosage or "1 dose").strip(),
        "times": parsed_times, "notes": str(notes or "").strip(),
        "doctor_name": str(doctor_name or "").strip(), "frequency_per_day": freq,
        "benefits": str(benefits or "").strip(), "side_effects": str(side_effects or "").strip(),
        "approx_price": str(approx_price or "").strip(), "alternatives": str(alternatives or "").strip(),
        "active": True,
    }


def list_medications(active_only: bool = True) -> list[dict[str, Any]]:
    q = "SELECT * FROM medications" + (" WHERE active = 1" if active_only else "") + " ORDER BY id ASC"
    with db_session() as conn:
        rows = conn.execute(q).fetchall()
    out = []
    for r in rows:
        times = json.loads(r["times_json"] or "[]")
        d = dict(r)
        out.append({
            "id": int(r["id"]), "name": str(r["name"]), "dosage": str(r["dosage"] or ""),
            "times": times, "notes": str(r["notes"] or ""),
            "doctor_name": str(d.get("doctor_name") or ""),
            "frequency_per_day": int(d.get("frequency_per_day") or max(1, len(times))),
            "benefits": str(d.get("benefits") or ""), "side_effects": str(d.get("side_effects") or ""),
            "approx_price": str(d.get("approx_price") or ""), "alternatives": str(d.get("alternatives") or ""),
            "active": bool(r["active"]), "created_at": str(r["created_at"] or ""),
        })
    return out


def remove_medication(identifier: str | int) -> bool:
    target = str(identifier or "").strip().lower()
    if not target:
        return False
    with db_session() as conn:
        if target.isdigit():
            cur = conn.execute("UPDATE medications SET active = 0 WHERE id = ? AND active = 1", (int(target),))
            return cur.rowcount > 0
        cur = conn.execute("UPDATE medications SET active = 0 WHERE lower(name) LIKE ? AND active = 1", (f"%{target}%",))
        return cur.rowcount > 0


def has_log_for_slot(med_id: int, day_str: str, time_str: str) -> bool:
    with db_session() as conn:
        row = conn.execute(
            "SELECT 1 FROM medication_logs WHERE med_id=? AND scheduled_day=? AND scheduled_time=? LIMIT 1",
            (int(med_id), day_str, time_str),
        ).fetchone()
    return row is not None


def record_reminder(med: dict[str, Any], day_str: str, time_str: str) -> int | None:
    if has_log_for_slot(med["id"], day_str, time_str):
        return None
    stamp = now_iso()
    with db_session() as conn:
        cur = conn.execute(
            "INSERT INTO medication_logs(med_id, med_name, scheduled_day, scheduled_time, status, logged_at, method, reminder_count, last_reminded_at) "
            "VALUES(?,?,?,?,?,?,?,1,?)",
            (med["id"], med["name"], day_str, time_str, "reminded", stamp, "scheduler", stamp),
        )
        return int(cur.lastrowid)


def get_open_reminders(day_str: str | None = None) -> list[dict[str, Any]]:
    target = day_str or today_str()
    with db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM medication_logs WHERE scheduled_day=? AND status='reminded' ORDER BY scheduled_time ASC, id ASC",
            (target,),
        ).fetchall()
    return [dict(r) for r in rows]


def mark_reminder_repeated(log_id: int) -> None:
    stamp = now_iso()
    with db_session() as conn:
        conn.execute(
            "UPDATE medication_logs SET reminder_count = COALESCE(reminder_count, 1) + 1, last_reminded_at = ? WHERE id = ?",
            (stamp, int(log_id)),
        )


def mark_log_missed(log_id: int) -> None:
    stamp = now_iso()
    with db_session() as conn:
        conn.execute(
            "UPDATE medication_logs SET status = 'missed', last_reminded_at = ? WHERE id = ? AND status = 'reminded'",
            (stamp, int(log_id)),
        )


def mark_taken(med_query: str | int = "", method: str = "web") -> dict[str, Any] | None:
    today = today_str()
    stamp = now_iso()
    q = str(med_query or "").strip().lower()
    meds = list_medications(active_only=True)

    with db_session() as conn:
        if q:
            matched = next((m for m in meds if (q.isdigit() and m["id"] == int(q)) or (q in m["name"].lower())), None)
            if matched:
                open_log = conn.execute(
                    "SELECT id, scheduled_time, status FROM medication_logs "
                    "WHERE med_id=? AND scheduled_day=? AND status IN ('reminded', 'missed') ORDER BY id DESC LIMIT 1",
                    (matched["id"], today),
                ).fetchone()
                if open_log:
                    m_tag = f"{method}_late" if open_log["status"] == "missed" else method
                    conn.execute("UPDATE medication_logs SET status='taken', logged_at=?, method=? WHERE id=?", (stamp, m_tag, open_log["id"]))
                    slot = str(open_log["scheduled_time"])
                else:
                    slot = datetime.now().strftime("%H:%M")
                    conn.execute(
                        "INSERT INTO medication_logs(med_id, med_name, scheduled_day, scheduled_time, status, logged_at, method, reminder_count, last_reminded_at) "
                        "VALUES(?,?,?,?,?,?,?,1,?)",
                        (matched["id"], matched["name"], today, slot, "taken", stamp, method, stamp),
                    )
                return {"med_id": matched["id"], "med_name": matched["name"], "dosage": matched["dosage"], "time": slot, "logged_at": stamp}

        open_any = conn.execute(
            "SELECT id, med_id, med_name, scheduled_time, status FROM medication_logs "
            "WHERE scheduled_day=? AND status IN ('reminded', 'missed') ORDER BY id DESC LIMIT 1",
            (today,),
        ).fetchone()
        if open_any:
            m_tag = f"{method}_late" if open_any["status"] == "missed" else method
            conn.execute("UPDATE medication_logs SET status='taken', logged_at=?, method=? WHERE id=?", (stamp, m_tag, open_any["id"]))
            return {"med_id": open_any["med_id"], "med_name": str(open_any["med_name"]), "dosage": "", "time": str(open_any["scheduled_time"]), "logged_at": stamp}

        if len(meds) == 1:
            m = meds[0]
            slot = datetime.now().strftime("%H:%M")
            conn.execute(
                "INSERT INTO medication_logs(med_id, med_name, scheduled_day, scheduled_time, status, logged_at, method, reminder_count, last_reminded_at) "
                "VALUES(?,?,?,?,?,?,?,1,?)",
                (m["id"], m["name"], today, slot, "taken", stamp, method, stamp),
            )
            return {"med_id": m["id"], "med_name": m["name"], "dosage": m["dosage"], "time": slot, "logged_at": stamp}
    return None


def next_upcoming_dose() -> dict[str, Any] | None:
    now_hhmm = datetime.now().strftime("%H:%M")
    today_list, all_list = [], []
    for m in list_medications(active_only=True):
        for t in m["times"]:
            item = {"time": t, "name": m["name"], "dosage": m["dosage"], "id": m["id"], "doctor_name": m["doctor_name"], "tomorrow": False}
            all_list.append(item)
            if t >= now_hhmm:
                today_list.append(item)
    if today_list:
        today_list.sort(key=lambda x: x["time"])
        return today_list[0]
    if all_list:
        all_list.sort(key=lambda x: x["time"])
        nxt = dict(all_list[0]); nxt["tomorrow"] = True
        return nxt
    return None


def logs_for_day(day_str: str | None = None) -> list[dict[str, Any]]:
    target = day_str or today_str()
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM medication_logs WHERE scheduled_day=? ORDER BY scheduled_time ASC, id ASC", (target,)).fetchall()
    return [dict(r) for r in rows]


def adherence_stats(day_str: str | None = None) -> dict[str, Any]:
    target = day_str or today_str()
    meds = list_medications(active_only=True)
    scheduled_total = sum(len(m["times"]) for m in meds)
    logs = logs_for_day(target)
    taken = sum(1 for l in logs if l["status"] == "taken")
    reminded = sum(1 for l in logs if l["status"] == "reminded")
    missed = sum(1 for l in logs if l["status"] == "missed")
    pct = round(min(100.0, (taken / scheduled_total * 100.0)), 1) if scheduled_total > 0 else (100.0 if taken > 0 else 0.0)
    return {
        "day": target, "active_meds": len(meds), "scheduled_doses": scheduled_total,
        "taken_doses": taken, "pending_reminders": reminded, "missed_doses": missed,
        "adherence_pct": pct, "next_dose": next_upcoming_dose(),
    }


def medications_summary_text() -> str:
    meds = list_medications(active_only=True)
    today = today_str()
    logs = logs_for_day(today)
    if not meds:
        return "لا توجد أدوية مسجلة حالياً في جدول MediMate."
    lines = ["💊 جدول الأدوية المسجلة (MediMate):"]
    for m in meds:
        doc = f" | د. {m['doctor_name']}" if m.get("doctor_name") else ""
        note = f" ({m['notes']})" if m["notes"] else ""
        lines.append(f"• [{m['id']}] {m['name']} — {m['dosage']} ({m['frequency_per_day']}x يومياً: {', '.join(m['times'])}){doc}{note}")
    if logs:
        lines.append(f"\n📋 سجل جرعات اليوم ({today}):")
        for lg in logs:
            icon = "✅" if lg["status"] == "taken" else ("❌" if lg["status"] == "missed" else "⏰")
            lines.append(f"{icon} {lg['med_name']} ({lg['scheduled_time']}) — {lg['status']} @ {str(lg['logged_at'])[11:16]}")
    else:
        lines.append(f"\n📋 لم يتم تسجيل جرعات بعد اليوم ({today}).")
    return "\n".join(lines)


def log_telemetry(snap: dict[str, Any], source: str = "LIVE") -> None:
    with db_session() as conn:
        conn.execute(
            """INSERT INTO medimate_telemetry(
                created_at, state_id, state_name, confidence, inference_ms,
                gyro_rms_dps, gyro_hp_rms_dps, dyn_accel_rms_g, dominant_freq_hz,
                tremor_band_ratio, board_temp_c, bpm, spo2_pct, ir_raw, red_raw,
                hand_steadiness, tremor_risk_pct, source
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                snap.get("timestamp") or now_iso(), int(snap.get("state_id") or 0),
                str(snap.get("state_name") or "RESTING_STEADY"), float(snap.get("confidence") or 0.0),
                float(snap.get("inference_ms") or 0.0), float(snap.get("gyro_rms_dps") or 0.0),
                float(snap.get("gyro_hp_rms_dps") or 0.0), float(snap.get("dyn_accel_rms_g") or 0.0),
                float(snap.get("dominant_freq_hz") or 0.0), float(snap.get("tremor_band_ratio") or 0.0),
                snap.get("board_temp_c"), snap.get("bpm_display"), snap.get("spo2_display"),
                int(snap.get("live_ir") or 0), int(snap.get("live_red") or 0),
                float(snap.get("hand_steadiness") or 100.0), float(snap.get("tremor_risk_pct") or 0.0), source,
            ),
        )


def get_telemetry_rows(day_str: str | None = None, limit: int = 3000) -> list[dict[str, Any]]:
    prefix = day_str or today_str()
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM medimate_telemetry WHERE created_at LIKE ? ORDER BY id ASC LIMIT ?", (f"{prefix}%", int(limit))).fetchall()
        if not rows:
            rows = conn.execute("SELECT * FROM medimate_telemetry ORDER BY id DESC LIMIT ?", (min(int(limit), 1000),)).fetchall()
            return [dict(r) for r in reversed(rows)]
    return [dict(r) for r in rows]


def add_vision_scan(source: str, image_path: Path, report: str, meta: dict[str, Any] | None = None) -> dict[str, Any]:
    stamp = now_iso()
    fname = image_path.name
    meta_dict = meta or {}
    with db_session() as conn:
        cur = conn.execute(
            "INSERT INTO medimate_vision_scans(created_at, source, filename, image_path, report, meta_json) VALUES(?,?,?,?,?,?)",
            (stamp, source, fname, str(image_path), report, json.dumps(meta_dict, ensure_ascii=False)),
        )
        sid = int(cur.lastrowid)
    return {"id": sid, "created_at": stamp, "source": source, "filename": fname, "image_url": f"/captures/{fname}", "report": report, "meta": meta_dict}


def list_vision_scans(limit: int = 25) -> list[dict[str, Any]]:
    with db_session() as conn:
        rows = conn.execute("SELECT id, created_at, source, filename, image_path, report, meta_json FROM medimate_vision_scans ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    out = []
    for r in rows:
        try: m = json.loads(r["meta_json"] or "{}")
        except Exception: m = {}
        out.append({"id": int(r["id"]), "created_at": str(r["created_at"]), "source": str(r["source"]), "filename": str(r["filename"]), "image_url": f"/captures/{r['filename']}" if r["filename"] else "", "report": str(r["report"]), "meta": m})
    return out


def add_voice_log(role: str, content: str) -> None:
    text = str(content or "").strip()
    if not text:
        return
    with db_session() as conn:
        conn.execute("INSERT INTO medimate_voice_logs(created_at, role, content) VALUES(?,?,?)", (now_iso(), role, text[:3000]))


def list_voice_logs(limit: int = 80) -> list[dict[str, Any]]:
    with db_session() as conn:
        rows = conn.execute("SELECT id, created_at, role, content FROM medimate_voice_logs ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    return [dict(r) for r in reversed(rows)]


def log_event(event_type: str, message: str) -> None:
    with db_session() as conn:
        conn.execute("INSERT INTO medimate_events(created_at, event_type, message) VALUES(?,?,?)", (now_iso(), str(event_type)[:60], str(message)[:2000]))


def list_events(limit: int = 80) -> list[dict[str, Any]]:
    with db_session() as conn:
        rows = conn.execute("SELECT id, created_at, event_type, message FROM medimate_events ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    return [dict(r) for r in rows]


def get_dashboard_data() -> dict[str, Any]:
    init_db()
    return {
        "medications": list_medications(active_only=True),
        "today_logs": logs_for_day(),
        "adherence": adherence_stats(),
        "vision_scans": list_vision_scans(20),
        "voice_logs": list_voice_logs(60),
        "events": list_events(50),
    }
