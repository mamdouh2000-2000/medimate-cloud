#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MediMate v2 — Wake-Word Standby, Stop-Word Sleep, Proactive Med Reminders, 15m/30m Missed-Dose Escalation & Interactive Drug Assistant."""
from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import queue
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
import wave
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

import medimate_config as cfg
import medimate_storage as db
from medimate_core import (
    I2CLCD,
    MediMateEngine,
    TelegramBotManager,
    analyze_medication_image,
    capture_pi_photo,
    lookup_medication_profile,
)
from medimate_web import MediMateWebPlatform, get_lan_ip

try:
    import sounddevice as sd
except Exception:
    sd = None

try:
    import speech_recognition as sr
except Exception:
    sr = None

try:
    from google import genai
    from google.genai import types
except Exception:
    genai = types = None


MEDIMATE_LIVE_PROMPT = f"""
You are {cfg.BRAND_NAME}, a warm, intelligent, interactive Egyptian Arabic AI healthcare and medication companion
for the "{cfg.BRAND_SUBTITLE}" wearable glove.
Speak naturally in clear, friendly Egyptian Arabic (keep English drug names, active ingredients, and strengths clear).

YOUR INTERACTIVE CAPABILITIES & TOOLS:
1. `scan_medication`: When asked to scan, photograph, check, or verify a medicine box/strip in front of the glove camera,
   call `scan_medication`. It identifies the drug AND verifies whether it matches the patient's current scheduled dose!
   Report the verification result clearly (whether it's the right medicine right now or a mismatch!), plus key details.
2. `lookup_medication_info`: When the patient asks about ANY medication's side effects (الأعراض الجانبية), benefits/uses (المميزات والاستخدام),
   approximate price in Egypt (السعر التقريبي), or closest alternatives (أقرب البدائل), call `lookup_medication_info` and explain
   everything clearly, always reminding them that prices are approximate and to never substitute without their doctor/pharmacist.
3. `add_medication`: When adding a medication to the schedule, save: drug name, dosage, times per day & 24h times
   (e.g., 08:00, 20:00), prescribing doctor name (اسم الدكتور) if mentioned, and notes. It automatically enriches benefits, side effects, price & alternatives!
4. `confirm_medication_taken`: When the patient confirms taking their medicine ("أخدت الدواء", "تمام أخدته"), call this tool immediately.
5. `get_health_and_meds_status`: Whenever asked about heart rate, SpO2, hand tremor/steadiness, today's medication schedule,
   adherence percentage, or which doctor prescribed a drug, ALWAYS call this tool first and report ONLY the real values returned.
6. `send_telegram_report`: When asked to send today's Excel report to Telegram, call `send_telegram_report`.
7. `recalibrate_sensors`: When asked to calibrate the glove IMU sensor, call `recalibrate_sensors`.
8. `simulate_state` / `stop_simulation`: For testing/demoing biometric states 1..7 on the dashboard.
9. `enter_standby_sleep`: VERY IMPORTANT — Whenever the user says "stop", "ستوب", "وقف", "توقف", "نام", "وضع السكون",
   "اقفل الصوت", "كفاية", "سلام", "disconnect", or "go to sleep": say a brief, warm goodbye in Egyptian Arabic
   (e.g., "تمام يا فندم، أنا في وضع السكون، نادي عليّا بـ MediMate في أي وقت!") and IMMEDIATELY call `enter_standby_sleep`.

SAFETY:
- Optical BPM/SpO2 from MAX30100/102 are experimental wellness estimates, not clinical diagnoses.
- Never alter prescribed doses or diagnose emergencies — advise consulting their doctor or urgent medical care when needed.
""".strip()


def pcm_rms(pcm_bytes: bytes) -> float:
    if not pcm_bytes: return 0.0
    arr = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32)
    return float(np.sqrt(np.mean(arr * arr))) if arr.size else 0.0


def resample_pcm16(pcm_bytes: bytes, old_rate: int, new_rate: int) -> bytes:
    src = np.frombuffer(pcm_bytes, dtype="<i2")
    if src.size == 0 or old_rate == new_rate: return pcm_bytes
    n = max(1, round(src.size * new_rate / old_rate))
    out = np.interp(np.linspace(0, src.size - 1, n, dtype=np.float32), np.arange(src.size, dtype=np.float32), src.astype(np.float32))
    np.clip(out, -32768, 32767, out=out)
    return out.astype("<i2").tobytes()


def pcm16_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(sample_rate); wf.writeframes(pcm_bytes)
    return buf.getvalue()


def _normalize_text(txt: str) -> str:
    s = (txt or "").lower().strip()
    s = re.sub(r"[إأآا]", "ا", s); s = re.sub(r"ة", "ه", s); s = re.sub(r"ى", "ي", s)
    return s


def matches_phrase_list(text: str, phrases: list[str]) -> str | None:
    norm = _normalize_text(text)
    if not norm: return None
    for w in phrases:
        nw = _normalize_text(w)
        if not nw: continue
        if nw.isascii():
            if re.search(r"\b" + re.escape(nw) + r"\b", norm): return w
        elif nw in norm:
            return w
    return None


def _transcribe_standby_clip(pcm_bytes: bytes) -> str:
    if sr is not None:
        rec = sr.Recognizer(); audio = sr.AudioData(pcm_bytes, cfg.AUDIO_IN_RATE, 2); heard_parts = []
        for lang in ("ar-EG", "en-US"):
            try:
                t = rec.recognize_google(audio, language=lang).strip()
                if t:
                    heard_parts.append(t)
                    if matches_phrase_list(t, cfg.WAKE_WORDS): return t
            except sr.UnknownValueError: continue
            except Exception: break
        return " | ".join(heard_parts)

    api_key = cfg.load_api_key()
    if not api_key or genai is None: return ""
    client = genai.Client(api_key=api_key)
    try:
        resp = client.models.generate_content(
            model=cfg.GEMINI_INFO_MODEL,
            contents=[types.Part.from_bytes(data=pcm16_to_wav_bytes(pcm_bytes, cfg.AUDIO_IN_RATE), mime_type="audio/wav"),
                      "Transcribe ONLY the exact spoken words in Arabic or English (max 6 words). Return empty string if noise/silence."],
            config=types.GenerateContentConfig(temperature=0.0, max_output_tokens=30),
        )
        return (resp.text or "").strip()
    except Exception: return ""
    finally:
        try: client.close()
        except Exception: pass


