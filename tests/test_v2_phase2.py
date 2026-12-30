"""Phase 2 v2 verification tests: contract-red, API snapshot, Escalation, affected modules."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml

from bpack.api_snapshot import (
    filter_skeleton_java_files,
    load_api_snapshot,
    parse_javap_public,
    save_api_snapshot,
    verify_signature_superset,
)
from bpack.gate import evaluate_contract_red_suite
from bpack.test_adapter import NormalizedCaseResult, SuiteExecutionReport
from factory.escalation import (
    build_test_conflict_escalation,
    record_approved_test_edit,
    render_escalation_markdown,
)
from factory.models import Escalation
from factory.orchestrator import detect_affected_gradle_modules


class TestPhase2ContractRed(unittest.TestCase):
    def _report(
        self,
        *,
        compile_ok: bool = True,
        report_fresh: bool = True,
        cases: tuple[NormalizedCaseResult, ...] = (),
        passed: int = 0,
        failed: int = 0,
        errors: int = 0,
        skipped: int = 0,
    ) -> SuiteExecutionReport:
        return SuiteExecutionReport(
            adapter="junit-gradle",
            command=("./gradlew", "test"),
            exit_code=0 if (failed == 0 and errors == 0 and compile_ok) else 1,
            compile_ok=compile_ok,
            report_fresh=report_fresh,
            retry_count=0,
            executed_cases=tuple(c.case_id for c in cases),
            cases=cases,
            passed=passed,
            failed=failed,
            errors=errors,
            skipped=skipped,
        )

    def test_rejects_false_green_test(self) -> None:
        rep = self._report(
            cases=(NormalizedCaseResult("com.acme.FooTest#empty", "passed"),),
            passed=1,
        )
        ok, errs, _ = evaluate_contract_red_suite(rep)
        self.assertFalse(ok)
        self.assertTrue(any("false green" in e for e in errs))

    def test_rejects_compile_error_and_spring_di_crash(self) -> None:
        rep_compile = self._report(compile_ok=False)
        ok, errs, _ = evaluate_contract_red_suite(rep_compile)
        self.assertFalse(ok)
        self.assertTrue(any("compile_ok=False" in e for e in errs))

        rep_di = self._report(
            cases=(
                NormalizedCaseResult(
                    "com.acme.OrderIT#loads",
                    "error",
                    exception_type="org.springframework.beans.factory.BeanCreationException",
                ),
            ),
            errors=1,
        )
        ok2, errs2, _ = evaluate_contract_red_suite(rep_di)
        self.assertFalse(ok2)
        self.assertTrue(any("disallowed failure exception" in e for e in errs2))

    def test_rejects_branch_b_src_main_edit(self) -> None:
        rep = self._report(
            cases=(
                NormalizedCaseResult(
                    "com.acme.OrderTest#bugfix",
                    "failed",
                    exception_type="org.opentest4j.AssertionFailedError",
                ),
            ),
            failed=1,
        )
        ok, errs, branch = evaluate_contract_red_suite(
            rep,
            src_main_files=["src/main/java/com/acme/OrderService.java"],
            src_main_lines=5,
            allow_skeleton=False,
        )
        self.assertFalse(ok)
        self.assertEqual(branch, "branch-a-skeleton")
        self.assertTrue(any("Branch B forbids src/main" in e for e in errs))

    def test_accepts_minimal_uoe_skeleton_within_budget(self) -> None:
        rep = self._report(
            cases=(
                NormalizedCaseResult(
                    "com.acme.OrderTest#create",
                    "failed",
                    exception_type="java.lang.UnsupportedOperationException",
                ),
                NormalizedCaseResult(
                    "com.acme.OrderTest#validate",
                    "failed",
                    exception_type="org.opentest4j.AssertionFailedError",
                ),
            ),
            failed=2,
        )
        ok, errs, branch = evaluate_contract_red_suite(
            rep,
            src_main_files=["src/main/java/com/acme/OrderService.java"],
            src_main_lines=12,
            allow_skeleton=True,
            skeleton_max_lines=50,
            skeleton_max_files=5,
            required_cases=["com.acme.OrderTest#create", "com.acme.OrderTest#validate"],
        )
        self.assertTrue(ok, errs)
        self.assertEqual(branch, "branch-a-skeleton")


class TestPhase2ApiSnapshot(unittest.TestCase):
    def test_parse_javap_filters_header_constructors_synthetic_and_lombok(self) -> None:
        javap_c1 = """\
