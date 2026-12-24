"""Unit tests for factory.escalation."""

from __future__ import annotations

import json
import unittest

from factory.escalation import (
    build_contract_summary,
    extract_open_questions,
    load_escalation,
    parse_answers,
    write_escalation,
)
from factory.models import DecisionItem, DecisionOption, Escalation
from tests.helpers import TempWorkspace, write_sample_contract


class EscalationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()

    def tearDown(self) -> None:
        self.tw.cleanup()

    def test_open_questions_summary_write_load_and_answers(self) -> None:
        repo = self.tw.tmp / "repo"
        write_sample_contract(repo, "001-demo", open_question="What should empty input return?")
        qs = extract_open_questions(repo / "specs" / "001-demo" / "spec.md")
        self.assertEqual(len(qs), 1)
        self.assertEqual(qs[0].id, "Q-001")
        self.assertIn("empty input", qs[0].question)

        summary, behaviors, scope = build_contract_summary(repo, "001-demo", "changes/CHG-1.yaml")
        self.assertIn("001-demo", summary)
        self.assertEqual(len(behaviors), 1)
        self.assertIsNotNone(scope)
        self.assertEqual(scope["change"], "CHG-1")

        esc = Escalation(
            run_id="2026-12-23-0001",
            reason="ambiguity_detected",
            summary=summary,
            decisions=(
                DecisionItem(
                    id="Q-001",
                    behavior="BEH-SAMPLE-001",
                    question="Empty list?",
                    options=(
                        DecisionOption(id="A", label="200 []", source="probe-a"),
                        DecisionOption(id="B", label="204", source="probe-b"),
                    ),
                ),
            ),
            change_scope=scope,
            behaviors_summary=tuple(behaviors),
        )
        run_dir = self.tw.tmp / "run"
        json_path, md_path = write_escalation(run_dir, esc)
        raw = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["event"], "HUMAN_ESCALATION")
        self.assertEqual(raw["run"], "2026-12-23-0001")
        self.assertEqual(raw["decisions"][0]["options"][0]["source"], "probe-a")
        md = md_path.read_text(encoding="utf-8")
        self.assertIn("factory approve 2026-12-23-0001", md)
        self.assertIn("--answer Q-001=A", md)
        self.assertNotIn("--accept-chg", md)

        # Pure chg_approval with zero pending decisions suggests --accept-chg.
        esc_approve = Escalation(
            run_id="2026-12-23-0001",
            reason="chg_approval",
            summary=summary,
            decisions=(),
            change_scope=scope,
            behaviors_summary=tuple(behaviors),
        )
        _, md_approve_path = write_escalation(self.tw.tmp / "run-approve", esc_approve)
        self.assertIn("--accept-chg", md_approve_path.read_text(encoding="utf-8"))

        loaded = load_escalation(run_dir)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.run_id, "2026-12-23-0001")

        self.assertEqual(parse_answers(["Q-001=A", "Q-002=B"]), {"Q-001": "A", "Q-002": "B"})
        with self.assertRaises(ValueError):
            parse_answers(["bad-format"])


if __name__ == "__main__":
    unittest.main()
