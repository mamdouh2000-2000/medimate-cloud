#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MediMate v2 — HTTP Dashboard, Real-Time WebSocket, Mobile/Pi Vision Verification, Drug Info Lookup & 8-Sheet Excel Export."""
from __future__ import annotations

def _list_audio_pactl() -> dict:
    import subprocess
    res = {"default_sink": "unknown", "default_source": "unknown", "sinks": [], "sources": []}
    try:
        res["default_sink"] = subprocess.check_output(["pactl", "get-default-sink"], text=True, timeout=2).strip()
        res["default_source"] = subprocess.check_output(["pactl", "get-default-source"], text=True, timeout=2).strip()
        for line in subprocess.check_output(["pactl", "list", "short", "sinks"], text=True, timeout=2).splitlines():
            p = line.split("\t")
            if len(p) >= 2: res["sinks"].append({"name": p[1], "state": p[-1]})
        for line in subprocess.check_output(["pactl", "list", "short", "sources"], text=True, timeout=2).splitlines():
            p = line.split("\t")
            if len(p) >= 2 and ".monitor" not in p[1]: res["sources"].append({"name": p[1], "state": p[-1]})
    except Exception as exc:
        res["error"] = str(exc)
    return res

def _set_audio_pactl(sink: str = "", source: str = "") -> dict:
    import subprocess
    try:
        if sink:
            subprocess.run(["pactl", "set-default-sink", sink], check=False, timeout=2)
            subprocess.run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"], check=False, timeout=2)
        if source:
            subprocess.run(["pactl", "set-default-source", source], check=False, timeout=2)
            subprocess.run(["pactl", "set-source-mute", "@DEFAULT_SOURCE@", "0"], check=False, timeout=2)
        return {"ok": True, **_list_audio_pactl()}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


import asyncio
import base64
import csv
import io
import json
import mimetypes
import socket
import threading
from collections import deque
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import medimate_config as cfg
import medimate_storage as db
from medimate_core import lookup_medication_profile

try:
    import websockets
except ImportError:
    websockets = None

try:
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
except ImportError:
    openpyxl = None


def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(("8.8.8.8", 80)); ip = s.getsockname()[0]; s.close(); return ip
    except Exception:
        return "heathcare-pi.local"


def _read_csv_matrix(path: Path) -> dict[str, Any]:
    if not path.exists(): return {"headers": [], "rows": []}
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    return {"headers": rows[0], "rows": rows[1:]} if rows else {"headers": [], "rows": []}


def load_ai_reports_payload() -> dict[str, Any]:
    cfg.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    sp = cfg.REPORTS_DIR / "metrics_summary.json"
    summary = json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else {}
    images, files = [], []
    for p in sorted(cfg.REPORTS_DIR.iterdir()):
        if not p.is_file() or p.suffix == ".zip": continue
        info = {"name": p.name, "size_kb": round(p.stat().st_size / 1024.0, 1), "url": f"/reports/{p.name}", "download_url": f"/reports/{p.name}?download=1", "ext": p.suffix.lower()}
        files.append(info)
        if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
            images.append({**info, "title": p.stem.split("_", 1)[-1].replace("_", " ").title()})
    return {
        "summary": summary,
        "cm_8class": _read_csv_matrix(cfg.REPORTS_DIR / "confusion_matrix_8class.csv"),
        "cm_binary": _read_csv_matrix(cfg.REPORTS_DIR / "confusion_matrix_binary.csv"),
        "classification_report": _read_csv_matrix(cfg.REPORTS_DIR / "classification_report.csv"),
        "images": images, "files": files,
    }