Compiled from "OrderService.java"
public class com.acme.OrderService {
  public com.acme.OrderService();
  public com.acme.Order cancel(java.lang.String);
  public static com.acme.OrderService$Builder builder();
  public boolean canEqual(java.lang.Object);
  public synthetic void lambda$0();
  public bridge java.lang.Object get();
}
"""
        members_c1 = parse_javap_public(javap_c1, class_name="com.acme.OrderService")
        self.assertEqual(members_c1, ["public com.acme.Order cancel(java.lang.String);"])

        # Commit 2 implements a new interface, adds DI constructor, and adds helper method -> PASS
        javap_c2_ok = """\
Compiled from "OrderService.java"
public final class com.acme.OrderService implements com.acme.Auditable {
  public com.acme.OrderService(com.acme.OrderRepo);
  public com.acme.Order cancel(java.lang.String);
  public void auditHelper();
}
"""
        members_c2_ok = parse_javap_public(javap_c2_ok, class_name="com.acme.OrderService")
        res_ok = verify_signature_superset(
            {"com.acme.OrderService": members_c1},
            {"com.acme.OrderService": members_c2_ok},
        )
        self.assertTrue(res_ok.ok)

        # Commit 2 widens parameter String -> CharSequence -> FAIL
        javap_c2_bad = """\
Compiled from "OrderService.java"
public class com.acme.OrderService {
  public com.acme.Order cancel(java.lang.CharSequence);
}
"""
        members_c2_bad = parse_javap_public(javap_c2_bad, class_name="com.acme.OrderService")
        res_bad = verify_signature_superset(
            {"com.acme.OrderService": members_c1},
            {"com.acme.OrderService": members_c2_bad},
        )
        self.assertFalse(res_bad.ok)
        self.assertTrue(res_bad.errors())

    def test_filter_skeleton_files_and_snapshot_round_trip(self) -> None:
        files = [
            "order/src/main/java/com/acme/OrderService.java",
            "order/src/main/java/com/acme/OrderService$Inner.java",
            "order/build/generated/sources/annotationProcessor/OrderMapperImpl.java",
            "order/src/test/java/com/acme/OrderServiceTest.java",
        ]
        self.assertEqual(
            filter_skeleton_java_files(files),
            ["order/src/main/java/com/acme/OrderService.java"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "specs" / "001-order" / "api-signatures.json"
            save_api_snapshot(
                out,
                {"com.acme.OrderService": ["public void cancel(java.lang.String);"]},
                feature="001-order",
            )
            loaded = load_api_snapshot(out)
            self.assertEqual(
                loaded,
                {"com.acme.OrderService": ["public void cancel(java.lang.String);"]},
            )


class TestPhase2EscalationAndModules(unittest.TestCase):
    def test_escalation_renders_inline_skeleton_and_build_diff(self) -> None:
        esc = Escalation(
            run_id="run-123",
            reason="contract_approval",
            summary="Review Commit 1 skeleton",
            details={
                "src_main_diff": "+public void cancel(String id) { throw new UnsupportedOperationException(); }",
                "build_script_diff": "+testImplementation 'org.awaitility:awaitility:4.2.0'",
            },
        )
        md = render_escalation_markdown(esc)
        self.assertIn("Commit 1 `src/main` Skeleton Diff", md)
        self.assertIn("UnsupportedOperationException", md)
        self.assertIn("Build Script Diff", md)
        self.assertIn("awaitility", md)

    def test_test_conflict_escalation_and_approved_edit_record(self) -> None:
        esc = build_test_conflict_escalation(
            "run-456",
            conflict_file="src/test/java/com/acme/LegacyOrderTest.java",
            conflict_behavior="BEH-ORDER-001",
            diff_summary="asserts old sync status",
        )
        self.assertEqual(esc.reason, "TEST_CONFLICT")
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            entry = record_approved_test_edit(
                repo,
                "changes/CHG-002.yaml",
                test_path="src/test/java/com/acme/LegacyOrderTest.java",
                conflict_behavior="BEH-ORDER-001",
                approved_by="tony",
                reason="async cancellation changed expected status",
            )
            self.assertEqual(entry["path"], "src/test/java/com/acme/LegacyOrderTest.java")
            doc = yaml.safe_load((repo / "changes" / "CHG-002.yaml").read_text(encoding="utf-8"))
            self.assertEqual(doc["kind"], "test-escalation")
            self.assertEqual(len(doc["approved_test_edits"]), 1)

    def test_detect_affected_gradle_modules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "services" / "order" / "src" / "main").mkdir(parents=True)
            (repo / "services" / "order" / "build.gradle").write_text("", encoding="utf-8")
            (repo / "common" / "src" / "main").mkdir(parents=True)
            (repo / "common" / "build.gradle.kts").write_text("", encoding="utf-8")
            tasks = detect_affected_gradle_modules(
                repo,
                [
                    "services/order/src/main/Order.java",
                    "common/src/main/Money.kt",
                ],
            )
            self.assertEqual(tasks, [":common:test", ":services:order:test"])


if __name__ == "__main__":
    unittest.main()
