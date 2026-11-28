import tempfile
import unittest
from pathlib import Path

from cryptography.fernet import Fernet

from sync_store import cache_status, detect_new_resources, merge_failed_types, read_cache, write_cache


class SyncStoreTests(unittest.TestCase):
    def test_first_sync_creates_baseline_without_new_alerts(self):
        old = {"resources": {}}
        current = {"resources": {"Observation": [{"id": "lab-1", "code": {"text": "Example"}}]}}
        self.assertEqual(detect_new_resources(old, current), {"first_sync": True, "new": []})

    def test_later_sync_reports_only_new_resource_ids(self):
        old = {"synced_at": "2026-10-18T12:00:00Z", "resources": {"Observation": [{"id": "lab-1"}]}}
        current = {"resources": {"Observation": [{"id": "lab-1"}, {"id": "lab-2"}]}}
        self.assertEqual(detect_new_resources(old, current), {"first_sync": False, "new": [{"resource_type": "Observation", "id": "lab-2"}]})

    def test_cache_round_trip_is_encrypted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cache.enc"
            key = Fernet.generate_key()
            payload = {"resources": {"Encounter": [{"id": "visit-1"}]}}
            write_cache(path, key, payload)
            self.assertNotIn(b"visit-1", path.read_bytes())
            self.assertEqual(read_cache(path, key), payload)

    def test_cache_file_is_owner_only_and_leaves_no_temp_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "store" / "cache.enc"
            write_cache(path, Fernet.generate_key(), {"resources": {}})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual([p.name for p in path.parent.iterdir()], ["cache.enc"])

    def test_failed_types_keep_previous_copy(self):
        previous = {"resources": {"Condition": [{"id": "c1"}]}}
        merged, stale = merge_failed_types(previous, {"Encounter": []}, {"Condition": "HTTP 500", "Procedure": "HTTP 500"})
        self.assertEqual(merged, {"Encounter": [], "Condition": [{"id": "c1"}]})
        self.assertEqual(stale, ["Condition"])

    def test_cache_status_has_counts_but_no_record_content(self):
        payload = {"synced_at": "2026-11-01T00:00:00Z", "complete": False, "errors": {"Procedure": "HTTP 500"},
                   "resources": {"Encounter": [{"id": "visit-1", "type": [{"text": "Example visit"}]}]}}
        status = cache_status(payload)
        self.assertEqual(status["counts"], {"Encounter": 1})
        self.assertNotIn("visit-1", str(status))
        self.assertNotIn("Example visit", str(status))


if __name__ == "__main__":
    unittest.main()
