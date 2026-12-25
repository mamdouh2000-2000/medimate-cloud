from __future__ import annotations
import time

class PN532Reader:
    """PN532 NFC reader over I2C. Reads tag UID only; never reads/stores medical data from a tag."""
    def __init__(self):
        self.pn532 = None

    def open(self):
        try:
            import board
            import busio
            from adafruit_pn532.i2c import PN532_I2C
        except ImportError as exc:
            raise RuntimeError("Install adafruit-blinka and adafruit-circuitpython-pn532 in the venv.") from exc
        i2c = busio.I2C(board.SCL, board.SDA)
        self.pn532 = PN532_I2C(i2c, debug=False)
        self.pn532.SAM_configuration()
        return self

    def read_uid(self, timeout: float = 0.5) -> bytes | None:
        if self.pn532 is None:
            self.open()
        return self.pn532.read_passive_target(timeout=timeout)

    def close(self):
        self.pn532 = None
