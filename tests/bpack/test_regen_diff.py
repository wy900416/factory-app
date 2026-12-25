"""Migrated regeneration prompt & pairwise implementation diff tests (Batch 2C)."""

from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from bpack.cli import main as bp_main
from bpack.frozen import generate, load_suite
from bpack.regen import build_regen_prompt, compare_implementations


def run_bp(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = bp_main(list(argv))
    return code, out.getvalue(), err.getvalue()


OK_TOOL = """\
import sys
if len(sys.argv) < 2 or sys.argv[1] != "run":
    print("bad usage", file=sys.stderr)
    raise SystemExit(2)
print("ok")
"""

DIFF_TOOL = """\
import sys
if len(sys.argv) < 2 or sys.argv[1] != "run":
    print("bad usage", file=sys.stderr)
    raise SystemExit(2)
print("different")
"""


class RegenerationPromptTest(unittest.TestCase):
    def test_cli_prompt_covers_pack_and_hides_implementation(self) -> None:
        boundary = {
            "system": "specd",
            "owner": "team",
            "version": 1,
            "declared_at": "2026-12-04",
            "source": {"entry": "tools/specd.py"},
            "faces": {
                "upstream": [{"protocol": "cli", "operations": ["check", "hash", "index"], "auth": "none"}],
                "user": [{"surface": "terminal", "observables": ["exit_code", "stdout", "stderr"]}],
                "downstream": [],
            },
            "outcomes": {"success": "exit 0"},
            "state": {"tree": {"mode": "read-only", "paths": "per trace"}},
            "env": {"clock": "fixed", "git": "present"},
            "comparators": [{"path": "stdout", "mode": "exact"}],
            "unknowns": [],
        }
        pack = {
            "pack": "specd/cli",
            "version": 6,
            "boundary": "specd@1",
            "owner": "team",
            "updated_at": "2026-12-04",
            "behaviors": [
                {
                    "id": "BEH-SPECD-001",
                    "title": "check",
                    "given": "repo",
                    "when": "check",
                    "then": "ok",
                    "examples": ["TR-1"],
                    "comparators": ["stdout"],
                    "since": 1,
                }
            ],
        }
        prompt = build_regen_prompt(boundary, pack, "specs/002-specd/corpus.jsonl")
        self.assertIn("BEH-SPECD-001", prompt)
        for cmd in ("check", "hash", "index"):
            self.assertIn(cmd, prompt)
        self.assertIn("tests/frozen/specd.cli@6", prompt)
        self.assertNotIn("tools/specd.py", prompt)
        self.assertIn("without reading any existing implementation", prompt)
        self.assertIn("## Execution environment", prompt)
        self.assertIn('`git`: `"present"`', prompt)
        self.assertIn("upstream protocol: `cli`", prompt)

    def test_http_stateful_downstream_prompt_describes_service_and_stores(self) -> None:
        boundary = {
            "system": "taskhub",
            "owner": "team",
            "version": 1,
            "declared_at": "2026-12-20",
            "faces": {
                "upstream": [{"protocol": "http", "operations": ["POST /tasks"], "auth": "none"}],
                "user": [{"surface": "http", "observables": ["response"]}],
                "downstream": [{"name": "webhook", "kind": "http", "base_url_env": "WEBHOOK_BASE_URL"}],
            },
            "outcomes": {"created": "201"},
            "state": {"tasks_db": {"mode": "inside", "kind": "sqlite", "target": "tasks.db"}},
            "env": {"clock": "fixed"},
            "comparators": [{"path": "response.status", "mode": "exact"}],
            "unknowns": [],
        }
        pack = {
            "pack": "taskhub/http",
            "version": 1,
            "boundary": "taskhub@1",
            "owner": "team",
            "updated_at": "2026-12-20",
            "behaviors": [
                {
                    "id": "BEH-TASK-001",
                    "title": "create task",
                    "given": "empty db",
                    "when": "POST /tasks",
                    "then": "201",
                    "examples": ["TR-1"],
                    "comparators": ["response.status"],
                    "since": 1,
                }
            ],
        }
        prompt = build_regen_prompt(boundary, pack, "specs/001-taskhub/corpus.jsonl")
        self.assertIn("upstream protocol: `http`", prompt)
        self.assertIn("## Isolated mutable state (`mode: inside`)", prompt)
        self.assertIn("`tasks_db`: `kind: sqlite`, target `tasks.db`", prompt)
        self.assertIn("## Downstream HTTP endpoints (`mode: outside`)", prompt)
        self.assertIn("`webhook`: base URL in `$WEBHOOK_BASE_URL`", prompt)
        self.assertIn("tests/frozen/taskhub.http@1", prompt)

    def test_bp_regen_cli_writes_prompt_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "specs/systems").mkdir(parents=True)
            fdir = root / "specs/001-demo"
            fdir.mkdir(parents=True)
            (root / "specs/systems/demo.boundary.yaml").write_text(
                "system: demo\nowner: t\nversion: 1\ndeclared_at: 2026-01-01\n"
                "faces:\n  upstream:\n    - protocol: cli\n      operations: [run]\n"
                "  user:\n    - surface: terminal\n      observables: [stdout]\n"
                "  downstream: []\n"
                "outcomes:\n  success: exit 0\n"
                "state:\n  ro:\n    mode: read-only\n    paths: per trace\n"
                "env:\n  clock: fixed\n"
                "comparators:\n  - path: stdout\n    mode: exact\n"
                "unknowns: []\n",
                encoding="utf-8",
            )
            (fdir / "behaviors.yaml").write_text(
                "pack: demo/cli\nversion: 1\nboundary: demo@1\nowner: t\nupdated_at: 2026-01-01\n"
                "behaviors:\n  - id: BEH-1\n    title: run\n    given: g\n    when: w\n    then: t\n"
                "    examples: [TR-1]\n    comparators: [stdout]\n    since: 1\n",
                encoding="utf-8",
            )
            (fdir / "corpus.jsonl").write_text(
                json.dumps(
                    {
                        "id": "TR-1",
                        "behavior": "BEH-1",
                        "boundary": "demo@1",
                        "outcome": "success",
                        "inbound": {"argv": ["run"]},
                        "state": {"paths": []},
                        "env": {"clock": "fixed"},
                        "outbound": {"stdout": "ok\n"},
                        "source": "hand",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            out_file = root / "prompt.md"
            code, _, err = run_bp(
                "regen", "--root", str(root), "--feature", "001-demo", "--out", str(out_file)
            )
            self.assertEqual(code, 0, err)
            self.assertTrue(out_file.read_text(encoding="utf-8").startswith("# Regenerate"))


class PairwiseDiffAndNonPythonParityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "specs/systems").mkdir(parents=True)
        self.fdir = self.root / "specs/001-demo"
        self.fdir.mkdir(parents=True)
        (self.root / "legacy").mkdir()
        (self.root / "legacy/a.tool").write_text(OK_TOOL, encoding="utf-8")
        (self.root / "legacy/b.tool").write_text(OK_TOOL, encoding="utf-8")
        (self.root / "legacy/diff.tool").write_text(DIFF_TOOL, encoding="utf-8")
        (self.root / "legacy/ok.py").write_text(OK_TOOL, encoding="utf-8")
        (self.root / "legacy/diff.py").write_text(DIFF_TOOL, encoding="utf-8")

        boundary = {
            "system": "demo",
            "owner": "tester",
            "version": 1,
            "declared_at": "2026-01-01",
            "faces": {
                "upstream": [{"protocol": "cli", "operations": ["run"], "auth": "none"}],
                "user": [{"surface": "terminal", "observables": ["exit_code", "stdout", "stderr"]}],
                "downstream": [],
            },
            "outcomes": {"success": "exit 0"},
            "state": {"ro": {"mode": "read-only", "paths": "per trace"}},
            "env": {"clock": "fixed"},
            "comparators": [
                {"path": "exit_code", "mode": "exact"},
                {"path": "stdout", "mode": "exact"},
                {"path": "stderr", "mode": "exact"},
            ],
            "unknowns": [],
        }
        pack = {
            "pack": "demo/cli",
            "version": 1,
            "boundary": "demo@1",
            "owner": "tester",
            "updated_at": "2026-01-01",
            "behaviors": [
                {
                    "id": "BEH-DEMO-001",
                    "title": "run",
                    "given": "none",
                    "when": "run",
                    "then": "prints ok",
                    "examples": ["TR-1"],
                    "comparators": ["exit_code", "stdout", "stderr"],
                    "since": 1,
                },
                {
                    "id": "BEH-DEMO-002",
                    "title": "run second",
                    "given": "none",
                    "when": "run 2",
                    "then": "prints ok",
                    "examples": ["TR-2"],
                    "comparators": ["exit_code", "stdout", "stderr"],
                    "since": 1,
                },
            ],
        }
        import yaml

        (self.root / "specs/systems/demo.boundary.yaml").write_text(
            yaml.safe_dump(boundary), encoding="utf-8"
        )
        (self.fdir / "behaviors.yaml").write_text(yaml.safe_dump(pack), encoding="utf-8")
        rows = [
            {
                "id": "TR-1",
                "behavior": "BEH-DEMO-001",
                "boundary": "demo@1",
                "outcome": "success",
                "inbound": {"argv": ["run"]},
                "state": {"paths": []},
                "env": {"clock": "fixed"},
                "outbound": {"exit_code": 0, "stdout": "ok\n", "stderr": ""},
                "source": "hand",
            },
            {
                "id": "TR-2",
                "behavior": "BEH-DEMO-002",
                "boundary": "demo@1",
                "outcome": "success",
                "inbound": {"argv": ["run", "2"]},
                "state": {"paths": []},
                "env": {"clock": "fixed"},
                "outbound": {"exit_code": 0, "stdout": "ok\n", "stderr": ""},
                "source": "hand",
            },
        ]
        corpus = self.fdir / "corpus.jsonl"
        corpus.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        (self.fdir / "runner.yaml").write_text(
            f"source: legacy/a.tool\nroot: .\ninterpreter: [{json.dumps(sys.executable)}]\ncommands: [run]\n",
            encoding="utf-8",
        )
        suite_dir = self.root / "tests/frozen/demo.cli@1"
        generate(boundary, pack, corpus, suite_dir, root=self.root)
        self.suite = load_suite(suite_dir)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_identical_python_implementations_do_not_diverge(self) -> None:
        report = compare_implementations(
            self.suite, {"a": self.root / "legacy/ok.py", "b": self.root / "legacy/ok.py"}
        )
        self.assertEqual(report.divergences, ())
        self.assertEqual(report.rate, 0.0)

    def test_divergent_variant_and_report_dict(self) -> None:
        # Variant diverges only when 2nd arg is absent (TR-1 -> BEH-DEMO-001)
        selective = self.root / "legacy/selective.py"
        selective.write_text(
            "import sys\n"
            "if len(sys.argv) == 2:\n"
            "    print('changed')\n"
            "else:\n"
            "    print('ok')\n",
            encoding="utf-8",
        )
        report = compare_implementations(
            self.suite, {"ok": self.root / "legacy/ok.py", "sel": selective}
        )
        self.assertEqual(len(report.divergences), 1)
        self.assertEqual(report.divergences[0].trace, "TR-1")
        self.assertEqual(report.divergent_behaviors, {"BEH-DEMO-001"})
        self.assertAlmostEqual(report.rate, 0.5, places=4)
        data = report.to_dict()
        self.assertEqual(data["divergent_cases"], 1)
        self.assertEqual(data["divergent_behaviors"], ["BEH-DEMO-001"])
        self.assertEqual(data["ambiguity_rate"], 0.5)

    def test_needs_at_least_two_implementations(self) -> None:
        with self.assertRaises(ValueError):
            compare_implementations(self.suite, {"only": self.root / "legacy/ok.py"})

    def test_configured_interpreter_and_shell_implementations(self) -> None:
        same = compare_implementations(
            self.suite,
            {"a": self.root / "legacy/a.tool", "b": self.root / "legacy/b.tool"},
            interpreter=[sys.executable],
        )
        self.assertEqual(same.divergences, ())
        self.assertEqual(same.rate, 0.0)

        diverged = compare_implementations(
            self.suite,
            {"a": self.root / "legacy/a.tool", "b": self.root / "legacy/diff.tool"},
            interpreter=[sys.executable],
        )
        self.assertEqual(len(diverged.divergences), 2)
        self.assertEqual(diverged.rate, 1.0)

        sh = shutil.which("sh")
        if sh:
            sh_ok = self.root / "legacy/ok.sh"
            sh_diff = self.root / "legacy/diff.sh"
            sh_ok.write_text('printf "ok\\n"\n', encoding="utf-8")
            sh_diff.write_text('printf "nope\\n"\n', encoding="utf-8")
            self.assertEqual(
                compare_implementations(self.suite, {"a": sh_ok, "b": sh_ok}, interpreter=[sh]).divergences,
                (),
            )
            self.assertEqual(
                len(compare_implementations(self.suite, {"a": sh_ok, "b": sh_diff}, interpreter=[sh]).divergences),
                2,
            )

    def test_bp_diff_cli_with_feature_and_suite_modes(self) -> None:
        code, out, err = run_bp(
            "diff",
            "--root",
            str(self.root),
            "--feature",
            "001-demo",
            "--impl",
            "a=legacy/a.tool",
            "--impl",
            "b=legacy/b.tool",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["divergent_cases"], 0)

        code_d, out_d, err_d = run_bp(
            "diff",
            "--root",
            str(self.root),
            "--feature",
            "001-demo",
            "--impl",
            "a=legacy/a.tool",
            "--impl",
            "b=legacy/diff.tool",
        )
        self.assertEqual(code_d, 1, err_d)
        self.assertEqual(json.loads(out_d)["divergent_cases"], 2)

        code_s, out_s, err_s = run_bp(
            "diff",
            "--root",
            str(self.root),
            "--suite",
            str(self.root / "tests/frozen/demo.cli@1"),
            "--impl",
            "a=legacy/ok.py",
            "--impl",
            "b=legacy/diff.py",
        )
        self.assertEqual(code_s, 1, err_s)
        self.assertEqual(json.loads(out_s)["divergent_cases"], 2)

        code_bad, _, err_bad = run_bp(
            "diff",
            "--root",
            str(self.root),
            "--feature",
            "001-demo",
            "--impl",
            "missing-equals",
            "--impl",
            "b=legacy/b.tool",
        )
        self.assertEqual(code_bad, 2)
        self.assertIn("NAME=PATH", err_bad)


if __name__ == "__main__":
    unittest.main()
