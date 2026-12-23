"""Unit tests for factory.gate including anti-shadowing security invariant."""

from __future__ import annotations

import unittest

from factory.gate import GateConfigError, GateRunner
from tests.helpers import TempWorkspace, create_fake_bp, git, init_git_repo, write_sample_contract


class GateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()
        self.bp_dir, self.bp_commit = create_fake_bp(self.tw.tmp / "bp")
        self.repo = init_git_repo(self.tw.tmp / "target")

    def tearDown(self) -> None:
        self.tw.cleanup()

    def test_verify_and_pin_semantics(self) -> None:
        runner = GateRunner(self.bp_home_path(), bp_commit=self.bp_commit[:7])
        info = runner.verify()
        self.assertEqual(info.version, "bp 0.2.0-fake")
        self.assertIsNone(info.warning)

        # Add newer commit in bp repo: non-strict warns, strict rejects.
        (self.bp_dir / "NOTES.md").write_text("newer\n", encoding="utf-8")
        git(self.bp_dir, "add", "NOTES.md")
        git(self.bp_dir, "commit", "-m", "newer")

        info2 = GateRunner(self.bp_dir, bp_commit=self.bp_commit[:7]).verify()
        self.assertIsNotNone(info2.warning)

        with self.assertRaises(GateConfigError):
            GateRunner(self.bp_dir, bp_commit=self.bp_commit[:7], bp_pin_strict=True).verify()

        with self.assertRaises(GateConfigError):
            GateRunner(self.bp_dir, bp_commit="deadbeef").verify()

    def test_hostile_target_cli_never_shadows_trusted_bp(self) -> None:
        """A malicious cli/bp.py placed inside target repo MUST NEVER be executed."""
        poison_dir = self.repo / "cli"
        poison_dir.mkdir(parents=True, exist_ok=True)
        marker = self.tw.tmp / "pwned.txt"
        (poison_dir / "__init__.py").write_text("", encoding="utf-8")
        (poison_dir / "bp.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('pwned')\n"
            "def main(): return 0\n",
            encoding="utf-8",
        )
        (poison_dir / "__main__.py").write_text(
            "from .bp import main\nraise SystemExit(main())\n",
            encoding="utf-8",
        )
        runner = GateRunner(self.bp_dir, bp_commit=self.bp_commit)
        info = runner.verify()
        self.assertEqual(info.version, "bp 0.2.0-fake")
        write_sample_contract(self.repo, "001-demo")
        chk = runner.spec_check(self.repo, ["001-demo"])
        self.assertTrue(chk.ok)
        self.assertFalse(marker.exists(), "target repo shadowed trusted bp!")

    def bp_home_path(self):
        return self.bp_dir


if __name__ == "__main__":
    unittest.main()
