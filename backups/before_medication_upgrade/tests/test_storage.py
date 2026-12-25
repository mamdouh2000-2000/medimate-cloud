import tempfile
import unittest
from pathlib import Path
from app.storage import CareStore

class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="careband-test-"))
        self.store = CareStore(self.tmp / "unit-test.sqlite3", key_path=self.tmp / "test.key")

    def tearDown(self):
        self.store.close()

    def test_encrypted_sensor_roundtrip(self):
        sample = {"mpu6050": {"accel_g": [0.1, 0.2, 0.3]}, "max30102": {"red_raw": 123}}
        self.store.add_sensor_record(sample, recorded_at="2026-11-24T10:00:00+00:00")
        rows = self.store.sensor_records_for_day("2026-11-24")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["mpu6050"]["accel_g"], [0.1, 0.2, 0.3])
        blob = self.store.conn.execute("SELECT payload_enc FROM sensor_records LIMIT 1").fetchone()[0]
        self.assertNotIn(b"accel_g", blob)

    def test_nfc_uid_is_pseudonymized(self):
        pseudonym = self.store.record_nfc_tap(bytes([1, 2, 3, 4]))
        self.assertEqual(len(pseudonym), 64)
        row = self.store.conn.execute("SELECT uid_pseudonym FROM nfc_taps").fetchone()
        self.assertEqual(row[0], pseudonym)

    def test_integrity(self):
        result = self.store.conn.execute("PRAGMA integrity_check").fetchone()[0]
        self.assertEqual(result, "ok")

if __name__ == "__main__":
    unittest.main(verbosity=2)
