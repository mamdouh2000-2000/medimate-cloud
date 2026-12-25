from __future__ import annotations
import os
from datetime import date
from pathlib import Path
from app.config import EXPORT_DIR
import xlsxwriter


def export_daily_xlsx(store, day: str | None = None, output_dir: Path | None = None):
    """Explicit plaintext XLSX export of experimental sensor logs and device events."""
    day = day or date.today().isoformat()
    destination = Path(output_dir) if output_dir is not None else EXPORT_DIR
    destination.mkdir(parents=True, exist_ok=True)
    output = destination / f"careband_{day}.xlsx"
    sensors = store.sensor_records_for_day(day)
    events = store.events_for_day(day)
    wb = xlsxwriter.Workbook(str(output))
    title = wb.add_format({"bold": True, "font_size": 15, "font_color": "#FFFFFF", "bg_color": "#14324A"})
    header = wb.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": "#276678", "text_wrap": True})
    caution = wb.add_format({"text_wrap": True, "font_color": "#8A3B12", "bg_color": "#FFF2CC"})

    summary = wb.add_worksheet("Daily Summary")
    summary.merge_range("A1:F1", "NEXTRONIC CareBand — Daily Sensor Export", title)
    summary.write("A3", "Date"); summary.write("B3", day)
    summary.write("A4", "Sensor samples"); summary.write_number("B4", len(sensors))
    summary.write("A5", "Device events"); summary.write_number("B5", len(events))
    summary.write("A7", "Engineering metric (daily average)", header)
    summary.write("B7", "Average", header)
    summary.write("C7", "Samples", header)

    def numeric_values(getter):
        values = []
        for record in sensors:
            try:
                value = getter(record)
                if value is not None:
                    value = float(value)
                    if value == value and abs(value) != float("inf"):
                        values.append(value)
            except (KeyError, IndexError, TypeError, ValueError):
                continue
        return values

    metrics = [
        ("MPU accel X (g)", lambda r: (r.get("mpu6050") or {}).get("accel_g", [None]*3)[0]),
        ("MPU accel Y (g)", lambda r: (r.get("mpu6050") or {}).get("accel_g", [None]*3)[1]),
        ("MPU accel Z (g)", lambda r: (r.get("mpu6050") or {}).get("accel_g", [None]*3)[2]),
        ("MPU gyro X (dps)", lambda r: (r.get("mpu6050") or {}).get("gyro_dps", [None]*3)[0]),
        ("MPU gyro Y (dps)", lambda r: (r.get("mpu6050") or {}).get("gyro_dps", [None]*3)[1]),
        ("MPU gyro Z (dps)", lambda r: (r.get("mpu6050") or {}).get("gyro_dps", [None]*3)[2]),
        ("MPU board temperature (C)", lambda r: (r.get("mpu6050") or {}).get("board_temp_c")),
        ("MAX RED raw (average count)", lambda r: (r.get("max30102") or {}).get("red_raw")),
        ("MAX IR raw (average count)", lambda r: (r.get("max30102") or {}).get("ir_raw")),
        ("Experimental pulse estimate (BPM; not medical)", lambda r: (r.get("max30102") or {}).get("pulse_bpm_experimental") if "usable experimental" in str((r.get("max30102") or {}).get("signal_quality", "")) else None),
    ]
    for row, (label, getter) in enumerate(metrics, start=7):
        vals = numeric_values(getter)
        summary.write(row, 0, label)
        if vals:
            summary.write_number(row, 1, sum(vals) / len(vals))
        else:
            summary.write(row, 1, "No accepted samples")
        summary.write_number(row, 2, len(vals))

    warning_row = len(metrics) + 9
    summary.write(warning_row, 0, "Prototype limitation")
    summary.merge_range(warning_row, 1, warning_row + 2, 5,
        "Experimental electronics/wellness logger only; not a medical device. Sensor averages are engineering telemetry, not clinical measurements. Pulse BPM is a rough experimental estimate only; no SpO2 is calculated. Do not use these values or alerts to diagnose, make treatment decisions, or assess emergencies.", caution)
    summary.set_column("A:A", 44); summary.set_column("B:B", 26); summary.set_column("C:C", 14); summary.set_column("D:F", 18)
    summary.freeze_panes(7, 0)

    ws = wb.add_worksheet("Sensor Readings")
    heads = ["Recorded UTC", "MPU Accel X (g)", "MPU Accel Y (g)", "MPU Accel Z (g)", "MPU Gyro X (dps)", "MPU Gyro Y (dps)", "MPU Gyro Z (dps)", "Board Temp (C)", "MAX RED raw", "MAX IR raw", "Experimental BPM only", "Optical Signal Quality"]
    ws.write_row(0, 0, heads, header)
    for i, rec in enumerate(sensors, 1):
        mpu = rec.get("mpu6050") or {}; ppg = rec.get("max30102") or {}
        accel = mpu.get("accel_g") or [None]*3; gyro = mpu.get("gyro_dps") or [None]*3
        ws.write_row(i, 0, [rec.get("recorded_utc") or rec.get("recorded_at"), *accel, *gyro, mpu.get("board_temp_c"), ppg.get("red_raw"), ppg.get("ir_raw"), ppg.get("pulse_bpm_experimental"), ppg.get("signal_quality")])
    ws.freeze_panes(1,0); ws.autofilter(0,0,max(1,len(sensors)),len(heads)-1)
    ws.set_column("A:A",26); ws.set_column("B:K",18); ws.set_column("L:L",52)

    ev = wb.add_worksheet("Device Events")
    ev.write_row(0,0,["Recorded UTC","Event Type","Message"],header)
    for i, row in enumerate(events,1): ev.write_row(i,0,[row["recorded_at"],row["event_type"],row["message"]])
    ev.freeze_panes(1,0); ev.set_column("A:A",26); ev.set_column("B:B",24); ev.set_column("C:C",60)
    wb.close()
    try: os.chmod(output,0o600)
    except OSError: pass
    return output
