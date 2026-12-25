from __future__ import annotations
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from app.config import DATA_DIR, DB_PATH
from app.security import LocalVault


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class CareStore:
    """Encrypted local wellness-telemetry store; no medication management."""
    def __init__(self, db_path: Path | None = None, key_path: Path | None = None):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path or DB_PATH
        self.vault = LocalVault(key_path=key_path)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        try:
            self.db_path.chmod(0o600)
        except OSError:
            pass
        self._init_db()

    def _init_db(self):
        with self.lock, self.conn:
            self.conn.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS sensor_records (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              recorded_at TEXT NOT NULL,
              sensor_kind TEXT NOT NULL,
              payload_enc BLOB NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_sensor_date ON sensor_records(recorded_at);
            CREATE TABLE IF NOT EXISTS camera_scans (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              recorded_at TEXT NOT NULL,
              image_path TEXT,
              payload_enc BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS nfc_taps (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              recorded_at TEXT NOT NULL,
              uid_pseudonym TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS system_events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              recorded_at TEXT NOT NULL,
              event_type TEXT NOT NULL,
              message TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS voice_transcripts (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              recorded_at TEXT NOT NULL,
              role TEXT NOT NULL,
              payload_enc BLOB NOT NULL
            );
            """)

    def _enc(self, payload: dict[str, Any]) -> bytes:
        return self.vault.encrypt(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())

    def _dec(self, blob: bytes) -> dict[str, Any]:
        return json.loads(self.vault.decrypt(blob).decode("utf-8"))

    def add_sensor_record(self, payload: dict[str, Any], sensor_kind: str = "combined", recorded_at: str | None = None) -> int:
        with self.lock, self.conn:
            cur = self.conn.execute(
                "INSERT INTO sensor_records(recorded_at,sensor_kind,payload_enc) VALUES(?,?,?)",
                (recorded_at or utc_now(), sensor_kind, self._enc(payload)),
            )
            return int(cur.lastrowid)

    def add_camera_scan(self, report: str, image_path: str | None) -> int:
        payload = {"image_report": report, "note": "General device/component description only; not for medicine or diagnosis."}
        with self.lock, self.conn:
            cur = self.conn.execute(
                "INSERT INTO camera_scans(recorded_at,image_path,payload_enc) VALUES(?,?,?)",
                (utc_now(), image_path, self._enc(payload)),
            )
            return int(cur.lastrowid)

    def add_voice_transcript(self, role: str, text: str):
        with self.lock, self.conn:
            self.conn.execute("INSERT INTO voice_transcripts(recorded_at,role,payload_enc) VALUES(?,?,?)", (utc_now(), role, self._enc({"text": text[:2000]})))

    def record_nfc_tap(self, raw_uid: bytes) -> str:
        pseudo = self.vault.pseudonym(raw_uid)
        with self.lock, self.conn:
            self.conn.execute("INSERT INTO nfc_taps(recorded_at,uid_pseudonym) VALUES(?,?)", (utc_now(), pseudo))
        return pseudo

    def log_event(self, event_type: str, message: str):
        with self.lock, self.conn:
            self.conn.execute("INSERT INTO system_events(recorded_at,event_type,message) VALUES(?,?,?)", (utc_now(), event_type, message[:1000]))

    def sensor_records_for_day(self, day: str) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute("SELECT id,recorded_at,sensor_kind,payload_enc FROM sensor_records WHERE substr(recorded_at,1,10)=? ORDER BY recorded_at", (day,)).fetchall()
        return [{"id": r["id"], "recorded_at": r["recorded_at"], "sensor_kind": r["sensor_kind"], **self._dec(r["payload_enc"])} for r in rows]

    def events_for_day(self, day: str) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute("SELECT id,recorded_at,event_type,message FROM system_events WHERE substr(recorded_at,1,10)=? ORDER BY recorded_at", (day,)).fetchall()
        return [dict(r) for r in rows]

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass
