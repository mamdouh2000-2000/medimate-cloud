from __future__ import annotations
import time
from smbus2 import SMBus

WHO_AM_I = 0x75
PWR_MGMT_1 = 0x6B
ACCEL_XOUT_H = 0x3B


def signed16(high: int, low: int) -> int:
    value = (high << 8) | low
    return value - 65536 if value >= 32768 else value


class MPU6050:
    def __init__(self, bus_no: int = 1, address: int = 0x68):
        self.bus_no, self.address = bus_no, address
        self.bus = None
        self.chip_id = None

    def open(self):
        self.bus = SMBus(self.bus_no)
        self.chip_id = self.bus.read_byte_data(self.address, WHO_AM_I)
        if self.chip_id not in (0x68, 0x70):
            raise OSError(f"Unexpected MPU identity 0x{self.chip_id:02X} at 0x{self.address:02X}")
        self.bus.write_byte_data(self.address, PWR_MGMT_1, 0x01)
        self.bus.write_byte_data(self.address, 0x1A, 0x03)
        self.bus.write_byte_data(self.address, 0x19, 0x13)
        self.bus.write_byte_data(self.address, 0x1B, 0x00)
        self.bus.write_byte_data(self.address, 0x1C, 0x00)
        time.sleep(0.05)
        return self

    def read(self) -> dict:
        if self.bus is None:
            self.open()
        raw = self.bus.read_i2c_block_data(self.address, ACCEL_XOUT_H, 14)
        vals = [signed16(raw[i], raw[i + 1]) for i in (0, 2, 4, 6, 8, 10, 12)]
        temp = vals[3] / 333.87 + 21.0 if self.chip_id == 0x70 else vals[3] / 340.0 + 36.53
        return {
            "accel_g": [round(v / 16384.0, 5) for v in vals[:3]],
            "gyro_dps": [round(v / 131.0, 4) for v in vals[4:7]],
            "board_temp_c": round(temp, 2),
            "sensor": "MPU6050/compatible",
            "medical_interpretation": False,
        }

    def close(self):
        if self.bus is not None:
            self.bus.close()
            self.bus = None
