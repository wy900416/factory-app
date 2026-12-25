"""Migrated `bp check` CLI, `evaluate_check`, offline actuals, and declarative invariant tests (Batch 2C)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import yaml

from bpack.check import evaluate_check
from bpack.cli import main as bp_main
from bpack.corpus import load_corpus


IMPL_SOURCE = """\
import json, sys

cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "index":
    print(json.dumps({"count": 2}))
    raise SystemExit(0)
elif cmd == "risk":
    print("high  asm")
    raise SystemExit(0)
elif cmd == "fail":
    sys.stderr.write("bad input\\n")
    raise SystemExit(1)
raise SystemExit(2)
"""


class CheckCommandAndInvariantsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "specs/systems").mkdir(parents=True)
        self.fdir = self.root / "specs/001-specd"
        self.fdir.mkdir(parents=True)
        (self.root / "changes").mkdir()
        (self.root / "ledger").mkdir()

        self.boundary_doc = {
            "system": "specd",
            "owner": "team",
            "version": 1,
            "declared_at": "2026-12-04",
            "faces": {
                "upstream": [{"protocol": "cli", "operations": ["index", "risk", "fail"], "auth": "none"}],
                "user": [{"surface": "terminal", "observables": ["exit_code", "stdout", "stderr"]}],
                "downstream": [],
            },
            "outcomes": {"success": "exit 0", "blocked": "exit 1"},
            "exclude": [],
            "state": {"ro": {"mode": "read-only", "paths": "per trace"}},
            "env": {"clock": "fixed"},
            "comparators": [
                {"path": "exit_code", "mode": "exact"},
                {"path": "stdout", "mode": "exact"},
                {"path": "stderr", "mode": "exact"},
            ],
            "unknowns": [],
        }
        self.pack_doc = {
            "pack": "specd/cli",
            "version": 1,
            "boundary": "specd@1",
            "owner": "team",
            "updated_at": "2026-12-04",
            "behaviors": [
                {
                    "id": "BEH-SPECD-004",
                    "title": "blocked run",
                    "given": "bad input",
                    "when": "fail",
                    "then": "exits 1",
                    "examples": ["TR-0008"],
                    "comparators": ["exit_code", "stdout", "stderr"],
                    "since": 1,
                },
                {
                    "id": "BEH-SPECD-005",
                    "title": "index json",
                    "given": "repo",
                    "when": "index",
                    "then": "prints json",
                    "examples": ["TR-0001", "TR-0002"],
                    "comparators": ["exit_code", "stdout", "stderr"],
                    "since": 1,
                },
                {
                    "id": "BEH-SPECD-011",
                    "title": "risk row",
                    "given": "repo",
                    "when": "risk",
                    "then": "prints risk",
                    "examples": ["TR-0021"],
                    "comparators": ["exit_code", "stdout", "stderr"],
                    "since": 1,
                },
            ],
        }
        rows = [
            {
                "id": "TR-0001",
                "behavior": "BEH-SPECD-005",
                "boundary": "specd@1",
                "outcome": "success",
                "inbound": {"argv": ["index"]},
                "state": {"paths": []},
                "env": {"clock": "fixed"},
                "outbound": {"exit_code": 0, "stdout": '{"count": 2}\n', "stderr": ""},
                "source": "hand",
            },
            {
                "id": "TR-0002",
                "behavior": "BEH-SPECD-005",
                "boundary": "specd@1",
                "outcome": "success",
                "inbound": {"argv": ["index", "--extra"]},
                "state": {"paths": []},
                "env": {"clock": "fixed"},
                "outbound": {"exit_code": 0, "stdout": '{"count": 2}\n', "stderr": ""},
                "source": "hand",
            },
            {
                "id": "TR-0008",
                "behavior": "BEH-SPECD-004",
                "boundary": "specd@1",
                "outcome": "blocked",
                "inbound": {"argv": ["fail"]},
                "state": {"paths": []},
                "env": {"clock": "fixed"},
                "outbound": {"exit_code": 1, "stdout": "", "stderr": "bad input\n"},
                "source": "hand",
            },
            {
                "id": "TR-0021",
                "behavior": "BEH-SPECD-011",
                "boundary": "specd@1",
                "outcome": "success",
                "inbound": {"argv": ["risk"]},
                "state": {"paths": []},
                "env": {"clock": "fixed"},
                "outbound": {"exit_code": 0, "stdout": "high  asm\n", "stderr": ""},
                "source": "hand",
            },
        ]
        self.boundary_path = self.root / "specs/systems/specd.boundary.yaml"
        self.pack_path = self.fdir / "behaviors.yaml"
        self.corpus_path = self.fdir / "corpus.jsonl"
        self.source_path = self.root / "specd.py"
        self.change_path = self.root / "changes/CHG-1.yaml"
        self.kd_path = self.root / "ledger/known-deviations.yaml"

        self.boundary_path.write_text(yaml.safe_dump(self.boundary_doc), encoding="utf-8")
        self.pack_path.write_text(yaml.safe_dump(self.pack_doc), encoding="utf-8")
        self.corpus_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        self.source_path.write_text(IMPL_SOURCE, encoding="utf-8")
        self.change_path.write_text(
            "change: CHG-1\npack: specd/cli@1\nboundary: specd@1\n"
            "behaviors: [BEH-SPECD-011]\nstatus: proposed\n",
            encoding="utf-8",
        )
        self.kd_path.write_text(
            "- id: KD-001\n"
            "  system: specd@1\n"
            "  behaviors: [BEH-SPECD-004]\n"
            "  match: {path: stderr, contains: 'Traceback (most recent call last)'}\n"
            "  symptom: traceback on fail\n"
            "  repro: specd fail\n"
            "  why_excluded: legacy\n"
            "  risk: low\n"
            "  owner: team\n"
            "  review_by: 2028-01-01\n",
            encoding="utf-8",
        )
        self.traces = load_corpus(
            self.corpus_path, boundary=self.boundary_doc, pack=self.pack_doc, root=self.root
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_check(self, *extra: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = bp_main(
                [
                    "check",
                    "--root",
                    str(self.root),
                    "--boundary",
                    str(self.boundary_path),
                    "--pack",
                    str(self.pack_path),
                    "--corpus",
                    str(self.corpus_path),
                    *extra,
                ]
            )
        return code, out.getvalue(), err.getvalue()

    def write_actuals(self, mutate=None) -> Path:
        rows = []
        for trace in self.traces:
            actual = dict(trace.outbound)
            if mutate:
                mutate(trace.id, actual)
            rows.append({"id": trace.id, "actual": actual})
        path = self.root / "actuals.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return path

    def test_end_to_end_against_source_and_feature_flag(self) -> None:
        code, out, err = self.run_check("--source", str(self.source_path))
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["summary"]["clean"], 4)
        self.assertEqual(report["exit_code"], 0)

        (self.fdir / "runner.yaml").write_text("source: specd.py\nroot: .\n", encoding="utf-8")
        out2, err2 = io.StringIO(), io.StringIO()
        with redirect_stdout(out2), redirect_stderr(err2):
            f_code = bp_main(["check", "--root", str(self.root), "--feature", "001-specd"])
        self.assertEqual(f_code, 0, err2.getvalue())

    def test_trace_filter_reports_selection(self) -> None:
        path = self.write_actuals()
        code, out, err = self.run_check("--actuals", str(path), "--trace", "TR-0021")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["selection"], {"selected": 1, "total": 4})
        self.assertEqual(report["summary"]["clean"], 1)
        self.assertEqual([row["trace"] for row in report["results"]], ["TR-0021"])

    def test_filters_keep_full_change_validation(self) -> None:
        code, out, err = self.run_check(
            "--source",
            str(self.source_path),
            "--trace",
            "TR-0001",
            "--change",
            str(self.change_path),
        )
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["summary"]["clean"], 1)
        self.assertEqual(report["change"], "CHG-1")

    def test_behavior_and_limit_filters(self) -> None:
        code, out, err = self.run_check(
            "--source",
            str(self.source_path),
            "--behavior",
            "BEH-SPECD-005",
            "--limit",
            "1",
        )
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["summary"]["clean"], 1)
        self.assertEqual(report["results"][0]["behavior"], "BEH-SPECD-005")

    def test_unknown_trace_and_non_positive_limit_exit_2(self) -> None:
        code, _, err = self.run_check("--source", str(self.source_path), "--trace", "TR-NOPE")
        self.assertEqual(code, 2)
        self.assertIn("unknown trace(s): TR-NOPE", err)

        code_lim, _, err_lim = self.run_check("--source", str(self.source_path), "--limit", "0")
        self.assertEqual(code_lim, 2)
        self.assertIn("--limit must be a positive integer", err_lim)

    def test_regression_via_recorded_actuals(self) -> None:
        def mutate(tid, actual):
            if tid == "TR-0021":
                actual["stdout"] = "risk=high asm\n"

        path = self.write_actuals(mutate)
        code, out, _ = self.run_check("--actuals", str(path))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["summary"]["regression"], 1)

    def test_known_deviation_matches_symptom_and_rejects_unrelated_diff(self) -> None:
        def match_mutate(tid, actual):
            if tid == "TR-0008":
                actual["stderr"] = "Traceback (most recent call last):\n  ...\n"

        path = self.write_actuals(match_mutate)
        code, out, err = self.run_check(
            "--actuals",
            str(path),
            "--known-deviations",
            str(self.kd_path),
            "--today",
            "2026-12-25",
        )
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["summary"]["known deviation"], 1)
        row = next(r for r in report["results"] if r["trace"] == "TR-0008")
        self.assertEqual(row["known_deviation"], "KD-001")

        def unrelated_mutate(tid, actual):
            if tid == "TR-0008":
                actual["stdout"] = "bogus\n"

        path2 = self.write_actuals(unrelated_mutate)
        code2, out2, _ = self.run_check(
            "--actuals",
            str(path2),
            "--known-deviations",
            str(self.kd_path),
            "--today",
            "2026-12-25",
        )
        self.assertEqual(code2, 1)
        rep2 = json.loads(out2)
        self.assertEqual(rep2["summary"]["known deviation"], 0)
        self.assertEqual(rep2["summary"]["regression"], 1)

    def test_expired_known_deviation_exits_2(self) -> None:
        path = self.write_actuals()
        code, _, err = self.run_check(
            "--actuals",
            str(path),
            "--known-deviations",
            str(self.kd_path),
            "--today",
            "2029-01-01",
        )
        self.assertEqual(code, 2)
        self.assertIn("due for review", err)

    def test_declared_change_holds_for_proposed_and_passes_with_allow_proposed(self) -> None:
        def mutate(tid, actual):
            if tid == "TR-0021":
                actual["stdout"] = "risk=high asm\n"

        path = self.write_actuals(mutate)
        code, out, _ = self.run_check("--actuals", str(path), "--change", str(self.change_path))
        self.assertEqual(code, 1)
        report = json.loads(out)
        self.assertEqual(report["summary"]["declared change"], 1)
        self.assertTrue(report["unapproved"])

        a_code, a_out, _ = self.run_check(
            "--actuals", str(path), "--change", str(self.change_path), "--allow-proposed"
        )
        self.assertEqual(a_code, 0)
        a_rep = json.loads(a_out)
        self.assertTrue(a_rep["unapproved"])
        self.assertFalse(a_rep["require_accepted"])

    def test_markdown_output_and_validation_or_missing_source_errors(self) -> None:
        path = self.write_actuals()
        code, out, _ = self.run_check("--actuals", str(path), "--format", "markdown")
        self.assertEqual(code, 0)
        self.assertIn("# Diff report", out)

        bad = self.root / "bad.yaml"
        bad.write_text("unknowns: [x]\n", encoding="utf-8")
        out_b, err_b = io.StringIO(), io.StringIO()
        with redirect_stdout(out_b), redirect_stderr(err_b):
            b_code = bp_main(
                [
                    "check",
                    "--boundary",
                    str(bad),
                    "--pack",
                    str(self.pack_path),
                    "--corpus",
                    str(self.corpus_path),
                ]
            )
        self.assertEqual(b_code, 2)

        code_no_src, _, err_no_src = self.run_check()
        self.assertEqual(code_no_src, 2)
        self.assertIn("--source or --actuals", err_no_src)

    def test_declarative_invariants_pass_and_fail_closed_on_violation(self) -> None:
        pack = yaml.safe_load(self.pack_path.read_text(encoding="utf-8"))
        for beh in pack["behaviors"]:
            if beh["id"] == "BEH-SPECD-005":
                beh["invariants"] = [
                    {"type": "exit_code_in", "values": [0]},
                    {"type": "stdout_contains", "value": "count"},
                    {"type": "stderr_empty_on_success"},
                    {"type": "json_valid"},
                ]
        clean = evaluate_check(
            self.boundary_doc, pack, self.corpus_path, source=self.source_path, root=self.root
        )
        self.assertEqual(clean.report.exit_code, 0)

        # Unsupported invariant type must fail closed as regression
        pack["behaviors"][1]["invariants"] = [{"type": "unknown_magic_invariant"}]
        bad_inv = evaluate_check(
            self.boundary_doc, pack, self.corpus_path, source=self.source_path, root=self.root
        )
        self.assertEqual(bad_inv.report.exit_code, 1)
        self.assertGreaterEqual(bad_inv.report.summary()["regression"], 1)


if __name__ == "__main__":
    unittest.main()
