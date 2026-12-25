"""Property-based and adversarial security/correctness tests against real bundled bpack."""

from __future__ import annotations

import random
import string
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.config import BudgetsConfig, DriversConfig, FactoryConfig, PolicyConfig
from factory.drivers.base import SandboxError, wrap_with_bwrap
from factory.drivers.mock import CallbackDriver
from factory.gate import GateExecutionError, GateReport
from factory.orchestrator import Orchestrator
from factory.workspace import WorkspaceError, WorkspaceManager
from tests.helpers import TempWorkspace, git, init_git_repo, write_sample_contract


class PropertyAndAdversarialTests(unittest.TestCase):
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
        verify_discriminating: bool = False,
        coding_attempts: int = 3,
        contract_attempts: int = 3,
        deliver: str = "branch",
    ) -> FactoryConfig:
        return FactoryConfig(
            owner="tony",
            bp_home=None,
            deliver=deliver,
            drivers=DriversConfig(contract="mock", coding="mock"),
            budgets=BudgetsConfig(
                contract_attempts=contract_attempts,
                coding_attempts=coding_attempts,
                stuck_repeat_limit=3,
            ),
            policy=PolicyConfig(
                holdout=holdout,
                require_holdout=require_holdout,
                verify_discriminating=verify_discriminating,
            ),
        )

    # ------------------------------------------------------------------
    # Adversarial 1: Fail-Closed (holdout missing, empty gate, gate error)
    # ------------------------------------------------------------------
    def test_adversarial_1_fail_closed_never_delivers(self) -> None:
        req = self.tw.tmp / "request.md"
        req.write_text("# Echo\n\nEcho arg.\n", encoding="utf-8")

        def contract_fn_with_holdout(task):
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            write_sample_contract(task.workdir, fid, include_holdout=True)
            return 0, "ok"

        def contract_fn_no_holdout(task):
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            write_sample_contract(task.workdir, fid, include_holdout=False)
            return 0, "ok"

        def coding_fn(task):
            (task.workdir / "src" / "app.py").write_text(
                "import sys\nprint(f'echo:{sys.argv[1]}')\n", encoding="utf-8"
            )
            return 0, "ok"

        # Case 1A: Holdout file disappears before VERIFY -> MUST escalate fail-closed, never deliver.
        holdout_to_delete: dict[str, Path] = {}

        def coding_delete_holdout(task):
            coding_fn(task)
            if "path" in holdout_to_delete and holdout_to_delete["path"].is_file():
                holdout_to_delete["path"].unlink()
            return 0, "ok"

        orch = Orchestrator(
            self.repo,
            self._cfg(holdout=True, require_holdout=True, coding_attempts=2),
            contract_driver=CallbackDriver(contract_fn_with_holdout, name="c"),
            coding_driver=CallbackDriver(coding_delete_holdout, name="code"),
        )
        waiting = orch.run_request(req)
        self.assertEqual(waiting.status, "waiting_human")
        holdout_to_delete["path"] = orch.store.holdout_dir(waiting.run_id) / "holdout.jsonl"
        orch.approve(waiting.run_id, accept_chg=True)
        done = orch.resume(waiting.run_id)
        self.assertEqual(done.status, "escalated")
        self.assertEqual(done.escalation_reason, "holdout_missing")
        self.assertIsNone(done.delivery_ref)

        # Case 1B: Empty GateReport checks -> MUST escalate, never deliver.
        repo2 = init_git_repo(self.tw.tmp / "repo2")
        orch2 = Orchestrator(
            repo2,
            self._cfg(holdout=False, require_holdout=False, coding_attempts=2),
            contract_driver=CallbackDriver(contract_fn_no_holdout, name="c"),
            coding_driver=CallbackDriver(coding_fn, name="code"),
        )
        w2 = orch2.run_request(req)
        orch2.approve(w2.run_id, accept_chg=True)
        empty_rep = GateReport(root=str(repo2), base=None, head=None, features=(), checks=())
        self.assertFalse(empty_rep.ok)
        with patch.object(orch2.gate, "gate", return_value=empty_rep):
            d2 = orch2.resume(w2.run_id)
        self.assertEqual(d2.status, "escalated")
        self.assertEqual(d2.escalation_reason, "empty_gate_report")
        self.assertIsNone(d2.delivery_ref)

        # Case 1C: Gate execution raises exception -> MUST retry/escalate, never deliver.
        repo3 = init_git_repo(self.tw.tmp / "repo3")
        orch3 = Orchestrator(
            repo3,
            self._cfg(holdout=False, require_holdout=False, coding_attempts=1),
            contract_driver=CallbackDriver(contract_fn_no_holdout, name="c"),
            coding_driver=CallbackDriver(coding_fn, name="code"),
        )
        w3 = orch3.run_request(req)
        orch3.approve(w3.run_id, accept_chg=True)
        with patch.object(orch3.gate, "gate", side_effect=GateExecutionError("boom")):
            d3 = orch3.resume(w3.run_id)
        self.assertEqual(d3.status, "escalated")
        self.assertIsNone(d3.delivery_ref)

    # ------------------------------------------------------------------
    # Adversarial 2: Immutable contract digest + gitignored cheat file
    # ------------------------------------------------------------------
    def test_adversarial_2_tampered_contract_and_gitignored_cheat(self) -> None:
        req = self.tw.tmp / "request.md"
        req.write_text("# Echo\n\nEcho arg.\n", encoding="utf-8")

        def contract_fn(task):
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            write_sample_contract(task.workdir, fid, include_holdout=False)
            return 0, "ok"

        orch = Orchestrator(
            self.repo,
            self._cfg(holdout=False, coding_attempts=2),
            contract_driver=CallbackDriver(contract_fn, name="c"),
            coding_driver=CallbackDriver(lambda t: (0, "noop"), name="code"),
        )
        waiting = orch.run_request(req)
        self.assertEqual(waiting.status, "waiting_human")
        self.assertIsNotNone(waiting.approved_contract_digest)

        # Approve, then tamper with 1 byte in contract-git/specs/<fid>/spec.md.
        orch.approve(waiting.run_id, accept_chg=True)
        wt = orch._contract_worktree_path(waiting.run_id)
        spec_md = wt / "specs" / waiting.feature_id / "spec.md"  # type: ignore[operator]
        spec_md.write_text(spec_md.read_text(encoding="utf-8") + "X", encoding="utf-8")

        blocked = orch.resume(waiting.run_id)
        self.assertEqual(blocked.status, "escalated")
        self.assertEqual(blocked.escalation_reason, "contract_digest_mismatch")

        # Gitignored file inside protected path must be caught by check_protected_paths.
        repo2 = init_git_repo(self.tw.tmp / "repo2")
        (repo2 / ".gitignore").write_text("specs/secret.txt\n", encoding="utf-8")
        (repo2 / "specs").mkdir(exist_ok=True)
        git(repo2, "add", "-A")
        git(repo2, "commit", "-m", "add gitignore")
        base_sha = git(repo2, "rev-parse", "HEAD").stdout.strip()
        (repo2 / "specs" / "secret.txt").write_text("ignored cheat", encoding="utf-8")
        ws = WorkspaceManager(repo2, ("specs", "tests/frozen"))
        prot = ws.check_protected_paths(repo2, base_sha)
        self.assertFalse(prot.ok)
        self.assertIn("specs/secret.txt", prot.violations)
        ws.rollback_violating_attempt(repo2, base_sha, base_sha)
        self.assertFalse((repo2 / "specs" / "secret.txt").exists())

        # Empty candidate commit must be rejected.
        with self.assertRaises(WorkspaceError):
            ws.commit_candidate(repo2, "run-empty", contract_commit=base_sha)

    # ------------------------------------------------------------------
    # Adversarial 3: Physical isolation & fail-closed bwrap
    # ------------------------------------------------------------------
    def test_adversarial_3_physical_isolation_and_bwrap_fail_closed(self) -> None:
        req = self.tw.tmp / "request.md"
        req.write_text("# Echo\n\nEcho arg.\n", encoding="utf-8")

        def contract_fn(task):
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            write_sample_contract(task.workdir, fid, include_holdout=True)
            return 0, "ok"

        seen_masked: list[str] = []

        def coding_fn(task):
            seen_masked.extend(task.tool_policy.masked_paths)
            # Coding agent's corpus.jsonl must NEVER contain the holdout trace!
            corpus_text = (task.workdir / "specs" / "001-echo" / "corpus.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("secret", corpus_text)
            (task.workdir / "src" / "app.py").write_text(
                "import sys\nprint(f'echo:{sys.argv[1]}')\n", encoding="utf-8"
            )
            return 0, "ok"

        orch = Orchestrator(
            self.repo,
            self._cfg(holdout=True, require_holdout=True),
            contract_driver=CallbackDriver(contract_fn, name="c"),
            coding_driver=CallbackDriver(coding_fn, name="code"),
        )
        waiting = orch.run_request(req)
        orch.approve(waiting.run_id, accept_chg=True)
        done = orch.resume(waiting.run_id)
        self.assertEqual(done.status, "delivered", done.last_error)

        # ZERO holdout / transcript / contract-ws / .factory files inside target repo!
        self.assertFalse((self.repo / ".factory").exists())
        for p in self.repo.rglob("*"):
            if ".git" in p.parts:
                continue
            self.assertNotIn("holdout", p.name.lower())
            self.assertNotIn("transcript", p.name.lower())
            self.assertNotEqual(p.name, "contract-ws")

        # Coding-Agent policy masks the external runs dir containing holdout & transcripts.
        self.assertIn(str((orch.store.state_base / "runs").resolve()), seen_masked)

        # bwrap must fail closed when unavailable.
        with patch("factory.drivers.base.shutil.which", return_value=None):
            with self.assertRaises(SandboxError):
                wrap_with_bwrap(["echo", "hi"], self.repo)

        # Verify bwrap command masks external FACTORY_STATE_DIR/runs when binary exists.
        fake_runs = orch.store.state_base / "runs"
        fake_runs.mkdir(parents=True, exist_ok=True)
        argv = wrap_with_bwrap(
            ["echo", "hi"],
            orch.store.workspaces_dir / "ws",
            ("specs",),
            masked_paths=orch.store.masked_paths_for_agent(),
            bwrap_binary="/usr/bin/bwrap",
        )
        idx = argv.index(str(fake_runs.resolve()))
        self.assertEqual(argv[idx - 1], "--tmpfs")

    # ------------------------------------------------------------------
    # Adversarial 4: Open questions block --accept-chg & partial answers
    # ------------------------------------------------------------------
    def test_adversarial_4_open_questions_block_approval(self) -> None:
        req = self.tw.tmp / "request.md"
        req.write_text("# Echo\n\nEcho arg.\n", encoding="utf-8")
        round_num = {"n": 0}

        def contract_fn(task):
            round_num["n"] += 1
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            if round_num["n"] == 1:
                write_sample_contract(task.workdir, fid, open_question="First question?")
                spec = task.workdir / "specs" / fid / "spec.md"
                spec.write_text(
                    spec.read_text(encoding="utf-8") + "- [ ] Second question?\n",
                    encoding="utf-8",
                )
            elif round_num["n"] == 2:
                # Still leaves an unchecked open question even after answers!
                write_sample_contract(task.workdir, fid, open_question="Follow-up question?")
            else:
                write_sample_contract(task.workdir, fid, open_question=None)
            return 0, "ok"

        orch = Orchestrator(
            self.repo,
            self._cfg(holdout=False),
            contract_driver=CallbackDriver(contract_fn, name="c"),
            coding_driver=CallbackDriver(lambda t: (0, "ok"), name="code"),
        )
        w1 = orch.run_request(req)
        self.assertEqual(w1.status, "waiting_human")
        self.assertEqual(w1.escalation_reason, "open_questions")
        self.assertEqual(len(w1.pending_decisions), 2)

        # Combining --answer and --accept-chg must be rejected.
        with self.assertRaises(ValueError):
            orch.approve(w1.run_id, answers={"OQ-001": "A"}, accept_chg=True)

        # Passing --accept-chg alone while open questions exist must be rejected.
        with self.assertRaises(ValueError):
            orch.approve(w1.run_id, accept_chg=True)

        # Answering only 1 of 2 questions keeps run blocked from resume.
        orch.approve(w1.run_id, answers={"OQ-001": "keep"})
        with self.assertRaises(ValueError):
            orch.resume(w1.run_id)

        # Unknown decision id must be rejected.
        with self.assertRaises(ValueError):
            orch.approve(w1.run_id, answers={"BAD-999": "nope"})

        # Answer second question -> resume loops back to CONTRACT.
        orch.approve(w1.run_id, answers={"OQ-002": "drop"})
        w2 = orch.resume(w1.run_id)
        self.assertEqual(w2.status, "waiting_human")
        self.assertEqual(w2.escalation_reason, "open_questions")
        self.assertEqual(len(w2.pending_decisions), 1)

        # Resolve follow-up -> Round 3 has 0 open questions -> now reaches chg_approval!
        orch.approve(w2.run_id, answers={"OQ-001": "yes"})
        w3 = orch.resume(w2.run_id)
        self.assertEqual(w3.status, "waiting_human")
        self.assertEqual(w3.escalation_reason, "chg_approval")

    # ------------------------------------------------------------------
    # Property-based test: randomized hostile paths/symlinks in sync_contract_back
    # ------------------------------------------------------------------
    def test_property_sync_contract_back_rejects_hostile_paths(self) -> None:
        rng = random.Random(42)
        ws = WorkspaceManager(self.repo, ("specs", "tests/frozen", "changes", "ledger"))
        export_dir = self.tw.tmp / "export"
        target_dir = self.tw.tmp / "target"
        target_dir.mkdir()
        (target_dir / "specs" / "001-target").mkdir(parents=True)
        (target_dir / "specs" / "002-other").mkdir(parents=True)
        (target_dir / "corpus").mkdir(parents=True)
        (target_dir / "corpus" / "shared.txt").write_text("orig", encoding="utf-8")

        snapshot = ws.export_contract_workspace(target_dir, export_dir)

        (export_dir / "corpus" / "shared.txt").write_text("tampered", encoding="utf-8")
        (export_dir / "specs" / "002-other" / "spec.md").write_text("hijack", encoding="utf-8")
        (export_dir / "changes").mkdir(exist_ok=True)
        (export_dir / "changes" / "CHG-999.yaml").write_text("status: accepted\n", encoding="utf-8")
        outside = self.tw.tmp / "outside.txt"
        outside.write_text("secret", encoding="utf-8")
        for _ in range(30):
            tok = "".join(rng.choices(string.ascii_lowercase + string.digits, k=8))
            prefix = rng.choice(["tests/frozen", "ledger", ".git", ".factory", "src", "specs/002-other"])
            p = export_dir / prefix / f"{tok}.txt"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("evil", encoding="utf-8")
        sym = export_dir / "specs" / "001-target" / "escape.md"
        sym.symlink_to(outside)

        (export_dir / "specs" / "001-target" / "spec.md").write_text("ok", encoding="utf-8")
        (export_dir / "changes" / "CHG-1.yaml").write_text("status: accepted\n", encoding="utf-8")

        res = ws.sync_contract_back(
            export_dir,
            target_dir,
            snapshot,
            target_feature="001-target",
            allowed_change_path="changes/CHG-1.yaml",
        )
        self.assertIn("specs/001-target/spec.md", res.synced)
        self.assertIn("changes/CHG-1.yaml", res.synced)
        self.assertIn("changes/CHG-1.yaml", res.forced_proposed)
        self.assertIn("corpus/shared.txt", res.rejected)
        self.assertIn("specs/002-other/spec.md", res.rejected)
        self.assertIn("changes/CHG-999.yaml", res.rejected)
        self.assertIn("specs/001-target/escape.md", res.rejected)
        self.assertEqual((target_dir / "corpus" / "shared.txt").read_text(encoding="utf-8"), "orig")
        self.assertIn("status: proposed", (target_dir / "changes" / "CHG-1.yaml").read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # Recovery: resume --retry --extend-budget + auto cleanup
    # ------------------------------------------------------------------
    def test_resume_retry_extend_budget_and_cleanup(self) -> None:
        req = self.tw.tmp / "request.md"
        req.write_text("# Echo\n\nEcho arg.\n", encoding="utf-8")

        def contract_fn(task):
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            write_sample_contract(task.workdir, fid, include_holdout=False)
            return 0, "ok"

        calls = {"n": 0}

        def coding_fn(task):
            calls["n"] += 1
            if calls["n"] == 1:
                return 1, "transient failure"
            (task.workdir / "src" / "app.py").write_text(
                "import sys\nprint(f'echo:{sys.argv[1]}')\n", encoding="utf-8"
            )
            return 0, "ok"

        orch = Orchestrator(
            self.repo,
            self._cfg(holdout=False, coding_attempts=1),
            contract_driver=CallbackDriver(contract_fn, name="c"),
            coding_driver=CallbackDriver(coding_fn, name="code"),
        )
        w = orch.run_request(req)
        orch.approve(w.run_id, accept_chg=True)
        esc = orch.resume(w.run_id)
        self.assertEqual(esc.status, "escalated")

        with self.assertRaises(WorkspaceError):
            orch.resume(esc.run_id)

        done = orch.resume(esc.run_id, retry=True, extend_budget=2)
        self.assertEqual(done.status, "delivered", done.last_error)
        self.assertFalse((orch.store.workspaces_dir / done.run_id / "impl-ws").exists())


if __name__ == "__main__":
    unittest.main()
