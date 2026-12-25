from __future__ import annotations
import time
import statistics
from collections import deque
from smbus2 import SMBus, i2c_msg

class MAX30102:
    """MAX30102 raw PPG reader. BPM estimate is experimental; no SpO2 output."""
    def __init__(self, bus_no: int = 1, address: int = 0x57):
        self.bus_no, self.address = bus_no, address
        self.bus = None
        self.sample_index = 0
        self.baseline = None
        self.smooth = 0.0
        self.envelope = 0.0
        self.prev2 = 0.0
        self.prev1 = 0.0
        self.last_peak = None
        self.intervals = deque(maxlen=6)
        self.latest_bpm = None
        self.quality = "waiting for optical samples"
        self.latest_red = None
        self.latest_ir = None

    def _read_reg(self, reg):
        return self.bus.read_byte_data(self.address, reg)

    def _write_reg(self, reg, value):
        self.bus.write_byte_data(self.address, reg, value)

    def open(self):
        self.bus = SMBus(self.bus_no)
        part_id = self._read_reg(0xFF)
        if part_id != 0x15:
            raise OSError(f"MAX30102 PART_ID mismatch: expected 0x15, got 0x{part_id:02X}")
        self._write_reg(0x09, 0x40)
        time.sleep(0.12)
        for reg in (0x04, 0x05, 0x06):
            self._write_reg(reg, 0)
        self._write_reg(0x08, 0x10)
        self._write_reg(0x0A, 0x27)
        self._write_reg(0x0C, 0x24)
        self._write_reg(0x0D, 0x24)
        self._write_reg(0x09, 0x03)
        return self

    def _read_one(self):
        msg = i2c_msg.read(self.address, 6)
        self.bus.i2c_rdwr(i2c_msg.write(self.address, [0x07]), msg)
        data = list(msg)
        red = ((data[0] & 0x03) << 16) | (data[1] << 8) | data[2]
        ir = ((data[3] & 0x03) << 16) | (data[4] << 8) | data[5]
        return red, ir

    def _process(self, red: int, ir: int):
        self.latest_red, self.latest_ir = int(red), int(ir)
        self.sample_index += 1
        if self.baseline is None:
            self.baseline = float(ir)
            return
        self.baseline += 0.01 * (ir - self.baseline)
        pulse = float(ir) - self.baseline
        self.smooth = 0.25 * pulse + 0.75 * self.smooth
        self.envelope += 0.03 * (abs(self.smooth) - self.envelope)
        threshold = max(12.0, self.envelope * 0.55)
        peak = self.sample_index > 200 and self.prev2 < self.prev1 and self.prev1 >= self.smooth and self.prev1 > threshold
        if peak and (self.last_peak is None or self.sample_index - self.last_peak >= 30):
            if self.last_peak is not None:
                interval = self.sample_index - self.last_peak
                bpm = 6000.0 / interval  # configured to nominal 100 samples/s
                if 40.0 <= bpm <= 180.0:
                    self.intervals.append(bpm)
            self.last_peak = self.sample_index
        self.prev2, self.prev1 = self.prev1, self.smooth
        if ir < 5000:
            self.latest_bpm = None
            self.quality = "low optical contact; threshold is module/placement dependent"
        elif len(self.intervals) >= 3:
            vals = list(self.intervals)
            mean = statistics.mean(vals)
            cv = statistics.pstdev(vals) / mean if mean else 1.0
            if cv <= 0.22 and self.envelope >= 15:
                self.latest_bpm = round(statistics.median(vals), 1)
                self.quality = "usable experimental pulse waveform; not a medical measurement"
            else:
                self.latest_bpm = None
                self.quality = "unstable optical waveform; no estimate"
        else:
            self.latest_bpm = None
            self.quality = "collecting optical waveform; no estimate yet"

    def read_available(self, max_samples: int = 30) -> dict:
        if self.bus is None:
            self.open()
        wr = self._read_reg(0x04) & 0x1F
        rd = self._read_reg(0x06) & 0x1F
        available = (wr - rd) & 0x1F
        for _ in range(min(available, max_samples)):
            self._process(*self._read_one())
        return {
            "red_raw": self.latest_red,
            "ir_raw": self.latest_ir,
            "pulse_bpm_experimental": self.latest_bpm,
            "signal_quality": self.quality,
            "spo2": None,
            "note": "No clinical heart-rate or SpO2 measurement is provided.",
        }

    def close(self):
        if self.bus is not None:
            try:
                self._write_reg(0x09, 0x80)
            except Exception:
                pass
            self.bus.close()
            self.bus = None
