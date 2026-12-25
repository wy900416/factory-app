"""Unit tests for factory.feedback."""

from __future__ import annotations

import unittest

from factory.feedback import (
    build_violation_feedback,
    summarize_contract_check,
    summarize_gate_report,
)
from factory.gate import CheckReport, ContractCheckReport, GateCheckItem, GateReport


class FeedbackTests(unittest.TestCase):
    def test_summarize_enriches_expected_actual_caps_bytes_and_nudges(self) -> None:
        report = GateReport(
            root="/tmp/r",
            base=None,
            head=None,
            features=("001-demo",),
            checks=(
                GateCheckItem(name="contract-check", ok=True, detail="ok"),
                GateCheckItem(
                    name="check:001-demo",
                    ok=False,
                    detail="0 clean, 1 regression",
                    errors=("TR-0001 (BEH-1): regression",),
                ),
            ),
        )
        details = {
            "check:001-demo": CheckReport(
                ok=False,
                exit_code=1,
                raw={
                    "results": [
                        {
                            "trace": "TR-0001",
                            "behavior": "BEH-1",
                            "class": "regression",
                            "differences": [
                                {"path": "stdout", "expected": "hello\n", "actual": "bye\n"}
                            ],
                        }
                    ]
                },
            )
        }
        b1 = summarize_gate_report(report, check_details=details, max_bytes=6144, repeat_count=0)
        self.assertIn("expected=hello\\n", b1.text)
        self.assertIn("actual=bye\\n", b1.text)
        self.assertNotIn("contract-check", b1.text)
        self.assertNotIn("different approach", b1.text)

        b2 = summarize_gate_report(report, check_details=details, max_bytes=6144, repeat_count=2)
        self.assertIn("different approach", b2.text)
        self.assertEqual(b1.signature, b2.signature)

        # Byte cap check.
        huge = GateReport(
            root="/tmp/r",
            base=None,
            head=None,
            features=("001-demo",),
            checks=(
                GateCheckItem(
                    name="frozen:sample@1",
                    ok=False,
                    detail="fail",
                    errors=tuple(f"err-{i}-" + ("x" * 200) for i in range(10)),
                ),
            ),
        )
        capped = summarize_gate_report(huge, max_bytes=512)
        self.assertLessEqual(len(capped.text.encode("utf-8")), 512)
        self.assertIn("truncated", capped.text)

    def test_violation_and_contract_check_feedback(self) -> None:
        v = build_violation_feedback(["specs/001/behaviors.yaml"], history_rewritten=True)
        self.assertIn("ROLLED BACK", v)
        self.assertIn("specs/001/behaviors.yaml", v)

        sc = summarize_contract_check(
            ContractCheckReport(
                ok=False,
                errors=1,
                warnings=0,
                raw={
                    "features": [
                        {
                            "feature": "001-demo",
                            "issues": [{"level": "error", "message": "missing behaviors.yaml"}],
                        }
                    ]
                },
            )
        )
        self.assertIn("missing behaviors.yaml", sc)


if __name__ == "__main__":
    unittest.main()
