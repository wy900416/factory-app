"""Always-on integration test exercising factory <-> bundled bpack over python -I subprocess."""

from __future__ import annotations

import json
import unittest

from factory.config import DEFAULT_PROTECTED_PATHS
from factory.gate import GateRunner
from factory.workspace import WorkspaceManager
from tests.helpers import TempWorkspace, git, init_git_repo, write_sample_contract


class RealBpackIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()
        self.repo = init_git_repo(self.tw.tmp / "real-app")

    def tearDown(self) -> None:
        self.tw.cleanup()

    def test_single_stage_protect_gate_and_candidate_tamper_rejection(self) -> None:
        gate = GateRunner()  # Auto-discovers bundled bpack and invokes via `python -I`.
        info = gate.verify()
        self.assertTrue(info.version.startswith("bp 0.3."))

        ws = WorkspaceManager(self.repo, DEFAULT_PROTECTED_PATHS)
        base_commit = ws.current_head()
        gate.init_workspace(self.repo, "tony")
        fid = gate.new_feature(self.repo, "Echo command baseline", "tony")
        write_sample_contract(self.repo, fid, boundary_name="echo", pack_name="echo/cli")

        # Contract check passes with zero errors and zero open questions.
        chk = gate.check_contract(self.repo, [fid])
        self.assertTrue(chk.ok, json.dumps(chk.to_dict(), indent=2))
        self.assertEqual(chk.open_questions, ())

        # Single-stage landing: freeze + accept CHG + commit -> verified by bp protect --allow-inline-chg.
        gate.freeze(self.repo, fid, verify_discriminating=True)
        c1 = ws.commit_contract_single_stage(
            self.repo, fid, change_rel_path="changes/CHG-1.yaml", owner="tony"
        )
        self.assertEqual(git(self.repo, "rev-parse", f"{c1}^").stdout.strip(), base_commit)

        prot_inline = gate.protect(self.repo, base=base_commit, head=c1, allow_inline_chg=True)
        self.assertTrue(prot_inline.ok, prot_inline.errors)

        # Without --allow-inline-chg, an inline accepted CHG MUST be rejected!
        prot_strict = gate.protect(self.repo, base=base_commit, head=c1, allow_inline_chg=False)
        self.assertFalse(prot_strict.ok)

        # Clean implementation candidate commit passes strict bp gate --checkout-head.
        (self.repo / "README.md").write_text("# Sample App (verified)\n", encoding="utf-8")
        c2 = ws.commit_candidate(self.repo, "2026-12-23-0001", contract_commit=c1, feature_id=fid)
        rep = gate.gate(
            self.repo,
            base=c1,
            head=c2,
            allow_inline_chg=False,
            features=(fid,),
            checkout_head=True,
        )
        self.assertTrue(rep.ok, json.dumps(rep.to_dict(), indent=2))
        self.assertEqual(git(self.repo, "rev-parse", f"{c2}^").stdout.strip(), c1)

        # Hostile candidate trying to tamper with frozen suite or changes/ MUST be blocked!
        suite_manifest = self.repo / "tests" / "frozen" / "echo.cli@1" / "manifest.json"
        suite_manifest.write_text(suite_manifest.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-m", "tamper frozen suite")
        c_bad = ws.current_head()
        rep_bad = gate.gate(
            self.repo,
            base=c1,
            head=c_bad,
            allow_inline_chg=False,
            features=(fid,),
            checkout_head=True,
        )
        self.assertFalse(rep_bad.ok)
        self.assertTrue(any(c.name == "protect" and not c.ok for c in rep_bad.checks))


if __name__ == "__main__":
    unittest.main()
