"""Audit regression tests covering CFG-01 and F-01 through F-08."""

from __future__ import annotations

import io
import json
from pathlib import Path
import stat
import sys
import unittest
from unittest.mock import patch

import yaml

from bpack.cli import main as bp_main
from bpack.discovery import discover_test_inventory
from bpack.protect import report as protect_report
from factory.adopt import format_pre_analysis_brief, validate_recon_plan
from factory.cli import main as factory_main
from factory.config import ConfigError, FactoryConfig, PolicyConfig, init_config_file, load_config
from factory.drivers.base import AgentTask
from factory.drivers.mock import CallbackDriver
from factory.escalation import load_escalation
from factory.orchestrator import Orchestrator
from factory.prompts import PROMPTS_DIR
from tests.helpers import TempWorkspace, git, init_git_repo, write_sample_contract


def _make_cfg(repo: Path, *, verify_discriminating: bool = True, pre_analyze: bool = True) -> FactoryConfig:
    return FactoryConfig(
        owner="tony",
        deliver="branch",
        policy=PolicyConfig(
            verify_discriminating=verify_discriminating,
            pre_analyze=pre_analyze,
        ),
        config_path=repo / "factory.yaml",
    )


def _write_junit_runner_script(repo: Path) -> None:
    """Tiny deterministic Python pytest-like runner that emits fresh JUnit XML for `tests/test_*.py`."""
    (repo / "run_py_junit.py").write_text(
        "import importlib.util, pathlib, sys, time, traceback, unittest, xml.etree.ElementTree as ET\n"
        "out_dir = pathlib.Path('build/test-results/test')\n"
        "out_dir.mkdir(parents=True, exist_ok=True)\n"
        "for old in out_dir.glob('*.xml'): old.unlink()\n"
        "loader = unittest.TestLoader()\n"
        "suite = unittest.TestSuite()\n"
        "for p in sorted(pathlib.Path('tests').glob('test_*.py')):\n"
        "    spec = importlib.util.spec_from_file_location(p.stem, p)\n"
        "    mod = importlib.util.module_from_spec(spec)\n"
        "    spec.loader.exec_module(mod)\n"
        "    suite.addTests(loader.loadTestsFromModule(mod))\n"
        "cases = []\n"
        "failed = 0\n"
        "for grp in suite:\n"
        "    for tc in grp:\n"
        "        cls_name = f'{tc.__class__.__module__}.{tc.__class__.__qualname__}'\n"
        "        m_name = tc._testMethodName\n"
        "        res = unittest.TestResult()\n"
        "        tc.run(res)\n"
        "        el = ET.Element('testcase', classname=cls_name, name=m_name, time='0.001')\n"
        "        if res.failures or res.errors:\n"
        "            failed += 1\n"
        "            kind, tb = ('failure', res.failures[0][1]) if res.failures else ('error', res.errors[0][1])\n"
        "            exc_type = 'AssertionError' if res.failures else 'RuntimeError'\n"
        "            for ln in reversed(tb.splitlines()):\n"
        "                s = ln.strip()\n"
        "                if s and not ln.startswith((' ', '-', '+', '?')) and ':' in s:\n"
        "                    cand = s.split(':', 1)[0].strip()\n"
        "                    if cand.isidentifier() or '.' in cand:\n"
        "                        exc_type = cand\n"
        "                        break\n"
        "            sub = ET.SubElement(el, kind, type=exc_type, message=exc_type)\n"
        "            sub.text = tb\n"
        "        cases.append(el)\n"
        "root = ET.Element('testsuite', name='py', tests=str(len(cases)), failures=str(failed), errors='0')\n"
        "for c in cases: root.append(c)\n"
        "xml_path = out_dir / 'TEST-py.xml'\n"
        "ET.ElementTree(root).write(xml_path, encoding='utf-8', xml_declaration=True)\n"
        "sys.exit(1 if failed else 0)\n",
        encoding="utf-8",
    )


class AuditRemediationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()

    def tearDown(self) -> None:
        self.tw.cleanup()

    # ------------------------------------------------------------------
    # CFG-01 (P0): v2 config schema, init output, and migrated copilot options
    # ------------------------------------------------------------------
    def test_cfg01_init_and_migrated_copilot_config_load_cleanly(self) -> None:
        repo = init_git_repo(self.tw.tmp / "cfg-repo")
        cfg_path = init_config_file(repo, owner="asiatech-team")
        raw_text = cfg_path.read_text(encoding="utf-8")
        for removed_v1_key in ("auto_approve_additive", "holdout", "require_holdout"):
            self.assertNotIn(removed_v1_key, raw_text)
        self.assertNotIn("\nsandbox:", raw_text)

        cfg = load_config(repo, cfg_path)
        self.assertEqual(cfg.deliver, "branch")
        self.assertEqual(cfg.drivers.recon, "copilot-headless")
        self.assertTrue(cfg.policy.pre_analyze)

        # Verify legacy v1 keys fail closed, and migrated AsiaTech config with custom copilot launch loads.
        for bad_doc in (
            {"owner": "t", "sandbox": {"enabled": True}},
            {"owner": "t", "holdout": {"dir": ".holdout"}},
            {"owner": "t", "policy": {"auto_approve_additive": True}},
            {"owner": "t", "policy": {"require_holdout": True}},
        ):
            bad_path = repo / "bad-factory.yaml"
            bad_path.write_text(yaml.safe_dump(bad_doc), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(repo, bad_path)

        migrated = repo / "migrated-factory.yaml"
        migrated.write_text(
            yaml.safe_dump({
                "owner": "asiatech-team",
                "deliver": "branch",
                "integration_branch": "factory/integration",
                "drivers": {
                    "contract": "copilot-headless",
                    "coding": "copilot-headless",
                    "recon": "copilot-headless",
                    "options": {
                        "copilot": {
                            "launch": "copilot --model claude-sonnet-4.5",
                        }
                    },
                },
            }),
            encoding="utf-8",
        )
        m_cfg = load_config(repo, migrated)
        self.assertEqual(m_cfg.deliver, "branch")
        self.assertEqual(m_cfg.drivers.recon, "copilot-headless")
        self.assertEqual(m_cfg.drivers.options["copilot"]["launch"], "copilot --model claude-sonnet-4.5")

    # ------------------------------------------------------------------
    # F-01 (P0): Unapproved / invalid / mismatched CHG cannot exempt Tier-2 test edits
    # ------------------------------------------------------------------
    def test_f01_only_valid_accepted_base_chg_with_matching_path_exempts_tier2_edit(self) -> None:
        repo = init_git_repo(self.tw.tmp / "f01-repo")
        test_rel = "src/test/java/com/pt/LegacyReportTest.java"
        other_rel = "src/test/java/com/pt/OtherReportTest.java"
        (repo / test_rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / test_rel).write_text("class LegacyReportTest {}\n", encoding="utf-8")
        (repo / other_rel).write_text("class OtherReportTest {}\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "baseline with existing tier-2 tests")
        base_no_chg = git(repo, "rev-parse", "HEAD").stdout.strip()

        # 1. Missing CHG -> blocked
        (repo / test_rel).write_text("class LegacyReportTest { /* edited */ }\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "candidate edits tier2 without CHG")
        head_no_chg = git(repo, "rev-parse", "HEAD").stdout.strip()
        rep1 = protect_report(repo, base_no_chg, head_no_chg)
        self.assertFalse(rep1.ok())
        self.assertIn(test_rel, rep1.tier2_violations)

        # 2. `proposed` CHG on base with exact matching path -> MUST BE BLOCKED (F-01 repro!)
        git(repo, "reset", "--hard", base_no_chg)
        (repo / "changes").mkdir(exist_ok=True)
        proposed_chg = {
            "change": "CHG-1",
            "pack": "report/core@1",
            "boundary": "report@1",
            "behaviors": ["BEH-001"],
            "status": "proposed",
            "approved_test_edits": [{"path": test_rel, "approved_by": "tony"}],
        }
        (repo / "changes" / "CHG-1.yaml").write_text(yaml.safe_dump(proposed_chg), encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "base with proposed CHG")
        base_proposed = git(repo, "rev-parse", "HEAD").stdout.strip()

        (repo / test_rel).write_text("class LegacyReportTest { /* edited */ }\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "candidate with proposed CHG")
        head_proposed = git(repo, "rev-parse", "HEAD").stdout.strip()
        rep2 = protect_report(repo, base_proposed, head_proposed)
        self.assertEqual(rep2.accepted_change_sources, [])
        self.assertFalse(rep2.ok())
        self.assertIn(test_rel, rep2.tier2_violations)

        # 3. Invalid CHG schema (missing `pack` / `boundary`, even with `status: accepted`) -> BLOCKED
        git(repo, "reset", "--hard", base_no_chg)
        (repo / "changes").mkdir(exist_ok=True)
        (repo / "changes" / "CHG-bad.yaml").write_text(
            yaml.safe_dump({
                "change": "CHG-bad",
                "status": "accepted",
                "approved_test_edits": [{"path": test_rel}],
            }),
            encoding="utf-8",
        )
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "base with malformed accepted CHG")
        base_invalid = git(repo, "rev-parse", "HEAD").stdout.strip()
        (repo / test_rel).write_text("class LegacyReportTest { /* edited */ }\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "candidate on invalid CHG")
        rep3 = protect_report(repo, base_invalid, git(repo, "rev-parse", "HEAD").stdout.strip())
        self.assertFalse(rep3.ok())
        self.assertIn(test_rel, rep3.tier2_violations)

        # 4. Candidate self-writes `accepted` (or `proposed`) CHG on `head` -> BLOCKED
        git(repo, "reset", "--hard", base_no_chg)
        (repo / "changes").mkdir(exist_ok=True)
        (repo / "changes" / "CHG-self.yaml").write_text(
            yaml.safe_dump({**proposed_chg, "change": "CHG-self", "status": "accepted"}),
            encoding="utf-8",
        )
        (repo / test_rel).write_text("class LegacyReportTest { /* self-exempted */ }\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "candidate tries to exempt itself")
        rep4 = protect_report(repo, base_no_chg, git(repo, "rev-parse", "HEAD").stdout.strip())
        self.assertFalse(rep4.ok())
        self.assertIn(test_rel, rep4.tier2_violations)

        # 5. Valid `accepted` CHG on base, but path mismatch -> BLOCKED; exact path -> ALLOWED
        git(repo, "reset", "--hard", base_no_chg)
        (repo / "changes").mkdir(exist_ok=True)
        (repo / "changes" / "CHG-ok.yaml").write_text(
            yaml.safe_dump({**proposed_chg, "change": "CHG-ok", "status": "accepted"}),
            encoding="utf-8",
        )
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "contract commit with accepted CHG for LegacyReportTest")
        base_accepted = git(repo, "rev-parse", "HEAD").stdout.strip()

        # Mismatched edit (`OtherReportTest.java`) is blocked:
        (repo / other_rel).write_text("class OtherReportTest { /* unapproved */ }\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "candidate edits wrong test")
        rep_mismatch = protect_report(repo, base_accepted, git(repo, "rev-parse", "HEAD").stdout.strip())
        self.assertFalse(rep_mismatch.ok())
        self.assertEqual(rep_mismatch.tier2_violations, [other_rel])

        # Exact approved edit (`LegacyReportTest.java`) passes and is recorded in Partition 3:
        git(repo, "reset", "--hard", base_accepted)
        (repo / test_rel).write_text("class LegacyReportTest { /* approved edit */ }\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "candidate edits approved test only")
        rep_ok = protect_report(repo, base_accepted, git(repo, "rev-parse", "HEAD").stdout.strip())
        self.assertTrue(rep_ok.ok(), rep_ok.errors)
        self.assertEqual(rep_ok.accepted_change_sources, ["changes/CHG-ok.yaml"])
        self.assertEqual(rep_ok.tier2_violations, [])
        self.assertEqual(rep_ok.partitions["approved_test_edits"][0]["path"], test_rel)

    # ------------------------------------------------------------------
    # F-02 & F-03 (P0): Nested `src/main/java` source root & Gradle logical project path
    # ------------------------------------------------------------------
    def test_f02_and_f03_nested_source_dir_and_settings_gradle_project_dir_mapping(self) -> None:
        repo = self.tw.tmp / "asiatech"
        repo.mkdir()
        (repo / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")
        (repo / "build.gradle").write_text("plugins { id 'java' }\n", encoding="utf-8")
        (repo / "settings.gradle").write_text(
            "rootProject.name = 'ca-asia.ptpt-AsiaTech'\n"
            "include ':pt-taiwan-reportSubmissionService'\n"
            "project(':pt-taiwan-reportSubmissionService').projectDir = "
            "new File(settingsDir, 'src/application/pt-taiwan-reportSubmissionService')\n"
            "include ':pt-japan-orderService'\n"
            "project(':pt-japan-orderService').projectDir = "
            "file('src/application/pt-japan-orderService')\n",
            encoding="utf-8",
        )

        tw_mod = repo / "src" / "application" / "pt-taiwan-reportSubmissionService"
        tw_mod.mkdir(parents=True, exist_ok=True)
        (tw_mod / "build.gradle").write_text(
            "plugins { id 'org.springframework.boot' version '3.2.0' }\n",
            encoding="utf-8",
        )
        (tw_mod / "src" / "main" / "java" / "com" / "pt" / "tw").mkdir(parents=True)
        (tw_mod / "src" / "main" / "java" / "com" / "pt" / "tw" / "ReportApp.java").write_text(
            "package com.pt.tw;\npublic class ReportApp {}\n", encoding="utf-8",
        )
        tw_test_dir = tw_mod / "src" / "test" / "java" / "com" / "pt" / "tw"
        tw_test_dir.mkdir(parents=True)
        for idx in range(1, 10):
            methods_java = "\n".join(
                f"    @Test void case{m}() {{ org.junit.jupiter.api.Assertions.assertEquals(1, 1); }}"
                for m in range(1, 9 if idx < 9 else 8)
            )
            (tw_test_dir / f"ReportSubmission{idx}Test.java").write_text(
                f"package com.pt.tw;\nimport org.junit.jupiter.api.Test;\n"
                f"class ReportSubmission{idx}Test {{\n{methods_java}\n}}\n",
                encoding="utf-8",
            )

        # Sibling module whose tests MUST NOT leak into Taiwan module discovery
        jp_mod = repo / "src" / "application" / "pt-japan-orderService"
        jp_mod.mkdir(parents=True, exist_ok=True)
        (jp_mod / "build.gradle").write_text("plugins { id 'java' }\n", encoding="utf-8")
        jp_test_dir = jp_mod / "src" / "test" / "java" / "com" / "pt" / "jp"
        jp_test_dir.mkdir(parents=True)
        (jp_test_dir / "JapanOrderTest.java").write_text(
            "package com.pt.jp;\nimport org.junit.jupiter.api.Test;\n"
            "class JapanOrderTest { @Test void jpOnly() {} }\n",
            encoding="utf-8",
        )

        inv_from_mod_root = discover_test_inventory(
            repo, source="src/application/pt-taiwan-reportSubmissionService",
        )
        inv_from_src_main = discover_test_inventory(
            repo, source="src/application/pt-taiwan-reportSubmissionService/src/main/java",
        )

        # F-02: Both entry points discover the exact same 9 classes & 71 methods, excluding sibling modules!
        self.assertEqual(inv_from_src_main["root"], "src/application/pt-taiwan-reportSubmissionService")
        self.assertEqual(inv_from_src_main, inv_from_mod_root)
        self.assertEqual(len(inv_from_src_main["test_classes"]), 9)
        total_methods = sum(len(c["methods"]) for c in inv_from_src_main["test_classes"])
        self.assertEqual(total_methods, 71)
        self.assertTrue(all("JapanOrderTest" not in c["name"] for c in inv_from_src_main["test_classes"]))

        # F-03: Logical Gradle project path is `:pt-taiwan-reportSubmissionService`, NOT `:src:application:...`!
        build = inv_from_src_main["build"]
        self.assertEqual(build["gradle_project_path"], ":pt-taiwan-reportSubmissionService")
        self.assertEqual(build["suggested_build_cmd"], ["./gradlew", ":pt-taiwan-reportSubmissionService:bootJar"])
        self.assertEqual(build["suggested_test_cmd"], ["./gradlew", ":pt-taiwan-reportSubmissionService:test"])

        # Verify `bp discover --json` CLI returns the exact same inventory for `.../src/main/java`
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = bp_main([
                "discover", "--root", str(repo),
                "--source", "src/application/pt-taiwan-reportSubmissionService/src/main/java",
                "--json",
            ])
        self.assertEqual(rc, 0)
        cli_inv = json.loads(buf.getvalue())
        self.assertEqual(len(cli_inv["test_classes"]), 9)
        self.assertEqual(cli_inv["build"]["suggested_test_cmd"], ["./gradlew", ":pt-taiwan-reportSubmissionService:test"])

    # ------------------------------------------------------------------
    # F-04 (P1): Default config (`drivers.recon: None`, `contract: copilot-headless`) triggers Recon
    # ------------------------------------------------------------------
    def test_f04_default_copilot_triggers_recon_explicit_overrides_and_cache_reused(self) -> None:
        repo = init_git_repo(self.tw.tmp / "f04-repo")
        (repo / "tests").mkdir(exist_ok=True)
        (repo / "tests" / "test_app.py").write_text("def test_echo(): assert True\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "add test")

        roles_called: list[tuple[str, str]] = []

        def make_fake_driver(driver_name: str):
            def _fn(task: AgentTask) -> tuple[int, str]:
                roles_called.append((driver_name, task.role))
                if task.role == "recon":
                    if task.prompt.startswith("# Repo Recon Sub-Agent"):
                        return 0, json.dumps({
                            "build_tool": "python",
                            "root": ".",
                            "protocols": ["cli"],
                            "modules": [{"name": "root", "root": "."}],
                        })
                    return 0, json.dumps([
                        {"title": "Echo CLI argument", "requirements": ["FR-001"], "tests": ["tests/test_app.py#test_echo"]}
                    ])
                # Contract agent: fail attempt 1 (missing `title`) to verify attempt 2 reuses `pre-analysis.json` cache!
                contract_calls = sum(1 for _, r in roles_called if r == "contract")
                fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
                write_sample_contract(task.workdir, fid, change_status="proposed")
                if contract_calls == 1:
                    beh_file = task.workdir / "specs" / fid / "behaviors.yaml"
                    bdoc = yaml.safe_load(beh_file.read_text(encoding="utf-8"))
                    bdoc["behaviors"][0].pop("title", None)
                    beh_file.write_text(yaml.safe_dump(bdoc, sort_keys=False), encoding="utf-8")
                return 0, "wrote contract"

            return CallbackDriver(_fn, name=driver_name)

        # Default configuration: `drivers.recon = None`, `drivers.contract = "copilot-headless"`, `pre_analyze = True`
        cfg_default = _make_cfg(repo, verify_discriminating=True, pre_analyze=True)
        self.assertIsNone(cfg_default.drivers.recon)
        self.assertTrue(cfg_default.policy.pre_analyze)

        with patch("factory.orchestrator.create_driver", side_effect=lambda name, _cfg: make_fake_driver(name)):
            orch = Orchestrator(repo, cfg_default)
            st = orch.run_adopt(source="src/app.py", auto_approve=True)

        self.assertEqual(st.status, "delivered")
        self.assertEqual(st.contract_attempts, 2)
        recon_invocations = [d for d, r in roles_called if r == "recon"]
        # Recon + 1 Mapper ran ONCE before Attempt 1, and Attempt 2 reused pre-analysis.json cache!
        self.assertEqual(len(recon_invocations), 2)
        self.assertTrue((orch.store.run_dir(st.run_id) / "pre-analysis.json").is_file())

        # Explicit `drivers.recon` overrides `drivers.contract`; `pre_analyze=False` disables Recon completely.
        cfg_explicit_yaml = repo / "explicit-recon.yaml"
        cfg_explicit_yaml.write_text(
            yaml.safe_dump({
                "owner": "tony",
                "drivers": {"contract": "copilot-headless", "coding": "copilot-headless", "recon": "grok-headless"},
                "policy": {"pre_analyze": True},
            }),
            encoding="utf-8",
        )
        cfg_explicit = load_config(repo, cfg_explicit_yaml)
        with patch("factory.orchestrator.create_driver", side_effect=lambda name, _cfg: make_fake_driver(name)):
            orch_exp = Orchestrator(repo, cfg_explicit)
            self.assertEqual(orch_exp._get_recon_driver().name, "grok-headless")  # type: ignore[union-attr]

        cfg_off_yaml = repo / "off-recon.yaml"
        cfg_off_yaml.write_text(
            yaml.safe_dump({
                "owner": "tony",
                "drivers": {"contract": "copilot-headless", "coding": "copilot-headless", "recon": "copilot-headless"},
                "policy": {"pre_analyze": False},
            }),
            encoding="utf-8",
        )
        cfg_off = load_config(repo, cfg_off_yaml)
        with patch("factory.orchestrator.create_driver", side_effect=lambda name, _cfg: make_fake_driver(name)):
            orch_off = Orchestrator(repo, cfg_off)
            self.assertIsNone(orch_off._get_recon_driver())

    # ------------------------------------------------------------------
    # F-05 (P1): Gradle `--dry-run` task validation & honest Verified vs Unverified prompt labels
    # ------------------------------------------------------------------
    def test_f05_validate_recon_plan_verifies_gradle_dry_run_and_drops_invalid_tasks(self) -> None:
        repo = self.tw.tmp / "f05-gradle"
        (repo / "src" / "application" / "pt-taiwan-reportSubmissionService").mkdir(parents=True)
        gradlew = repo / "gradlew"
        gradlew.write_text(
            "#!/bin/sh\n"
            "for arg in \"$@\"; do\n"
            "  case \"$arg\" in\n"
            "    :src:application:*) echo \"Project 'src' not found in root project\" >&2; exit 1 ;;\n"
            "  esac\n"
            "done\n"
            "echo \":pt-taiwan-reportSubmissionService:test SKIPPED\"\n"
            "echo \"BUILD SUCCESSFUL in 0s\"\n"
            "exit 0\n",
            encoding="utf-8",
        )
        gradlew.chmod(gradlew.stat().st_mode | stat.S_IXUSR)

        # 1. F-03's bad `:src:application:...` commands fail `--dry-run` and are DROPPED with warnings!
        bad_plan, bad_warnings = validate_recon_plan(
            repo,
            {
                "build_tool": "gradle",
                "root": "src/application/pt-taiwan-reportSubmissionService",
                "build_cwd": ".",
                "build_command": ["./gradlew", ":src:application:pt-taiwan-reportSubmissionService:bootJar"],
                "test_cwd": ".",
                "test_command": ["./gradlew", ":src:application:pt-taiwan-reportSubmissionService:test"],
            },
        )
        self.assertNotIn("build_command", bad_plan)
        self.assertNotIn("test_command", bad_plan)
        self.assertEqual(len(bad_warnings), 2)
        self.assertIn("failed Gradle --dry-run", bad_warnings[0])

        # 2. Valid `:pt-taiwan-reportSubmissionService:...` commands pass `--dry-run` and are marked VERIFIED!
        good_plan, good_warnings = validate_recon_plan(
            repo,
            {
                "build_tool": "gradle",
                "root": "src/application/pt-taiwan-reportSubmissionService",
                "build_cwd": ".",
                "build_command": ["./gradlew", ":pt-taiwan-reportSubmissionService:bootJar"],
                "test_cwd": ".",
                "test_command": ["./gradlew", ":pt-taiwan-reportSubmissionService:test"],
            },
        )
        self.assertEqual(good_warnings, [])
        self.assertEqual(good_plan["verified_commands"], {"build_command": True, "test_command": True})
        good_brief = format_pre_analysis_brief({"recon_plan": good_plan, "behaviors": [], "gaps": []})
        self.assertIn("### Verified Gradle Commands (`--dry-run` Verified)", good_brief)
        self.assertIn("`test_command` [VERIFIED]", good_brief)

        # 3. When JVM / Gradle cannot run in the environment, mark UNVERIFIED with reason (never claim verified!)
        gradlew.write_text(
            "#!/bin/sh\necho 'ERROR: JAVA_HOME is not set and no java command could be found' >&2\nexit 1\n",
            encoding="utf-8",
        )
        unv_plan, _ = validate_recon_plan(
            repo,
            {
                "build_tool": "gradle",
                "build_cwd": ".",
                "test_cwd": ".",
                "test_command": ["./gradlew", ":pt-taiwan-reportSubmissionService:test"],
            },
        )
        self.assertEqual(unv_plan["verified_commands"]["test_command"], False)
        self.assertIn("JAVA_HOME", unv_plan["unverified_reasons"]["test_command"])
        unv_brief = format_pre_analysis_brief({"recon_plan": unv_plan, "behaviors": [], "gaps": []})
        self.assertNotIn("### Verified Gradle Commands", unv_brief)
        self.assertIn("[UNVERIFIED —", unv_brief)
        self.assertIn("JAVA_HOME", unv_brief)

    # ------------------------------------------------------------------
    # F-06 (P1): Incremental `kind: test` contract-red auto-pauses on false green, passes on expected red -> merge
    # ------------------------------------------------------------------
    def test_f06_incremental_test_contract_enforces_contract_red_before_implement(self) -> None:
        repo = init_git_repo(self.tw.tmp / "f06-repo")
        _write_junit_runner_script(repo)
        (repo / "pricing.py").write_text(
            "def calc_price(amount: int, vip: bool = False) -> int:\n"
            "    return amount\n",
            encoding="utf-8",
        )
        (repo / "tests").mkdir()
        (repo / "tests" / "test_baseline.py").write_text(
            "import unittest\nfrom pricing import calc_price\n"
            "class BaselinePricingTest(unittest.TestCase):\n"
            "    def test_regular_price(self):\n"
            "        self.assertEqual(calc_price(100, False), 100)\n",
            encoding="utf-8",
        )
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "baseline pricing with existing green test")

        req = self.tw.tmp / "vip-request.md"
        req.write_text("# VIP Discount\n\nFR-VIP-001: Apply 20% discount for VIP orders.\n", encoding="utf-8")

        contract_round = {"n": 0}
        coding_round = {"n": 0}

        def contract_fn(task: AgentTask) -> tuple[int, str]:
            contract_round["n"] += 1
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            (task.workdir / "specs" / "systems").mkdir(parents=True, exist_ok=True)
            (task.workdir / "specs" / "systems" / "pricing.boundary.yaml").write_text(
                yaml.safe_dump({
                    "system": "pricing", "owner": "tony", "version": 1, "declared_at": "2026-12-31",
                    "faces": {
                        "upstream": [{"protocol": "cli", "operations": ["calc_price"]}],
                        "user": [{"surface": "return", "observables": ["price"]}],
                        "downstream": [],
                    },
                    "outcomes": {"ok": "calculated"},
                    "state": {"files": {"mode": "read-only", "paths": "none"}},
                    "env": {"clock": "fixed"},
                    "comparators": [{"path": "price", "mode": "exact"}],
                    "unknowns": [],
                }),
                encoding="utf-8",
            )
            fdir = task.workdir / "specs" / fid
            (fdir / "behaviors.yaml").write_text(
                yaml.safe_dump({
                    "pack": "pricing/vip", "version": 1, "boundary": "pricing@1",
                    "owner": "tony", "updated_at": "2026-12-31",
                    "behaviors": [{
                        "id": "BEH-VIP-001",
                        "title": "VIP orders receive 20 percent discount",
                        "requirements": ["FR-VIP-001"],
                        "evidence": {
                            "kind": "test",
                            "tests": ["test_vip_discount.VipDiscountTest#test_vip_discount"],
                        },
                    }],
                }),
                encoding="utf-8",
            )
            (fdir / "corpus.jsonl").write_text("", encoding="utf-8")
            (fdir / "runner.yaml").write_text(
                yaml.safe_dump({
                    "test_command": [sys.executable, "run_py_junit.py"],
                    "junit_report_dir": "build/test-results/test",
                }),
                encoding="utf-8",
            )
            (task.workdir / "tests").mkdir(exist_ok=True)
            if contract_round["n"] == 1:
                # Round 1: FALSE GREEN test (passes even before VIP discount is implemented!)
                (task.workdir / "tests" / "test_vip_discount.py").write_text(
                    "import unittest\nfrom pricing import calc_price\n"
                    "class VipDiscountTest(unittest.TestCase):\n"
                    "    def test_vip_discount(self):\n"
                    "        self.assertEqual(calc_price(100, True), 100)\n",
                    encoding="utf-8",
                )
            else:
                # Round 2: Real RED test expecting 80 (fails with AssertionError before implementation!)
                (task.workdir / "tests" / "test_vip_discount.py").write_text(
                    "import unittest\nfrom pricing import calc_price\n"
                    "class VipDiscountTest(unittest.TestCase):\n"
                    "    def test_vip_discount(self):\n"
                    "        self.assertEqual(calc_price(100, True), 80)\n",
                    encoding="utf-8",
                )
            return 0, "wrote incremental test contract"

        def coding_fn(task: AgentTask) -> tuple[int, str]:
            coding_round["n"] += 1
            (task.workdir / "pricing.py").write_text(
                "def calc_price(amount: int, vip: bool = False) -> int:\n"
                "    return int(amount * 0.8) if vip else amount\n",
                encoding="utf-8",
            )
            return 0, "implemented VIP discount"

        cfg = _make_cfg(repo, pre_analyze=False)
        orch = Orchestrator(
            repo,
            cfg,
            contract_driver=CallbackDriver(contract_fn, name="mock-contract"),
            coding_driver=CallbackDriver(coding_fn, name="mock-coding"),
        )

        # Round 1: Unexpectedly passing new test MUST pause before IMPLEMENT (`coding_attempts == 0`)!
        paused = orch.run_request(req, auto_approve=True)
        self.assertEqual(paused.status, "waiting_human")
        self.assertEqual(paused.escalation_reason, "contract_red_failed")
        self.assertEqual(paused.coding_attempts, 0)
        self.assertEqual(coding_round["n"], 0)
        red_gate_file = orch.store.run_dir(paused.run_id) / "gate-reports" / "gate-contract-red.json"
        self.assertTrue(red_gate_file.is_file())
        red_gate_doc = json.loads(red_gate_file.read_text(encoding="utf-8"))
        self.assertEqual(red_gate_doc["mode"], "contract-red")
        self.assertFalse(red_gate_doc["ok"])

        # Round 2: Human requests contract test revision -> expected red passes `contract-red` -> IMPLEMENT -> `merge`!
        orch.approve(paused.run_id, answers={"CR-001": "REVISE"})
        delivered = orch.resume(paused.run_id)
        self.assertEqual(delivered.status, "delivered")
        self.assertEqual(coding_round["n"], 1)
        verify_doc = json.loads((orch.store.run_dir(delivered.run_id) / "gate-reports" / "verify.json").read_text(encoding="utf-8"))
        self.assertEqual(verify_doc["mode"], "merge")
        self.assertTrue(verify_doc["ok"])

    # ------------------------------------------------------------------
    # F-07 (P1): TEST_CONFLICT auto-pause, path/behavior/diff display, exact path scoping & report audit trail
    # ------------------------------------------------------------------
    def test_f07_test_conflict_pause_exact_path_approval_and_final_report_traceability(self) -> None:
        repo = init_git_repo(self.tw.tmp / "f07-repo")
        _write_junit_runner_script(repo)
        (repo / "service.py").write_text("def cancel_order() -> str:\n    return 'CANCELLED'\n", encoding="utf-8")
        (repo / "tests").mkdir()
        legacy_a = "tests/test_legacy_cancel.py"
        legacy_b = "tests/test_legacy_audit.py"
        (repo / legacy_a).write_text(
            "import unittest\nfrom service import cancel_order\n"
            "class LegacyCancelTest(unittest.TestCase):\n"
            "    def test_old_sync_status(self):\n"
            "        self.assertEqual(cancel_order(), 'CANCELLED')\n",
            encoding="utf-8",
        )
        (repo / legacy_b).write_text(
            "import unittest\n"
            "class LegacyAuditTest(unittest.TestCase):\n"
            "    def test_audit_invariant(self):\n"
            "        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "baseline with two existing tier-2 tests")

        req = self.tw.tmp / "async-cancel.md"
        req.write_text("# Async Cancel\n\nFR-ASYNC-001: Return CANCEL_PENDING on cancel.\n", encoding="utf-8")

        def contract_fn(task: AgentTask) -> tuple[int, str]:
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            (task.workdir / "specs" / "systems").mkdir(parents=True, exist_ok=True)
            (task.workdir / "specs" / "systems" / "order.boundary.yaml").write_text(
                yaml.safe_dump({
                    "system": "order", "owner": "tony", "version": 1, "declared_at": "2026-12-31",
                    "faces": {
                        "upstream": [{"protocol": "cli", "operations": ["cancel_order"]}],
                        "user": [{"surface": "return", "observables": ["status"]}],
                        "downstream": [],
                    },
                    "outcomes": {"ok": "pending"},
                    "state": {"files": {"mode": "read-only", "paths": "none"}},
                    "env": {"clock": "fixed"},
                    "comparators": [{"path": "status", "mode": "exact"}],
                    "unknowns": [],
                }),
                encoding="utf-8",
            )
            fdir = task.workdir / "specs" / fid
            (fdir / "behaviors.yaml").write_text(
                yaml.safe_dump({
                    "pack": "order/cancel", "version": 1, "boundary": "order@1",
                    "owner": "tony", "updated_at": "2026-12-31",
                    "behaviors": [{
                        "id": "BEH-ASYNC-001",
                        "title": "Cancel order transitions to CANCEL_PENDING",
                        "requirements": ["FR-ASYNC-001"],
                        "evidence": {
                            "kind": "test",
                            "tests": ["test_async_cancel.AsyncCancelTest#test_returns_pending"],
                        },
                    }],
                }),
                encoding="utf-8",
            )
            (fdir / "corpus.jsonl").write_text("", encoding="utf-8")
            (fdir / "runner.yaml").write_text(
                yaml.safe_dump({
                    "test_command": [sys.executable, "run_py_junit.py"],
                    "junit_report_dir": "build/test-results/test",
                }),
                encoding="utf-8",
            )
            (task.workdir / "tests").mkdir(exist_ok=True)
            (task.workdir / "tests" / "test_async_cancel.py").write_text(
                "import unittest\nfrom service import cancel_order\n"
                "class AsyncCancelTest(unittest.TestCase):\n"
                "    def test_returns_pending(self):\n"
                "        self.assertEqual(cancel_order(), 'CANCEL_PENDING')\n",
                encoding="utf-8",
            )
            return 0, "wrote async cancel contract"

        coding_step = {"n": 0}

        def coding_fn(task: AgentTask) -> tuple[int, str]:
            coding_step["n"] += 1
            (task.workdir / "service.py").write_text(
                "def cancel_order() -> str:\n    return 'CANCEL_PENDING'\n",
                encoding="utf-8",
            )
            (task.workdir / legacy_a).write_text(
                "import unittest\nfrom service import cancel_order\n"
                "class LegacyCancelTest(unittest.TestCase):\n"
                "    def test_old_sync_status(self):\n"
                "        self.assertEqual(cancel_order(), 'CANCEL_PENDING')\n",
                encoding="utf-8",
            )
            if coding_step["n"] == 2:
                # Step 2 tries to ALSO edit unapproved `tests/test_legacy_audit.py`!
                (task.workdir / legacy_b).write_text(
                    "import unittest\nclass LegacyAuditTest(unittest.TestCase):\n"
                    "    def test_audit_invariant(self): self.assertTrue(False)\n",
                    encoding="utf-8",
                )
            return 0, "updated service and legacy test"

        cfg = _make_cfg(repo, pre_analyze=False)
        cfg_file = repo / "factory.yaml"
        cfg_file.write_text(yaml.safe_dump({"owner": "tony", "deliver": "branch"}), encoding="utf-8")
        orch = Orchestrator(
            repo,
            cfg,
            contract_driver=CallbackDriver(contract_fn, name="mock-contract"),
            coding_driver=CallbackDriver(coding_fn, name="mock-coding"),
        )

        # 1. Attempt 1 edits unapproved `tests/test_legacy_cancel.py` -> pauses with TEST_CONFLICT!
        st1 = orch.run_request(req, auto_approve=True)
        self.assertEqual(st1.status, "waiting_human")
        self.assertEqual(st1.stage, "IMPLEMENT")
        self.assertEqual(st1.escalation_reason, "TEST_CONFLICT")

        esc1 = load_escalation(orch.store.run_dir(st1.run_id))
        self.assertIsNotNone(esc1)
        assert esc1 is not None
        self.assertEqual(esc1.details["conflict_file"], legacy_a)
        self.assertIn("BEH-ASYNC-001", esc1.details["conflict_behavior"])
        self.assertIn("CANCEL_PENDING", esc1.details["diff_summary"])
        esc_md = (orch.store.run_dir(st1.run_id) / "escalation.md").read_text(encoding="utf-8")
        self.assertIn(legacy_a, esc_md)
        self.assertIn("BEH-ASYNC-001", esc_md)
        self.assertIn("CANCEL_PENDING", esc_md)
        self.assertIn(f"--approve-test-edit {legacy_a}", esc_md)

        # Tier-1 mapped test file (`tests/test_async_cancel.py`) MUST be rejected even if someone tries to approve it!
        with self.assertRaises(ValueError):
            orch.approve(st1.run_id, approve_test_edits=["tests/test_async_cancel.py"], reason="illegal tier1")

        # 2. Approve ONLY `tests/test_legacy_cancel.py` via CLI `factory approve --approve-test-edit ...`
        with patch("sys.stdout", io.StringIO()):
            rc_app = factory_main([
                "approve", st1.run_id,
                "--repo", str(repo),
                "--config", str(cfg_file),
                "--approve-test-edit", legacy_a,
                "--reason", "sync CANCELLED replaced by async CANCEL_PENDING",
            ])
        self.assertEqual(rc_app, 0)

        # 3. Resume: Attempt 2 touches BOTH `legacy_a` (approved) AND `legacy_b` (unapproved) -> blocked on `legacy_b`!
        st2 = orch.resume(st1.run_id)
        self.assertEqual(st2.status, "waiting_human")
        self.assertEqual(st2.escalation_reason, "TEST_CONFLICT")
        esc2 = load_escalation(orch.store.run_dir(st2.run_id))
        assert esc2 is not None
        self.assertEqual(esc2.details["conflict_files"], [legacy_b])

        # 4. Human rejects editing `legacy_b` (`--answer TC-001=REJECT`) and resumes -> Attempt 3 edits ONLY `legacy_a` -> DELIVERED!
        orch.approve(st2.run_id, answers={"TC-001": "REJECT"})
        st3 = orch.resume(st2.run_id)
        self.assertEqual(st3.status, "delivered")

        verify_doc = json.loads((orch.store.run_dir(st3.run_id) / "gate-reports" / "verify.json").read_text(encoding="utf-8"))
        self.assertTrue(verify_doc["ok"])
        part3 = verify_doc["partitions"]["approved_test_edits"]
        self.assertEqual(len(part3), 1)
        self.assertEqual(part3[0]["path"], legacy_a)
        self.assertEqual(part3[0]["conflict_behavior"], "BEH-ASYNC-001")
        self.assertEqual(part3[0]["reason"], "sync CANCELLED replaced by async CANCEL_PENDING")

    # ------------------------------------------------------------------
    # F-08 (P2): Prompts list only actual v2 checks and highlight human judgment for coverage gaps
    # ------------------------------------------------------------------
    def test_f08_prompts_do_not_claim_removed_v1_gates_and_note_human_judgment(self) -> None:
        repair_md = (PROMPTS_DIR / "adopt_repair.md").read_text(encoding="utf-8")
        coding_md = (PROMPTS_DIR / "coding.md").read_text(encoding="utf-8")

        self.assertNotIn("fails the `scope_shrinking` and `coverage` gates", repair_md)
        self.assertIn("human judgment", repair_md)
        self.assertIn("bp check-contract", repair_md)
        self.assertIn("bp test-adapter", repair_md)
        self.assertIn("bp gate --mode merge", repair_md)

        self.assertNotIn("`check` + `reconcile` + frozen suites", coding_md)
        self.assertIn("bp gate --mode merge", coding_md)
        self.assertIn("TEST_CONFLICT", coding_md)


if __name__ == "__main__":
    unittest.main()