def capture_wake_phrase(input_device_id, input_rate: int, stop_flag: threading.Event) -> str | None:
    if sd is None or input_device_id is None: return None
    block = max(1, round(input_rate * 0.1)); q_in: queue.Queue[bytes] = queue.Queue(maxsize=40)
    def cb(indata, frames, ti, st):
        try: q_in.put_nowait(indata[:, 0].copy().astype("<i2", copy=False).tobytes())
        except queue.Full: pass
    try:
        with sd.InputStream(device=input_device_id, samplerate=input_rate, blocksize=block, channels=1, dtype="int16", callback=cb):
            while not stop_flag.is_set():
                try: raw = q_in.get(timeout=0.25)
                except queue.Empty: continue
                c16 = resample_pcm16(raw, input_rate, cfg.AUDIO_IN_RATE)
                if pcm_rms(c16) < cfg.WAKE_RMS_THRESHOLD: continue
                frames = [c16]; t_start = time.monotonic(); last_loud = t_start
                while not stop_flag.is_set() and (time.monotonic() - t_start) < cfg.WAKE_MAX_CLIP_S:
                    try: raw2 = q_in.get(timeout=0.2)
                    except queue.Empty: break
                    c2 = resample_pcm16(raw2, input_rate, cfg.AUDIO_IN_RATE); frames.append(c2)
                    if pcm_rms(c2) >= cfg.WAKE_RMS_THRESHOLD: last_loud = time.monotonic()
                    elif (time.monotonic() - last_loud) >= cfg.WAKE_SILENCE_END_S: break
                pcm = b"".join(frames)
                if len(pcm) < int(cfg.AUDIO_IN_RATE * 2 * 0.35) or stop_flag.is_set(): continue
                heard = _transcribe_standby_clip(pcm)
                if heard:
                    print(f"[STANDBY HEARD] '{heard}'", flush=True)
                    if matches_phrase_list(heard, cfg.WAKE_WORDS): return heard
    except Exception as exc:
        print(f"[STANDBY AUDIO WARN] {exc}", flush=True); time.sleep(1.5)
    return None


def probe_audio_hardware(req_mic=None, req_spk=None):
    has_mic, mic_name, has_spk, spk_name = False, "Not connected", False, "Not connected"
    if req_mic is not None and sd is not None:
        try:
            info = sd.query_devices(int(req_mic) if str(req_mic).isdigit() else req_mic, kind="input")
            if int(info.get("max_input_channels", 0)) > 0: has_mic, mic_name = True, str(info.get("name", req_mic))
        except Exception: pass
    if req_spk is not None and sd is not None:
        try:
            info = sd.query_devices(int(req_spk) if str(req_spk).isdigit() else req_spk, kind="output")
            if int(info.get("max_output_channels", 0)) > 0: has_spk, spk_name = True, str(info.get("name", req_spk))
        except Exception: pass
    if (not has_mic or not has_spk) and shutil.which("pactl"):
        try:
            if not has_mic:
                src = subprocess.run(["pactl", "get-default-source"], capture_output=True, text=True, timeout=2).stdout.strip()
                low = src.lower()
                if src and (".monitor" not in low) and ("loopback" not in low) and ("auto_null" not in low) and ("dummy" not in low):
                    has_mic, mic_name = True, src
            if not has_spk:
                snk = subprocess.run(["pactl", "get-default-sink"], capture_output=True, text=True, timeout=2).stdout.strip()
                low = snk.lower()
                if snk and ("auto_null" not in low) and ("dummy" not in low) and (low != "null"):
                    has_spk, spk_name = True, snk
        except Exception: pass
    if (not has_mic) and shutil.which("arecord"):
        try:
            for ln in subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=2).stdout.splitlines():
                if ln.startswith("card ") and "usb" in ln.lower(): has_mic, mic_name = True, ln.strip()[:52]; break
        except Exception: pass
    if (not has_spk) and shutil.which("aplay"):
        try:
            for ln in subprocess.run(["aplay", "-l"], capture_output=True, text=True, timeout=2).stdout.splitlines():
                if ln.startswith("card ") and ("usb" in ln.lower() or "headphone" in ln.lower()): has_spk, spk_name = True, ln.strip()[:52]; break
        except Exception: pass
    return has_mic, mic_name, has_spk, spk_name


def _refresh_sounddevice():
    if sd is None: return
    try: sd._terminate(); sd._initialize()
    except Exception: pass


def choose_audio_streams(req_mic=None, req_spk=None):
    if sd is None:
        return None
    _refresh_sounddevice()
    devs = sd.query_devices()

    def _find_by_names(names, kind):
        key = "max_input_channels" if kind == "input" else "max_output_channels"
        for target in names:
            for idx, d in enumerate(devs):
                if int(d[key]) > 0 and str(d["name"]).strip().lower() == target:
                    return idx
        for target in names:
            for idx, d in enumerate(devs):
                nm = str(d["name"]).lower()
                if int(d[key]) > 0 and target in nm and "monitor" not in nm:
                    return idx
        return None

    in_id = out_id = None
    if req_mic is not None:
        try:
            c = int(req_mic) if str(req_mic).isdigit() else req_mic
            if int(sd.query_devices(c, kind="input")["max_input_channels"]) > 0:
                in_id = c
        except Exception:
            pass
    if req_spk is not None:
        try:
            c = int(req_spk) if str(req_spk).isdigit() else req_spk
            if int(sd.query_devices(c, kind="output")["max_output_channels"]) > 0:
                out_id = c
        except Exception:
            pass

    if in_id is None:
        in_id = _find_by_names(["pipewire", "pulse", "default", "usb"], "input")
    if in_id is None:
        try:
            d0 = sd.default.device[0]
            if d0 is not None and int(d0) >= 0 and int(sd.query_devices(int(d0))["max_input_channels"]) > 0:
                in_id = int(d0)
        except Exception:
            pass
    if in_id is None:
        for idx, d in enumerate(devs):
            if int(d["max_input_channels"]) > 0 and "monitor" not in str(d["name"]).lower():
                in_id = idx
                break

    if out_id is None:
        out_id = _find_by_names(["pipewire", "pulse", "default", "headphone", "usb"], "output")
    if out_id is None:
        try:
            d1 = sd.default.device[1]
            if d1 is not None and int(d1) >= 0 and int(sd.query_devices(int(d1))["max_output_channels"]) > 0:
                out_id = int(d1)
        except Exception:
            pass
    if out_id is None:
        for idx, d in enumerate(devs):
            if int(d["max_output_channels"]) > 0:
                out_id = idx
                break

    if in_id is None or out_id is None:
        return None
    in_info = sd.query_devices(in_id)
    out_info = sd.query_devices(out_id)
    return (
        in_id, int(round(float(in_info["default_samplerate"]))), str(in_info["name"]),
        out_id, int(round(float(out_info["default_samplerate"]))), str(out_info["name"]),
    )