def build_excel_bytes(app, day_str: str | None = None) -> tuple[str, bytes]:
    target_day = day_str or date.today().isoformat()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dash = db.get_dashboard_data(); all_meds = db.list_medications(active_only=False)
    med_logs = db.logs_for_day(target_day); tel = db.get_telemetry_rows(target_day, limit=3000)
    reports = load_ai_reports_payload(); snap = app.engine.get_snapshot()

    if openpyxl is None:
        buf = io.StringIO(); w = csv.writer(buf)
        w.writerow(["Timestamp", "State", "Confidence", "Latency_ms", "GyroRMS", "HPGyro", "DynAccel", "FreqHz", "BPM", "SpO2", "Steadiness", "TremorRisk"])
        for r in tel:
            w.writerow([r["created_at"], r["state_name"], r["confidence"], r["inference_ms"], r["gyro_rms_dps"], r["gyro_hp_rms_dps"], r["dyn_accel_rms_g"], r["dominant_freq_hz"], r["bpm"], r["spo2_pct"], r["hand_steadiness"], r["tremor_risk_pct"]])
        return f"{cfg.BRAND_NAME}_Report_{stamp}.csv", buf.getvalue().encode("utf-8-sig")

    wb = openpyxl.Workbook()
    hdr_fill = PatternFill(start_color="0B192C", end_color="0B192C", fill_type="solid")
    hdr_font = Font(color="FFFFFF", bold=True, size=11); title_font = Font(color="0B192C", bold=True, size=14)
    ok_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    warn_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
    err_fill = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")
    thin = Border(left=Side(style="thin", color="CBD5E1"), right=Side(style="thin", color="CBD5E1"), top=Side(style="thin", color="CBD5E1"), bottom=Side(style="thin", color="CBD5E1"))

    def style_hdr(ws, ri, cols):
        for ci, h in enumerate(cols, 1):
            c = ws.cell(row=ri, column=ci, value=h); c.fill = hdr_fill; c.font = hdr_font; c.border = thin; c.alignment = Alignment(horizontal="center", vertical="center")

    def auto_fit(ws):
        for col in ws.columns:
            ml = max((len(str(c.value or "")) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(max(ml + 4, 13), 52)

    ws1 = wb.active; ws1.title = "Executive_Summary"
    ws1["A1"] = f"{cfg.BRAND_NAME} — {cfg.BRAND_SUBTITLE}"; ws1["A1"].font = title_font
    ws1["A2"] = f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | Report Day: {target_day} | Current State: {snap.get('state_name', 'RESTING_STEADY')}"
    style_hdr(ws1, 4, ["Metric", "Value", "Notes"])
    rep_s = reports.get("summary") or {}; m8 = rep_s.get("metrics_8class") or {}; mb = rep_s.get("metrics_binary") or {}; adh = dash["adherence"]
    for ri, row in enumerate([
        ("8-Class Model Accuracy", f"{float(m8.get('accuracy', 0))*100:.2f}%" if m8 else "N/A", f"Held-out test n={rep_s.get('synthetic_test_rows', 'N/A')}"),
        ("Macro F1 / ROC-AUC", f"{m8.get('macro_f1', 'N/A')} / {m8.get('macro_roc_auc', 'N/A')}", "8-state RandomForestClassifier (Single MPU + MAX30100/102)"),
        ("Binary Accuracy (Safe vs Alert)", f"{float(mb.get('accuracy', 0))*100:.2f}%" if mb else "N/A", f"Brier={mb.get('brier_score', 'N/A')}"),
        ("Edge Response Time (Fast-Forest)", f"{rep_s.get('fast_inference_ms', 'N/A')} ms/sample", f"Compiled Python bytecode (sklearn: {rep_s.get('sklearn_inference_ms', 'N/A')} ms)"),
        ("Active Medications", adh["active_meds"], f"Scheduled doses/day: {adh['scheduled_doses']}"),
        ("Today's Adherence", f"{adh['taken_doses']} / {adh['scheduled_doses']} ({adh['adherence_pct']}%)", f"Pending: {adh['pending_reminders']} | Missed (>30m): {adh.get('missed_doses', 0)}"),
        ("Gemini Vision Med Scans", len(dash["vision_scans"]), "Schedule-verified Pi Camera V2 & Mobile scans"),
        ("Telemetry Samples Logged", len(tel), "Persistent local SQLite storage"),
    ], 5):
        for ci, v in enumerate(row, 1): ws1.cell(row=ri, column=ci, value=v).border = thin
    auto_fit(ws1)

    ws2 = wb.create_sheet("Medications_Schedule")
    style_hdr(ws2, 1, ["ID", "Medicine", "Dosage", "Times/Day", "Scheduled Times", "Prescribing Doctor", "Benefits / Uses", "Side Effects", "Approx Price", "Alternatives", "Notes", "Status"])
    for ri, m in enumerate(all_meds, 2):
        for ci, v in enumerate([m["id"], m["name"], m["dosage"], m.get("frequency_per_day", len(m["times"])), ", ".join(m["times"]), m.get("doctor_name", ""), m.get("benefits", ""), m.get("side_effects", ""), m.get("approx_price", ""), m.get("alternatives", ""), m["notes"], "Active" if m["active"] else "Inactive"], 1):
            c = ws2.cell(row=ri, column=ci, value=v); c.border = thin; c.fill = ok_fill if m["active"] else warn_fill
    auto_fit(ws2)

    ws3 = wb.create_sheet("Dose_Adherence_Log")
    style_hdr(ws3, 1, ["Log ID", "Medication", "Day", "Scheduled Time", "Status", "Reminders Sent", "Logged At", "Method"])
    for ri, lg in enumerate(med_logs, 2):
        st = lg["status"]; fill = ok_fill if st == "taken" else (err_fill if st == "missed" else warn_fill)
        for ci, v in enumerate([lg["id"], lg["med_name"], lg["scheduled_day"], lg["scheduled_time"], st.upper(), lg.get("reminder_count", 1), lg["logged_at"], lg["method"]], 1):
            c = ws3.cell(row=ri, column=ci, value=v); c.border = thin; c.fill = fill
    auto_fit(ws3)

    ws4 = wb.create_sheet("Live_Vitals_Telemetry")
    style_hdr(ws4, 1, ["Timestamp", "AI State", "Conf", "Latency ms", "Gyro RMS", "HP Gyro", "Dyn Accel g", "Freq Hz", "Temp C", "BPM (Exp)", "SpO2 % (Exp)", "IR Raw", "RED Raw", "Steadiness %", "Tremor Risk %", "Source"])
    for ri, r in enumerate(tel, 2):
        for ci, v in enumerate([r["created_at"], r["state_name"], r["confidence"], r["inference_ms"], r["gyro_rms_dps"], r["gyro_hp_rms_dps"], r["dyn_accel_rms_g"], r["dominant_freq_hz"], r["board_temp_c"], r["bpm"], r["spo2_pct"], r["ir_raw"], r["red_raw"], r["hand_steadiness"], r["tremor_risk_pct"], r["source"]], 1):
            ws4.cell(row=ri, column=ci, value=v).border = thin
    auto_fit(ws4)

    ws5 = wb.create_sheet("Vision_Med_Scans")
    style_hdr(ws5, 1, ["Scan ID", "Timestamp", "Source", "Verification", "Detected Drug", "Image File", "Gemini Vision Report"])
    for ri, sc in enumerate(dash["vision_scans"], 2):
        mt = sc.get("meta") or {}
        for ci, v in enumerate([sc["id"], sc["created_at"], sc["source"], mt.get("verification_status", ""), mt.get("drug_name", ""), sc["filename"], sc["report"]], 1):
            ws5.cell(row=ri, column=ci, value=v).border = thin
    auto_fit(ws5)

    ws6 = wb.create_sheet("AI_Classification_Report")
    cr = reports.get("classification_report") or {}
    if cr.get("headers"):
        style_hdr(ws6, 1, cr["headers"])
        for ri, row in enumerate(cr["rows"], 2):
            for ci, v in enumerate(row, 1): ws6.cell(row=ri, column=ci, value=v).border = thin
    auto_fit(ws6)

    ws7 = wb.create_sheet("Confusion_Matrix_8Class")
    cm8 = reports.get("cm_8class") or {}
    if cm8.get("headers"):
        style_hdr(ws7, 1, cm8["headers"])
        for ri, row in enumerate(cm8["rows"], 2):
            for ci, v in enumerate(row, 1):
                val = int(v) if ci > 1 and str(v).isdigit() else v
                c = ws7.cell(row=ri, column=ci, value=val); c.border = thin
                if ci > 1 and (ci - 1) == (ri - 1): c.fill = ok_fill
    auto_fit(ws7)

    ws8 = wb.create_sheet("Voice_Memory_Log")
    style_hdr(ws8, 1, ["Timestamp", "Role", "Transcript"])
    for ri, m in enumerate(dash["voice_logs"], 2):
        for ci, v in enumerate([m["created_at"], m["role"], m["content"]], 1): ws8.cell(row=ri, column=ci, value=v).border = thin
    auto_fit(ws8)

    buf = io.BytesIO(); wb.save(buf)
    return f"{cfg.BRAND_NAME}_Full_Report_{stamp}.xlsx", buf.getvalue()


class MediMateWebPlatform:
    def __init__(self, app, http_port: int = cfg.HTTP_PORT, ws_port: int = cfg.WS_PORT):
        self.app = app; self.http_port = int(http_port); self.ws_port = int(ws_port)
        self.httpd = None; self.ws_clients: set[Any] = set(); self.telemetry_ring: deque[dict[str, Any]] = deque(maxlen=120)

    def broadcast_threadsafe(self, payload: dict[str, Any]) -> None:
        if self.app.loop and self.ws_clients:
            asyncio.run_coroutine_threadsafe(self.broadcast(payload), self.app.loop)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        if not self.ws_clients: return
        raw = json.dumps(payload, ensure_ascii=False)
        await asyncio.gather(*(c.send(raw) for c in list(self.ws_clients)), return_exceptions=True)

    def get_full_state(self) -> dict[str, Any]:
        return {
            "brand": {"name": cfg.BRAND_NAME, "badge": cfg.BRAND_BADGE, "subtitle": cfg.BRAND_SUBTITLE},
            "telemetry": self.app.engine.get_snapshot(), "states": self.app.engine.list_states(),
            "voice": self.app.get_voice_status(), "data": db.get_dashboard_data(),
            "reports": load_ai_reports_payload(), "config": self.app.get_public_config(),
            "network": {"ip": get_lan_ip(), "http_port": self.http_port, "ws_port": self.ws_port},
        }

    def execute_command(self, body: dict[str, Any]) -> dict[str, Any]:
        act = str(body.get("action") or "").lower(); eng = self.app.engine
        if act == "simulate":
            res = eng.start_simulation(body.get("state", 1), body.get("duration", 60))
            if res.get("ok"): self.broadcast_threadsafe({"type": "toast", "message": f"Simulation: {res['display_name']}"})
            return res
        if act == "stop_simulation":
            res = eng.stop_simulation(); self.broadcast_threadsafe({"type": "toast", "message": "Returned to live glove sensors."}); return res
        if act == "calibrate": return eng.request_calibration()
        if act == "manual_eval": return eng.evaluate_manual_readings(body)
        if act == "manual_inject":
            res = eng.inject_manual_readings(body, body.get("duration", 60))
            self.broadcast_threadsafe({"type": "toast", "message": f"Injected live: {res['snapshot']['display_name']}"}); return res
        if act == "ask_voice":
            txt = str(body.get("text") or "").strip()
            if not txt: return {"ok": False, "error": "Empty message"}
            self.app.send_web_prompt(txt); return {"ok": True, "message": "Sent to MediMate Voice."}
        if act == "wake_voice": self.app.request_voice_wake(); return {"ok": True, "message": "Waking up MediMate Voice..."}
        if act == "sleep_voice": self.app.request_voice_sleep(); return {"ok": True, "message": "MediMate Voice entered wake-word standby."}
        if act == "toggle_mute": muted = self.app.toggle_mic_mute(); return {"ok": True, "mic_muted": muted, "message": "Mic Muted" if muted else "Mic Active"}
        if act == "send_telegram_report":
            try: p = self.app.tg_bot.send_excel_report(); return {"ok": True, "message": f"Excel report sent to Telegram ({p.name})"}
            except Exception as exc: return {"ok": False, "error": str(exc)}
        return {"ok": False, "error": f"Unknown action '{act}'"}

    def start_http(self) -> None:
        platform = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args): pass
            def _cors(self):
                self.send_header("Access-Control-Allow-Origin", "*"); self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS"); self.send_header("Access-Control-Allow-Headers", "Content-Type")
            def _send_json(self, obj: Any, code: int = 200):
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code); self._cors(); self.send_header("Content-Type", "application/json; charset=utf-8"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            def do_OPTIONS(self): self.send_response(204); self._cors(); self.end_headers()
            def do_GET(self):
                parsed = urlparse(self.path); path = parsed.path; qs = parse_qs(parsed.query)
                if path in ("/", "/index.html", "/medimate_index.html"):
                    idx = cfg.BASE_DIR / "medimate_index.html"
                    if not idx.exists(): idx = cfg.BASE_DIR / "index.html"
                    if idx.exists():
                        data = idx.read_bytes(); self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
                    else: self._send_json({"error": "medimate_index.html not found"}, 404)
                    return
                if path == "/api/state": self._send_json(platform.get_full_state()); return
                if path == "/api/audio/devices": self._send_json(_list_audio_pactl()); return
                if path == "/api/reports": self._send_json(load_ai_reports_payload()); return
                if path == "/api/medications": self._send_json(db.get_dashboard_data()); return
                if path == "/api/export/excel":
                    fname, data = build_excel_bytes(platform.app)
                    mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if fname.endswith(".xlsx") else "text/csv"
                    self.send_response(200); self._cors(); self.send_header("Content-Type", mime); self.send_header("Content-Disposition", f'attachment; filename="{fname}"'); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data); return
                if path.startswith("/reports/"):
                    fp = (cfg.REPORTS_DIR / Path(path.split("/reports/", 1)[1]).name).resolve()
                    if not fp.exists() or not fp.is_file() or fp.parent != cfg.REPORTS_DIR.resolve(): self._send_json({"error": "Report not found"}, 404); return
                    data = fp.read_bytes(); self.send_response(200); self._cors(); self.send_header("Content-Type", mimetypes.guess_type(fp.name)[0] or "application/octet-stream")
                    if qs.get("download") == ["1"]: self.send_header("Content-Disposition", f'attachment; filename="{fp.name}"')
                    self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data); return
                if path.startswith("/captures/"):
                    fp = (cfg.CAPTURES_DIR / Path(path.split("/captures/", 1)[1]).name).resolve()
                    if not fp.exists() or not fp.is_file() or fp.parent != cfg.CAPTURES_DIR.resolve(): self._send_json({"error": "Capture not found"}, 404); return
                    data = fp.read_bytes(); self.send_response(200); self._cors(); self.send_header("Content-Type", mimetypes.guess_type(fp.name)[0] or "image/jpeg"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data); return
                self._send_json({"error": "Not found"}, 404)

            def do_POST(self):
                parsed = urlparse(self.path); ln = int(self.headers.get("Content-Length", "0") or 0)
                try: body = json.loads((self.rfile.read(min(ln, 20 * 1024 * 1024)) if ln > 0 else b"{}").decode("utf-8"))
                except Exception as exc: self._send_json({"ok": False, "error": str(exc)}, 400); return
                if parsed.path == "/api/command": self._send_json(platform.execute_command(body)); return
                if parsed.path == "/api/config":
                    updated = platform.app.update_config(body); platform.broadcast_threadsafe({"type": "config_updated", "config": updated}); self._send_json({"ok": True, "config": updated}); return
                if parsed.path == "/api/audio/default":
                    self._send_json(_set_audio_pactl(str(body.get("sink") or ""), str(body.get("source") or ""))); return
                if parsed.path == "/api/telegram/test":
                    try:
                        platform.app.tg_bot.send_message("✅ اختبار تليجرام من CareBand / MediMate — الاتصال يعمل بنجاح!")
                        self._send_json({"ok": True, "message": "Test message sent to Telegram!"})
                    except Exception as exc:
                        self._send_json({"ok": False, "error": str(exc)}, 500)
                    return
                if parsed.path == "/api/medications":
                    op = str(body.get("op") or "add").lower()
                    try:
                        if op == "lookup": self._send_json({"ok": True, "profile": lookup_medication_profile(body.get("name", ""))}); return
                        if op == "add":
                            added = db.add_medication(name=body.get("name", ""), dosage=body.get("dosage", "1 dose"), times=body.get("times", ""), notes=body.get("notes", ""), doctor_name=body.get("doctor_name", ""), frequency_per_day=body.get("frequency_per_day"), benefits=body.get("benefits", ""), side_effects=body.get("side_effects", ""), approx_price=body.get("approx_price", ""), alternatives=body.get("alternatives", ""))
                            db.log_event("med_added", json.dumps(added, ensure_ascii=False))
                            if platform.app.tg_bot.enabled:
                                doc_s = f"\n👨‍⚕️ د. {added['doctor_name']}" if added.get("doctor_name") else ""
                                platform.app.tg_bot.send_message(f"💊 تم إضافة دواء عبر الموقع:\n{added['name']} ({added['dosage']}) — {added['frequency_per_day']}x: {', '.join(added['times'])}{doc_s}")
                            platform.app.broadcast_data_update(); self._send_json({"ok": True, "medication": added}); return
                        if op == "taken":
                            res = db.mark_taken(body.get("id") or body.get("med_name") or "", method="web")
                            if res:
                                if platform.app.lcd: platform.app.lcd.show(["DOSE CONFIRMED!", res["med_name"][:16]], priority_seconds=6.0)
                                db.log_event("med_taken", json.dumps(res, ensure_ascii=False))
                                if platform.app.tg_bot.enabled: platform.app.tg_bot.send_message(f"✅ تم تأكيد أخذ الدواء من الموقع:\n💊 {res['med_name']} — {res['logged_at'][11:16]}")
                                platform.app.broadcast_data_update(); self._send_json({"ok": True, "dose": res}); return
                            self._send_json({"ok": False, "error": "No matching or pending medication found."}); return
                        if op == "delete":
                            ok = db.remove_medication(body.get("id") or body.get("name") or ""); platform.app.broadcast_data_update(); self._send_json({"ok": ok}); return
                    except Exception as exc: self._send_json({"ok": False, "error": str(exc)}, 400); return
                if parsed.path == "/api/vision/pi-capture":
                    try: self._send_json({"ok": True, "scan": platform.app.run_pi_vision_scan()}); return
                    except Exception as exc: self._send_json({"ok": False, "error": str(exc)}, 500); return
                if parsed.path == "/api/vision/upload":
                    try:
                        b64 = str(body.get("data_base64") or "")
                        if "," in b64 and b64.startswith("data:"): b64 = b64.split(",", 1)[1]
                        self._send_json({"ok": True, "scan": platform.app.run_uploaded_vision_scan(base64.b64decode(b64), str(body.get("filename") or "mobile_med.jpg"), source=str(body.get("source") or "mobile_upload"))}); return
                    except Exception as exc: self._send_json({"ok": False, "error": str(exc)}, 500); return
                self._send_json({"error": "Not found"}, 404)

        self.httpd = ThreadingHTTPServer(("0.0.0.0", self.http_port), Handler)
        threading.Thread(target=self.httpd.serve_forever, name="MediMateHTTP", daemon=True).start()
        print(f"[WEB] MediMate Dashboard ready -> http://{get_lan_ip()}:{self.http_port}/", flush=True)

    async def _ws_handler(self, websocket) -> None:
        self.ws_clients.add(websocket)
        try:
            await websocket.send(json.dumps({"type": "init", "payload": self.get_full_state()}, ensure_ascii=False))
            async for raw in websocket:
                try: cmd = json.loads(raw)
                except Exception: continue
                await websocket.send(json.dumps({"type": "command_result", "result": self.execute_command(cmd)}, ensure_ascii=False))
        except Exception: pass
        finally: self.ws_clients.discard(websocket)

    async def run_ws_and_broadcaster(self, stop_event: asyncio.Event) -> None:
        async def broadcaster():
            tick = 0
            while not stop_event.is_set():
                await asyncio.sleep(0.5); tick += 1
                snap = self.app.engine.get_snapshot()
                if not snap: continue
                self.telemetry_ring.append(snap)
                if tick % 10 == 0:
                    try: db.log_telemetry(snap, source="MANUAL" if snap.get("manual_active") else ("SIMULATION" if snap.get("simulation_active") else "LIVE"))
                    except Exception: pass
                if self.ws_clients:
                    await self.broadcast({"type": "telemetry", "data": snap, "voice": self.app.get_voice_status()})

        bc_task = asyncio.create_task(broadcaster())
        try:
            if websockets is not None:
                print(f"[WS] Live WebSocket listening on ws://0.0.0.0:{self.ws_port}", flush=True)
                async with websockets.serve(self._ws_handler, "0.0.0.0", self.ws_port, ping_interval=20, ping_timeout=20):
                    await stop_event.wait()
            else: await stop_event.wait()
        finally:
            bc_task.cancel(); await asyncio.gather(bc_task, return_exceptions=True)

    def stop_http(self) -> None:
        if self.httpd is not None:
            try: self.httpd.shutdown(); self.httpd.server_close()
            except Exception: pass
