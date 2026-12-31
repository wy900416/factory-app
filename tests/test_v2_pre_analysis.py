"""Tests for Pre-Analysis Small-Agent pipeline (Recon + Parallel Test-Mappers + Grounding + Cache)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

from factory.adopt import (
    extract_json_payload,
    format_pre_analysis_brief,
    run_adopt_pre_analysis,
    validate_recon_plan,
)
from factory.config import BudgetsConfig, FactoryConfig, PolicyConfig, load_config
from factory.drivers.base import AgentTask
from factory.drivers.mock import CallbackDriver
from factory.orchestrator import Orchestrator
from tests.helpers import TempWorkspace, git


class TestPreAnalysisSmallAgents(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()

    def tearDown(self) -> None:
        self.tw.cleanup()

    def _setup_nonstandard_monorepo(self, repo: Path) -> None:
        (repo / ".github" / "workflows").mkdir(parents=True)
        (repo / ".github" / "workflows" / "ci.yml").write_text(
            "name: CI\njobs:\n  build:\n    steps:\n"
            "      - run: ./gradlew :services:order:customBootDist :services:order:functionalTest\n",
            encoding="utf-8",
        )
        (repo / "gradlew").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (repo / "settings.gradle.kts").write_text(
            'include(":services:order", ":services:billing")\n', encoding="utf-8"
        )

        # Module 1: services/order (1 real test + 1 smoke-only contextLoads test)
        order_main = repo / "services" / "order" / "src" / "main" / "java" / "com" / "acme" / "order"
        order_test = repo / "services" / "order" / "src" / "test" / "java" / "com" / "acme" / "order"
        order_main.mkdir(parents=True)
        order_test.mkdir(parents=True)
        (repo / "services" / "order" / "build.gradle.kts").write_text(
            'plugins { id("acme.custom-conventions") }\n', encoding="utf-8"
        )
        (order_main / "OrderService.java").write_text("package com.acme.order;\npublic class OrderService {}\n", encoding="utf-8")
        (order_test / "OrderServiceTest.java").write_text(
            "package com.acme.order;\n"
            "import org.junit.jupiter.api.Test;\n"
            "public class OrderServiceTest {\n"
            "  @InjectMocks OrderService orderService;\n"
            "  @MockBean PaymentClient paymentClient;\n"
            "  @Test void createsOrderIdempotently() {}\n"
            "  @Test void cancelsActiveOrder() {}\n"
            "}\n",
            encoding="utf-8",
        )
        (order_test / "OrderAppSmokeTest.java").write_text(
            "package com.acme.order;\n"
            "import org.junit.jupiter.api.Test;\n"
            "@SpringBootTest\n"
            "public class OrderAppSmokeTest {\n"
            "  @Test void contextLoads() {}\n"
            "}\n",
            encoding="utf-8",
        )

        # Module 2: services/billing
        bill_test = repo / "services" / "billing" / "src" / "test" / "java" / "com" / "acme" / "billing"
        bill_test.mkdir(parents=True)
        (repo / "services" / "billing" / "build.gradle.kts").write_text("", encoding="utf-8")
        (bill_test / "InvoiceTest.java").write_text(
            "package com.acme.billing;\n"
            "import org.junit.jupiter.api.Test;\n"
            "public class InvoiceTest {\n"
            "  @Test void issuesInvoice() {}\n"
            "}\n",
            encoding="utf-8",
        )

    def test_example_yaml_is_valid_v2_config(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        cfg = load_config(repo_root, repo_root / "factory.example.yaml")
        self.assertEqual(cfg.drivers.recon, "copilot-headless")
        self.assertTrue(cfg.policy.pre_analyze)
        self.assertEqual(cfg.policy.recon_max_workers, 3)

    def test_extract_json_and_recon_grounding_rejects_hallucinations(self) -> None:
        obj = extract_json_payload("Here is the plan:\n```json\n{\"build_tool\": \"gradle\"}\n```\nDone.")
        self.assertEqual(obj, {"build_tool": "gradle"})

        repo = self.tw.tmp / "ground-repo"
        repo.mkdir()
        (repo / "services" / "order").mkdir(parents=True)
        (repo / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")

        plan, warnings = validate_recon_plan(
            repo,
            {
                "build_tool": "gradle",
                "root": "services/order",
                "build_cwd": ".",
                "build_command": ["./gradlew", ":services:order:customBootDist"],
                "test_cwd": "../escape",
                "test_command": ["./nonexistent-wrapper", "test"],
                "modules": [
                    {"name": "order", "root": "services/order"},
                    {"name": "ghost", "root": "services/ghost"},
                ],
            },
        )
        self.assertEqual(plan["root"], "services/order")
        self.assertEqual(plan["build_command"], ["./gradlew", ":services:order:customBootDist"])
        self.assertNotIn("test_cwd", plan)
        self.assertNotIn("test_command", plan)
        self.assertEqual(plan["modules"], [{"name": "order", "root": "services/order"}])
        self.assertEqual(len(warnings), 3)

    def test_recon_and_parallel_mappers_strip_smoke_and_hallucinated_selectors(self) -> None:
        repo = self.tw.tmp / "mono"
        repo.mkdir()
        self._setup_nonstandard_monorepo(repo)
        seen_tasks: list[AgentTask] = []

        def small_agent_fn(task: AgentTask) -> tuple[int, str]:
            seen_tasks.append(task)
            # Every pre-analysis sub-agent MUST run with read-only & no-shell ToolPolicy!
            self.assertEqual(task.role, "recon")
            self.assertFalse(task.tool_policy.allow_write)
            self.assertFalse(task.tool_policy.allow_shell)

            if task.prompt.startswith("# Repo Recon Sub-Agent"):
                # Verify CI workflow snippet was fed to Recon Agent
                self.assertIn("customBootDist", task.prompt)
                return 0, json.dumps({
                    "build_tool": "gradle",
                    "root": ".",
                    "build_cwd": ".",
                    "build_command": ["./gradlew", ":services:order:customBootDist"],
                    "test_cwd": ".",
                    "test_command": ["./gradlew", ":services:order:test", ":services:order:functionalTest"],
                    "protocols": ["http"],
                    "modules": [
                        {"name": "order", "root": "services/order"},
                        {"name": "billing", "root": "services/billing"},
                    ],
                })

            if "`order`" in task.prompt:
                # Verify SUT clues and [smoke-only] tag appear in Mapper prompt
                self.assertIn("[smoke-only]", task.prompt)
                self.assertIn("@InjectMocks OrderService", task.prompt)
                return 0, (
                    "```json\n"
                    + json.dumps([
                        {
                            "title": "Create order idempotently",
                            "requirements": ["FR-001"],
                            "tests": [
                                "com.acme.order.OrderServiceTest#createsOrderIdempotently",
                                "com.acme.order.HallucinatedTest#nope",
                            ],
                        },
                        {
                            "title": "Fake behavior backed only by smoke test",
                            "requirements": ["FR-002"],
                            "tests": ["com.acme.order.OrderAppSmokeTest#contextLoads"],
                        },
                    ])
                    + "\n```"
                )

            return 0, json.dumps([
                {
                    "title": "Issue billing invoice",
                    "requirements": ["FR-003"],
                    "tests": ["com.acme.billing.InvoiceTest#issuesInvoice"],
                }
            ])

        cache_file = self.tw.tmp / "cache" / "pre-analysis.json"
        drv = CallbackDriver(small_agent_fn, name="small-recon")
        pre = run_adopt_pre_analysis(repo, drv, source=".", cache_path=cache_file, max_workers=2)

        # 1 Recon call + 2 parallel Module Mapper calls = 3 total calls
        self.assertEqual(len(seen_tasks), 3)
        self.assertTrue(cache_file.is_file())

        # HallucinatedTest was stripped; smoke-only behavior became a GAP!
        behs = pre["behaviors"]
        self.assertEqual(len(behs), 2)
        mapped_tests = {b["title"]: b["evidence"]["tests"] for b in behs}
        self.assertEqual(
            mapped_tests["Create order idempotently"],
            ["com.acme.order.OrderServiceTest#createsOrderIdempotently"],
        )
        self.assertEqual(
            mapped_tests["Issue billing invoice"],
            ["com.acme.billing.InvoiceTest#issuesInvoice"],
        )
        self.assertEqual(len(pre["gaps"]), 1)
        self.assertEqual(pre["gaps"][0]["title"], "Fake behavior backed only by smoke test")

        # Second invocation hits disk cache with ZERO additional agent calls!
        pre_cached = run_adopt_pre_analysis(repo, drv, source=".", cache_path=cache_file)
        self.assertEqual(len(seen_tasks), 3)
        self.assertEqual(pre_cached, pre)

        brief = format_pre_analysis_brief(pre)
        self.assertIn("customBootDist", brief)
        self.assertIn("OrderServiceTest#createsOrderIdempotently", brief)
        self.assertIn("[GAP]", brief)

    def test_orchestrator_adopt_runs_pre_analysis_once_and_reuses_cache_on_retry(self) -> None:
        repo = self.tw.tmp / "orch-repo"
        repo.mkdir()
        self._setup_nonstandard_monorepo(repo)
        (repo / "fake_junit.py").write_text(
            "import pathlib, time\n"
            "d = pathlib.Path('services/order/build/test-results/test')\n"
            "d.mkdir(parents=True, exist_ok=True)\n"
            "(d / 'TEST-OrderServiceTest.xml').write_text(\n"
            "  f'<testsuite name=\"s\" tests=\"2\" timestamp=\"{time.time_ns()}\">'\n"
            "  '<testcase classname=\"com.acme.order.OrderServiceTest\" name=\"createsOrderIdempotently\"/>'\n"
            "  '<testcase classname=\"com.acme.order.OrderServiceTest\" name=\"cancelsActiveOrder\"/>'\n"
            "  '</testsuite>', encoding='utf-8')\n",
            encoding="utf-8",
        )
        git(repo, "init", "-b", "main")
        git(repo, "config", "user.email", "t@example.com")
        git(repo, "config", "user.name", "T")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "init nonstandard monorepo")

        recon_calls = {"n": 0}
        contract_prompts: list[str] = []

        def recon_fn(task: AgentTask) -> tuple[int, str]:
            recon_calls["n"] += 1
            if task.prompt.startswith("# Repo Recon Sub-Agent"):
                return 0, json.dumps({
                    "build_tool": "gradle",
                    "root": "services/order",
                    "test_cwd": ".",
                    "test_command": [sys.executable, "fake_junit.py"],
                    "modules": [{"name": "order", "root": "services/order"}],
                })
            return 0, json.dumps([
                {
                    "title": "Create order idempotently",
                    "requirements": ["FR-001"],
                    "tests": ["com.acme.order.OrderServiceTest#createsOrderIdempotently"],
                }
            ])

        def contract_fn(task: AgentTask) -> tuple[int, str]:
            contract_prompts.append(task.prompt)
            attempt = len(contract_prompts)
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            (task.workdir / "specs" / "systems").mkdir(parents=True, exist_ok=True)
            (task.workdir / "specs" / "systems" / "order.boundary.yaml").write_text(
                yaml.safe_dump({
                    "system": "order", "owner": "tony", "version": 1, "declared_at": "2026-12-31",
                    "faces": {
                        "upstream": [{"protocol": "http", "operations": ["POST /orders"]}],
                        "user": [{"surface": "api", "observables": ["status"]}],
                        "downstream": [],
                    },
                    "outcomes": {"ok": "created"},
                    "state": {"files": {"mode": "read-only", "paths": "none"}},
                    "env": {"clock": "fixed"},
                    "comparators": [{"path": "status", "mode": "exact"}],
                    "unknowns": [],
                }),
                encoding="utf-8",
            )
            fdir = task.workdir / "specs" / fid
            # Attempt 1 intentionally omits `behaviors` title to trigger Attempt 2 repair!
            beh_item = (
                {"id": "BEH-001", "requirements": ["FR-001"], "evidence": {"kind": "test", "tests": ["com.acme.order.OrderServiceTest#createsOrderIdempotently"]}}
                if attempt == 1
                else {"id": "BEH-001", "title": "Create order idempotently", "requirements": ["FR-001"], "evidence": {"kind": "test", "tests": ["com.acme.order.OrderServiceTest#createsOrderIdempotently"]}}
            )
            (fdir / "behaviors.yaml").write_text(
                yaml.safe_dump({
                    "pack": "order/core", "version": 1, "boundary": "order@1",
                    "owner": "tony", "updated_at": "2026-12-31", "behaviors": [beh_item],
                }),
                encoding="utf-8",
            )
            (fdir / "corpus.jsonl").write_text("", encoding="utf-8")
            (fdir / "runner.yaml").write_text(
                yaml.safe_dump({"root": "services/order", "test_cwd": ".", "test_command": [sys.executable, "fake_junit.py"]}),
                encoding="utf-8",
            )
            return 0, f"contract attempt {attempt}"

        cfg = FactoryConfig(
            owner="tony",
            deliver="local-commit",
            budgets=BudgetsConfig(contract_attempts=3, coding_attempts=2, stuck_repeat_limit=3),
            policy=PolicyConfig(verify_discriminating=False, pre_analyze=True),
        )
        orch = Orchestrator(
            repo,
            cfg,
            recon_driver=CallbackDriver(recon_fn, name="mock-recon"),
            contract_driver=CallbackDriver(contract_fn, name="mock-contract"),
        )
        done = orch.run_adopt(source="services/order", auto_approve=True)
        self.assertEqual(done.status, "delivered", done.last_error)

        # Contract loop ran 2 attempts, while pre-analysis small agents ran ONLY ONCE (1 Recon + 1 Mapper = 2 calls)!
        self.assertEqual(len(contract_prompts), 2)
        self.assertEqual(recon_calls["n"], 2)
        for p in contract_prompts:
            self.assertIn("Pre-Analysis Brief (Recon & Grounded Test Whitelist)", p)
            self.assertIn("[UNVERIFIED —", p)
            self.assertIn("OrderServiceTest#createsOrderIdempotently", p)


if __name__ == "__main__":
    unittest.main()