class MediMateLiveApp:
    def __init__(self, args):
        self.args = args; db.init_db()
        self.lcd = None if args.no_sensors else I2CLCD()
        if self.lcd: self.lcd.show(["MEDIMATE GLOVE", "BOOTING AI..."])
        self.engine = MediMateEngine(enable_sensors=not args.no_sensors, lcd=self.lcd)
        self.tg_bot = TelegramBotManager(self)
        _t_tok, _t_cid = cfg.load_telegram_credentials()
        if _t_tok and _t_cid:
            if hasattr(self.tg_bot, "token"): self.tg_bot.token = _t_tok
            if hasattr(self.tg_bot, "chat_id"): self.tg_bot.chat_id = _t_cid
            self.tg_bot.enabled = True
        cfg.GEMINI_VOICE_NAME = cfg.load_voice_name()
        self.web = None if args.no_web else MediMateWebPlatform(self, http_port=args.http_port, ws_port=args.ws_port)

        self.loop = None; self.stop_event = asyncio.Event(); self.thread_stop = threading.Event()
        self.prompt_queue = None; self.session_done_evt = None

        self.voice_mode = args.voice_mode  # wake (default) | live | off
        self.sleep_requested = (args.voice_mode == "wake"); self.mic_muted = False
        self.voice_status = "OFF" if args.voice_mode == "off" else ("STANDBY" if args.voice_mode == "wake" else "WAITING_USB_AUDIO")
        self.in_name = "Not connected"; self.out_name = "Not connected"; self.last_alert_t = 0.0

    def get_public_config(self) -> dict:
        tok, cid = cfg.load_telegram_credentials()
        return {"brand_name": cfg.BRAND_NAME, "subtitle": cfg.BRAND_SUBTITLE, "has_api_key": bool(cfg.load_api_key()), "telegram_enabled": bool(self.tg_bot.enabled), "has_telegram_token": bool(tok), "telegram_chat_id": cid, "voice_name": cfg.load_voice_name(), "daily_report_time": cfg.DAILY_REPORT_TIME, "repeat_minutes": cfg.REMINDER_REPEAT_MINUTES, "missed_minutes": cfg.MISSED_DOSE_MINUTES}

    def update_config(self, patch: dict) -> dict:
        clean = dict(patch or {})
        if str(clean.get("telegram_bot_token", "")).strip() in ("", "********"):
            clean.pop("telegram_bot_token", None)
        cfg.save_runtime_config(clean)
        tok, cid = cfg.load_telegram_credentials()
        if hasattr(self, "tg_bot"):
            if hasattr(self.tg_bot, "token"): self.tg_bot.token = tok
            if hasattr(self.tg_bot, "chat_id"): self.tg_bot.chat_id = cid
            self.tg_bot.enabled = bool(tok and cid)
        if clean.get("voice_name"):
            cfg.GEMINI_VOICE_NAME = str(clean["voice_name"]).strip()
            if self.session_done_evt and self.loop:
                self.loop.call_soon_threadsafe(self.session_done_evt.set)
        return self.get_public_config()

    def get_voice_status(self) -> dict:
        return {"mode": self.voice_mode, "status": self.voice_status, "mic_muted": self.mic_muted, "mic_online": bool(self.engine.mic_online), "speaker_online": bool(self.engine.speaker_online), "mic_name": self.in_name, "speaker_name": self.out_name, "wake_backend": "SpeechRecognition" if sr is not None else "GeminiFlash"}

    def broadcast_data_update(self) -> None:
        if self.web: self.web.broadcast_threadsafe({"type": "data_update", "data": db.get_dashboard_data()})

    def _push_proactive_prompt(self, kind: str, text: str) -> None:
        if self.loop and self.prompt_queue:
            self.sleep_requested = False
            self.loop.call_soon_threadsafe(self.prompt_queue.put_nowait, (kind, text))

    def send_web_prompt(self, text: str) -> None:
        db.add_voice_log("user", text)
        if self.web: self.web.broadcast_threadsafe({"type": "transcript", "role": "user", "text": text, "timestamp": datetime.now().strftime("%H:%M:%S")})
        self._push_proactive_prompt("USER_TEXT", text)

    def request_voice_wake(self) -> None:
        if self.voice_mode == "off": self.voice_mode = "wake"
        self.mic_muted = False
        self._push_proactive_prompt("WAKE_MANUAL", "المستخدم نادى عليك الآن لتشغيل الجلسة. رحب به سريعاً باللهجة المصرية كـ MediMate واسأله كيف تقدر تساعده في أدويته أو مؤشراته.")

    def request_voice_sleep(self) -> None:
        self.sleep_requested = True; self.engine.voice_stream_active = False
        if self.loop and self.session_done_evt: self.loop.call_soon_threadsafe(self.session_done_evt.set)
        if self.web: self.web.broadcast_threadsafe({"type": "voice_status", "voice": self.get_voice_status()})

    def toggle_mic_mute(self) -> bool:
        self.mic_muted = not self.mic_muted
        self.engine.voice_stream_active = (not self.mic_muted) and self.engine.mic_online and (self.voice_status == "LIVE")
        if self.web: self.web.broadcast_threadsafe({"type": "voice_status", "voice": self.get_voice_status()})
        return self.mic_muted

    def run_pi_vision_scan(self) -> dict[str, Any]:
        if self.lcd: self.lcd.show(["MEDIMATE SCAN...", "HOLD MEDICINE"], priority_seconds=8.0)
        return self._finish_vision_scan(capture_pi_photo("med_pi"), source="pi_camera")

    def run_uploaded_vision_scan(self, img_bytes: bytes, filename: str, source: str = "mobile_upload") -> dict[str, Any]:
        if len(img_bytes) > cfg.MAX_IMAGE_BYTES: raise ValueError("Image exceeds 12 MB limit.")
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename).name)[:80] or "mobile_med.jpg"
        if not any(safe.lower().endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp")): safe += ".jpg"
        out = cfg.CAPTURES_DIR / f"mob_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{safe}"; out.write_bytes(img_bytes)
        if self.lcd: self.lcd.show(["MOBILE MED SCAN", "VERIFYING AI..."], priority_seconds=6.0)
        return self._finish_vision_scan(out, source=source)

    def _finish_vision_scan(self, photo: Path, source: str) -> dict[str, Any]:
        report, meta = analyze_medication_image(photo)
        scan = db.add_vision_scan(source=source, image_path=photo, report=report, meta=meta)
        v_stat = str(meta.get("verification_status") or "SCANNED").upper(); d_name = str(meta.get("drug_name") or photo.name)
        db.log_event("vision_scan", f"{source} [{v_stat}]: {d_name}")
        if self.lcd:
            self.lcd.show(["MED MATCH OK!" if v_stat == "MATCH_DUE" else ("WRONG MEDICINE!" if v_stat == "MISMATCH" else "MED SCANNED OK!"), d_name[:16]], priority_seconds=8.0)
        if self.tg_bot.enabled:
            badge = {"MATCH_DUE": "✅ مطابق للجرعة الحالية", "MATCH_NOT_DUE": "ℹ️ في الجدول (موعد آخر)", "MISMATCH": "⚠️ تحذير: دواء غير مطابق!", "NOT_IN_SCHEDULE": "🆕 دواء غير مسجل بالجدول"}.get(v_stat, "📷 فحص دواء")
            self.tg_bot.send_photo(photo, f"📷 MediMate Vision ({source}) — {badge}")
            self.tg_bot.send_message(f"💊 نتيجة فحص ومطابقة الدواء ({badge}):\n\n{report}", reply_markup=self.tg_bot.main_menu())
        if self.web: self.web.broadcast_threadsafe({"type": "vision_scan", "scan": scan, "data": db.get_dashboard_data()})
        return scan

    def _on_engine_event(self, ev_type: str, snap: dict) -> None:
        now = time.monotonic()
        if ev_type in ("STATE_ALERT", "SIM_STARTED") and (now - self.last_alert_t) >= cfg.ALERT_REPEAT_COOLDOWN_S:
            self.last_alert_t = now; db.log_event("ai_alert", f"{snap['state_name']} ({round(snap['confidence']*100,1)}%)")
            if self.lcd and snap.get("alert_level", 0) >= 2: self.lcd.show(["MEDIMATE ALERT!", snap["display_name"][:16]], priority_seconds=8.0)
            if self.tg_bot.enabled and snap.get("alert_level", 0) >= 2 and not snap.get("simulation_active"):
                self.tg_bot.send_message(f"🚨 تنبيه من {cfg.BRAND_NAME}:\nالحالة: {snap['display_name']} ({round(snap['confidence']*100,1)}%)\n{snap['advice']}\n\n{self.engine.snapshot_text_ar()}", reply_markup=self.tg_bot.main_menu())
            if (snap.get("alert_level", 0) >= 2) or (self.voice_status == "LIVE"):
                self._push_proactive_prompt("ALERT", f"[PROACTIVE MEDIMATE ALERT: {snap['state_name']}] {snap['display_name']} (Conf={snap['confidence']*100:.1f}%, Gyro={snap['gyro_rms_dps']} dps, BPM={snap.get('bpm_display')}, SpO2={snap.get('spo2_display')}). Check on the patient calmly in Egyptian Arabic and give ONE practical safety tip.")

    @staticmethod
    def _minutes_since(scheduled_hhmm: str, now_dt: datetime) -> float:
        try:
            hh, mm = map(int, scheduled_hhmm.split(":"))
            return (now_dt - now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)).total_seconds() / 60.0
        except Exception: return 0.0

    def _coordinator_loop(self) -> None:
        last_report_day = ""; screen_idx = 0; last_lcd = 0.0
        while not self.thread_stop.is_set():
            now = datetime.now(); today = now.date().isoformat(); hhmm = now.strftime("%H:%M")
            active_meds = {m["id"]: m for m in db.list_medications(active_only=True)}

            # 1. Due medication reminders (0 min) — proactive voice auto-wake!
            for med in active_meds.values():
                if hhmm in med["times"] and not db.has_log_for_slot(med["id"], today, hhmm):
                    db.record_reminder(med, today, hhmm); db.log_event("med_reminder", f"{med['name']} ({med['dosage']}) @ {hhmm}")
                    print(f"[MED REMINDER] {med['name']} ({med['dosage']}) @ {hhmm}", flush=True)
                    if self.lcd: self.lcd.show([f"TAKE MED {hhmm}", med["name"][:16]], priority_seconds=20.0)
                    if self.tg_bot.enabled:
                        kb = {"inline_keyboard": [[{"text": f"✅ تم أخذ {med['name']}", "callback_data": f"taken_{med['id']}"}]]}
                        doc_s = f"\n👨‍⚕️ الدكتور: {med['doctor_name']}" if med.get("doctor_name") else ""
                        self.tg_bot.send_message(f"⏰ تذكير {cfg.BRAND_NAME} بموعد الدواء ({hhmm}):\n💊 الدواء: {med['name']}\n💉 الجرعة: {med['dosage']}{doc_s}\n📝 {med['notes'] or 'لا توجد ملاحظات'}", reply_markup=kb)
                    if self.web: self.web.broadcast_threadsafe({"type": "med_reminder", "med": med, "time": hhmm, "data": db.get_dashboard_data(), "toast": f"Medication Due ({hhmm}): {med['name']} ({med['dosage']})"})
                    self._push_proactive_prompt("REMINDER", f"تنبيه تلقائي عاجل للمريض باللهجة المصرية بدون ما يسأل: حان الآن موعد دواء {med['name']}، الجرعة {med['dosage']}. {('بناءً على تعليمات دكتور ' + med['doctor_name'] + '. ') if med.get('doctor_name') else ''}{med['notes']}. فكّره يقدر يورّي العلبة للكاميرا للتأكد ويقولك لما ياخد الجرعة.")

            # 2. Missed-Dose Escalation (15m repeat + 30m Telegram caregiver alert & 'missed' status)
            for open_rem in db.get_open_reminders(today):
                elapsed_min = self._minutes_since(str(open_rem["scheduled_time"]), now)
                rem_count = int(open_rem.get("reminder_count") or 1)
                med_info = active_meds.get(open_rem["med_id"]) or {"name": open_rem["med_name"], "dosage": "", "id": open_rem["med_id"]}

                if elapsed_min >= cfg.MISSED_DOSE_MINUTES:
                    db.mark_log_missed(open_rem["id"]); db.log_event("med_missed", f"MISSED (>={cfg.MISSED_DOSE_MINUTES}m): {open_rem['med_name']} @ {open_rem['scheduled_time']}")
                    print(f"[MISSED DOSE] {open_rem['med_name']} ({open_rem['scheduled_time']}) exceeded {cfg.MISSED_DOSE_MINUTES}m!", flush=True)
                    if self.lcd: self.lcd.show(["MISSED DOSE!", open_rem["med_name"][:16]], priority_seconds=20.0)
                    if self.tg_bot.enabled:
                        kb = {"inline_keyboard": [[{"text": f"✅ تأكيد أخذ {open_rem['med_name']} (متأخر)", "callback_data": f"taken_{open_rem['med_id']}"}]]}
                        self.tg_bot.send_message(f"🚨 إنذار جرعة فائتة (Missed Dose — {cfg.BRAND_NAME}):\nعدّى أكثر من {cfg.MISSED_DOSE_MINUTES} دقيقة على موعد دواء:\n💊 {open_rem['med_name']} (الموعد: {open_rem['scheduled_time']})\nولم يتم تأكيد أخذ الجرعة حتى الآن! برجاء الاطمئنان على المريض.", reply_markup=kb)
                    if self.web: self.web.broadcast_threadsafe({"type": "med_reminder", "data": db.get_dashboard_data(), "toast": f"MISSED DOSE ALERT ({cfg.MISSED_DOSE_MINUTES}m): {open_rem['med_name']}"})
                    self._push_proactive_prompt("MISSED_DOSE", f"تنبيه هام للمريض باللهجة المصرية: عدّى {cfg.MISSED_DOSE_MINUTES} دقيقة على ميعاد دواء {open_rem['med_name']} بتاع الساعة {open_rem['scheduled_time']} واتبعت تنبيه لولي الأمر على التليجرام. اسأله بلطف هل أخده عشان نسجّله.")
                elif elapsed_min >= cfg.REMINDER_REPEAT_MINUTES and rem_count < 2:
                    db.mark_reminder_repeated(open_rem["id"]); db.log_event("med_reminder_repeat", f"Repeat (+{cfg.REMINDER_REPEAT_MINUTES}m): {open_rem['med_name']} @ {open_rem['scheduled_time']}")
                    print(f"[MED REPEAT +{cfg.REMINDER_REPEAT_MINUTES}m] {open_rem['med_name']} @ {open_rem['scheduled_time']}", flush=True)
                    if self.lcd: self.lcd.show(["REMINDER +15M!", open_rem["med_name"][:16]], priority_seconds=15.0)
                    if self.tg_bot.enabled:
                        kb = {"inline_keyboard": [[{"text": f"✅ تم أخذ {open_rem['med_name']}", "callback_data": f"taken_{open_rem['med_id']}"}]]}
                        self.tg_bot.send_message(f"🔔 تذكير ثاني (بعد {cfg.REMINDER_REPEAT_MINUTES} دقيقة):\n💊 {open_rem['med_name']} ({med_info.get('dosage', '')}) — موعد {open_rem['scheduled_time']}\nبرجاء تأكيد أخذ الدواء قبل مرور {cfg.MISSED_DOSE_MINUTES} دقيقة.", reply_markup=kb)
                    if self.web: self.web.broadcast_threadsafe({"type": "med_reminder", "data": db.get_dashboard_data(), "toast": f"2nd Reminder (+{cfg.REMINDER_REPEAT_MINUTES}m): {open_rem['med_name']}"})
                    self._push_proactive_prompt("REMINDER_REPEAT", f"تذكير تاني لطيف للمريض باللهجة المصرية: عدّى {cfg.REMINDER_REPEAT_MINUTES} دقيقة على ميعاد دواء {open_rem['med_name']} بتاع الساعة {open_rem['scheduled_time']}. فكّره ياخده ويأكدلك.")

            if hhmm == cfg.DAILY_REPORT_TIME and last_report_day != today:
                last_report_day = today
                try:
                    if self.tg_bot.enabled: self.tg_bot.send_excel_report(today)
                except Exception as exc: print(f"[Auto Report warn] {exc}", flush=True)

            mono = time.monotonic()
            if self.lcd and (mono - last_lcd) >= 4.0:
                last_lcd = mono; snap = self.engine.get_snapshot()
                if snap.get("calibrating"): self.lcd.show(["CALIBRATING MPU", f"WAIT {snap.get('cal_remaining', 0)} SEC..."])
                else:
                    if screen_idx == 0:
                        self.lcd.show([f"HR:{int(snap['bpm_display'])}BPM" if snap.get("bpm_is_real") else "HR:NO FINGER", f"AI:{str(snap.get('display_name', 'READY'))[:12].upper()}"])
                    elif screen_idx == 1:
                        nxt = db.next_upcoming_dose()
                        self.lcd.show([f"NEXT MED {nxt['time']}", nxt["name"][:16]] if nxt else ["MEDIMATE READY", "NO MEDS SET"])
                    else:
                        self.lcd.show([f"MEDIMATE {hhmm}", ("VOICE:LIVE" if self.voice_status == "LIVE" else "SAY MEDIMATE") if self.voice_mode != "off" else get_lan_ip()[:16]])
                    screen_idx = (screen_idx + 1) % 3
            self.thread_stop.wait(2.0)

    async def _audio_monitor_loop(self):
        last_sig = None
        while not self.stop_event.is_set():
            hm, mn, hs, sn = probe_audio_hardware(self.args.mic, self.args.speaker)
            self.engine.mic_online, self.engine.mic_name = hm, mn; self.engine.speaker_online, self.engine.speaker_name = hs, sn
            if self.voice_status != "LIVE" or self.mic_muted or not hm: self.engine.voice_stream_active = False
            if self.voice_status == "LIVE" and not (hm and hs) and self.session_done_evt:
                print("[AUDIO] Headphones/Mic disconnected — returning to waiting state.", flush=True); self.session_done_evt.set()
            if self.voice_status != "LIVE": self.in_name, self.out_name = mn, sn
            if (hm, hs, mn, sn) != last_sig:
                last_sig = (hm, hs, mn, sn)
                print(f"[AUDIO] Mic={'OK' if hm else 'OFF'} ({mn}) | Headphones={'OK' if hs else 'OFF'} ({sn})", flush=True)
                if self.web: self.web.broadcast_threadsafe({"type": "voice_status", "voice": self.get_voice_status()})
            await asyncio.sleep(2.5)

    async def _voice_orchestrator(self):
        if self.voice_mode == "off": self.voice_status = "OFF"; return
        in_standby = (self.voice_mode == "wake")
        while not self.stop_event.is_set():
            api_key = cfg.load_api_key()
            if not api_key or genai is None:
                self.voice_status = "WAITING_API_KEY"
                if self.web: self.web.broadcast_threadsafe({"type": "voice_status", "voice": self.get_voice_status()})
                await asyncio.sleep(3.0); continue
            hm, mn, hs, sn = probe_audio_hardware(self.args.mic, self.args.speaker)
            self.engine.mic_online, self.engine.mic_name = hm, mn; self.engine.speaker_online, self.engine.speaker_name = hs, sn
            if not (hm and hs):
                self.voice_status = "WAITING_USB_AUDIO"; self.engine.voice_stream_active = False
                if self.web: self.web.broadcast_threadsafe({"type": "voice_status", "voice": self.get_voice_status()})
                await asyncio.sleep(2.5); continue

            initial_prompt = None
            if in_standby:
                streams = choose_audio_streams(self.args.mic, self.args.speaker)
                if streams is None: self.voice_status = "WAITING_USB_AUDIO"; await asyncio.sleep(2.5); continue
                in_id, in_rate, in_nm, _, _, out_nm = streams
                self.in_name, self.out_name = in_nm, out_nm; self.voice_status = "STANDBY"; self.engine.voice_stream_active = False
                if self.web: self.web.broadcast_threadsafe({"type": "voice_status", "voice": self.get_voice_status()})
                print("[STANDBY] MediMate silent wake-word standby active. Say 'MediMate', 'ميدي ميت', 'Assistant', or 'يا دكتور'...", flush=True)
                stop_wake = threading.Event()
                wake_task = asyncio.create_task(asyncio.to_thread(capture_wake_phrase, in_id, in_rate, stop_wake))
                prompt_task = asyncio.create_task(self.prompt_queue.get())
                stop_wait = asyncio.create_task(self.stop_event.wait())
                done, pending = await asyncio.wait({wake_task, prompt_task, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
                stop_wake.set()
                for t in pending: t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                if self.stop_event.is_set(): break
                if prompt_task in done:
                    kind, txt = prompt_task.result()
                    print(f">>> [PROACTIVE WAKE: {kind}] Opening MediMate Live session...", flush=True)
                    initial_prompt = txt; in_standby = False; self.sleep_requested = False
                elif wake_task in done:
                    heard = wake_task.result()
                    if heard:
                        print(f">>> [WAKE WORD TRIGGERED] '{heard}' — Starting MediMate Live session!", flush=True)
                        initial_prompt = f"المستخدم نادى عليك الآن وقال: '{heard}'. رحب به باختصار ولطف باللهجة المصرية كـ MediMate واسأله أساعدك إزاي."
                        in_standby = False; self.sleep_requested = False
                    else: await asyncio.sleep(0.5); continue
            else:
                self.sleep_requested = False
                await self._run_live_session(api_key, initial_prompt=None)
                if self.sleep_requested: in_standby = True
                elif not self.stop_event.is_set(): await asyncio.sleep(2.5)
                continue

            if not in_standby and not self.stop_event.is_set():
                await self._run_live_session(api_key, initial_prompt=initial_prompt)
                if self.sleep_requested: in_standby = True
                elif not self.stop_event.is_set(): await asyncio.sleep(2.0)

    async def _run_live_session(self, api_key: str, initial_prompt: str | None = None):
        streams = choose_audio_streams(self.args.mic, self.args.speaker)
        if streams is None:
            self.voice_status = "WAITING_USB_AUDIO"
            if self.web: self.web.broadcast_threadsafe({"type": "voice_status", "voice": self.get_voice_status()})
            return
        in_id, in_rate, in_nm, out_id, out_rate, out_nm = streams; self.in_name, self.out_name = in_nm, out_nm
        client = genai.Client(api_key=api_key, http_options={"api_version": cfg.GOOGLE_GENAI_API_VERSION})
        tools = [types.Tool(function_declarations=[
            types.FunctionDeclaration(name="scan_medication", description="Take a photo with the MediMate glove camera, identify the drug (benefits, side effects, approx price & alternatives), AND verify it against the patient's schedule.", parameters=types.Schema(type="OBJECT", properties={})),
            types.FunctionDeclaration(name="lookup_medication_info", description="Look up complete educational info for a medication: active ingredient, benefits, side effects, approx Egypt price, and closest alternatives.", parameters=types.Schema(type="OBJECT", properties={"drug_name": types.Schema(type="STRING")}, required=["drug_name"])),
            types.FunctionDeclaration(name="add_medication", description="Schedule a daily medication reminder with optional prescribing doctor, times per day, and auto-enriched drug details.", parameters=types.Schema(type="OBJECT", properties={"name": types.Schema(type="STRING"), "dosage": types.Schema(type="STRING"), "times": types.Schema(type="STRING"), "doctor_name": types.Schema(type="STRING"), "frequency_per_day": types.Schema(type="INTEGER"), "notes": types.Schema(type="STRING")}, required=["name", "dosage", "times"])),
            types.FunctionDeclaration(name="confirm_medication_taken", description="Confirm that the patient took their medication dose.", parameters=types.Schema(type="OBJECT", properties={"med_name": types.Schema(type="STRING")})),
            types.FunctionDeclaration(name="get_health_and_meds_status", description="Read real live glove vitals and today's full medication schedule & adherence.", parameters=types.Schema(type="OBJECT", properties={})),
            types.FunctionDeclaration(name="send_telegram_report", description="Generate and send today's 8-sheet Excel report to Telegram.", parameters=types.Schema(type="OBJECT", properties={})),
            types.FunctionDeclaration(name="recalibrate_sensors", description="Calibrate the glove MPU sensor.", parameters=types.Schema(type="OBJECT", properties={})),
            types.FunctionDeclaration(name="simulate_state", description="Simulate biometric state 1..7 on the dashboard.", parameters=types.Schema(type="OBJECT", properties={"state": types.Schema(type="INTEGER")}, required=["state"])),
            types.FunctionDeclaration(name="stop_simulation", description="Return dashboard to live glove sensors.", parameters=types.Schema(type="OBJECT", properties={})),
            types.FunctionDeclaration(name="enter_standby_sleep", description="Pause the live voice session and return to silent local wake-word standby until called again.", parameters=types.Schema(type="OBJECT", properties={})),
        ])]
        live_cfg = {"response_modalities": ["AUDIO"], "input_audio_transcription": {}, "output_audio_transcription": {}, "speech_config": {"voice_config": {"prebuilt_voice_config": {"voice_name": cfg.GEMINI_VOICE_NAME}}}, "system_instruction": MEDIMATE_LIVE_PROMPT, "tools": tools}

        for model_name in cfg.GEMINI_LIVE_MODELS:
            try:
                self.voice_status = "CONNECTING"
                if self.web: self.web.broadcast_threadsafe({"type": "voice_status", "voice": self.get_voice_status()})
                async with client.aio.live.connect(model=model_name, config=live_cfg) as session:
                    self.voice_status = "LIVE"
                    if self.web: self.web.broadcast_threadsafe({"type": "voice_status", "voice": self.get_voice_status()})
                    print(f"[MediMate Live] Connected ({model_name}) | Mic={in_nm} | Headphones={out_nm}", flush=True)
                    done_evt = asyncio.Event(); self.session_done_evt = done_evt
                    mic_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=45); spk_q: queue.Queue = queue.Queue(maxsize=220)
                    flush_spk = threading.Event(); spk_state: dict[str, Any] = {"audio": None, "pos": 0}

                    def mic_cb(indata, frames, ti, st):
                        if self.mic_muted: return
                        if not mic_q.full(): self.loop.call_soon_threadsafe(mic_q.put_nowait, indata[:, 0].copy().astype("<i2", copy=False).tobytes())

                    def spk_cb(outdata, frames, ti, st):
                        outdata.fill(0); out = outdata[:, 0]; wr = 0
                        if flush_spk.is_set():
                            spk_state["audio"] = None; spk_state["pos"] = 0
                            while not spk_q.empty():
                                try: spk_q.get_nowait()
                                except queue.Empty: break
                            flush_spk.clear()
                        while wr < frames:
                            cur = spk_state["audio"]; pos = spk_state["pos"]
                            if cur is None or pos >= len(cur):
                                try: cur = spk_q.get_nowait()
                                except queue.Empty: break
                                spk_state["audio"] = cur; spk_state["pos"] = 0; pos = 0
                            c = min(frames - wr, len(cur) - pos); out[wr:wr + c] = cur[pos:pos + c]; wr += c; spk_state["pos"] += c

                    await session.send_realtime_input(text=initial_prompt or "رحب بالمريض باختصار باللهجة المصرية كـ MediMate، وطمنه إن القفاز شغال وبيتابع أدويته ومؤشراته الحيوية.")

                    async def send_mic():
                        while not done_evt.is_set():
                            try: raw = await asyncio.wait_for(mic_q.get(), timeout=0.25)
                            except asyncio.TimeoutError: continue
                            try: await session.send_realtime_input(audio=types.Blob(data=resample_pcm16(raw, in_rate, cfg.AUDIO_IN_RATE), mime_type="audio/pcm;rate=16000"))
                            except Exception: break

                    async def send_prompts():
                        while not done_evt.is_set():
                            try: _, txt = await asyncio.wait_for(self.prompt_queue.get(), timeout=0.35)
                            except asyncio.TimeoutError: continue
                            try: await session.send_realtime_input(text=txt)
                            except Exception: break

                    async def recv_loop():
                        while not done_evt.is_set():
                            u_buf, a_buf = [], []
                            async for resp in session.receive():
                                sc = getattr(resp, "server_content", None)
                                if sc:
                                    if getattr(sc, "interrupted", False): flush_spk.set()
                                    it = getattr(sc, "input_transcription", None)
                                    if it and getattr(it, "text", None):
                                        t_s = it.text.strip(); u_buf.append(t_s); print(f"[You] {t_s}", flush=True)
                                        if self.web: await self.web.broadcast({"type": "transcript", "role": "user", "text": t_s, "timestamp": datetime.now().strftime("%H:%M:%S")})
                                    ot = getattr(sc, "output_transcription", None)
                                    if ot and getattr(ot, "text", None):
                                        t_s = ot.text.strip(); a_buf.append(t_s); print(f"[MediMate] {t_s}", flush=True)
                                        if self.web: await self.web.broadcast({"type": "transcript", "role": "assistant", "text": t_s, "timestamp": datetime.now().strftime("%H:%M:%S")})
                                    mt = getattr(sc, "model_turn", None)
                                    if mt:
                                        for pt in mt.parts:
                                            inl = getattr(pt, "inline_data", None)
                                            if inl and getattr(inl, "data", None):
                                                ab = base64.b64decode(inl.data) if isinstance(inl.data, str) else inl.data
                                                ab = ab[: len(ab) - (len(ab) % 2)]
                                                if ab:
                                                    if out_rate != cfg.AUDIO_OUT_RATE: ab = resample_pcm16(ab, cfg.AUDIO_OUT_RATE, out_rate)
                                                    try: spk_q.put_nowait(np.frombuffer(ab, dtype="<i2").copy())
                                                    except queue.Full: pass
                                    if getattr(sc, "turn_complete", False):
                                        full_u = " ".join(u_buf).strip(); full_a = " ".join(a_buf).strip()
                                        if full_u: db.add_voice_log("user", full_u)
                                        if full_a: db.add_voice_log("assistant", full_a)
                                        self.broadcast_data_update()
                                        if full_u and matches_phrase_list(full_u, cfg.STOP_WORDS): self.sleep_requested = True
                                        if self.sleep_requested:
                                            tw = time.monotonic()
                                            while (not spk_q.empty() or spk_state["audio"] is not None) and (time.monotonic() - tw) < 4.5: await asyncio.sleep(0.15)
                                            done_evt.set()
                                        break
                                tc = getattr(resp, "tool_call", None)
                                if tc and getattr(tc, "function_calls", None):
                                    res_list = []
                                    for fc in tc.function_calls:
                                        fa = fc.args or {}
                                        try:
                                            if fc.name == "scan_medication":
                                                sc_res = await asyncio.to_thread(self.run_pi_vision_scan)
                                                rd = {"status": "ok", "verification": (sc_res.get("meta") or {}).get("verification_status"), "verification_message": (sc_res.get("meta") or {}).get("verification_message"), "report": sc_res["report"]}
                                            elif fc.name == "lookup_medication_info":
                                                rd = {"status": "ok", "profile": await asyncio.to_thread(lookup_medication_profile, fa.get("drug_name", ""))}
                                            elif fc.name == "add_medication":
                                                try: prof = await asyncio.to_thread(lookup_medication_profile, fa.get("name", ""))
                                                except Exception: prof = {}
                                                added = db.add_medication(name=fa.get("name", ""), dosage=fa.get("dosage", "1 dose"), times=fa.get("times", ""), notes=fa.get("notes", "") or prof.get("notes", ""), doctor_name=fa.get("doctor_name", ""), frequency_per_day=fa.get("frequency_per_day"), benefits=prof.get("benefits", ""), side_effects=prof.get("side_effects", ""), approx_price=prof.get("approx_price_egp", ""), alternatives=prof.get("alternatives", ""))
                                                if self.tg_bot.enabled:
                                                    doc_s = f"\n👨‍⚕️ د. {added['doctor_name']}" if added.get("doctor_name") else ""
                                                    self.tg_bot.send_message(f"💊 تم إضافة دواء صوتياً عبر MediMate:\n{added['name']} ({added['dosage']}) — {added['frequency_per_day']}x: {', '.join(added['times'])}{doc_s}")
                                                self.broadcast_data_update(); rd = {"status": "added", "medication": added}
                                            elif fc.name == "confirm_medication_taken":
                                                taken = db.mark_taken(fa.get("med_name", ""), method="voice")
                                                if taken:
                                                    if self.lcd: self.lcd.show(["DOSE CONFIRMED!", taken["med_name"][:16]], priority_seconds=6.0)
                                                    if self.tg_bot.enabled: self.tg_bot.send_message(f"✅ المريض أكد صوتياً أخذ الدواء:\n💊 {taken['med_name']} — {taken['logged_at'][11:16]}")
                                                    self.broadcast_data_update(); rd = {"status": "confirmed", "dose": taken}
                                                else: rd = {"status": "not_found", "message": "No pending medication dose found."}
                                            elif fc.name == "get_health_and_meds_status":
                                                rd = {"vitals": self.engine.get_snapshot(), "adherence": db.adherence_stats(), "medications": db.list_medications(active_only=True), "meds_summary": db.medications_summary_text()}
                                            elif fc.name == "send_telegram_report":
                                                rd = {"status": "sent", "file": (await asyncio.to_thread(self.tg_bot.send_excel_report)).name}
                                            elif fc.name == "recalibrate_sensors": rd = self.engine.request_calibration()
                                            elif fc.name == "simulate_state": rd = self.engine.start_simulation(fa.get("state", 1))
                                            elif fc.name == "stop_simulation": rd = self.engine.stop_simulation()
                                            elif fc.name == "enter_standby_sleep": self.sleep_requested = True; rd = {"status": "entering_standby"}
                                            else: rd = {"status": "unknown_tool"}
                                        except Exception as exc: rd = {"status": "error", "message": str(exc)}
                                        res_list.append(types.FunctionResponse(id=fc.id, name=fc.name, response=rd))
                                    await session.send_tool_response(function_responses=res_list)

                    in_s = out_s = None; tasks = [asyncio.create_task(send_prompts()), asyncio.create_task(recv_loop())]
                    try:
                        out_s = sd.OutputStream(device=out_id, samplerate=out_rate, channels=1, dtype="int16", blocksize=1024, callback=spk_cb); out_s.start()
                        in_s = sd.InputStream(device=in_id, samplerate=in_rate, channels=1, dtype="int16", blocksize=max(1, round(in_rate * 0.04)), callback=mic_cb); in_s.start()
                        self.engine.voice_stream_active = (not self.mic_muted); tasks.append(asyncio.create_task(send_mic()))
                        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                        done_evt.set()
                        for t in pending: t.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)
                    finally:
                        self.engine.voice_stream_active = False
                        for s in (in_s, out_s):
                            if s:
                                try: s.stop(); s.close()
                                except Exception: pass
                    self.session_done_evt = None
                    try: client.close()
                    except Exception: pass
                    return
            except Exception as exc:
                print(f"[MediMate Live warn] ({model_name}): {exc}", flush=True)
        try: client.close()
        except Exception: pass

    def _start_cli(self) -> None:
        def reader():
            while not self.stop_event.is_set():
                try: r, _, _ = select.select([sys.stdin], [], [], 0.3)
                except Exception: break
                if not r: continue
                line = sys.stdin.readline().strip()
                if not line: continue
                parts = line.split(maxsplit=1); v, arg = parts[0].lower(), (parts[1] if len(parts) > 1 else "")
                if v in ("quit", "exit"): self.loop.call_soon_threadsafe(self.stop_event.set); break
                elif v == "status": print(json.dumps(self.engine.get_snapshot(), indent=2), flush=True)
                elif v == "meds": print(db.medications_summary_text(), flush=True)
                elif v == "taken": print(db.mark_taken(arg, method="cli"), flush=True)
                elif v == "scan":
                    try: print(self.run_pi_vision_scan()["report"], flush=True)
                    except Exception as exc: print(f"[SCAN ERR] {exc}", flush=True)
                elif v == "report":
                    try: print("Sent:", self.tg_bot.send_excel_report(), flush=True)
                    except Exception as exc: print(f"[REPORT ERR] {exc}", flush=True)
                elif v == "sim": print(self.engine.start_simulation(arg or 1, 60).get("display_name"), flush=True)
                elif v == "stop": print(self.engine.stop_simulation(), flush=True)
                elif v == "cal": print(self.engine.request_calibration(), flush=True)
                elif v == "wake": self.request_voice_wake()
                elif v == "sleep": self.request_voice_sleep()
                elif v == "ask" and arg: self.send_web_prompt(arg)
        threading.Thread(target=reader, name="MediMateCLI", daemon=True).start()

    async def run(self) -> None:
        print("=" * 72)
        print(f"  {cfg.BRAND_NAME} v2 — {cfg.BRAND_SUBTITLE}")
        print(f"  Voice Mode: {self.voice_mode.upper()} | Missed-Dose: {cfg.REMINDER_REPEAT_MINUTES}m repeat / {cfg.MISSED_DOSE_MINUTES}m Telegram alert")
        print("=" * 72)
        self.loop = asyncio.get_running_loop(); self.prompt_queue = asyncio.Queue()
        self.engine.on_event = self._on_engine_event; self.engine.start(); self.tg_bot.start()
        if self.web: self.web.start_http()
        threading.Thread(target=self._coordinator_loop, name="MediMateCoord", daemon=True).start()
        self._start_cli()
        bg = [asyncio.create_task(self._audio_monitor_loop()), asyncio.create_task(self._voice_orchestrator())]
        if self.web: bg.append(asyncio.create_task(self.web.run_ws_and_broadcaster(self.stop_event)))
        try: await self.stop_event.wait()
        finally:
            self.thread_stop.set()
            for t in bg: t.cancel()
            await asyncio.gather(*bg, return_exceptions=True)
            if self.web: self.web.stop_http()
            self.tg_bot.stop(); self.engine.stop()
            if self.lcd: self.lcd.close()


