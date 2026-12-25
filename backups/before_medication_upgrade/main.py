#!/usr/bin/env python3
"""NEXTRONIC CareBand — independent Raspberry Pi wearable data logger prototype."""
from __future__ import annotations
import argparse
import asyncio
import shutil
import threading
import time
from datetime import date
from pathlib import Path

from app.config import *
from app.storage import CareStore


def test_storage():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    probe = DATA_DIR / ".write_test"
    probe.write_text("careband storage ok", encoding="utf-8")
    probe.unlink()
    store = CareStore()
    try:
        result = store.conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        store.close()
    usage = shutil.disk_usage(DATA_DIR)
    print(f"Storage writable; SQLite integrity={result}; free={usage.free / (1024**3):.2f} GiB")
    return result == "ok"


def test_mpu():
    from app.sensors.mpu6050 import MPU6050
    sensor = MPU6050(I2C_BUS, MPU6050_ADDRESS)
    try:
        sensor.open()
        print("MPU compatible board detected. One raw engineering sample:", sensor.read())
        return True
    finally:
        sensor.close()


def test_max():
    from app.sensors.max30102 import MAX30102
    sensor = MAX30102(I2C_BUS, MAX30102_ADDRESS)
    try:
        sensor.open()
        print("MAX30102 detected. Raw optical samples for 3 seconds; BPM is experimental only.")
        for _ in range(30):
            print(sensor.read_available())
            time.sleep(0.1)
        return True
    finally:
        sensor.close()


def test_lcd():
    from app.display.lcd_i2c import I2CLCD
    lcd = I2CLCD()
    try:
        lcd.open()
        lcd.show(["NEXTRONIC", "CareBand LCD OK"])
        print("LCD message sent. Confirm the text physically on the screen.")
        return True
    finally:
        lcd.close()


def test_camera():
    from app.camera.capture import capture_photo
    path = capture_photo("camera_test")
    print(f"Camera capture saved: {path} ({path.stat().st_size} bytes)")
    return True


def test_nfc():
    from app.nfc.pn532_reader import PN532Reader
    reader = PN532Reader()
    try:
        reader.open()
        print("PN532 ready. Present a tag within 15 seconds.")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            uid = reader.read_uid(timeout=0.5)
            if uid:
                store = CareStore()
                try:
                    pseudonym = store.record_nfc_tap(bytes(uid))
                finally:
                    store.close()
                print("NFC tag read. Local pseudonym:", pseudonym[:16], "(raw UID not stored or displayed)")
                return True
        print("No tag detected in the 15-second test window.")
        return False
    finally:
        reader.close()


def test_audio():
    import sounddevice as sd
    print(sd.query_devices())
    print("Default input/output:", sd.default.device)
    return True


def run_tests(name: str) -> bool:
    tests = {"storage": test_storage, "mpu": test_mpu, "max": test_max,
             "lcd": test_lcd, "camera": test_camera, "nfc": test_nfc, "audio": test_audio}
    selected = list(tests) if name == "all" else [name]
    all_ok = True
    for item in selected:
        print(f"\n=== TEST: {item.upper()} ===")
        try:
            result = tests[item]()
            if result is False:
                all_ok = False
                print(f"FAILED: {item} reported an unsuccessful test.")
            else:
                print(f"PASSED: {item}")
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            all_ok = False
            print(f"FAILED: {type(exc).__name__}: {exc}")
    return all_ok


def capture_and_describe(store: CareStore):
    from app.camera.capture import capture_photo
    from app.ai.codecraft_vision import CodeCraftVision
    image = capture_photo("device")
    report, usage = CodeCraftVision().analyze_device_image(image)
    scan_id = store.add_camera_scan(report, str(image))
    print("\n=== CODECRAFT DEVICE IMAGE DESCRIPTION ===")
    print(report)
    print(f"\nImage report saved locally as record {scan_id}.")
    if usage:
        print("CodeCraft usage:", usage)


