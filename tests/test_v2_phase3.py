"""Phase 3 v2 verification tests: Node adapter, TS snapshot, PITest, Spring audit, trace holdout."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bpack.api_snapshot import parse_ts_declaration, verify_signature_superset
from bpack.node_adapter import NodeTestAdapter, parse_jest_vitest_json_report
from bpack.pitest_plugin import (
    build_pitest_gradle_args,
    evaluate_pitest_report,
    extract_target_tests_from_manifest,
    parse_pitest_mutations_xml,
)
from bpack.spring_audit import (
    detect_added_spring_test_config_overrides,
    parse_spring_positive_matches,
)
from bpack.test_adapter import TestRunnerAdapter
from bpack.trace_holdout import run_private_trace_holdout


class TestPhase3NodeAndTS(unittest.TestCase):
    def test_node_adapter_implements_protocol_and_parses_vitest_json(self) -> None:
        adapter = NodeTestAdapter("vitest")
        self.assertIsInstance(adapter, TestRunnerAdapter)
        sample = {
            "testResults": [
                {
                    "name": "/repo/src/order.test.ts",
                    "assertionResults": [
                        {"fullName": "Order creates order", "status": "passed", "failureMessages": []},
                        {
                            "fullName": "Order rejects invalid payload",
                            "status": "failed",
                            "failureMessages": ["AssertionError: expected 400 to equal 200"],
                        },
                        {"fullName": "Order pending case", "status": "pending", "failureMessages": []},
                    ],
                }
            ]
        }
        cases = parse_jest_vitest_json_report(sample, repo_root="/repo")
        self.assertEqual(len(cases), 3)
        self.assertEqual(cases[0].case_id, "src/order.test.ts#Order creates order")
        self.assertEqual(cases[0].status, "passed")
        self.assertEqual(cases[1].status, "failed")
        self.assertEqual(cases[1].exception_type, "AssertionError")
        self.assertEqual(cases[2].status, "skipped")

    def test_ts_declaration_superset_check(self) -> None:
        dts_c1 = """\
export declare function createOrder(id: string): Promise<void>;
export interface OrderDto { id: string; }
"""
        dts_c2_ok = """\
export declare function createOrder(id: string): Promise<void>;
export declare function cancelOrder(id: string): Promise<void>;
export interface OrderDto { id: string; }
"""
        dts_c2_bad = """\
export declare function createOrder(id: string | number): Promise<void>;
export interface OrderDto { id: string; }
"""
        c1 = {"order.d.ts": parse_ts_declaration(dts_c1)}
        c2_ok = {"order.d.ts": parse_ts_declaration(dts_c2_ok)}
        c2_bad = {"order.d.ts": parse_ts_declaration(dts_c2_bad)}
        self.assertTrue(verify_signature_superset(c1, c2_ok).ok)
        self.assertFalse(verify_signature_superset(c1, c2_bad).ok)


class TestPhase3PitestPlugin(unittest.TestCase):
    def test_targeted_pitest_args_and_xml_parse(self) -> None:
        manifest = {
            "mapped_behaviors": {
                "BEH-1": {
                    "selectors": ["com.acme.OrderServiceTest"],
                    "expanded_cases": ["com.acme.OrderServiceTest#create"],
                }
            }
        }
        targets = extract_target_tests_from_manifest(manifest)
        self.assertEqual(targets, ["com.acme.OrderServiceTest"])
        args = build_pitest_gradle_args(["com.acme.OrderService"], targets)
        self.assertIn("-Ppitest.targetClasses=com.acme.OrderService", args)
        self.assertIn("-Ppitest.targetTests=com.acme.OrderServiceTest", args)

        xml = """\
<mutations>
  <mutation status="KILLED"/>
  <mutation status="KILLED"/>
  <mutation status="KILLED"/>
  <mutation status="SURVIVED"/>
</mutations>
"""
        summary = parse_pitest_mutations_xml(xml)
        self.assertEqual(summary.total_mutations, 4)
        self.assertAlmostEqual(summary.kill_rate, 0.75)
        ok, detail = evaluate_pitest_report(summary, min_kill_rate=0.7)
        self.assertTrue(ok)
        self.assertIn("75.0%", detail)
        ok_strict, _ = evaluate_pitest_report(summary, min_kill_rate=0.8)
        self.assertFalse(ok_strict)


class TestPhase3SpringAuditAndTraceHoldout(unittest.TestCase):
    def test_spring_audit_detects_added_test_config_bean(self) -> None:
        debug_log = """\
CONDITIONS EVALUATION REPORT
============================
Positive matches:
   FakePaymentConfig matched:
      - @ConditionalOnMissingBean matched
   org.springframework.boot.autoconfigure.web.WebMvcAutoConfiguration matched:
      - @ConditionalOnClass matched
Negative matches:
   IgnoredTestConfig:
      - Did not match
"""
        matched = parse_spring_positive_matches(debug_log)
        self.assertIn("FakePaymentConfig", matched)
        self.assertNotIn("IgnoredTestConfig", matched)

        violations = detect_added_spring_test_config_overrides(
            debug_log,
            [
                "src/test/java/com/acme/FakePaymentConfig.java",
                "src/test/java/com/acme/IgnoredTestConfig.java",
                "src/test/java/com/acme/LegitHelperTest.java",
            ],
        )
        self.assertEqual(violations, ["src/test/java/com/acme/FakePaymentConfig.java"])

    def test_private_trace_holdout_evaluates_without_leaking_payloads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hf = Path(tmp) / "holdout.jsonl"
            hf.write_text(
                json.dumps({"id": "H-001", "secret_input": "42", "expected": "ok"}) + "\n"
                + json.dumps({"id": "H-002", "secret_input": "99", "expected": "err"}) + "\n",
                encoding="utf-8",
            )
            res = run_private_trace_holdout(hf, lambda row: row["expected"] == "ok")
            self.assertFalse(res.ok)
            self.assertEqual(res.passed, 1)
            self.assertEqual(res.total, 2)
            public_dict = res.to_dict()
            self.assertNotIn("secret_input", json.dumps(public_dict))
            self.assertNotIn("H-002", json.dumps(public_dict))
            self.assertEqual(public_dict["failed_count"], 1)


if __name__ == "__main__":
    unittest.main()
