from __future__ import annotations
import time
from smbus2 import SMBus
from app.config import I2C_BUS, LCD_I2C_ADDRESS, LCD_COLS, LCD_ROWS

class I2CLCD:
    """HD44780-compatible character LCD via common PCF8574 backpack mapping."""
    LCD_CHR = 1
    LCD_CMD = 0
    LINE = (0x80, 0xC0, 0x94, 0xD4)
    BACKLIGHT = 0x08
    ENABLE = 0x04

    def __init__(self, bus_no=I2C_BUS, address=LCD_I2C_ADDRESS, cols=LCD_COLS, rows=LCD_ROWS):
        self.bus_no, self.address, self.cols, self.rows = bus_no, address, cols, rows
        self.bus = None

    def open(self):
        self.bus = SMBus(self.bus_no)
        for cmd in (0x33, 0x32, 0x06, 0x0C, 0x28, 0x01):
            self._write(cmd, self.LCD_CMD)
            time.sleep(0.004 if cmd == 0x01 else 0.001)
        return self

    def _expander(self, data):
        if self.bus is None:
            self.open()
        self.bus.write_byte(self.address, data | self.BACKLIGHT)
        self.bus.write_byte(self.address, data | self.ENABLE | self.BACKLIGHT)
        time.sleep(0.0005)
        self.bus.write_byte(self.address, (data & ~self.ENABLE) | self.BACKLIGHT)
        time.sleep(0.0001)

    def _write(self, value, mode):
        high = mode | (value & 0xF0)
        low = mode | ((value << 4) & 0xF0)
        self._expander(high)
        self._expander(low)

    def clear(self):
        self._write(0x01, self.LCD_CMD)
        time.sleep(0.002)

    def write_line(self, row: int, text: str):
        if row < 0 or row >= self.rows:
            return
        self._write(self.LINE[min(row, len(self.LINE)-1)], self.LCD_CMD)
        content = (text or "")[:self.cols].ljust(self.cols)
        for char in content:
            code = ord(char)
            # HD44780 ROM is not UTF-8. Use ASCII/Latin text on the screen;
            # speech remains Arabic via Gemini Live.
            if code > 127:
                char = "?"
            self._write(ord(char), self.LCD_CHR)

    def show(self, lines):
        if self.bus is None:
            self.open()
        for row in range(self.rows):
            self.write_line(row, lines[row] if row < len(lines) else "")

    def close(self):
        if self.bus:
            try:
                self.clear()
            except Exception:
                pass
            self.bus.close()
            self.bus = None
