"""Unit tests for factory.gate including python -I anti-shadowing security invariant."""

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

    def test_default_bundled_bpack_discovery(self) -> None:
        runner = GateRunner()
        info = runner.verify()
        self.assertTrue(info.version.startswith("bp 0.3."))

    def test_verify_and_pin_semantics(self) -> None:
        runner = GateRunner(self.bp_dir, bp_commit=self.bp_commit[:7])
        info = runner.verify()
        self.assertEqual(info.version, "bp 0.3.0-fake")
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
        """Malicious bpack/cli.py AND cli/bp.py inside target repo MUST NEVER be executed."""
        marker = self.tw.tmp / "pwned.txt"
        payload = (
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('pwned')\n"
            "def main(argv=None): return 0\n"
        )
        for pkg, mod in (("bpack", "cli.py"), ("cli", "bp.py")):
            poison_dir = self.repo / pkg
            poison_dir.mkdir(parents=True, exist_ok=True)
            (poison_dir / "__init__.py").write_text("", encoding="utf-8")
            (poison_dir / mod).write_text(payload, encoding="utf-8")

        write_sample_contract(self.repo, "001-demo")

        # Verify against both bundled real bpack and explicit bp_home.
        for runner in (GateRunner(), GateRunner(self.bp_dir, bp_commit=self.bp_commit)):
            info = runner.verify()
            self.assertTrue(info.version.startswith("bp "))
            chk = runner.check_contract(self.repo, ["001-demo"])
            self.assertTrue(chk.ok, chk.to_dict())
            self.assertFalse(marker.exists(), "target repo shadowed trusted bpack!")


if __name__ == "__main__":
    unittest.main()
