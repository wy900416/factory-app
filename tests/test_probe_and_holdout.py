"""Unit tests for M3 holdout extraction/verification and ambiguity probe."""

from __future__ import annotations

import json
import unittest

import yaml

from factory.drivers.mock import CallbackDriver
from factory.gate import GateRunner
from factory.holdout import extract_holdout_traces, verify_holdout
from factory.probe import run_probe, should_run_probe
from tests.helpers import TempWorkspace, create_fake_bp, init_git_repo, write_sample_contract


class ProbeAndHoldoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()
        self.bp_dir, _ = create_fake_bp(self.tw.tmp / "bp")
        self.gate = GateRunner(self.bp_dir)
        self.repo = init_git_repo(self.tw.tmp / "repo")

    def tearDown(self) -> None:
        self.tw.cleanup()

    def test_holdout_extraction_strips_public_and_detects_overfitting(self) -> None:
        write_sample_contract(self.repo, "001-demo", include_holdout=True)
        hdir = self.tw.tmp / "holdout"
        ext = extract_holdout_traces(self.repo / "specs" / "001-demo", hdir)
        self.assertEqual(ext.count, 1)
        self.assertEqual(ext.trace_ids, ("TR-0002",))

        public_corpus = (self.repo / "specs" / "001-demo" / "corpus.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("TR-0002", public_corpus)
        pack = yaml.safe_load((self.repo / "specs" / "001-demo" / "behaviors.yaml").read_text(encoding="utf-8"))
        self.assertEqual(pack["behaviors"][0]["examples"], ["TR-0001"])

        # Hardcoded implementation passes public TR-0001 but fails holdout TR-0002.
        (self.repo / "src" / "app.py").write_text("print('echo:hello')\n", encoding="utf-8")
        pub_chk = self.gate.check(self.repo, feature="001-demo")
        self.assertTrue(pub_chk.ok)
        hold_chk = verify_holdout(self.gate, self.repo, "001-demo", ext.holdout_path)
        self.assertFalse(hold_chk.ok)

        # General implementation passes holdout too.
        (self.repo / "src" / "app.py").write_text("import sys\nprint(f'echo:{sys.argv[1]}')\n", encoding="utf-8")
        self.assertTrue(verify_holdout(self.gate, self.repo, "001-demo", ext.holdout_path).ok)

    def test_probe_policy_clean_divergence_and_both_wrong(self) -> None:
        self.assertTrue(should_run_probe("auto", "GREENFIELD", 1))
        self.assertTrue(should_run_probe("auto", "INCREMENT", 3))
        self.assertFalse(should_run_probe("auto", "INCREMENT", 1))
        self.assertFalse(should_run_probe("never", "GREENFIELD", 5))
        self.assertTrue(should_run_probe("always", "INCREMENT", 0))

        write_sample_contract(self.repo, "001-demo")
        run_dir = self.tw.tmp / "run"

        def mk_driver(code: str, name: str, vendor: str) -> CallbackDriver:
            def fn(task):
                (task.workdir / "impl.py").write_text(code, encoding="utf-8")
                return 0, "done"
            return CallbackDriver(fn, name=name, vendor=vendor)

        # Clean: both match expected.
        out_clean = run_probe(
            self.gate,
            [
                mk_driver("import sys\nprint(f'echo:{sys.argv[1]}')\n", "d-a", "v1"),
                mk_driver("import sys\nprint('echo:' + sys.argv[1])\n", "d-b", "v2"),
            ],
            self.repo,
            "001-demo",
            run_dir,
            timeout_s=30,
            env_allowlist=("PATH",),
        )
        self.assertEqual(out_clean.status, "clean")

        # Divergence: A != B.
        out_div = run_probe(
            self.gate,
            [
                mk_driver("print('echo:hello')\n", "d-a", "v1"),
                mk_driver("print('different')\n", "d-b", "v2"),
            ],
            self.repo,
            "001-demo",
            run_dir,
            timeout_s=30,
            env_allowlist=("PATH",),
        )
        self.assertEqual(out_div.status, "escalate")
        self.assertIn("ambiguity detected", out_div.summary)
        self.assertEqual(len(out_div.decisions), 1)

        # Both agree but contradict expected contract.
        out_wrong = run_probe(
            self.gate,
            [
                mk_driver("print('both-wrong')\n", "d-a", "v1"),
                mk_driver("print('both-wrong')\n", "d-b", "v2"),
            ],
            self.repo,
            "001-demo",
            run_dir,
            timeout_s=30,
            env_allowlist=("PATH",),
        )
        self.assertEqual(out_wrong.status, "escalate")
        self.assertIn("expectation mismatch", out_wrong.summary)


if __name__ == "__main__":
    unittest.main()
