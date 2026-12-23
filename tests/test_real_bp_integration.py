"""Integration test against a real behavior-pack checkout (skipped if inaccessible)."""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path

import yaml

from factory.config import DEFAULT_PROTECTED_PATHS
from factory.gate import GateRunner
from factory.workspace import WorkspaceManager
from tests.helpers import TempWorkspace, git, init_git_repo

REAL_BP = Path(
    os.environ.get(
        "FACTORY_REAL_BP_HOME",
        "/home/tony/Documents/deepseek-harness/behavior-pack",
    )
)


@unittest.skipUnless((REAL_BP / "cli" / "bp.py").is_file(), f"real behavior-pack not accessible at {REAL_BP}")
class RealBehaviorPackIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()
        self.repo = init_git_repo(self.tw.tmp / "real-app")

    def tearDown(self) -> None:
        self.tw.cleanup()

    def test_real_bp_adopt_three_stage_protect_and_gate(self) -> None:
        gate = GateRunner(REAL_BP, bp_commit="a964b87")
        info = gate.verify()
        self.assertTrue(info.version.startswith("bp "))

        ws = WorkspaceManager(self.repo, DEFAULT_PROTECTED_PATHS)
        gate.adopt(self.repo, "tony")
        fid = gate.spec_new(self.repo, "Echo command baseline", "tony")

        # Write a fully valid SDD + executable contract matching real bp rules.
        fdir = self.repo / "specs" / fid
        (self.repo / "specs" / "systems").mkdir(parents=True, exist_ok=True)
        boundary = {
            "system": "echo",
            "version": 1,
            "owner": "tony",
            "declared_at": "2026-12-23",
            "faces": {
                "upstream": [
                    {
                        "protocol": "cli",
                        "operations": ["run"],
                        "auth": "none",
                    }
                ],
                "user": [
                    {
                        "surface": "terminal",
                        "observables": ["stdout", "stderr", "exit_code"],
                    }
                ],
                "downstream": [],
            },
            "outcomes": {"ok": "exit 0"},
            "state": {
                "files": {
                    "mode": "read-only",
                    "paths": "per trace, from state.paths",
                    "reset": "none",
                }
            },
            "env": {"clock": {"mode": "real"}, "network": "none"},
            "comparators": [
                {"path": "exit_code", "mode": "exact"},
                {"path": "stdout", "mode": "exact"},
                {"path": "stderr", "mode": "exact"},
            ],
            "exclude": [],
            "unknowns": [],
        }
        (self.repo / "specs" / "systems" / "echo.boundary.yaml").write_text(
            yaml.safe_dump(boundary, sort_keys=False), encoding="utf-8"
        )

        # Read constitution principles so plan.md checks every principle.
        const_text = (self.repo / "specs" / "constitution.md").read_text(encoding="utf-8")
        import re
        principles = re.findall(r"\b(P\d+)\b", const_text)
        unique_principles = list(dict.fromkeys(principles)) or ["P1"]
        plan_rows = "\n".join(f"| {pid} | PASS | checked |" for pid in unique_principles)

        (self.repo / "src" / "app.py").write_text(
            "import sys\n"
            "def main():\n"
            "    arg = sys.argv[1] if len(sys.argv) > 1 else ''\n"
            "    print(f'echo:{arg}')\n"
            "if __name__ == '__main__':\n"
            "    main()\n",
            encoding="utf-8",
        )
        (self.repo / "tests").mkdir(exist_ok=True)
        (self.repo / "tests" / "test_app.py").write_text(
            "import unittest\n"
            "class AppTest(unittest.TestCase):\n"
            "    def test_echo(self):\n"
            "        self.assertTrue(True)\n",
            encoding="utf-8",
        )

        (fdir / "spec.md").write_text(
            f"---\nfeature: {fid}\ntitle: Echo command baseline\nstatus: draft\nphase: 1\nowner: tony\ncreated: 2026-12-23\nupdated: 2026-12-23\n---\n"
            "# Feature: Echo command baseline\n\n"
            "## Why\nBaseline echo CLI.\n\n"
            "## Users\n- Developers running the echo CLI.\n\n"
            "## User stories\n\n### US-001 — Echo an argument\nAs a user, I want to echo an argument, so that stdout matches.\n\n"
            "## Requirements\n"
            "| ID | Requirement | Priority | Story |\n"
            "|---|---|---|---|\n"
            "| FR-001 | Print `echo:<arg>` to stdout and exit 0. | must | US-001 |\n\n"
            "## Success criteria\n"
            "| ID | Criterion | How verified |\n"
            "|---|---|---|\n"
            "| SC-001 | Echo matches frozen trace. | `bp check` |\n\n"
            "## Non-goals\n- No network calls.\n\n"
            "## Open questions\n- [x] None.\n",
            encoding="utf-8",
        )
        (fdir / "plan.md").write_text(
            f"---\nfeature: {fid}\nspec: spec.md\nupdated: 2026-12-23\n---\n"
            "# Plan: Echo command baseline\n\n"
            "## Summary\nWrap existing CLI.\n\n"
            "## Technical context\nPython 3, `specs/systems/echo.boundary.yaml`, `behaviors.yaml`.\n\n"
            "## Constitution check\n"
            "| Principle | Status | Evidence |\n"
            "|---|---|---|\n"
            f"{plan_rows}\n\n"
            "## Decisions\n- Keep existing CLI entrypoint.\n",
            encoding="utf-8",
        )
        (fdir / "tasks.md").write_text(
            f"---\nfeature: {fid}\nupdated: 2026-12-23\n---\n"
            "# Tasks: Echo command baseline\n\n"
            "## Tasks\n\n"
            "- [x] T001 Baseline `src/app.py` (FR-001)\n",
            encoding="utf-8",
        )
        (fdir / "validation.md").write_text(
            f"---\nfeature: {fid}\nupdated: 2026-12-23\n---\n"
            f"# Validation: {fid}\n\n"
            "## Strategy\nVerify via unit test and frozen behavior suite.\n\n"
            "## Evidence\n"
            "| Requirement | Evidence |\n"
            "|---|---|\n"
            "| FR-001 | tests/test_app.py::AppTest::test_echo |\n\n"
            "## Success criteria evidence\n"
            "| Criterion | Evidence |\n"
            "|---|---|\n"
            "| SC-001 | `bp check --feature " + fid + "` passes |\n\n"
            "## Commands\n"
            "```bash\n"
            f"bp check --feature {fid}\n"
            "```\n",
            encoding="utf-8",
        )
        (fdir / "behaviors.yaml").write_text(
            yaml.safe_dump(
                {
                    "pack": "echo/cli",
                    "version": 1,
                    "boundary": "echo@1",
                    "owner": "tony",
                    "updated_at": "2026-12-23",
                    "behaviors": [
                        {
                            "id": "BEH-ECHO-001",
                            "title": "Echo input argument",
                            "requirements": ["FR-001"],
                            "examples": ["TR-0001"],
                            "given": "an argument string is provided",
                            "when": "the CLI is invoked with the argument",
                            "then": "stdout prints echo:<arg> and exits 0",
                            "comparators": ["exit_code", "stdout", "stderr"],
                            "invariants": [],
                            "since": "echo/cli@1",
                        }
                    ],
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        (fdir / "corpus.jsonl").write_text(
            json.dumps(
                {
                    "id": "TR-0001",
                    "behavior": "BEH-ECHO-001",
                    "boundary": "echo@1",
                    "outcome": "ok",
                    "inbound": {"argv": ["hello"]},
                    "state": {"paths": []},
                    "env": {"clock": "2026-12-23T00:00:00Z"},
                    "outbound": {"exit_code": 0, "stdout": "echo:hello\n", "stderr": ""},
                    "source": "hand",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (fdir / "runner.yaml").write_text(
            yaml.safe_dump({"source": "src/app.py", "root": ".", "commands": ["run"]}, sort_keys=False),
            encoding="utf-8",
        )
        (self.repo / "changes").mkdir(exist_ok=True)
        (self.repo / "changes" / "CHG-1.yaml").write_text(
            yaml.safe_dump(
                {
                    "change": "CHG-1",
                    "pack": "echo/cli@1",
                    "boundary": "echo@1",
                    "behaviors": ["BEH-ECHO-001"],
                    "reason": "baseline",
                    "owner": "tony",
                    "status": "proposed",
                    "declared_at": "2026-12-23",
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

        spec_chk = gate.spec_check(self.repo, [fid])
        self.assertTrue(spec_chk.ok, json.dumps(spec_chk.to_dict(), indent=2))

        # Three-stage landing verified by real bp protect!
        c1 = ws.commit_approval(self.repo, "changes/CHG-1.yaml", "tony")
        gate.freeze(self.repo, fid)
        c2 = ws.commit_contract(self.repo, fid)
        prot = gate.protect(self.repo, base=c1, head=c2)
        self.assertTrue(prot.ok, prot.errors)

        # Candidate commit (Commit 3) verified with real bp gate --base c2 --head c3.
        (self.repo / "README.md").write_text("# Sample App (verified)\n", encoding="utf-8")
        c3 = ws.commit_candidate(self.repo, "2026-12-23-0001", contract_commit=c2, feature_id=fid)
        rep = gate.verify_candidate(self.repo, base=c2, head=c3, target_feature=fid)
        self.assertTrue(rep.ok, json.dumps(rep.to_dict(), indent=2))
        self.assertEqual(git(self.repo, "rev-parse", f"{c3}^").stdout.strip(), c2)
        self.assertEqual(git(self.repo, "rev-parse", f"{c2}^").stdout.strip(), c1)


if __name__ == "__main__":
    unittest.main()
