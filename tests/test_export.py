import tempfile
import unittest
import zipfile
from pathlib import Path
from app.storage import CareStore
from app.reports.exporter import export_daily_xlsx

class ExportTests(unittest.TestCase):
    def test_daily_excel_export(self):
        tmp = Path(tempfile.mkdtemp(prefix="careband-export-"))
        store = CareStore(tmp / "export.sqlite3", key_path=tmp / "test.key")
        try:
            store.add_sensor_record({"recorded_utc": "2026-11-24T10:00:00+00:00", "mpu6050": {"accel_g": [0, 0, 1], "gyro_dps": [0, 0, 0]}, "max30102": {"red_raw": 200, "ir_raw": 300, "pulse_bpm_experimental": 72.0, "signal_quality": "usable experimental pulse waveform; not a medical measurement"}}, recorded_at="2026-11-24T10:00:00+00:00")
            store.log_event("unit_test", "test event")
            # Exporter uses configured EXPORT_DIR; ensure the workbook format can be built.
            output = export_daily_xlsx(store, "2026-11-24", output_dir=tmp)
            self.assertTrue(output.exists())
            with zipfile.ZipFile(output) as zf:
                names = zf.namelist()
                self.assertIn("xl/workbook.xml", names)
                xml = zf.read("xl/workbook.xml").decode("utf-8")
                self.assertIn("Daily Summary", xml)
                self.assertIn("Sensor Readings", xml)
                self.assertIn("Device Events", xml)
                shared = zf.read("xl/sharedStrings.xml").decode("utf-8")
                self.assertIn("MPU accel X (g)", shared)
                self.assertIn("Experimental pulse estimate", shared)
        finally:
            store.close()

if __name__ == "__main__":
    unittest.main(verbosity=2)