def run_monitor(store: CareStore, with_voice: bool, with_nfc: bool):
    from app.display.lcd_i2c import I2CLCD
    from app.notifications.telegram import send_device_status
    from app.sensors.monitor import SensorMonitor
    lcd = I2CLCD()
    lcd_ok = False
    monitor = None
    try:
        try:
            lcd.open()
            lcd.show(["CareBand Ready", "Sensors starting"])
            lcd_ok = True
        except Exception as exc:
            print("[LCD unavailable]", exc)
            store.log_event("lcd_unavailable", str(exc))
        monitor = SensorMonitor(store)
        monitor.start()
        nfc_stop = None
        nfc_thread = None
        if with_nfc:
            nfc_stop = threading.Event()
            def nfc_worker():
                from app.nfc.pn532_reader import PN532Reader
                reader = PN532Reader()
                try:
                    reader.open()
                    store.log_event("nfc_status", "PN532 reader connected")
                    while not nfc_stop.is_set():
                        uid = reader.read_uid(timeout=0.5)
                        if uid:
                            pseudonym = store.record_nfc_tap(bytes(uid))
                            print("[NFC] Tag tap recorded as pseudonym", pseudonym[:16])
                            store.log_event("nfc_tap", "An NFC tag was scanned; raw UID not stored")
                            time.sleep(1.0)
                except Exception as exc:
                    store.log_event("nfc_error", f"{type(exc).__name__}: {exc}")
                    try:
                        send_device_status(f"PN532 reader unavailable: {type(exc).__name__}: {exc}")
                    except Exception:
                        pass
                finally:
                    reader.close()
            nfc_thread = threading.Thread(target=nfc_worker, name="careband-nfc", daemon=True)
            nfc_thread.start()
        time.sleep(1.5)
        status = monitor.status
        print("Sensor status:", status)
        missing = [f"{key}: {value}" for key, value in status.items() if "unavailable" in value]
        if missing:
            try:
                send_device_status("Hardware status needs checking: " + "; ".join(missing))
            except Exception as exc:
                print("[Telegram device notification failed]", exc)
        print("Monitoring started. This is an experimental data logger, not a medical device or emergency monitor.")
        if with_voice:
            from app.ai.gemini_live import GeminiLiveAssistant
            from json import dumps
            engineering_context = (
                "Current hardware connection status: " + dumps(status, ensure_ascii=False) +
                "\nLatest engineering telemetry sample (not medical data): " +
                dumps(monitor.last_sample, ensure_ascii=False, default=str)
            )
            asyncio.run(GeminiLiveAssistant(store=store, context_text=engineering_context).run())
        else:
            while True:
                mpu_ok = "connected" in str(status.get("mpu", ""))
                max_ok = "connected" in str(status.get("max30102", ""))
                if lcd_ok:
                    lcd.show(["MPU: OK" if mpu_ok else "MPU: CHECK",
                              "MAX: OK" if max_ok else "MAX: CHECK"])
                time.sleep(5)
    except KeyboardInterrupt:
        print("\nStopping CareBand...")
    finally:
        if 'nfc_stop' in locals() and nfc_stop:
            nfc_stop.set()
        if 'nfc_thread' in locals() and nfc_thread:
            nfc_thread.join(timeout=3)
        if monitor:
            monitor.stop()
        if lcd_ok:
            lcd.close()


def main():
    parser = argparse.ArgumentParser(description="NEXTRONIC CareBand wearable data logger prototype")
    parser.add_argument("--test", choices=["all", "storage", "mpu", "max", "lcd", "camera", "nfc", "audio"])
    parser.add_argument("--run", action="store_true", help="Start local sensor logging and LCD status")
    parser.add_argument("--voice", action="store_true", help="Also start direct Gemini Live voice interaction")
    parser.add_argument("--nfc", action="store_true", help="Enable PN532 tag reader while monitoring")
    parser.add_argument("--capture-image", action="store_true", help="Capture and describe non-medical device/electronics image")
    parser.add_argument("--export-day", metavar="YYYY-MM-DD", help="Export one day of sensor/device logs to Excel")
    parser.add_argument("--list-vision-models", action="store_true", help="List CodeCraft models advertising vision capability")
    args = parser.parse_args()
    if args.test:
        if not run_tests(args.test):
            raise SystemExit(1)
        return
    store = CareStore()
    try:
        if args.capture_image:
            capture_and_describe(store)
        elif args.export_day:
            from app.reports.exporter import export_daily_xlsx
            path = export_daily_xlsx(store, args.export_day)
            print("Excel export written:", path)
            print("This workbook is plaintext; keep it private and store it securely.")
        elif args.list_vision_models:
            from app.ai.codecraft_vision import CodeCraftVision
            for model in CodeCraftVision().list_vision_models():
                print(model.get("id"), "|", ",".join(model.get("capabilities") or []))
        elif args.run:
            run_monitor(store, with_voice=args.voice, with_nfc=args.nfc)
        else:
            parser.print_help()
    finally:
        store.close()

if __name__ == "__main__":
    main()
