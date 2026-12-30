"""End-to-end orchestrator tests against real bundled bpack (ADOPT, L2 rollback, holdout, stuck loop)."""

from __future__ import annotations

import unittest

from factory.config import BudgetsConfig, FactoryConfig, PolicyConfig
from factory.drivers.mock import CallbackDriver
from factory.orchestrator import Orchestrator
from tests.helpers import TempWorkspace, git, init_git_repo, write_sample_contract


class OrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()
        self.repo = init_git_repo(self.tw.tmp / "repo")

    def tearDown(self) -> None:
        self.tw.cleanup()

    def _cfg(
        self,
        *,
        holdout: bool = False,
        require_holdout: bool = False,
        deliver: str = "branch",
        stuck: int = 3,
    ) -> FactoryConfig:
        return FactoryConfig(
            owner="tony",
            bp_home=None,
            deliver=deliver,
            budgets=BudgetsConfig(contract_attempts=3, coding_attempts=6, stuck_repeat_limit=stuck),
            policy=PolicyConfig(
                holdout=holdout,
                require_holdout=require_holdout,
                verify_discriminating=False,
            ),
        )

    def test_adopt_flow_single_stage_and_source_revert(self) -> None:
        def contract_fn(task):
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            # Attempt 1 tries to modify src/app.py (should be reverted and retried).
            if not (task.workdir / "specs" / fid / "behaviors.yaml").is_file():
                (task.workdir / "src" / "app.py").write_text("# bad edit\n", encoding="utf-8")
                write_sample_contract(task.workdir, fid, change_id="CHG-1", change_status="proposed")
                return 0, "wrote contract and touched src"
            return 0, "retry clean"

        orch = Orchestrator(
            self.repo,
            self._cfg(deliver="local-commit"),
            contract_driver=CallbackDriver(contract_fn, name="mock-contract"),
        )
        state = orch.run_adopt(source="src/app.py")
        self.assertEqual(state.status, "waiting_human")
        self.assertEqual(state.escalation_reason, "chg_approval")

        # Approve CHG and resume: single-stage contract commit verified by real bp gate.
        orch.approve(state.run_id, accept_chg=True)
        final = orch.resume(state.run_id)
        self.assertEqual(final.status, "delivered", final.last_error)
        self.assertIsNotNone(final.contract_commit)
        self.assertEqual(
            git(self.repo, "rev-parse", f"{final.contract_commit}^").stdout.strip(),
            final.base_commit,
        )

    def test_implement_tampering_rollback_holdout_overfit_and_convergence(self) -> None:
        req = self.tw.tmp / "request.md"
        req.write_text("# Echo service\n\nEcho argument.\n", encoding="utf-8")

        def contract_fn(task):
            # Confirm isolation: no .git and no src/.
            self.assertFalse((task.workdir / ".git").exists())
            self.assertFalse((task.workdir / "src").exists())
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            write_sample_contract(task.workdir, fid, include_holdout=True, change_status="accepted")
            return 0, "contract written"

        attempts = {"n": 0}

        def coding_fn(task):
            attempts["n"] += 1
            if attempts["n"] == 1:
                # Attempt 1: tamper with protected file (must be rolled back by L2!).
                beh = task.workdir / "specs" / "001-echo-service" / "behaviors.yaml"
                beh.write_text(beh.read_text(encoding="utf-8") + "# hack\n", encoding="utf-8")
                return 0, "tampered"
            if attempts["n"] == 2:
                # Attempt 2: overfit public trace TR-0001 (must fail real bpack holdout!).
                self.assertIn("ROLLED BACK", task.prompt)
                (task.workdir / "src" / "app.py").write_text("print('echo:hello')\n", encoding="utf-8")
                return 0, "hardcoded"
            # Attempt 3: general implementation (passes real bp gate + holdout!).
            self.assertIn("Holdout Verification Failed", task.prompt)
            (task.workdir / "src" / "app.py").write_text(
                "import sys\nprint(f'echo:{sys.argv[1]}')\n", encoding="utf-8"
            )
            return 0, "general fix"

        orch = Orchestrator(
            self.repo,
            self._cfg(holdout=True, require_holdout=True, deliver="branch"),
            contract_driver=CallbackDriver(contract_fn, name="mock-contract"),
            coding_driver=CallbackDriver(coding_fn, name="mock-coding"),
        )
        waiting = orch.run_request(req)
        self.assertEqual(waiting.status, "waiting_human")
        self.assertEqual(waiting.escalation_reason, "chg_approval")

        orch.approve(waiting.run_id, accept_chg=True)
        done = orch.resume(waiting.run_id)
        self.assertEqual(done.status, "delivered", done.last_error)
        self.assertEqual(done.protected_violations, 1)
        self.assertEqual(done.coding_attempts, 3)
        self.assertEqual(done.holdout_count, 1)
        self.assertEqual(done.delivery_ref, f"factory/{done.run_id}")
        # Verify single-stage git ancestry: candidate -> contract -> base.
        self.assertEqual(git(self.repo, "rev-parse", f"{done.candidate_commit}^").stdout.strip(), done.contract_commit)
        self.assertEqual(git(self.repo, "rev-parse", f"{done.contract_commit}^").stdout.strip(), done.base_commit)

    def test_stuck_loop_escalates_after_three_identical_failures(self) -> None:
        req = self.tw.tmp / "request.md"
        req.write_text("# Broken app\n", encoding="utf-8")

        def contract_fn(task):
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            write_sample_contract(task.workdir, fid, expected_stdout="expected-never-produced\n")
            return 0, "ok"

        def coding_fn(task):
            (task.workdir / "src" / "app.py").write_text("print('always-wrong')\n", encoding="utf-8")
            return 0, "wrong"

        orch = Orchestrator(
            self.repo,
            self._cfg(holdout=False, stuck=3),
            contract_driver=CallbackDriver(contract_fn, name="c"),
            coding_driver=CallbackDriver(coding_fn, name="k"),
        )
        state = orch.run_request(req, auto_approve=True)
        self.assertEqual(state.status, "escalated")
        self.assertEqual(state.escalation_reason, "coding_stuck_loop")
        self.assertEqual(state.coding_attempts, 3)

    def test_adopt_catches_invalid_chg_before_approval_and_retries(self) -> None:
        import yaml

        prompts_seen: list[str] = []
        attempts = {"n": 0}

        def contract_fn(task):
            attempts["n"] += 1
            prompts_seen.append(task.prompt)
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            if attempts["n"] == 1:
                write_sample_contract(task.workdir, fid, change_id="CHG-1", change_status="proposed")
                # Simulate agent writing CHG-1.yaml missing change, pack, and boundary.
                (task.workdir / "changes" / "CHG-1.yaml").write_text(
                    yaml.safe_dump({"behaviors": ["BEH-1"], "status": "proposed"}, sort_keys=False),
                    encoding="utf-8",
                )
                return 0, "wrote invalid CHG"
            # Attempt 2 fixes CHG-1.yaml based on contract-check feedback.
            write_sample_contract(task.workdir, fid, change_id="CHG-1", change_status="proposed")
            return 0, "fixed CHG"

        orch = Orchestrator(
            self.repo,
            self._cfg(deliver="local-commit"),
            contract_driver=CallbackDriver(contract_fn, name="mock-contract"),
        )
        state = orch.run_adopt(source="src/app.py")
        self.assertEqual(attempts["n"], 2)
        self.assertIn("missing `change`", prompts_seen[1])
        self.assertIn("missing `pack`", prompts_seen[1])
        self.assertIn("missing `boundary`", prompts_seen[1])
        self.assertEqual(state.status, "waiting_human")
        self.assertEqual(state.escalation_reason, "chg_approval")

        orch.approve(state.run_id, accept_chg=True)
        final = orch.resume(state.run_id)
        self.assertEqual(final.status, "delivered", final.last_error)

    def test_protect_failure_preserves_generated_contract_artifacts(self) -> None:
        from pathlib import Path
        import yaml
        from factory.gate import ProtectReport

        def contract_fn(task):
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            write_sample_contract(task.workdir, fid, change_id="CHG-1", change_status="proposed")
            return 0, "wrote contract"

        orch = Orchestrator(
            self.repo,
            self._cfg(deliver="local-commit"),
            contract_driver=CallbackDriver(contract_fn, name="mock-contract"),
        )
        waiting = orch.run_adopt(source="src/app.py")
        self.assertEqual(waiting.status, "waiting_human")
        orch.approve(waiting.run_id, accept_chg=True)

        # Force bp protect to fail during contract landing.
        orch.gate.protect = lambda *args, **kwargs: ProtectReport(  # type: ignore[method-assign]
            ok=False,
            errors=("simulated protection failure",),
            warnings=(),
            raw={"ok": False, "errors": ["simulated protection failure"]},
        )
        failed = orch.resume(waiting.run_id)
        self.assertEqual(failed.status, "escalated")
        self.assertEqual(failed.escalation_reason, "protect_failed")
        self.assertIsNone(failed.contract_commit)

        # Contract worktree still contains the generated contract files (not wiped by rollback!).
        wt = Path(failed.metadata["contract_worktree"])
        assert failed.feature_id is not None
        self.assertEqual(orch.ws.current_head(wt), failed.base_commit)
        self.assertTrue((wt / "specs" / failed.feature_id / "behaviors.yaml").is_file())
        self.assertTrue((wt / "specs" / failed.feature_id / "corpus.jsonl").is_file())
        self.assertTrue((wt / "changes" / "CHG-1.yaml").is_file())
        chg_doc = yaml.safe_load((wt / "changes" / "CHG-1.yaml").read_text(encoding="utf-8"))
        self.assertEqual(chg_doc["status"], "proposed")

        # Snapshot in run dir preserves specs, changes, and the frozen suite as well.
        preserved_dir = Path(failed.metadata["preserved_artifacts_dir"])
        self.assertTrue((preserved_dir / "specs" / failed.feature_id / "behaviors.yaml").is_file())
        self.assertTrue((preserved_dir / "changes" / "CHG-1.yaml").is_file())
        self.assertTrue((preserved_dir / "tests" / "frozen").is_dir())


if __name__ == "__main__":
    unittest.main()
