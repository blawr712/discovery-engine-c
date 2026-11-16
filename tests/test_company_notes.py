from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from src.company_notes import CompanyNoteStore


class CompanyNoteStoreTests(unittest.TestCase):
    def _store(self, directory):
        return CompanyNoteStore(
            Path(directory) / "company_notes.json",
            clock=lambda: datetime(2026, 11, 16, tzinfo=timezone.utc),
        )

    def test_set_normalises_and_persists_an_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self._store(directory)
            entry = store.set(
                " anik ", status="Researching",
                tags="Medical Devices, turnaround ,medical devices", note="  Call the IR desk. ",
            )
            self.assertEqual(entry["status"], "researching")
            self.assertEqual(entry["tags"], ["medical devices", "turnaround"])
            self.assertEqual(entry["note"], "Call the IR desk.")
            self.assertEqual(entry["updated_at"], "2026-11-16T00:00:00+00:00")
            self.assertEqual(self._store(directory).all(), {"ANIK": entry})
            saved = json.loads((Path(directory) / "company_notes.json").read_text("utf-8"))
            self.assertEqual(saved["schema_version"], 1)

    def test_an_empty_entry_removes_the_ticker(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self._store(directory)
            store.set("ANIK", status="own")
            self.assertIsNone(store.set("ANIK", status="", tags=[], note="  "))
            self.assertEqual(store.all(), {})

    def test_invalid_input_is_rejected_without_saving(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self._store(directory)
            for arguments in (
                {"ticker": "../etc", "status": "own"},
                {"ticker": "ANIK", "status": "buy"},
                {"ticker": "ANIK", "note": "x" * 4001},
                {"ticker": "ANIK", "tags": ["t" * 25]},
                {"ticker": "ANIK", "tags": [str(number) for number in range(9)]},
                {"ticker": "ANIK", "tags": {"a": 1}},
            ):
                with self.assertRaises(ValueError):
                    store.set(**arguments)
            self.assertEqual(store.all(), {})
            self.assertFalse((Path(directory) / "company_notes.json").exists())

    def test_an_unreadable_file_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "company_notes.json").write_text("{", encoding="utf-8")
            with self.assertRaises(ValueError):
                self._store(directory).all()


if __name__ == "__main__":
    unittest.main()