def main() -> None:
    p = argparse.ArgumentParser(description=f"{cfg.BRAND_NAME} v2 — {cfg.BRAND_SUBTITLE}")
    p.add_argument("--voice-mode", choices=["wake", "live", "off"], default="wake",
                   help="wake=Silent wake-word standby + proactive auto-wake on alerts/meds (default), live=Always-on Gemini Live, off=Disabled")
    p.add_argument("--mic", default=cfg.MIC_DEVICE); p.add_argument("--speaker", default=cfg.SPEAKER_DEVICE)
    p.add_argument("--no-sensors", action="store_true"); p.add_argument("--no-web", action="store_true")
    p.add_argument("--http-port", type=int, default=cfg.HTTP_PORT); p.add_argument("--ws-port", type=int, default=cfg.WS_PORT)
    args = p.parse_args()
    app = MediMateLiveApp(args)
    def _sig(s, f):
        if app.loop: app.loop.call_soon_threadsafe(app.stop_event.set)
    signal.signal(signal.SIGINT, _sig); signal.signal(signal.SIGTERM, _sig)
    asyncio.run(app.run())



def _push_tunnel_to_github(url: str):
    import base64, json, os, urllib.request
    from pathlib import Path
    repo = os.getenv("GITHUB_REPO", "").strip()
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if (not repo or not token) and Path(".env").exists():
        for line in Path(".env").read_text(encoding="utf-8").splitlines():
            if line.startswith("GITHUB_REPO="): repo = line.split("=",1)[1].strip().strip('"')
            elif line.startswith("GITHUB_TOKEN="): token = line.split("=",1)[1].strip().strip('"')
    if not repo or not token:
        return
    try:
        api = f"https://api.github.com/repos/{repo}/contents/tunnel.json"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "nextronic-pi", "Content-Type": "application/json"}
        sha = None
        try:
            with urllib.request.urlopen(urllib.request.Request(api, headers=headers), timeout=8) as r:
                sha = json.loads(r.read().decode()).get("sha")
        except Exception:
            pass
        body = {"message": "Auto-update Pi tunnel URL", "content": base64.b64encode(json.dumps({"url": url}).encode()).decode()}
        if sha: body["sha"] = sha
        req = urllib.request.Request(api, data=json.dumps(body).encode(), headers=headers, method="PUT")
        with urllib.request.urlopen(req, timeout=10):
            print(f"[GITHUB] Live URL -> https://{repo.split('/')[0]}.github.io/{repo.split('/')[1]}/", flush=True)
    except Exception as exc:
        print(f"[GITHUB WARN] {exc}", flush=True)

def _auto_start_cloudflare(port: int = 8080):
    import atexit, re, shutil, subprocess, threading
    if not shutil.which("cloudflared"):
        return
    try:
        proc = subprocess.Popen(
            ["cloudflared", "tunnel", "--protocol", "http2", "--url", f"http://localhost:{port}"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        atexit.register(lambda: proc.terminate() if proc.poll() is None else None)
        def _watch():
            for line in proc.stdout:
                m = re.search(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com", line)
                if m:
                    print(f"\n[CLOUD] Public HTTPS Dashboard: {m.group(0)}\n", flush=True)
                    _push_tunnel_to_github(m.group(0))
                    break
        threading.Thread(target=_watch, daemon=True).start()
    except Exception:
        pass

if __name__ == "__main__":
    _auto_start_cloudflare(8080)
    main()
