"""Unit tests for factory.store."""

from __future__ import annotations

import unittest
from datetime import date

from factory.store import RunStore, StoreError
from tests.helpers import TempWorkspace


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()
        self.store = RunStore(self.tw.tmp / "repo")

    def tearDown(self) -> None:
        self.tw.cleanup()

    def test_run_allocation_persistence_and_events(self) -> None:
        id1 = self.store.allocate_run_id(day="2026-12-23")
        self.assertEqual(id1, "2026-12-23-0001")
        s1 = self.store.create_run("GREENFIELD", run_id=id1, metadata={"date": date(2026, 12, 23)})
        id2 = self.store.allocate_run_id(day="2026-12-23")
        self.assertEqual(id2, "2026-12-23-0002")
        s1.feature_id = "001-demo"
        self.store.save_state(s1)

        loaded = self.store.load_state(id1)
        self.assertEqual(loaded.feature_id, "001-demo")
        self.assertEqual(loaded.metadata["date"], "2026-12-23")

        self.store.append_event(id1, "step_done", stage="CONTRACT", data={"ok": True})
        events = self.store.read_events(id1)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["seq"], 1)
        self.assertEqual(events[1]["seq"], 2)
        self.assertEqual(events[1]["event"], "step_done")

        self.assertEqual([r.run_id for r in self.store.list_runs()], [id1])

        with self.assertRaises(StoreError):
            self.store.run_dir("../escape")

        with self.assertRaises(StoreError):
            self.store.load_state("2026-12-23-9999")


if __name__ == "__main__":
    unittest.main()
