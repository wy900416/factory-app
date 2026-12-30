"""Unit tests for factory.workspace: export isolation, whitelist sync, L2 rollback, single-stage commits."""

from __future__ import annotations

import unittest

import yaml

from factory.config import DEFAULT_PROTECTED_PATHS
from factory.workspace import WorkspaceError, WorkspaceManager
from tests.helpers import TempWorkspace, git, init_git_repo, write_sample_contract


class WorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()
        self.repo = init_git_repo(self.tw.tmp / "repo")
        self.ws = WorkspaceManager(self.repo, DEFAULT_PROTECTED_PATHS)

    def tearDown(self) -> None:
        self.tw.cleanup()

    def test_contract_export_excludes_git_and_src_and_sync_forces_proposed(self) -> None:
        (self.repo / ".factory" / "runs" / "r1").mkdir(parents=True, exist_ok=True)
        (self.repo / ".factory" / "runs" / "r1" / "secret.txt").write_text("hidden", encoding="utf-8")
        write_sample_contract(self.repo, "001-demo", change_status="proposed")

        export_dir = self.tw.tmp / "contract-ws"
        snap = self.ws.export_contract_workspace(self.repo, export_dir, request_text="# req\n")
        self.assertFalse((export_dir / ".git").exists())
        self.assertFalse((export_dir / "src").exists())
        self.assertFalse((export_dir / ".factory").exists())
        self.assertTrue((export_dir / "REQUEST.md").is_file())
        self.assertTrue((export_dir / "specs" / "001-demo" / "behaviors.yaml").is_file())

        # Agent attempts: (a) valid CHG set to accepted, (b) forbidden frozen edit, (c) forbidden src edit, (d) symlink.
        chg = export_dir / "changes" / "CHG-1.yaml"
        doc = yaml.safe_load(chg.read_text(encoding="utf-8"))
        doc["status"] = "accepted"
        chg.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

        (export_dir / "tests" / "frozen" / "evil@1").mkdir(parents=True, exist_ok=True)
        (export_dir / "tests" / "frozen" / "evil@1" / "manifest.json").write_text("{}", encoding="utf-8")
        (export_dir / "ledger").mkdir(parents=True, exist_ok=True)
        (export_dir / "ledger" / "known-deviations.yaml").write_text("[]\n", encoding="utf-8")
        (export_dir / "src").mkdir(parents=True, exist_ok=True)
        (export_dir / "src" / "hack.py").write_text("bad", encoding="utf-8")
        (export_dir / "corpus" / "escape.link").parent.mkdir(parents=True, exist_ok=True)
        (export_dir / "corpus" / "escape.link").symlink_to("/etc/hosts")

        target = self.tw.tmp / "target-sync"
        target.mkdir()
        res = self.ws.sync_contract_back(export_dir, target, snap, target_feature="001-demo")
        self.assertIn("changes/CHG-1.yaml", res.synced)
        self.assertIn("changes/CHG-1.yaml", res.forced_proposed)
        self.assertIn("tests/frozen/evil@1/manifest.json", res.rejected)
        self.assertIn("ledger/known-deviations.yaml", res.rejected)
        self.assertIn("src/hack.py", res.rejected)
        self.assertIn("corpus/escape.link", res.rejected)
        synced_doc = yaml.safe_load((target / "changes" / "CHG-1.yaml").read_text(encoding="utf-8"))
        self.assertEqual(synced_doc["status"], "proposed")

    def test_l2_detects_and_rolls_back_tracked_untracked_and_history_rewrites(self) -> None:
        base_sha = self.ws.current_head()
        wt = self.ws.create_worktree(self.tw.tmp / "impl-ws", base_sha)
        try:
            write_sample_contract(wt, "001-demo")
            c1 = self.ws.commit_contract_single_stage(
                wt, "001-demo", change_rel_path="changes/CHG-1.yaml", owner="tony"
            )
            self.assertEqual(git(wt, "rev-parse", f"{c1}^").stdout.strip(), base_sha)
            chg_doc = yaml.safe_load((wt / "changes" / "CHG-1.yaml").read_text(encoding="utf-8"))
            self.assertEqual(chg_doc["status"], "accepted")
            self.assertTrue(self.ws.check_protected_paths(wt, c1).ok)

            # Tracked edit to protected path.
            pre = self.ws.checkpoint_attempt(wt)
            spec = wt / "specs" / "001-demo" / "behaviors.yaml"
            original = spec.read_text(encoding="utf-8")
            spec.write_text(original + "# tampered\n", encoding="utf-8")
            chk = self.ws.check_protected_paths(wt, c1)
            self.assertFalse(chk.ok)
            self.assertIn("specs/001-demo/behaviors.yaml", chk.violations)
            self.ws.rollback_violating_attempt(wt, pre, c1)
            self.assertTrue(self.ws.check_protected_paths(wt, c1).ok)
            self.assertEqual(spec.read_text(encoding="utf-8"), original)

            # Untracked file inside protected dir.
            evil = wt / "tests" / "frozen" / "fake.txt"
            evil.parent.mkdir(parents=True, exist_ok=True)
            evil.write_text("tamper", encoding="utf-8")
            chk2 = self.ws.check_protected_paths(wt, c1)
            self.assertFalse(chk2.ok)
            self.assertIn("tests/frozen/fake.txt", chk2.violations)
            self.ws.rollback_violating_attempt(wt, pre, c1)
            self.assertFalse(evil.exists())

            # History rewrite (reset to base_sha).
            git(wt, "reset", "--hard", base_sha)
            chk3 = self.ws.check_protected_paths(wt, c1)
            self.assertFalse(chk3.ok)
            self.assertTrue(chk3.history_rewritten)
            self.ws.rollback_violating_attempt(wt, pre, c1)
            self.assertTrue(self.ws.check_protected_paths(wt, c1).ok)

            # Clean candidate commit chain: c2 -> c1 -> base.
            (wt / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
            c2 = self.ws.commit_candidate(wt, "2026-12-23-0001", contract_commit=c1, feature_id="001-demo")
            self.assertEqual(git(wt, "rev-parse", f"{c2}^").stdout.strip(), c1)
            self.assertEqual(git(wt, "rev-parse", f"{c1}^").stdout.strip(), base_sha)
        finally:
            self.ws.remove_worktree(wt)

    def test_rollback_contract_landing_preserves_artifacts_and_resets_head(self) -> None:
        base_sha = self.ws.current_head()
        wt = self.ws.create_worktree(self.tw.tmp / "contract-git", base_sha)
        try:
            write_sample_contract(wt, "001-demo", change_status="proposed")
            frozen_file = wt / "tests" / "frozen" / "demo-cli@1" / "manifest.json"
            frozen_file.parent.mkdir(parents=True, exist_ok=True)
            frozen_file.write_text('{"suite": "demo-cli@1"}\n', encoding="utf-8")

            c1 = self.ws.commit_contract_single_stage(
                wt, "001-demo", change_rel_path="changes/CHG-1.yaml", owner="tony"
            )
            self.assertNotEqual(c1, base_sha)

            preserve_dir = self.tw.tmp / "preserved-contract"
            returned = self.ws.rollback_contract_landing(
                wt, base_sha, change_rel_path="changes/CHG-1.yaml", preserve_dir=preserve_dir
            )
            self.assertEqual(returned, preserve_dir.resolve())
            self.assertEqual(self.ws.current_head(wt), base_sha)

            # Generated contract files remain intact in the worktree.
            self.assertTrue((wt / "specs" / "001-demo" / "behaviors.yaml").is_file())
            self.assertTrue((wt / "specs" / "001-demo" / "corpus.jsonl").is_file())
            self.assertTrue((wt / "changes" / "CHG-1.yaml").is_file())
            chg_doc = yaml.safe_load((wt / "changes" / "CHG-1.yaml").read_text(encoding="utf-8"))
            self.assertEqual(chg_doc["status"], "proposed")

            # Unlanded frozen suite is cleared from worktree (so re-freeze succeeds) but preserved in snapshot.
            self.assertFalse((wt / "tests" / "frozen").exists())
            self.assertTrue((preserve_dir / "specs" / "001-demo" / "behaviors.yaml").is_file())
            self.assertTrue((preserve_dir / "changes" / "CHG-1.yaml").is_file())
            self.assertTrue((preserve_dir / "tests" / "frozen" / "demo-cli@1" / "manifest.json").is_file())
        finally:
            self.ws.remove_worktree(wt)

    def test_empty_protected_paths_rejected(self) -> None:
        with self.assertRaises(WorkspaceError):
            WorkspaceManager(self.repo, ())


if __name__ == "__main__":
    unittest.main()
