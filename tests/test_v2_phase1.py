"""Phase 1 v2 verification tests: schema, manifest, adapter, Tier-1/2, gate, retry, adopt."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from bpack.frozen import SuiteError, load_frozen_manifest_v2, write_frozen_manifest_v2
from bpack.gate import ISOLATION_LOCAL_LABEL, _evaluate_suite_report_merge
from bpack.protect import (
    build_change_partition_report,
    check_tier1_paths,
    check_tier2_paths,
    report as protection_report,
)
from bpack.runner import apply_gradle_settings, detect_gradle_version
from bpack.test_adapter import (
    NormalizedCaseResult,
    SuiteExecutionReport,
    clean_report_dirs,
    detect_compile_ok,
)
from bpack.validate import validate_pack
from bpack.discovery import build_repo_index
from factory.adopt import (
    AdoptModule,
    BehaviorCandidate,
    extract_module_behaviors,
    materialize_adopt_contract_draft,
    merge_and_assign_ids,
    resolve_runner_mapping,
    validate_recon_plan,
)
from factory.config import FactoryConfig, load_config
from factory.models import RunState
from factory.orchestrator import Orchestrator
from factory.store import RunStore
from factory.workspace import WorkspaceError, WorkspaceManager


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> str:
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "build.gradle").write_text("plugins { id 'java' }\n", encoding="utf-8")
    (repo / "gradle.properties").write_text("org.gradle.jvmargs=-Xmx1g\n", encoding="utf-8")
    (repo / "src" / "test" / "java" / "com" / "acme").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "test" / "java" / "com" / "acme" / "OrderServiceTest.java").write_text(
        "package com.acme;\n\nimport org.junit.jupiter.api.Test;\n\n"
        "public class OrderServiceTest {\n    @Test\n    void createOrder() {}\n}\n",
        encoding="utf-8",
    )
    (repo / "src" / "test" / "java" / "com" / "acme" / "LegacyTest.java").write_text(
        "package com.acme;\n\nimport org.junit.jupiter.api.Test;\n\n"
        "public class LegacyTest {\n    @Test\n    void oldBehavior() {}\n}\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD")


class TestPhase1SchemaAndManifest(unittest.TestCase):
    def _boundary(self) -> dict:
        return {
            "system": "order",
            "version": 1,
            "comparators": [{"path": "status", "mode": "exact"}],
        }

    def test_accepts_v2_test_and_trace_evidence(self) -> None:
        pack = {
            "pack": "order/core",
            "version": 1,
            "boundary": "order@1",
            "owner": "tony",
            "updated_at": "2026-12-30",
            "known_deviations": [{"id": "KD-1", "reason": "legacy quirk"}],
            "behaviors": [
                {
                    "id": "BEH-ORDER-001",
                    "title": "Create order",
                    "requirements": ["FR-001"],
                    "evidence": {
                        "kind": "test",
                        "tests": ["com.acme.OrderServiceTest"],
                        "tag": "BEH-ORDER-001",
                    },
                },
                {
                    "id": "BEH-ORDER-HTTP-001",
                    "title": "Reject malformed payload",
                    "requirements": ["FR-002"],
                    "evidence": {"kind": "trace", "examples": ["TR-0001"]},
                    "comparators": ["status"],
                },
            ],
        }
        self.assertEqual(validate_pack(pack, self._boundary()), [])

    def test_rejects_legacy_verifier_and_single_test(self) -> None:
        pack_old_verifier = {
            "pack": "order/core",
            "version": 1,
            "boundary": "order@1",
            "owner": "tony",
            "updated_at": "2026-12-30",
            "behaviors": [
                {
                    "id": "BEH-1",
                    "title": "Old",
                    "verifier": "test-adapter",
                    "tests": ["Foo#bar"],
                }
            ],
        }
        errs = validate_pack(pack_old_verifier, self._boundary())
        self.assertTrue(any("evidence:" in e for e in errs))

        pack_single_test = {
            "pack": "order/core",
            "version": 1,
            "boundary": "order@1",
            "owner": "tony",
            "updated_at": "2026-12-30",
            "behaviors": [
                {
                    "id": "BEH-1",
                    "title": "Old single",
                    "evidence": {"kind": "test", "test": "Foo#bar"},
                }
            ],
        }
        errs2 = validate_pack(pack_single_test, self._boundary())
        self.assertTrue(any("evidence.tests" in e for e in errs2))

    def test_write_and_load_manifest_v2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            test_file = root / "src" / "test" / "java" / "com" / "acme" / "OrderServiceTest.java"
            test_file.parent.mkdir(parents=True, exist_ok=True)
            test_file.write_text("class OrderServiceTest {}\n", encoding="utf-8")
            pack = {
                "pack": "order/core",
                "version": 1,
                "behaviors": [
                    {
                        "id": "BEH-ORDER-001",
                        "evidence": {
                            "kind": "test",
                            "tests": ["com.acme.OrderServiceTest"],
                            "tag": "BEH-ORDER-001",
                        },
                    }
                ],
            }
            mf = write_frozen_manifest_v2(
                root,
                "001-order-core",
                pack,
                contract_commit_base="abc123",
                executed_cases=[
                    "com.acme.OrderServiceTest#createOrderSuccess",
                    "com.acme.OrderServiceTest#createOrderDuplicate",
                    "com.acme.OtherTest#ignored",
                ],
            )
            self.assertEqual(mf["schema_version"], 2)
            self.assertEqual(
                mf["mapped_behaviors"]["BEH-ORDER-001"]["expanded_cases"],
                [
                    "com.acme.OrderServiceTest#createOrderDuplicate",
                    "com.acme.OrderServiceTest#createOrderSuccess",
                ],
            )
            self.assertEqual(
                mf["executed_cases_baseline"],
                [
                    "com.acme.OrderServiceTest#createOrderDuplicate",
                    "com.acme.OrderServiceTest#createOrderSuccess",
                    "com.acme.OtherTest#ignored",
                ],
            )
            self.assertIn("src/test/java/com/acme/OrderServiceTest.java", mf["tier1_digests"])
            loaded = load_frozen_manifest_v2(root / "tests" / "frozen" / "manifest.json")
            self.assertEqual(loaded, mf)

            # Fail-closed when freezing kind:test behaviors with 0 live executed_cases
            with self.assertRaises(SuiteError):
                write_frozen_manifest_v2(root, "001-order-core", pack, executed_cases=[])


class TestPhase1GradleAndAdapter(unittest.TestCase):
    def test_gradle_version_detection_and_rerun_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            props = root / "gradle" / "wrapper" / "gradle-wrapper.properties"
            props.parent.mkdir(parents=True, exist_ok=True)
            props.write_text(
                "distributionUrl=https\\://services.gradle.org/distributions/gradle-8.5-bin.zip\n",
                encoding="utf-8",
            )
            self.assertEqual(detect_gradle_version(root), (8, 5))
            cmd = apply_gradle_settings(
                ["./gradlew", ":order:test", "check"],
                root=root,
                force_no_build_cache=True,
                force_rerun_test_tasks=True,
            )
            self.assertIn("--no-build-cache", cmd)
            self.assertNotIn("--rerun-tasks", cmd)
            idx = cmd.index(":order:test")
            self.assertEqual(cmd[idx + 1], "--rerun")

            # Older Gradle (< 7.6): no --rerun flag, still gets --no-build-cache
            props.write_text(
                "distributionUrl=https\\://services.gradle.org/distributions/gradle-7.4.2-bin.zip\n",
                encoding="utf-8",
            )
            cmd_old = apply_gradle_settings(
                ["./gradlew", "test"],
                root=root,
                force_no_build_cache=True,
                force_rerun_test_tasks=True,
            )
            self.assertIn("--no-build-cache", cmd_old)
            self.assertNotIn("--rerun", cmd_old)

    def test_clean_report_dirs_and_compile_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stale_gradle = root / "mod-a" / "build" / "test-results" / "test"
            stale_maven = root / "mod-b" / "target" / "surefire-reports"
            stale_gradle.mkdir(parents=True)
            stale_maven.mkdir(parents=True)
            (stale_gradle / "TEST-Foo.xml").write_text("<testsuite/>", encoding="utf-8")
            (stale_maven / "TEST-Bar.xml").write_text("<testsuite/>", encoding="utf-8")
            removed = clean_report_dirs(root)
            self.assertEqual(len(removed), 2)
            self.assertFalse(stale_gradle.exists())
            self.assertFalse(stale_maven.exists())

            self.assertFalse(detect_compile_ok("Task :compileTestJava FAILED\ncannot find symbol", 1, 0))
            self.assertTrue(detect_compile_ok("AssertionFailedError: expected 1 but was 2", 1, 1))

    def test_gate_merge_evaluation_detects_missing_and_stale(self) -> None:
        manifest = {
            "mapped_behaviors": {
                "BEH-1": {"expanded_cases": ["com.acme.FooTest#a", "com.acme.FooTest#b"]}
            },
            "executed_cases_baseline": ["com.acme.FooTest#a", "com.acme.FooTest#b"],
        }
        good = SuiteExecutionReport(
            adapter="junit-gradle", command=("gradlew", "test"), exit_code=0,
            compile_ok=True, report_fresh=True, retry_count=0,
            executed_cases=("com.acme.FooTest#a", "com.acme.FooTest#b"),
            cases=(
                NormalizedCaseResult("com.acme.FooTest#a", "passed"),
                NormalizedCaseResult("com.acme.FooTest#b", "passed"),
            ),
            passed=2, failed=0, errors=0, skipped=0,
        )
        ok, errs, note = _evaluate_suite_report_merge(good, manifest, require_manifest=True)
        self.assertTrue(ok)
        self.assertEqual(errs, [])
        self.assertIn("manifest=verified", note)

        # Missing manifest fails closed when require_manifest=True
        ok_no_mf, errs_no_mf, note_no_mf = _evaluate_suite_report_merge(good, None, require_manifest=True)
        self.assertFalse(ok_no_mf)
        self.assertEqual(note_no_mf, "manifest=missing")
        self.assertTrue(any("missing tests/frozen/manifest.json" in e for e in errs_no_mf))

        stale = SuiteExecutionReport(
            adapter="junit-gradle", command=("gradlew", "test"), exit_code=0,
            compile_ok=True, report_fresh=False, retry_count=0,
            executed_cases=("com.acme.FooTest#a",),
            cases=(NormalizedCaseResult("com.acme.FooTest#a", "passed"),),
            passed=1, failed=0, errors=0, skipped=0,
        )
        ok2, errs2, _ = _evaluate_suite_report_merge(stale, manifest, require_manifest=True)
        self.assertFalse(ok2)
        self.assertTrue(any("not fresh" in e for e in errs2))
        self.assertTrue(any("missing 1 frozen" in e for e in errs2))


class TestPhase1TierGuardrails(unittest.TestCase):
    def test_tier1_blocks_build_and_global_test_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            base = _init_repo(repo)
            (repo / "build.gradle").write_text("plugins { id 'java' } // tampered\n", encoding="utf-8")
            (repo / "gradle.properties").write_text("org.gradle.jvmargs=-javaagent:evil.jar\n", encoding="utf-8")
            jpp = repo / "src" / "test" / "resources" / "junit-platform.properties"
            jpp.parent.mkdir(parents=True, exist_ok=True)
            jpp.write_text("junit.jupiter.conditions.deactivate=*\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "tamper")
            head = _git(repo, "rev-parse", "HEAD")

            t1 = check_tier1_paths(repo, base, head)
            self.assertIn("build.gradle", t1)
            self.assertIn("gradle.properties", t1)
            self.assertIn("src/test/resources/junit-platform.properties", t1)

            rep = protection_report(repo, base, head)
            self.assertFalse(rep.ok())
            self.assertIn("build.gradle", rep.tier1_violations)

    def test_tier2_blocks_existing_modification_and_allows_add_and_approved_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            base = _init_repo(repo)
            # Add new test and fixture (allowed in Tier-2)
            new_test = repo / "src" / "test" / "java" / "com" / "acme" / "NewHelperTest.java"
            new_test.write_text("class NewHelperTest {}\n", encoding="utf-8")
            new_fix = repo / "src" / "test" / "resources" / "fixtures" / "new.json"
            new_fix.parent.mkdir(parents=True, exist_ok=True)
            new_fix.write_text("{}\n", encoding="utf-8")
            # Modify existing unmapped test (blocked unless approved)
            legacy = repo / "src" / "test" / "java" / "com" / "acme" / "LegacyTest.java"
            legacy.write_text(legacy.read_text(encoding="utf-8") + "// edited\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "modify legacy and add helper")
            head = _git(repo, "rev-parse", "HEAD")

            t2 = check_tier2_paths(repo, base, head)
            self.assertEqual(t2, ["src/test/java/com/acme/LegacyTest.java"])

            # Approved edit via CHG exempts LegacyTest.java
            t2_ok = check_tier2_paths(
                repo, base, head,
                approved_test_edits=["src/test/java/com/acme/LegacyTest.java"],
            )
            self.assertEqual(t2_ok, [])

            parts = build_change_partition_report(repo, base, head)
            self.assertIn("src/test/java/com/acme/NewHelperTest.java", parts["added_test_files"])
            self.assertIn("src/test/resources/fixtures/new.json", parts["added_test_files"])

            ws = WorkspaceManager(repo, ("specs",))
            res = ws.check_dual_tier_guardrails(repo, base)
            self.assertFalse(res.ok)
            self.assertIn("tier2:src/test/java/com/acme/LegacyTest.java", res.violations)


class TestPhase1RetryAndAdopt(unittest.TestCase):
    def test_resume_retry_blocks_frozen_test_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            state_dir = Path(tmp) / "state"
            _init_repo(repo)
            cfg = FactoryConfig(owner="tony")
            store = RunStore(repo, state_dir=state_dir)
            state = store.create_run("ADOPT", run_id="run-001")
            state.stage = "VERIFY"
            state.status = "escalated"
            state.escalation_reason = "adopt_gate_failed"
            state.last_failure_kind = "frozen_test_failed"
            store.save_state(state)
            orch = Orchestrator(repo, cfg, store=store)
            with self.assertRaises(WorkspaceError) as ctx:
                orch.resume("run-001", retry=True)
            self.assertIn("frozen_test_failed", str(ctx.exception))

    def test_adopt_stateless_pipeline_and_contract_draft_materialization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            (repo / "src" / "main" / "java").mkdir(parents=True, exist_ok=True)
            (repo / "gradlew").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            idx = build_repo_index(repo)
            self.assertTrue(any("OrderServiceTest.java" in p for p in idx.candidate_test_files))

            plan = validate_recon_plan(
                repo,
                {
                    "schema_version": 2,
                    "build_tool": "gradle",
                    "target_modules": ["app"],
                    "modules": [{
                        "name": "app",
                        "root": ".",
                        "build_file": "build.gradle",
                        "build_tool": "gradle",
                        "source_roots": ["src/main/java"],
                        "test_roots": ["src/test/java"],
                        "test_command": ["./gradlew", "test"],
                        "test_cwd": ".",
                    }],
                    "excluded_test_paths": [],
                    "docs": [],
                    "protocols": ["http"],
                    "evidence": [{"path": "build.gradle", "reason": "root build"}],
                },
                repo_index=idx,
            )
            mod = AdoptModule("app", ".", idx.candidate_test_files)
            cands = extract_module_behaviors(mod, repo_root=repo)
            cands.append(BehaviorCandidate(module="app", title="Missing test", is_gap=True))
            behaviors, gaps = merge_and_assign_ids(cands)
            self.assertEqual(len(behaviors), 2)
            self.assertEqual(len(gaps), 1)
            self.assertEqual(behaviors[0]["evidence"]["kind"], "test")

            runner_map = resolve_runner_mapping(plan)
            locked = materialize_adopt_contract_draft(
                repo,
                "001-order",
                "CHG-1",
                owner="tony",
                pre={
                    "recon_plan": plan.to_dict(),
                    "runner_mapping": runner_map,
                    "behaviors": behaviors,
                    "gaps": gaps,
                },
            )
            self.assertEqual(locked["runner_locked"]["test_command"], ["./gradlew", "test"])
            self.assertTrue((repo / "specs" / "001-order" / "behaviors.yaml").is_file())


if __name__ == "__main__":
    unittest.main()
