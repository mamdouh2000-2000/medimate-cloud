from __future__ import annotations
import threading
import time
from datetime import datetime, timezone
from app.config import I2C_BUS, MPU6050_ADDRESS, MAX30102_ADDRESS
from app.sensors.mpu6050 import MPU6050
from app.sensors.max30102 import MAX30102


class SensorMonitor:
    def __init__(self, store, on_review=None, interval: float = 0.25, record_interval: float = 1.0):
        self.store = store
        self.on_review = on_review
        self.interval = interval
        self.record_interval = record_interval
        self.stop_event = threading.Event()
        self.thread = None
        self.status = {"mpu": "not started", "max30102": "not started"}
        self.last_sample = {}

    def start(self):
        self.thread = threading.Thread(target=self._run, name="careband-sensors", daemon=True)
        self.thread.start()

    def _run(self):
        mpu = MAX = None
        try:
            mpu = MPU6050(I2C_BUS, MPU6050_ADDRESS).open()
            self.status["mpu"] = f"connected at 0x{MPU6050_ADDRESS:02X}"
        except Exception as exc:
            self.status["mpu"] = f"unavailable: {type(exc).__name__}: {exc}"
        try:
            MAX = MAX30102(I2C_BUS, MAX30102_ADDRESS).open()
            self.status["max30102"] = f"connected at 0x{MAX30102_ADDRESS:02X}"
        except Exception as exc:
            self.status["max30102"] = f"unavailable: {type(exc).__name__}: {exc}"
        self.store.log_event("sensor_start", str(self.status))
        last_saved = 0.0
        latest_payload = {}
        try:
            while not self.stop_event.is_set():
                payload = {"recorded_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")}
                if mpu:
                    try:
                        payload["mpu6050"] = mpu.read()
                    except Exception as exc:
                        payload["mpu6050_error"] = f"{type(exc).__name__}: {exc}"
                if MAX:
                    try:
                        payload["max30102"] = MAX.read_available()
                    except Exception as exc:
                        payload["max30102_error"] = f"{type(exc).__name__}: {exc}"
                if len(payload) > 1:
                    latest_payload = payload
                    self.last_sample = payload
                    now = time.monotonic()
                    if now - last_saved >= self.record_interval:
                        self.store.add_sensor_record(latest_payload)
                        last_saved = now
                self.stop_event.wait(self.interval)
        finally:
            if mpu:
                mpu.close()
            if MAX:
                MAX.close()
            self.status["stopped"] = True
            self.store.log_event("sensor_stop", "Sensor monitor stopped")

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=5)
