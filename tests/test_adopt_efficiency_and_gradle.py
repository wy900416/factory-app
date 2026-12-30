"""Tests for deterministic build/report discovery, audit scoping/caching, Gradle limits, and targeted adopt repair."""

from __future__ import annotations

import json
import os
import stat
import unittest
from pathlib import Path

from bpack.contracts import load_contract
from bpack.discovery import discover_business_surface, format_discovered_surface_markdown
from bpack.runner import _resolve_max_workers, apply_gradle_settings, ensure_contract_built
from bpack.test_adapter import (
    audit_cache_stats,
    audit_mapped_tests,
    clear_audit_cache,
    run_test_adapter,
)
from factory.config import BudgetsConfig, ConfigError, FactoryConfig, PolicyConfig, init_config_file, load_config
from factory.drivers.mock import CallbackDriver
from factory.gate import GateRunner
from factory.orchestrator import Orchestrator
from tests.helpers import TempWorkspace, init_git_repo


def _make_executable(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _junit_xml(classname: str, method: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<testsuite name="suite" tests="1" failures="0" errors="0" skipped="0">\n'
        f'  <testcase classname="{classname}" name="{method}" time="0.01"/>\n'
        '</testsuite>\n'
    )


class AdoptEfficiencyAndGradleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()
        clear_audit_cache()

    def tearDown(self) -> None:
        clear_audit_cache()
        self.tw.cleanup()

    def _write_boundary(self, repo: Path, system: str, upstream: list[dict], *, outcomes: dict[str, str] | None = None) -> None:
        b_dir = repo / "specs" / "systems"
        b_dir.mkdir(parents=True, exist_ok=True)
        import yaml

        doc = {
            "system": system,
            "version": 1,
            "owner": "team",
            "declared_at": "2026-01-01",
            "faces": {
                "upstream": upstream,
                "user": [{"surface": "api", "observables": ["exit_code", "stdout", "stderr", "status", "body"]}],
                "downstream": [],
            },
            "outcomes": outcomes or {"ok": "request succeeded"},
            "state": {"files": {"mode": "read-only", "paths": "none", "reset": "none"}},
            "env": {"clock": {"mode": "real"}, "network": "none"},
            "comparators": [
                {"path": "status", "mode": "exact"},
                {"path": "body", "mode": "exact"},
            ],
            "exclude": [],
            "unknowns": [],
        }
        (b_dir / f"{system}.boundary.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    def test_gradle_monorepo_build_jar_and_multidir_junit_autodiscovery(self) -> None:
        repo = self.tw.tmp / "gradle-mono"
        svc = repo / "services" / "order-app"
        (svc / "src" / "main" / "java" / "com" / "acme").mkdir(parents=True)
        (svc / "src" / "test" / "java" / "com" / "acme").mkdir(parents=True)
        (repo / "settings.gradle.kts").write_text('include(":services:order-app")\n', encoding="utf-8")
        (svc / "build.gradle.kts").write_text(
            'plugins {\n  id("org.springframework.boot") version "3.2.0"\n}\n'
            'tasks.register<Test>("integrationTest") {}\n',
            encoding="utf-8",
        )
        (svc / "src" / "main" / "java" / "com" / "acme" / "OrderController.java").write_text(
            '@RestController\nclass OrderController {\n'
            '  @PostMapping("/orders")\n  String createOrder() { return "ok"; }\n'
            '  @GetMapping("/orders/{id}")\n  String getOrder() { return "ok"; }\n'
            '}\n',
            encoding="utf-8",
        )
        (svc / "src" / "test" / "java" / "com" / "acme" / "OrderUnitTest.java").write_text(
            'package com.acme;\nclass OrderUnitTest {\n'
            '  @Test void createsOrder() { assertEquals(200, post("/orders")); }\n'
            '}\n',
            encoding="utf-8",
        )
        (svc / "src" / "test" / "java" / "com" / "acme" / "OrderIT.java").write_text(
            'package com.acme;\nclass OrderIT {\n'
            '  @Test void fetchesOrder() { assertEquals(200, get("/orders/42")); }\n'
            '}\n',
            encoding="utf-8",
        )
        argv_log = repo / "gradlew.argv.log"
        _make_executable(
            repo / "gradlew",
            "#!/usr/bin/env python3\n"
            "import sys, pathlib\n"
            f"log = pathlib.Path({str(argv_log)!r})\n"
            "with log.open('a', encoding='utf-8') as f:\n"
            "    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
            "mod = pathlib.Path('services/order-app')\n"
            "if any('bootJar' in a for a in sys.argv[1:]):\n"
            "    libs = mod / 'build' / 'libs'\n"
            "    libs.mkdir(parents=True, exist_ok=True)\n"
            "    (libs / 'order-app-0.1.0-SNAPSHOT-plain.jar').write_bytes(b'plain')\n"
            "    (libs / 'order-app-0.1.0-SNAPSHOT.jar').write_bytes(b'boot-jar-payload' * 10)\n"
            "if any(':test' in a or a == 'test' for a in sys.argv[1:]):\n"
            "    d1 = mod / 'build' / 'test-results' / 'test'\n"
            "    d2 = mod / 'build' / 'test-results' / 'integrationTest'\n"
            "    d1.mkdir(parents=True, exist_ok=True)\n"
            "    d2.mkdir(parents=True, exist_ok=True)\n"
            f"    (d1 / 'TEST-OrderUnitTest.xml').write_text({_junit_xml('com.acme.OrderUnitTest', 'createsOrder')!r}, encoding='utf-8')\n"
            f"    (d2 / 'TEST-OrderIT.xml').write_text({_junit_xml('com.acme.OrderIT', 'fetchesOrder')!r}, encoding='utf-8')\n",
        )

        surface = discover_business_surface(repo, "services/order-app")
        bi = surface.build_info
        self.assertEqual(bi["build_tool"], "gradle")
        self.assertEqual(bi["wrapper"], "./gradlew")
        self.assertEqual(bi["build_cwd"], ".")
        self.assertEqual(bi["gradle_project_path"], ":services:order-app")
        self.assertEqual(bi["suggested_build_cmd"], ["./gradlew", ":services:order-app:bootJar"])
        self.assertEqual(bi["suggested_test_cmd"], ["./gradlew", ":services:order-app:test"])
        self.assertEqual(bi["extra_test_tasks"], [":services:order-app:integrationTest"])
        md = format_discovered_surface_markdown(surface)
        self.assertIn("Auto-Discovered Build, Wrapper & JUnit Report Settings", md)

        self._write_boundary(
            repo,
            "order-app",
            [{"protocol": "http", "operations": ["POST /orders", "GET /orders/{id}"], "auth": "none"}],
        )
        fdir = repo / "specs" / "001-order-app"
        fdir.mkdir(parents=True)
        (fdir / "behaviors.yaml").write_text(
            "pack: order-app/http\nversion: 1\nboundary: order-app@1\nowner: team\nupdated_at: '2026-01-01'\n"
            "behaviors:\n"
            "  - id: BEH-1\n    title: create order\n    requirements: [FR-001]\n"
            "    verifier: test-adapter\n    operation: POST /orders\n    tests: ['OrderUnitTest#createsOrder']\n"
            "    given: payload\n    when: post\n    then: created\n    comparators: [status, body]\n    since: order-app/http@1\n"
            "  - id: BEH-2\n    title: get order\n    requirements: [FR-002]\n"
            "    verifier: test-adapter\n    operation: GET /orders/{id}\n    tests: ['OrderIT#fetchesOrder']\n"
            "    given: id\n    when: get\n    then: found\n    comparators: [status, body]\n    since: order-app/http@1\n",
            encoding="utf-8",
        )
        (fdir / "runner.yaml").write_text(
            "root: services/order-app\n"
            "build_cwd: .\n"
            "build: ['./gradlew', ':services:order-app:bootJar']\n"
            "source: 'build/libs/*.jar'\n"
            "interpreter: ['java', '-jar']\n"
            "gradle_max_workers: 2\n"
            "gradle_no_daemon: true\n"
            "test_cwd: .\n"
            "test_command: ['./gradlew', ':services:order-app:test']\n",
            encoding="utf-8",
        )

        contract = load_contract(repo, fdir)
        self.assertIsNotNone(contract)
        assert contract is not None
        self.assertEqual(contract.errors, [])

        built = ensure_contract_built(contract, repo)
        self.assertEqual(built.name, "order-app-0.1.0-SNAPSHOT.jar")
        self.assertNotIn("plain", built.name)

        # Missing versioned JAR filename also auto-resolves to the single runnable JAR.
        contract.runner["source"] = "build/libs/order-app.jar"
        self.assertEqual(contract.resolve_source_path(repo).name, "order-app-0.1.0-SNAPSHOT.jar")

        # Pointing accidentally at *-plain.jar resolves to the runnable sibling JAR.
        contract.runner["source"] = "build/libs/order-app-0.1.0-SNAPSHOT-plain.jar"
        self.assertEqual(contract.resolve_source_path(repo).name, "order-app-0.1.0-SNAPSHOT.jar")

        rep = run_test_adapter(contract, repo)
        self.assertTrue(rep.ok, rep.detail)
        self.assertEqual(rep.total, 2)
        self.assertEqual(set(rep.verified_behaviors), {"BEH-1", "BEH-2"})

        logged_lines = argv_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(logged_lines), 2)
        for line in logged_lines:
            self.assertIn("--max-workers=2", line)
            self.assertIn("--no-daemon", line)

    def test_maven_wrapper_and_shaded_original_jar_exclusion(self) -> None:
        repo = self.tw.tmp / "maven-mono"
        mod = repo / "modules" / "billing"
        (mod / "src" / "main" / "java" / "com" / "acme").mkdir(parents=True)
        (mod / "src" / "test" / "java" / "com" / "acme").mkdir(parents=True)
        (mod / "target" / "surefire-reports").mkdir(parents=True)
        (mod / "target" / "failsafe-reports").mkdir(parents=True)
        (repo / "pom.xml").write_text("<project><modules><module>modules/billing</module></modules></project>\n", encoding="utf-8")
        (mod / "pom.xml").write_text("<project><artifactId>billing</artifactId></project>\n", encoding="utf-8")
        (mod / "target" / "original-billing-1.0.jar").write_bytes(b"orig")
        (mod / "target" / "billing-1.0-sources.jar").write_bytes(b"src")
        (mod / "target" / "billing-1.0.jar").write_bytes(b"shaded-runnable-jar")
        (mod / "src" / "main" / "java" / "com" / "acme" / "BillingController.java").write_text(
            '@RestController\nclass BillingController { @GetMapping("/invoices") String list() { return "[]"; } }\n',
            encoding="utf-8",
        )
        (mod / "src" / "test" / "java" / "com" / "acme" / "BillingUnitTest.java").write_text(
            'class BillingUnitTest { @Test void unitInvoices() { assertEquals(200, get("/invoices")); } }\n',
            encoding="utf-8",
        )
        (mod / "src" / "test" / "java" / "com" / "acme" / "BillingIT.java").write_text(
            'class BillingIT { @Test void itInvoices() { assertEquals(200, get("/invoices")); } }\n',
            encoding="utf-8",
        )
        _make_executable(
            repo / "mvnw",
            "#!/usr/bin/env python3\n"
            "import pathlib\n"
            "m = pathlib.Path('modules/billing/target')\n"
            f"(m / 'surefire-reports' / 'TEST-BillingUnitTest.xml').write_text({_junit_xml('com.acme.BillingUnitTest', 'unitInvoices')!r}, encoding='utf-8')\n"
            f"(m / 'failsafe-reports' / 'TEST-BillingIT.xml').write_text({_junit_xml('com.acme.BillingIT', 'itInvoices')!r}, encoding='utf-8')\n",
        )

        surface = discover_business_surface(repo, "modules/billing")
        bi = surface.build_info
        self.assertEqual(bi["build_tool"], "maven")
        self.assertEqual(bi["wrapper"], "./mvnw")
        self.assertEqual(bi["build_cwd"], ".")
        self.assertEqual(bi["suggested_build_cmd"], ["./mvnw", "-B", "-pl", "modules/billing", "-am", "-DskipTests", "package"])
        self.assertEqual(bi["suggested_source"], "target/billing-1.0.jar")
        self.assertEqual(bi["junit_report_dirs"], ["target/surefire-reports", "target/failsafe-reports"])

        self._write_boundary(repo, "billing", [{"protocol": "http", "operations": ["GET /invoices"], "auth": "none"}])
        fdir = repo / "specs" / "001-billing"
        fdir.mkdir(parents=True)
        (fdir / "behaviors.yaml").write_text(
            "pack: billing/http\nversion: 1\nboundary: billing@1\nowner: team\nupdated_at: '2026-01-01'\n"
            "behaviors:\n"
            "  - id: BEH-1\n    title: unit list\n    requirements: [FR-001]\n"
            "    verifier: test-adapter\n    operation: GET /invoices\n    tests: ['BillingUnitTest#unitInvoices']\n"
            "    given: seeded\n    when: list\n    then: ok\n    comparators: [status, body]\n    since: billing/http@1\n"
            "  - id: BEH-2\n    title: it list\n    requirements: [FR-002]\n"
            "    verifier: test-adapter\n    operation: GET /invoices\n    tests: ['BillingIT#itInvoices']\n"
            "    given: seeded\n    when: list\n    then: ok\n    comparators: [status, body]\n    since: billing/http@1\n",
            encoding="utf-8",
        )
        (fdir / "runner.yaml").write_text(
            "root: modules/billing\n"
            "source: target/billing.jar\n"
            "interpreter: ['java', '-jar']\n"
            "test_cwd: .\n"
            "test_command: ['./mvnw', '-B', '-pl', 'modules/billing', 'test']\n",
            encoding="utf-8",
        )
        contract = load_contract(repo, fdir)
        assert contract is not None
        self.assertEqual(contract.errors, [])
        self.assertEqual(contract.resolve_source_path(repo).name, "billing-1.0.jar")

        rep = run_test_adapter(contract, repo)
        self.assertTrue(rep.ok, rep.detail)
        self.assertEqual(rep.total, 2)
        self.assertEqual(set(rep.verified_behaviors), {"BEH-1", "BEH-2"})

    def test_monorepo_scoped_audit_and_content_hash_cache_invalidation(self) -> None:
        repo = self.tw.tmp / "cache-mono"
        svc_a = repo / "services" / "svc-a"
        svc_b = repo / "services" / "svc-b"
        (svc_a / "src" / "main" / "java").mkdir(parents=True)
        (svc_a / "src" / "test" / "java").mkdir(parents=True)
        (svc_b / "src" / "test" / "java").mkdir(parents=True)
        test_a = svc_a / "src" / "test" / "java" / "SvcATest.java"
        test_a.write_text(
            'class SvcATest { @Test void checksHealth() { assertEquals(200, get("/items")); } }\n',
            encoding="utf-8",
        )
        test_b = svc_b / "src" / "test" / "java" / "SvcBTest.java"
        test_b.write_text(
            'class SvcBTest { @Test void sibling() { assertEquals(1, 2); } }\n',
            encoding="utf-8",
        )
        self._write_boundary(repo, "svc-a", [{"protocol": "http", "operations": ["GET /items"], "auth": "none"}])
        fdir = repo / "specs" / "001-svc-a"
        fdir.mkdir(parents=True)
        beh_file = fdir / "behaviors.yaml"
        beh_file.write_text(
            "pack: svc-a/http\nversion: 1\nboundary: svc-a@1\nowner: team\nupdated_at: '2026-01-01'\n"
            "behaviors:\n"
            "  - id: BEH-1\n    title: list items\n    requirements: [FR-001]\n"
            "    verifier: test-adapter\n    operation: GET /items\n    tests: ['SvcATest#checksHealth']\n"
            "    given: seeded\n    when: get\n    then: returns items\n    comparators: [status, body]\n    since: svc-a/http@1\n",
            encoding="utf-8",
        )
        (fdir / "runner.yaml").write_text(
            "root: services/svc-a\ntest_command: ['true']\n",
            encoding="utf-8",
        )
        contract = load_contract(repo, fdir)
        assert contract is not None

        cache_dir = self.tw.tmp / "audit-cache"
        old_env = os.environ.get("BP_AUDIT_CACHE_DIR")
        os.environ["BP_AUDIT_CACHE_DIR"] = str(cache_dir)
        try:
            clear_audit_cache()
            # 1. Cold miss
            self.assertEqual(audit_mapped_tests(contract, repo), [])
            self.assertEqual(audit_cache_stats(), {"hits": 0, "misses": 1})

            # 2. Memory hit + unaffected by sibling svc-b edit
            test_b.write_text('class SvcBTest { @Test void changedSibling() {} }\n', encoding="utf-8")
            self.assertEqual(audit_mapped_tests(contract, repo), [])
            self.assertEqual(audit_cache_stats(), {"hits": 1, "misses": 1})

            # 3. Disk cache hit after clearing memory cache (preserving counters via manual dict reset test)
            import bpack.test_adapter as ta
            ta._AUDIT_MEM_CACHE.clear()
            self.assertEqual(audit_mapped_tests(contract, repo), [])
            self.assertEqual(audit_cache_stats(), {"hits": 2, "misses": 1})

            # 4. 1-byte/source edit removing genuine assertion invalidates cache immediately
            test_a.write_text(
                'class SvcATest { @Test void checksHealth() { get("/items"); } }\n',
                encoding="utf-8",
            )
            errs = audit_mapped_tests(contract, repo)
            self.assertTrue(any("no genuine assertions" in e for e in errs), errs)
            self.assertEqual(audit_cache_stats(), {"hits": 2, "misses": 2})

            # 5. Contract edit invalidates cache immediately
            test_a.write_text(
                'class SvcATest { @Test void checksHealth() { assertEquals(200, get("/items")); } }\n',
                encoding="utf-8",
            )
            self.assertEqual(audit_mapped_tests(contract, repo), [])
            contract.pack["behaviors"][0]["tests"] = ["SvcATest#missingMethod"]
            errs2 = audit_mapped_tests(contract, repo)
            self.assertTrue(any("not found" in e for e in errs2), errs2)
        finally:
            if old_env is None:
                os.environ.pop("BP_AUDIT_CACHE_DIR", None)
            else:
                os.environ["BP_AUDIT_CACHE_DIR"] = old_env

    def test_gradle_worker_limits_and_runner_max_workers(self) -> None:
        old_env = {k: os.environ.get(k) for k in ("BP_GRADLE_MAX_WORKERS", "BP_GRADLE_NO_DAEMON", "BP_MAX_WORKERS")}
        try:
            os.environ["BP_GRADLE_MAX_WORKERS"] = "3"
            os.environ["BP_GRADLE_NO_DAEMON"] = "1"
            os.environ["BP_MAX_WORKERS"] = "2"

            # Env defaults applied for Gradle
            self.assertEqual(
                apply_gradle_settings(["./gradlew", ":svc:test"]),
                ["./gradlew", ":svc:test", "--max-workers=3", "--no-daemon"],
            )
            # runner.yaml overrides env and avoids duplicates
            self.assertEqual(
                apply_gradle_settings(
                    ["./gradlew", "test", "--max-workers=4"],
                    {"gradle_max_workers": 2, "gradle_no_daemon": False},
                ),
                ["./gradlew", "test", "--max-workers=4"],
            )
            # Non-Gradle untouched
            self.assertEqual(apply_gradle_settings(["mvn", "-B", "test"]), ["mvn", "-B", "test"])
            self.assertEqual(apply_gradle_settings(["pytest", "-q"]), ["pytest", "-q"])

            # Trace worker concurrency capping
            self.assertEqual(_resolve_max_workers(10, None, None), 2)
            self.assertEqual(_resolve_max_workers(10, None, {"max_workers": 1}), 1)
            self.assertEqual(_resolve_max_workers(10, 4, {"max_workers": 1}), 4)
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        # FactoryConfig round-trip + validation + GateRunner env propagation
        repo = self.tw.tmp / "cfg-repo"
        repo.mkdir()
        init_config_file(repo, owner="tony")
        cfg_text = (repo / "factory.yaml").read_text(encoding="utf-8")
        cfg_text = cfg_text.replace("gradle_max_workers: null", "gradle_max_workers: 2")
        cfg_text = cfg_text.replace("gradle_no_daemon: false", "gradle_no_daemon: true")
        cfg_text = cfg_text.replace("runner_max_workers: null", "runner_max_workers: 1")
        (repo / "factory.yaml").write_text(cfg_text, encoding="utf-8")
        cfg = load_config(repo)
        self.assertEqual(cfg.policy.gradle_max_workers, 2)
        self.assertTrue(cfg.policy.gradle_no_daemon)
        self.assertEqual(cfg.policy.runner_max_workers, 1)

        gate = GateRunner(
            gradle_max_workers=cfg.policy.gradle_max_workers,
            gradle_no_daemon=cfg.policy.gradle_no_daemon,
            runner_max_workers=cfg.policy.runner_max_workers,
            audit_cache_dir=self.tw.tmp / "gate-audit-cache",
        )
        env = gate._trusted_env()
        self.assertEqual(env["BP_GRADLE_MAX_WORKERS"], "2")
        self.assertEqual(env["BP_GRADLE_NO_DAEMON"], "1")
        self.assertEqual(env["BP_MAX_WORKERS"], "1")
        self.assertEqual(env["BP_AUDIT_CACHE_DIR"], str((self.tw.tmp / "gate-audit-cache").resolve()))

        (repo / "factory.yaml").write_text(
            "owner: tony\npolicy:\n  gradle_max_workers: 0\n",
            encoding="utf-8",
        )
        with self.assertRaises(ConfigError):
            load_config(repo)

    def test_adopt_retry_preserves_attempt1_interfaces_and_uses_targeted_repair_prompt(self) -> None:
        repo = init_git_repo(self.tw.tmp / "adopt-mono")
        app_dir = repo / "src" / "main" / "java" / "com" / "acme"
        app_dir.mkdir(parents=True)
        (app_dir / "OrderApp.java").write_text(
            '@RestController\nclass OrderApp {\n'
            '  @PostMapping("/orders")\n  String create() { return "ok"; }\n'
            '  @KafkaListener(topics = "orders.created")\n  void onOrder(String msg) {}\n'
            '}\n',
            encoding="utf-8",
        )
        from tests.helpers import git
        git(repo, "add", ".")
        git(repo, "commit", "-m", "add multi-protocol app")

        prompts: list[str] = []
        attempts = {"n": 0}

        def _write_full_contract(wt: Path, fid: str, *, include_kafka: bool, valid_corpus: bool) -> None:
            import yaml

            upstream = [{"protocol": "http", "operations": ["POST /orders"], "auth": "none"}]
            if include_kafka:
                upstream.append({"protocol": "kafka", "operations": ["orders.created"], "auth": "none"})
            bdoc = {
                "system": "order-app",
                "version": 1,
                "owner": "tony",
                "declared_at": "2026-01-01",
                "faces": {
                    "upstream": upstream,
                    "user": [{"surface": "api", "observables": ["status", "body"]}],
                    "downstream": [],
                },
                "outcomes": {"ok": "handled"},
                "state": {"files": {"mode": "read-only", "paths": "none", "reset": "none"}},
                "env": {"clock": {"mode": "real"}, "network": "none"},
                "comparators": [{"path": "status", "mode": "exact"}, {"path": "body", "mode": "exact"}],
                "exclude": [],
                "unknowns": [],
            }
            (wt / "specs" / "systems").mkdir(parents=True, exist_ok=True)
            (wt / "specs" / "systems" / "order-app.boundary.yaml").write_text(
                yaml.safe_dump(bdoc, sort_keys=False), encoding="utf-8"
            )
            fdir = wt / "specs" / fid
            fdir.mkdir(parents=True, exist_ok=True)
            behs = [
                {
                    "id": "BEH-1",
                    "title": "create order",
                    "requirements": ["FR-001"],
                    "examples": ["TR-0001"],
                    "given": "valid order",
                    "when": "POST /orders",
                    "then": "returns ok",
                    "comparators": ["status", "body"],
                    "invariants": [],
                    "since": "order-app/main@1",
                },
            ]
            if include_kafka:
                behs.append({
                    "id": "BEH-2",
                    "title": "consume order event",
                    "requirements": ["FR-002"],
                    "examples": ["TR-0002"],
                    "given": "order event",
                    "when": "orders.created consumed",
                    "then": "processed",
                    "comparators": ["status", "body"],
                    "invariants": [],
                    "since": "order-app/main@1",
                })
            (fdir / "behaviors.yaml").write_text(
                yaml.safe_dump({
                    "pack": "order-app/main",
                    "version": 1,
                    "boundary": "order-app@1",
                    "owner": "tony",
                    "updated_at": "2026-01-01",
                    "behaviors": behs,
                }, sort_keys=False),
                encoding="utf-8",
            )
            if valid_corpus:
                lines = [
                    json.dumps({
                        "id": "TR-0001", "behavior": "BEH-1", "boundary": "order-app@1", "outcome": "ok",
                        "inbound": {"method": "POST", "path": "/orders", "body": {"id": 1}},
                        "state": {"paths": []}, "env": {"clock": "2026-01-01T00:00:00Z"},
                        "outbound": {"status": 200, "body": "ok"}, "source": "hand",
                    }),
                ]
                if include_kafka:
                    lines.append(json.dumps({
                        "id": "TR-0002", "behavior": "BEH-2", "boundary": "order-app@1", "outcome": "ok",
                        "inbound": {"topic": "orders.created", "value": {"id": 1}},
                        "state": {"paths": []}, "env": {"clock": "2026-01-01T00:00:00Z"},
                        "outbound": {"status": 200, "body": "ok"}, "source": "hand",
                    }))
                (fdir / "corpus.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
            else:
                # Broken corpus JSONL so check_contract fails on Attempt 1.
                (fdir / "corpus.jsonl").write_text('{"id": "TR-0001", "behavior": "BEH-1"}\n', encoding="utf-8")
            (fdir / "runner.yaml").write_text(
                "source: src/main/java/com/acme/OrderApp.java\nroot: .\n",
                encoding="utf-8",
            )

        def contract_fn(task):
            attempts["n"] += 1
            prompts.append(task.prompt)
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            if attempts["n"] == 1:
                # Attempt 1 discovers both http + kafka, but has a corpus schema error.
                _write_full_contract(task.workdir, fid, include_kafka=True, valid_corpus=False)
                return 0, "attempt 1 draft"
            if attempts["n"] == 2:
                # Attempt 2 drops kafka — early scope ratchet must block scope_shrinking!
                _write_full_contract(task.workdir, fid, include_kafka=False, valid_corpus=True)
                return 0, "attempt 2 dropped kafka"
            # Attempt 3 keeps both http + kafka and fixes corpus schema.
            _write_full_contract(task.workdir, fid, include_kafka=True, valid_corpus=True)
            return 0, "attempt 3 restored both"

        orch = Orchestrator(
            repo,
            FactoryConfig(
                owner="tony",
                bp_home=None,
                deliver="local-commit",
                budgets=BudgetsConfig(contract_attempts=4, coding_attempts=2, stuck_repeat_limit=3),
                policy=PolicyConfig(verify_discriminating=False, gradle_max_workers=2),
            ),
            contract_driver=CallbackDriver(contract_fn, name="mock-adopt"),
        )
        # Stub only live baseline replay execution after check_contract so we test loop/prompt/ratchet cleanly.
        real_replay = orch._run_adopt_baseline_replay
        seen_shrink = {"hit": False}

        def wrapped_replay(state, wt, attempt):
            # Trigger scope ratchet directly; short-circuit live JVM execution once scope passes.
            shrink = orch._check_and_update_scope_ratchet(state, wt)
            if shrink:
                seen_shrink["hit"] = True
                from factory.feedback import summarize_coverage_failure
                return (
                    "scope_shrinking",
                    summarize_coverage_failure("scope_shrinking", errors=shrink, max_bytes=4096),
                )
            return None

        orch._run_adopt_baseline_replay = wrapped_replay  # type: ignore[method-assign]
        try:
            state = orch.run_adopt(source="src/main/java/com/acme/OrderApp.java")
        finally:
            orch._run_adopt_baseline_replay = real_replay  # type: ignore[method-assign]

        self.assertEqual(state.status, "waiting_human", state.last_error)
        self.assertEqual(state.escalation_reason, "chg_approval")
        self.assertEqual(attempts["n"], 3)
        self.assertTrue(seen_shrink["hit"], "expected early scope ratchet to block dropping kafka")

        # Attempt 1 used full adopt.md discovery prompt.
        self.assertIn("# Factory Contract Discovery Task (ADOPT Mode)", prompts[0])
        self.assertIn("## Valid Worked Example", prompts[0])

        # Attempt 2+ switched to targeted adopt_repair.md without full rediscovery worked example.
        for repair_prompt in prompts[1:]:
            self.assertIn("# Factory Targeted Contract Repair Task (ADOPT Mode — Attempt", repair_prompt)
            self.assertNotIn("## Valid Worked Example", repair_prompt)
            self.assertIn("Established Interface & Contract Inventory", repair_prompt)
            self.assertIn("POST /orders", repair_prompt)
            self.assertIn("orders.created", repair_prompt)
            self.assertIn("`http`", repair_prompt)
            self.assertIn("`kafka`", repair_prompt)

        # Persisted metadata captured preserved_interfaces early.
        preserved = state.metadata.get("preserved_interfaces") or {}
        self.assertEqual(set(preserved.get("locked_protocols") or ()), {"http", "kafka"})


if __name__ == "__main__":
    unittest.main()
