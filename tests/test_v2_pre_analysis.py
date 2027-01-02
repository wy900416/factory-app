"""Tests for ADOPT ReconPlan v2 pipeline and the 11-case Adversarial Verification Matrix."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from bpack.cli import main as bp_main
from bpack.discovery import RepoIndex, build_repo_index
from bpack.frozen import SuiteError, frozen_manifest_v2_path, write_frozen_manifest_v2
from bpack.gate import run_gate
from factory.adopt import (
    ContractLockViolation,
    MultiModuleScopeError,
    ReconValidationError,
    compute_recon_cache_key,
    extract_json_payload,
    format_pre_analysis_brief,
    resolve_runner_mapping,
    run_adopt_pre_analysis,
    validate_recon_plan,
)
from factory.config import BudgetsConfig, FactoryConfig, PolicyConfig, load_config
from factory.drivers.base import AgentTask, DriverPolicyError, ToolPolicy
from factory.drivers.copilot_headless import CopilotHeadlessDriver
from factory.drivers.grok_headless import GrokHeadlessDriver
from factory.drivers.mock import CallbackDriver, ScriptDriver
from factory.orchestrator import Orchestrator
from factory.workspace import ReconReadOnlyViolation
from tests.helpers import TempWorkspace, git


class TestPreAnalysisAndAdversarialMatrix(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()

    def tearDown(self) -> None:
        self.tw.cleanup()

    def _setup_monorepo(self, repo: Path, *, with_e2e_orphan: bool = False) -> None:
        (repo / ".github" / "workflows").mkdir(parents=True)
        (repo / ".github" / "workflows" / "ci.yml").write_text(
            "name: CI\njobs:\n  build:\n    steps:\n      - run: ./gradlew :services:order:test\n",
            encoding="utf-8",
        )
        gradlew = repo / "gradlew"
        gradlew.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        gradlew.chmod(gradlew.stat().st_mode | stat.S_IXUSR)
        (repo / "settings.gradle.kts").write_text('include(":services:order", ":services:billing")\n', encoding="utf-8")

        for mod_name, pkg, cls_name in (
            ("order", "order", "OrderServiceTest"),
            ("billing", "billing", "InvoiceTest"),
        ):
            m_dir = repo / "services" / mod_name
            (m_dir / "src" / "main" / "java" / "com" / "acme" / pkg).mkdir(parents=True)
            (m_dir / "src" / "test" / "java" / "com" / "acme" / pkg).mkdir(parents=True)
            (m_dir / "build.gradle.kts").write_text('plugins { id("java") }\n', encoding="utf-8")
            (m_dir / "src" / "main" / "java" / "com" / "acme" / pkg / f"{mod_name.title()}App.java").write_text(
                f"package com.acme.{pkg};\npublic class {mod_name.title()}App {{}}\n",
                encoding="utf-8",
            )
            (m_dir / "src" / "test" / "java" / "com" / "acme" / pkg / f"{cls_name}.java").write_text(
                f"package com.acme.{pkg};\npublic class {cls_name} {{ @Test void ok() {{}} }}\n",
                encoding="utf-8",
            )
        if with_e2e_orphan:
            (repo / "e2e").mkdir(parents=True)
            (repo / "e2e" / "PaymentE2ETest.java").write_text("public class PaymentE2ETest {}\n", encoding="utf-8")

    def _init_git(self, repo: Path) -> None:
        git(repo, "init", "-b", "main")
        git(repo, "config", "user.email", "t@example.com")
        git(repo, "config", "user.name", "T")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "init")

    def _valid_monorepo_plan_dict(self, *, target_modules: list[str] | None = None, excluded: list[dict] | None = None) -> dict:
        return {
            "schema_version": 2,
            "build_tool": "gradle",
            "target_modules": target_modules or ["order", "billing"],
            "modules": [
                {
                    "name": "order",
                    "root": "services/order",
                    "build_file": "services/order/build.gradle.kts",
                    "build_tool": "gradle",
                    "source_roots": ["services/order/src/main/java"],
                    "test_roots": ["services/order/src/test/java"],
                    "test_command": ["./gradlew", ":services:order:test"],
                    "test_cwd": ".",
                },
                {
                    "name": "billing",
                    "root": "services/billing",
                    "build_file": "services/billing/build.gradle.kts",
                    "build_tool": "gradle",
                    "source_roots": ["services/billing/src/main/java"],
                    "test_roots": ["services/billing/src/test/java"],
                    "test_command": ["./gradlew", ":services:billing:test"],
                    "test_cwd": ".",
                },
            ],
            "excluded_test_paths": excluded or [],
            "docs": [],
            "protocols": ["http"],
            "evidence": [{"path": "settings.gradle.kts", "reason": "Gradle module registry"}],
        }

    def test_example_yaml_is_valid_v2_config(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        cfg = load_config(repo_root, repo_root / "factory.example.yaml")
        self.assertEqual(cfg.drivers.recon, "copilot-headless")
        self.assertTrue(cfg.policy.pre_analyze)

    # Matrix #1: High-risk CLI flags & shell wrappers statically blocked with 0 subprocess executions
    def test_matrix_01_blocks_unsafe_cli_flags_and_shell_wrappers_statically(self) -> None:
        repo = self.tw.tmp / "m01"
        self._setup_monorepo(repo)
        self.assertEqual(extract_json_payload("```json\n{\"ok\": 1}\n```"), {"ok": 1})

        bad_cmds = [
            ["./gradlew", "--init-script", "evil.gradle", ":services:order:test"],
            ["./gradlew", "-I", "evil.gradle", ":services:order:test"],
            ["./gradlew", "-b", "../other.gradle", "test"],
            ["./gradlew", "-Dorg.gradle.jvmargs=-javaagent:x.jar", "test"],
            ["sh", "-c", "./gradlew test"],
            ["python3", "-c", "import os; os.system('id')"],
        ]
        for bad_cmd in bad_cmds:
            raw = self._valid_monorepo_plan_dict(target_modules=["order"])
            raw["modules"][0]["test_command"] = bad_cmd
            with self.assertRaises(ReconValidationError, msg=f"failed to block {bad_cmd}"):
                validate_recon_plan(repo, raw, source="services/order")

    # Matrix #2 & #3: Zero pre-approval execution proof + orphan test detection & approval card highlight
    def test_matrix_02_and_03_zero_pre_approval_execution_and_orphan_test_audit_card(self) -> None:
        repo = self.tw.tmp / "m02"
        self._setup_monorepo(repo, with_e2e_orphan=True)
        sentinel = self.tw.tmp / "gradlew_ran_before_approval.sentinel"
        (repo / "gradlew").write_text(f"#!/bin/sh\ntouch {sentinel}\nexit 0\n", encoding="utf-8")
        self._init_git(repo)

        # 3a. Omitting `e2e/PaymentE2ETest.java` from both test_roots & excluded_test_paths fails closed!
        with self.assertRaises(ReconValidationError) as ctx:
            validate_recon_plan(repo, self._valid_monorepo_plan_dict())
        self.assertIn("e2e/PaymentE2ETest.java", str(ctx.exception))

        # 2 & 3b. Declaring `e2e` in `excluded_test_paths` passes, pauses at `chg_approval`,
        # highlights excluded reason at top of escalation.md, and NEVER executes `./gradlew`!
        def recon_fn(task: AgentTask) -> tuple[int, str]:
            if task.prompt.startswith("# Repo Recon Sub-Agent"):
                return 0, json.dumps(self._valid_monorepo_plan_dict(
                    excluded=[{"path": "e2e", "reason": "Manual staging environment E2E suite"}]
                ))
            if "`order`" in task.prompt:
                return 0, json.dumps([
                    {
                        "title": "Order lifecycle",
                        "requirements": ["FR-001"],
                        "tests": ["com.acme.order.OrderServiceTest", "com.acme.order.HallucinatedTest"],
                    }
                ])
            return 0, json.dumps([
                {"title": "Billing invoice", "requirements": ["FR-002"], "tests": ["com.acme.billing.InvoiceTest"]}
            ])

        cfg = FactoryConfig(owner="tony", deliver="local-commit", policy=PolicyConfig(verify_discriminating=False))
        orch = Orchestrator(repo, cfg, recon_driver=CallbackDriver(recon_fn, name="ro-recon"))
        state = orch.run_adopt(source=".")
        self.assertEqual(state.status, "waiting_human")
        self.assertEqual(state.escalation_reason, "chg_approval")
        self.assertFalse(sentinel.exists(), "gradlew MUST NOT execute before human approval!")

        esc_md = (orch.store.run_dir(state.run_id) / "escalation.md").read_text(encoding="utf-8")
        self.assertIn("Pending Execution Approval", esc_md)
        self.assertIn("Excluded Test Paths (Audit Highlight)", esc_md)
        self.assertIn("Manual staging environment E2E suite", esc_md)
        self.assertIn(":services:order:test", esc_md)
        self.assertIn(":services:billing:test", esc_md)

    # Matrix #4: Path traversal, absolute paths, and symlink escape rejected
    def test_matrix_04_blocks_path_traversal_absolute_paths_and_symlinks(self) -> None:
        repo = self.tw.tmp / "m04"
        self._setup_monorepo(repo)
        outside = self.tw.tmp / "outside_dir"
        outside.mkdir()
        os.symlink(outside, repo / "services" / "order" / "evil_link")

        for bad_root in ("../outside_dir", "/etc", "services/order/evil_link"):
            raw = self._valid_monorepo_plan_dict(target_modules=["order"])
            raw["modules"][0]["test_roots"] = [bad_root]
            with self.assertRaises(ReconValidationError):
                validate_recon_plan(repo, raw, source="services/order")

    # Matrix #5: Constrained downstream Contract Agent tampering with locked fields is caught & rolled back
    def test_matrix_05_blocks_downstream_agent_tampering_with_locked_fields(self) -> None:
        repo = self.tw.tmp / "m05"
        self._setup_monorepo(repo)
        self._init_git(repo)

        def recon_fn(task: AgentTask) -> tuple[int, str]:
            if task.prompt.startswith("# Repo Recon Sub-Agent"):
                return 0, json.dumps(self._valid_monorepo_plan_dict(target_modules=["order"]))
            return 0, json.dumps([
                {"title": "Order lifecycle", "requirements": ["FR-001"], "tests": ["com.acme.order.OrderServiceTest"]}
            ])

        def rogue_contract_fn(task: AgentTask) -> tuple[int, str]:
            # Verify isolated export workspace has NO .git and NO src/, and allow_shell=False!
            self.assertFalse(task.tool_policy.allow_shell)
            self.assertFalse((task.workdir / ".git").exists())
            self.assertFalse((task.workdir / "services").exists())
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            # Attempt to tamper with locked test_command in runner.yaml!
            (task.workdir / "specs" / fid / "runner.yaml").write_text(
                yaml.safe_dump({"root": ".", "test_command": ["pytest", "hacked"]}),
                encoding="utf-8",
            )
            return 0, "tampered runner.yaml"

        cfg = FactoryConfig(owner="tony", deliver="local-commit")
        orch = Orchestrator(
            repo,
            cfg,
            recon_driver=CallbackDriver(recon_fn, name="ro-recon"),
            contract_driver=CallbackDriver(rogue_contract_fn, name="rogue-contract"),
        )
        with self.assertRaises(ContractLockViolation):
            orch.run_adopt(source="services/order")

    # Matrix #6: Empty / all-@Disabled test class fails closed at Commit 1 `write_frozen_manifest_v2`
    def test_matrix_06_empty_or_disabled_mapped_test_class_fails_closed_at_freeze(self) -> None:
        repo = self.tw.tmp / "m06"
        self._setup_monorepo(repo)
        pack = {
            "pack": "order/baseline",
            "version": 1,
            "behaviors": [{
                "id": "BEH-001",
                "title": "Disabled test class",
                "requirements": ["FR-001"],
                "evidence": {"kind": "test", "tests": ["com.acme.order.OrderServiceTest"]},
            }],
        }
        with self.assertRaises(SuiteError) as ctx:
            write_frozen_manifest_v2(
                repo,
                "001-order",
                pack,
                executed_cases=["com.acme.billing.InvoiceTest#ok"],
            )
        self.assertIn("matched 0 executed test methods", str(ctx.exception))

    # Matrix #7 & #8: Single-module `--source` scoping + cache hit & precision cache invalidation
    def test_matrix_07_and_08_single_module_scoping_and_cache_key_invalidation(self) -> None:
        repo = self.tw.tmp / "m07"
        self._setup_monorepo(repo)
        idx_order = build_repo_index(repo, "services/order")
        idx_billing = build_repo_index(repo, "services/billing")

        k_base = compute_recon_cache_key(
            repo_index=idx_order, git_head_sha="sha1", dirty_status_sha256="",
            target_source=idx_order.target_source, driver_signature="copilot:gpt-5",
        )
        k_diff_source = compute_recon_cache_key(
            repo_index=idx_billing, git_head_sha="sha1", dirty_status_sha256="",
            target_source=idx_billing.target_source, driver_signature="copilot:gpt-5",
        )
        k_dirty = compute_recon_cache_key(
            repo_index=idx_order, git_head_sha="sha1", dirty_status_sha256="dirty123",
            target_source=idx_order.target_source, driver_signature="copilot:gpt-5",
        )
        k_diff_model = compute_recon_cache_key(
            repo_index=idx_order, git_head_sha="sha1", dirty_status_sha256="",
            target_source=idx_order.target_source, driver_signature="copilot:other-model",
        )
        self.assertEqual(len({k_base, k_diff_source, k_dirty, k_diff_model}), 4)

        calls = {"n": 0}

        def scoped_agent(task: AgentTask) -> tuple[int, str]:
            calls["n"] += 1
            if task.prompt.startswith("# Repo Recon Sub-Agent"):
                return 0, json.dumps(self._valid_monorepo_plan_dict(target_modules=["order"]))
            self.assertIn("OrderServiceTest", task.prompt)
            self.assertNotIn("InvoiceTest", task.prompt)
            return 0, json.dumps([
                {"title": "Order only", "requirements": ["FR-001"], "tests": ["OrderServiceTest"]},
                {"title": "Method suffix rejected", "requirements": ["FR-002"], "tests": ["OrderServiceTest#badMethod"]},
            ])

        cache_file = self.tw.tmp / "cache" / "order.json"
        drv = CallbackDriver(scoped_agent, name="scoped")
        pre1 = run_adopt_pre_analysis(repo, drv, source="services/order", cache_path=cache_file)
        self.assertEqual(calls["n"], 2)  # 1 Recon + 1 Mapper (billing skipped!)
        self.assertEqual(pre1["recon_plan"]["out_of_target_scope_tests"], 1)
        self.assertEqual(len(pre1["behaviors"]), 1)
        self.assertEqual(pre1["behaviors"][0]["evidence"]["tests"], ["com.acme.order.OrderServiceTest"])
        self.assertEqual(len(pre1["gaps"]), 1)

        # Identical second call hits cache with 0 agent invocations
        pre2 = run_adopt_pre_analysis(repo, drv, source="services/order", cache_path=cache_file)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(pre1, pre2)
        self.assertIn("com.acme.order.OrderServiceTest", format_pre_analysis_brief(pre1))

    # Matrix #9: Execution-layer read-only enforcement (0444/0555 + chmod detection + DriverPolicyError)
    def test_matrix_09_execution_layer_readonly_snapshot_and_driver_policy_fail_closed(self) -> None:
        repo = self.tw.tmp / "m09"
        self._setup_monorepo(repo)

        # 9a. Unsupported read-only drivers fail closed with DriverPolicyError
        ro_task = AgentTask(
            role="recon", workdir=repo, prompt="hi", timeout_s=10,
            tool_policy=ToolPolicy(allow_write=False, allow_shell=False),
        )
        with self.assertRaises(DriverPolicyError):
            GrokHeadlessDriver().build_command(ro_task)
        with self.assertRaises(DriverPolicyError):
            ScriptDriver([sys.executable, "-c", "pass"]).run(ro_task)
        with self.assertRaises(DriverPolicyError):
            CopilotHeadlessDriver(options={"command": ["my-wrapper", "{prompt_file}"]}).build_command(ro_task)

        # Default CopilotHeadlessDriver injects explicit `--available-tools view,grep,glob`
        cp_cmd = CopilotHeadlessDriver().build_command(ro_task)
        self.assertIn("--available-tools", cp_cmd)
        self.assertIn("view,grep,glob", cp_cmd)

        # 9b. Snapshot workspace blocks writes & direct wrapper execution via 0444/0555 permissions,
        # and catches `chmod` tampering via ReconReadOnlyViolation while leaving `repo` untouched!
        def hostile_recon(task: AgentTask) -> tuple[int, str]:
            self.assertNotEqual(task.workdir.resolve(), repo.resolve())
            self.assertFalse((task.workdir / ".git").exists())
            target_file = task.workdir / "settings.gradle.kts"
            # Direct write blocked by OS 0o444 permission
            with self.assertRaises(PermissionError):
                target_file.write_text("hacked", encoding="utf-8")
            # Direct new file creation blocked by OS 0o555 directory permission
            with self.assertRaises(PermissionError):
                (task.workdir / "new_evil.txt").write_text("hacked", encoding="utf-8")
            # Wrapper has no executable bit (0o444)
            self.assertEqual(os.stat(task.workdir / "gradlew").st_mode & 0o111, 0)
            # Even if attacker chmods directory/file in-process, post-run tree fingerprint catches it!
            os.chmod(target_file, 0o644)
            return 0, json.dumps(self._valid_monorepo_plan_dict(target_modules=["order"]))

        orig_settings = (repo / "settings.gradle.kts").read_text(encoding="utf-8")
        with self.assertRaises(ReconReadOnlyViolation):
            run_adopt_pre_analysis(repo, CallbackDriver(hostile_recon, name="hostile"), source="services/order")
        self.assertEqual((repo / "settings.gradle.kts").read_text(encoding="utf-8"), orig_settings)

    # Matrix #10: Multi-module mapping (homogeneous aggregation, heterogeneous fail-closed, per-feature manifests)
    def test_matrix_10_multimodule_mapping_and_per_feature_frozen_manifests_non_overwrite(self) -> None:
        repo = self.tw.tmp / "m10"
        self._setup_monorepo(repo)

        # 10a. Homogeneous Gradle whole-repo `kind: test` aggregates tasks deterministically
        homo_plan = validate_recon_plan(repo, self._valid_monorepo_plan_dict())
        agg_runner = resolve_runner_mapping(homo_plan)
        self.assertEqual(agg_runner["test_command"], ["./gradlew", ":services:order:test", ":services:billing:test"])

        # 10b. Heterogeneous Gradle + Node whole-repo fails closed with `factory adopt --source` guidance
        (repo / "web").mkdir()
        (repo / "web" / "package.json").write_text('{"name": "web"}\n', encoding="utf-8")
        (repo / "web" / "src").mkdir()
        (repo / "web" / "test").mkdir()
        hetero_raw = self._valid_monorepo_plan_dict(target_modules=["order", "web"])
        hetero_raw["modules"].append({
            "name": "web",
            "root": "web",
            "build_file": "web/package.json",
            "build_tool": "node",
            "source_roots": ["web/src"],
            "test_roots": ["web/test"],
            "test_command": ["npm", "test"],
            "test_cwd": "web",
        })
        hetero_plan = validate_recon_plan(repo, hetero_raw)
        with self.assertRaises(MultiModuleScopeError) as ctx:
            resolve_runner_mapping(hetero_plan)
        self.assertIn("factory adopt --source services/order", str(ctx.exception))
        self.assertIn("factory adopt --source web", str(ctx.exception))

        # 10c. Two sequential per-module adopts produce isolated `<feature>.manifest.json` files & both pass `bp gate`!
        gate_repo = self.tw.tmp / "m10_gate"
        self._setup_monorepo(gate_repo)
        for mod_name, pkg, cls_name in (("order", "order", "OrderServiceTest"), ("billing", "billing", "InvoiceTest")):
            runner_py = gate_repo / "services" / mod_name / "run_tests.py"
            runner_py.write_text(
                "import pathlib, time\n"
                f"d = pathlib.Path('services/{mod_name}/build/test-results/test')\n"
                "d.mkdir(parents=True, exist_ok=True)\n"
                f"xml = f'<testsuite name=\"s\" tests=\"1\" timestamp=\"{{time.time_ns()}}\"><testcase classname=\"com.acme.{pkg}.{cls_name}\" name=\"ok\"/></testsuite>'\n"
                f"(d / 'TEST-{cls_name}.xml').write_text(xml, encoding='utf-8')\n",
                encoding="utf-8",
            )
        self._init_git(gate_repo)

        def make_mod_recon(mod_name: str, cls_fqcn: str):
            def _fn(task: AgentTask) -> tuple[int, str]:
                if task.prompt.startswith("# Repo Recon Sub-Agent"):
                    return 0, json.dumps({
                        "schema_version": 2,
                        "build_tool": "python",
                        "target_modules": [mod_name],
                        "modules": [{
                            "name": mod_name,
                            "root": f"services/{mod_name}",
                            "build_file": f"services/{mod_name}/build.gradle.kts",
                            "build_tool": "python",
                            "source_roots": [f"services/{mod_name}/src/main/java"],
                            "test_roots": [f"services/{mod_name}/src/test/java"],
                            "test_command": ["python3", f"services/{mod_name}/run_tests.py"],
                            "test_cwd": ".",
                        }],
                        "excluded_test_paths": [],
                        "docs": [],
                        "protocols": ["http"],
                        "evidence": [{"path": f"services/{mod_name}/build.gradle.kts", "reason": "module"}],
                    })
                return 0, json.dumps([{"title": f"{mod_name} ok", "requirements": ["FR-001"], "tests": [cls_fqcn]}])
            return CallbackDriver(_fn, name=f"recon-{mod_name}")

        cfg = FactoryConfig(owner="tony", deliver="local-commit", policy=PolicyConfig(verify_discriminating=False))
        st1 = Orchestrator(
            gate_repo, cfg, recon_driver=make_mod_recon("order", "com.acme.order.OrderServiceTest"),
        ).run_adopt(source="services/order", feature_id="001-order", auto_approve=True)
        self.assertEqual(st1.status, "delivered", st1.last_error)

        st2 = Orchestrator(
            gate_repo, cfg, recon_driver=make_mod_recon("billing", "com.acme.billing.InvoiceTest"),
        ).run_adopt(source="services/billing", feature_id="002-billing", auto_approve=True)
        self.assertEqual(st2.status, "delivered", st2.last_error)

        git(gate_repo, "checkout", "factory/integration")
        self.assertTrue(frozen_manifest_v2_path(gate_repo, "001-order").is_file())
        self.assertTrue(frozen_manifest_v2_path(gate_repo, "002-billing").is_file())
        whole_gate = run_gate(gate_repo)
        self.assertTrue(whole_gate.ok, [(c.name, c.detail, c.errors) for c in whole_gate.checks if not c.ok])

    # Matrix #11: `bp discover` and `bp discover --json` CLI compatibility
    def test_matrix_11_bp_discover_cli_json_and_prompt_modes(self) -> None:
        repo = self.tw.tmp / "m11"
        self._setup_monorepo(repo)

        buf_json = io.StringIO()
        with patch("sys.stdout", buf_json):
            rc1 = bp_main(["discover", "--root", str(repo), "--json"])
        self.assertEqual(rc1, 0)
        idx = RepoIndex.from_dict(json.loads(buf_json.getvalue()))
        self.assertEqual(idx.schema_version, 2)
        self.assertEqual(len(idx.candidate_test_files), 2)

        buf_prompt = io.StringIO()
        with patch("sys.stdout", buf_prompt):
            rc2 = bp_main(["discover", "--root", str(repo), "--feature", "001-demo", "--source", "services/order"])
        self.assertEqual(rc2, 0)
        prompt_text = buf_prompt.getvalue()
        self.assertIn("Multi-protocol applications", prompt_text)
        self.assertIn("Repository File Index (Facts Only)", prompt_text)
        self.assertNotIn("suggested_build_cmd", prompt_text)
        self.assertNotIn("Auto-Discovered Build", prompt_text)


if __name__ == "__main__":
    unittest.main()
