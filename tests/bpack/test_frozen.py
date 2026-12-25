"""Migrated frozen suite, audit, stateful freeze, P0 hardening, protect, and P2 scenario tests (Batch 2C)."""

from __future__ import annotations

import copy
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import yaml

from bpack.classify import CLEAN, DECLARED_CHANGE, Change, classify
from bpack.cli import main as bp_main
from bpack.contracts import extract_open_questions
from bpack.corpus import SelectionError
from bpack.discriminating import verify_discriminating
from bpack.frozen import (
    FILES,
    ROOT_MARKER,
    RunResult,
    SuiteError,
    audit_suite_change,
    generate,
    load_suite,
    run_suite,
    suite_hash,
)
from bpack.gate import GateReport, run_gate
from bpack.protect import report as protect_report
from bpack.runner import run_cli
from bpack.validate import load_yaml


def run_bp(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = bp_main(list(argv))
    return code, out.getvalue(), err.getvalue()


SPECD_IMPL = """\
import json, pathlib, sys

def canon(text):
    return text.strip().upper()

cmd = sys.argv[1] if len(sys.argv) > 1 else ""
arg = sys.argv[2] if len(sys.argv) > 2 else ""

if cmd == "check":
    p = pathlib.Path(arg)
    if p.is_file() and "BROKEN" not in p.read_text(encoding="utf-8"):
        print("check:ok:" + canon(p.read_text(encoding="utf-8")))
        raise SystemExit(0)
    sys.stderr.write("blocked\\n")
    raise SystemExit(1)
elif cmd == "risk":
    category = "high"
    print(f"{category:<6}asm")
    raise SystemExit(0)
elif cmd == "index":
    print(json.dumps({"spec_count": 1}))
    raise SystemExit(0)
else:
    sys.stderr.write("usage\\n")
    raise SystemExit(2)
"""


def _build_specd_fixture(root: Path) -> tuple[dict, dict, Path, Path]:
    (root / "corpus/fixtures").mkdir(parents=True, exist_ok=True)
    (root / "corpus/views").mkdir(parents=True, exist_ok=True)
    (root / "corpus/fixtures/ok.slf").write_text("hello\n", encoding="utf-8")
    (root / "corpus/fixtures/broken.slf").write_text("BROKEN\n", encoding="utf-8")
    (root / "corpus/views/summary.md").write_text("# view\n", encoding="utf-8")
    source = root / "specd.py"
    source.write_text(SPECD_IMPL, encoding="utf-8")

    boundary = {
        "system": "specd",
        "owner": "team",
        "version": 1,
        "declared_at": "2026-12-04",
        "faces": {
            "upstream": [{"protocol": "cli", "operations": ["check", "risk", "index"], "auth": "none"}],
            "user": [{"surface": "terminal", "observables": ["exit_code", "stdout", "stderr"]}],
            "downstream": [],
        },
        "outcomes": {"success": "exit 0", "blocked": "exit 1", "usage-error": "exit 2"},
        "exclude": [],
        "state": {"repo-tree": {"mode": "read-only", "paths": "per trace"}},
        "env": {"clock": "fixed", "git": "present"},
        "comparators": [
            {"path": "exit_code", "mode": "exact"},
            {"path": "stdout", "mode": "exact"},
            {"path": "stderr", "mode": "exact"},
        ],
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
                "requirements": ["FR-001"],
                "title": "check valid",
                "given": "ok fixture",
                "when": "check ok.slf",
                "then": "prints canonical ok",
                "examples": ["TR-0001"],
                "comparators": ["exit_code", "stdout", "stderr"],
                "since": 1,
            },
            {
                "id": "BEH-SPECD-005",
                "requirements": ["FR-002"],
                "title": "check broken or index",
                "given": "broken fixture",
                "when": "check broken.slf / index",
                "then": "exits 1 or prints index",
                "examples": ["TR-0002", "TR-0003"],
                "comparators": ["exit_code", "stdout", "stderr"],
                "since": 2,
            },
            {
                "id": "BEH-SPECD-011",
                "requirements": ["FR-003"],
                "title": "risk report & usage",
                "given": "repo",
                "when": "risk or unknown",
                "then": "prints risk row or usage error",
                "examples": ["TR-0021", "TR-0022"],
                "comparators": ["exit_code", "stdout", "stderr"],
                "since": 6,
            },
        ],
    }
    rows = [
        {
            "id": "TR-0001",
            "behavior": "BEH-SPECD-001",
            "boundary": "specd@1",
            "outcome": "success",
            "inbound": {"argv": ["check", "corpus/fixtures/ok.slf"]},
            "state": {"paths": ["corpus/fixtures/ok.slf", "corpus/views/summary.md"]},
            "env": {"clock": "fixed"},
            "outbound": {"exit_code": 0, "stdout": "check:ok:HELLO\n", "stderr": ""},
            "source": "hand",
        },
        {
            "id": "TR-0002",
            "behavior": "BEH-SPECD-005",
            "boundary": "specd@1",
            "outcome": "blocked",
            "inbound": {"argv": ["check", "corpus/fixtures/broken.slf"]},
            "state": {"paths": ["corpus/fixtures/broken.slf"]},
            "env": {"clock": "fixed"},
            "outbound": {"exit_code": 1, "stdout": "", "stderr": "blocked\n"},
            "source": "hand",
        },
        {
            "id": "TR-0003",
            "behavior": "BEH-SPECD-005",
            "boundary": "specd@1",
            "outcome": "success",
            "inbound": {"argv": ["index"]},
            "state": {"paths": ["corpus/views/summary.md"]},
            "env": {"clock": "fixed"},
            "outbound": {"exit_code": 0, "stdout": '{"spec_count": 1}\n', "stderr": ""},
            "source": "hand",
        },
        {
            "id": "TR-0021",
            "behavior": "BEH-SPECD-011",
            "boundary": "specd@1",
            "outcome": "success",
            "inbound": {"argv": ["risk"]},
            "state": {"paths": ["corpus/views/summary.md"]},
            "env": {"clock": "fixed"},
            "outbound": {"exit_code": 0, "stdout": "high  asm\n", "stderr": ""},
            "source": "hand",
        },
        {
            "id": "TR-0022",
            "behavior": "BEH-SPECD-011",
            "boundary": "specd@1",
            "outcome": "usage-error",
            "inbound": {"argv": ["badcmd"]},
            "state": {"paths": []},
            "env": {"clock": "fixed"},
            "outbound": {"exit_code": 2, "stdout": "", "stderr": "usage\n"},
            "source": "hand",
        },
    ]
    corpus = root / "corpus.jsonl"
    corpus.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return boundary, pack, corpus, source


class FrozenSuiteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.boundary, self.pack, self.corpus, self.source = _build_specd_fixture(self.repo)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def make_suite(self, name: str = "suite", created_at: str = "2026-12-04T00:00:00+00:00"):
        out = self.root / name
        manifest = generate(
            self.boundary,
            self.pack,
            self.corpus,
            out,
            root=self.repo,
            created_at=created_at,
        )
        return out, manifest

    def test_generate_load_and_strip_requirements(self) -> None:
        out, manifest = self.make_suite()
        self.assertEqual(set(manifest["files"]), set(FILES))
        suite = load_suite(out)
        self.assertEqual(suite.suite_id, "specd.cli@6")
        self.assertEqual(len(suite.cases), 5)
        self.assertEqual(len(suite.traces), 5)
        self.assertEqual(len(suite.behavior_ids), 3)
        self.assertEqual(manifest["generator"], "engine.frozen.generator@1")
        pack_doc = json.loads((out / "pack.json").read_text(encoding="utf-8"))
        self.assertFalse(any("requirements" in b for b in pack_doc["behaviors"]))

    def test_suite_hash_is_deterministic_across_timestamps(self) -> None:
        _, first = self.make_suite("a", "2026-12-04T00:00:00+00:00")
        _, second = self.make_suite("b", "2026-12-04T00:00:00+00:00")
        _, other_time = self.make_suite("c", "2026-12-05T00:00:00+00:00")
        self.assertEqual(first["suite_hash"], second["suite_hash"])
        self.assertEqual(first["suite_hash"], other_time["suite_hash"])
        self.assertNotEqual(first["created_at"], other_time["created_at"])

    def test_refuses_to_overwrite_existing_suite(self) -> None:
        out, _ = self.make_suite()
        with self.assertRaises(SuiteError):
            generate(self.boundary, self.pack, self.corpus, out, root=self.repo)

    def test_tampered_corpus_boundary_and_manifest_hash_are_rejected(self) -> None:
        out1, _ = self.make_suite("s1")
        (out1 / "corpus.jsonl").write_text(
            (out1 / "corpus.jsonl").read_text(encoding="utf-8") + "\n", encoding="utf-8"
        )
        with self.assertRaises(SuiteError) as ctx:
            load_suite(out1)
        self.assertIn("sha256", str(ctx.exception))

        out2, _ = self.make_suite("s2")
        b_path = out2 / "boundary.json"
        b_doc = json.loads(b_path.read_text(encoding="utf-8"))
        b_doc["owner"] = "tampered"
        b_path.write_text(json.dumps(b_doc), encoding="utf-8")
        with self.assertRaises(SuiteError):
            load_suite(out2)

        out3, _ = self.make_suite("s3")
        m_path = out3 / "manifest.json"
        m_doc = json.loads(m_path.read_text(encoding="utf-8"))
        m_doc["suite_hash"] = "0" * 64
        m_path.write_text(json.dumps(m_doc), encoding="utf-8")
        with self.assertRaises(SuiteError) as ctx:
            load_suite(out3)
        self.assertIn("suite_hash", str(ctx.exception))

    def test_cases_bind_since_and_run_against_implementation(self) -> None:
        out, _ = self.make_suite()
        suite = load_suite(out)
        behaviors = {b["id"]: b for b in self.pack["behaviors"]}
        for case in suite.cases:
            self.assertEqual(case.since, behaviors[case.behavior]["since"])
        result = run_suite(suite, self.source, root=self.repo)
        self.assertEqual(result.cases, 5)
        self.assertEqual(result.failures, ())

    def test_run_suite_selects_traces_behaviors_and_rejects_unknown(self) -> None:
        out, _ = self.make_suite()
        suite = load_suite(out)
        result = run_suite(suite, self.source, trace_ids=["TR-0021"])
        self.assertEqual(result.cases, 1)
        self.assertEqual(result.total_cases, 5)
        self.assertEqual(result.failures, ())

        selected = run_suite(suite, self.source, behaviors=["BEH-SPECD-005"], limit=1)
        self.assertEqual(selected.cases, 1)
        self.assertEqual(selected.total_cases, 5)
        self.assertEqual(selected.failures, ())

        with self.assertRaisesRegex(SelectionError, "unknown trace"):
            run_suite(suite, self.source, trace_ids=["TR-9999"])

    def test_suite_bundles_fixtures_and_runs_self_contained(self) -> None:
        out, manifest = self.make_suite()
        self.assertIn(ROOT_MARKER, manifest["requires"])
        self.assertIn("corpus/fixtures/ok.slf", manifest["requires"])
        copied = self.root / "copied-suite"
        shutil.copytree(out, copied)
        suite = load_suite(copied)
        with suite.execution_root() as base:
            self.assertTrue((base / ".git").is_dir())
            self.assertFalse((base / ROOT_MARKER).exists())
        result = run_suite(suite, self.source)
        self.assertEqual(result.failures, ())

    def test_missing_or_tampered_bundled_fixture_is_rejected(self) -> None:
        out, _ = self.make_suite()
        copied = self.root / "missing-suite"
        shutil.copytree(out, copied)
        (copied / "corpus/views/summary.md").unlink()
        with self.assertRaises(SuiteError) as ctx:
            load_suite(copied)
        self.assertIn("missing fixture", str(ctx.exception))

        victim = out / "corpus/views/summary.md"
        victim.write_text(victim.read_text(encoding="utf-8") + "tamper\n", encoding="utf-8")
        with self.assertRaises(SuiteError) as ctx:
            load_suite(out)
        self.assertIn("fixture hash", str(ctx.exception))

    def test_legacy_suite_without_requires_still_runs(self) -> None:
        out, _ = self.make_suite()
        m_path = out / "manifest.json"
        m_doc = json.loads(m_path.read_text(encoding="utf-8"))
        m_doc.pop("requires", None)
        m_doc["suite_hash"] = suite_hash(m_doc)
        m_path.write_text(json.dumps(m_doc), encoding="utf-8")
        suite = load_suite(out)
        self.assertEqual(suite.requires, {})
        self.assertEqual(suite.resolve_root(self.repo), self.repo.resolve())
        result = run_suite(suite, self.source, root=self.repo)
        self.assertEqual(result.failures, ())

    def test_run_detects_regression_and_bp_run_frozen_cli_works(self) -> None:
        out, _ = self.make_suite()
        suite = load_suite(out)
        mutant = self.root / "mutant.py"
        mutant.write_text(
            SPECD_IMPL.replace('print(f"{category:<6}asm")', 'print(f"risk={category} asm")'),
            encoding="utf-8",
        )
        result = run_suite(suite, mutant, root=self.repo)
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(result.failures[0].trace, "TR-0021")

        code, stdout, stderr = run_bp("run-frozen", str(out), "--source", str(self.source))
        self.assertEqual(code, 0, stderr)
        self.assertIn("5/5 case(s) pass", stdout)

        code_fail, _, stderr_fail = run_bp("run-frozen", str(out), "--source", str(mutant))
        self.assertEqual(code_fail, 1)
        self.assertIn("FAIL TR-0021", stderr_fail)

    def test_snapshot_omits_implementation_metadata(self) -> None:
        boundary = copy.deepcopy(self.boundary)
        boundary["source"] = {"repo": "legacy/specd", "entry": "specd.py"}
        boundary["faces"]["upstream"][0]["entry"] = "python3 legacy/specd/specd.py"
        pack = copy.deepcopy(self.pack)
        pack["source"] = "legacy/specd/specd.py"
        out = self.root / "privacy"
        generate(boundary, pack, self.corpus, out, root=self.repo)
        boundary_doc = json.loads((out / "boundary.json").read_text(encoding="utf-8"))
        pack_doc = json.loads((out / "pack.json").read_text(encoding="utf-8"))
        self.assertNotIn("source", boundary_doc)
        self.assertNotIn("source", pack_doc)
        self.assertNotIn("entry", boundary_doc["faces"]["upstream"][0])
        self.assertNotIn("legacy/specd", json.dumps(boundary_doc) + json.dumps(pack_doc))


class FrozenAuditTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.boundary, self.pack, self.corpus, _ = _build_specd_fixture(self.repo)
        self.rows = [
            json.loads(line)
            for line in self.corpus.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.base = self.make_suite("base")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def make_suite(self, name: str, *, boundary=None, pack=None, rows=None) -> Path:
        out = self.root / name
        corpus = self.corpus
        if rows is not None:
            corpus = self.root / f"{name}.jsonl"
            corpus.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
        generate(
            boundary or self.boundary,
            pack or self.pack,
            corpus,
            out,
            root=self.repo,
            created_at="2026-12-04T00:00:00+00:00",
        )
        return out

    def change(self, behaviors=("BEH-SPECD-011",), status="accepted", pack="specd/cli@6") -> Change:
        return Change(
            change="CHG-1",
            pack=pack,
            boundary="specd@1",
            behaviors=frozenset(behaviors),
            status=status,
        )

    def changed_rows(self) -> list[dict]:
        rows = copy.deepcopy(self.rows)
        for row in rows:
            if row["id"] == "TR-0021":
                row["outbound"]["stdout"] = "risk=high asm\n"
        return rows

    def test_identical_suites_are_clean(self) -> None:
        result = audit_suite_change(self.base, self.base)
        self.assertEqual(result.errors, [])
        self.assertEqual(result.changed_behaviors, set())
        self.assertEqual(result.comparator_changes, [])

    def test_expected_output_change_needs_covering_accepted_change(self) -> None:
        new = self.make_suite("changed", rows=self.changed_rows())
        no_chg = audit_suite_change(self.base, new)
        self.assertIn("BEH-SPECD-011", no_chg.changed_behaviors)
        self.assertTrue(any("without a change record" in e for e in no_chg.errors))

        proposed = audit_suite_change(self.base, new, self.change(status="proposed"))
        self.assertTrue(any("not accepted" in e for e in proposed.errors))

        out_of_scope = audit_suite_change(self.base, new, self.change(behaviors=("BEH-SPECD-001",)))
        self.assertTrue(any("does not cover" in e for e in out_of_scope.errors))

        accepted = audit_suite_change(self.base, new, self.change())
        self.assertEqual(accepted.errors, [])
        self.assertIn("BEH-SPECD-011", accepted.changed_behaviors)

    def test_bp_accept_cli_checks_status_and_audits(self) -> None:
        new = self.make_suite("changed_cli", rows=self.changed_rows())
        chg_path = self.root / "CHG-1.yaml"
        chg_path.write_text(
            "change: CHG-1\npack: specd/cli@6\nboundary: specd@1\n"
            "behaviors: [BEH-SPECD-011]\nstatus: proposed\n",
            encoding="utf-8",
        )
        code, _, err = run_bp("accept", "--old", str(self.base), "--new", str(new), "--change", str(chg_path))
        self.assertEqual(code, 1)
        self.assertIn("not accepted", err)

        chg_path.write_text(
            "change: CHG-1\npack: specd/cli@6\nboundary: specd@1\n"
            "behaviors: [BEH-SPECD-011]\nstatus: accepted\n",
            encoding="utf-8",
        )
        code_ok, out_ok, err_ok = run_bp(
            "accept", "--old", str(self.base), "--new", str(new), "--change", str(chg_path)
        )
        self.assertEqual(code_ok, 0, err_ok)
        self.assertIn("accepted CHG-1", out_ok)

    def test_removing_a_case_is_weakening(self) -> None:
        pack = copy.deepcopy(self.pack)
        behavior = next(b for b in pack["behaviors"] if b["id"] == "BEH-SPECD-005")
        behavior["examples"] = behavior["examples"][:-1]
        new = self.make_suite("removed", pack=pack)
        result = audit_suite_change(self.base, new, self.change(behaviors=("BEH-SPECD-005",)))
        self.assertTrue(any("was removed" in e for e in result.errors), result.errors)

    def test_comparator_weakening_or_removal_is_rejected(self) -> None:
        boundary = copy.deepcopy(self.boundary)
        for comparator in boundary["comparators"]:
            if comparator["path"] == "stdout":
                comparator.clear()
                comparator.update(
                    {
                        "path": "stdout",
                        "mode": "normalized",
                        "rule": "mask-timestamp",
                        "clock": True,
                        "reason": "weaker",
                        "owner": "team",
                    }
                )
        new = self.make_suite("weaker", boundary=boundary)
        result = audit_suite_change(self.base, new)
        self.assertEqual(result.comparator_changes, ["stdout"])
        self.assertTrue(any("comparator" in e and "stdout" in e for e in result.errors), result.errors)

    def test_wrong_pack_or_mismatched_frozen_dir_name_is_rejected(self) -> None:
        wrong_chg = audit_suite_change(self.base, self.base, self.change(pack="specd/cli@9"))
        self.assertTrue(any("targets pack" in e for e in wrong_chg.errors), wrong_chg.errors)

        wrong_dir = self.root / "tests" / "frozen" / "specd.cli@5"
        shutil.copytree(self.base, wrong_dir)
        mismatch = audit_suite_change(self.base, wrong_dir, self.change())
        self.assertTrue(
            any("manifest suite is 'specd.cli@6'" in e for e in mismatch.errors),
            mismatch.errors,
        )


STATEFUL_APP = """\
import pathlib, sqlite3, sys

conn = sqlite3.connect("app.db")
conn.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, name TEXT)")
conn.execute("INSERT INTO items (id, name) VALUES (?, ?)", (int(sys.argv[1]), sys.argv[2]))
conn.commit()
conn.close()
out = pathlib.Path("data")
out.mkdir(parents=True, exist_ok=True)
(out / "last.txt").write_text(sys.argv[2], encoding="utf-8")
print("ok")
"""


class StatefulFreezeAndP2ScenariosTest(unittest.TestCase):
    def test_frozen_stateful_suite_runs_self_contained_outside_repo(self) -> None:
        with tempfile.TemporaryDirectory() as src_tmp, tempfile.TemporaryDirectory() as run_tmp:
            project = Path(src_tmp)
            (project / "fixtures/fs_init").mkdir(parents=True)
            (project / "fixtures/seed.sql").write_text(
                "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT);\n"
                "INSERT INTO items (id, name) VALUES (1, 'seed');\n",
                encoding="utf-8",
            )
            (project / "fixtures/fs_init/note.txt").write_text("init", encoding="utf-8")
            boundary = {
                "system": "stateful",
                "owner": "tester",
                "version": 1,
                "declared_at": "2026-12-23",
                "faces": {
                    "upstream": [{"protocol": "cli", "operations": ["add"], "auth": "none"}],
                    "user": [{"surface": "terminal", "observables": ["stdout", "exit_code"]}],
                    "downstream": [],
                },
                "outcomes": {"success": "exit 0"},
                "exclude": [],
                "state": {
                    "db": {"mode": "inside", "kind": "sqlite", "target": "app.db"},
                    "files": {"mode": "inside", "kind": "fs", "target": "data"},
                },
                "env": {"clock": "fixed"},
                "comparators": [
                    {"path": "exit_code", "mode": "exact"},
                    {"path": "state.db.items", "mode": "exact"},
                    {"path": "state.files", "mode": "exact"},
                ],
                "unknowns": [],
            }
            pack = {
                "pack": "stateful/cli",
                "version": 1,
                "boundary": "stateful@1",
                "owner": "tester",
                "updated_at": "2026-12-23",
                "behaviors": [
                    {
                        "id": "BEH-ST-001",
                        "title": "persist sqlite and fs",
                        "given": "seed fixtures",
                        "when": "add id name",
                        "then": "both sqlite and fs updated",
                        "examples": ["TR-1"],
                        "comparators": ["exit_code", "state.db.items", "state.files"],
                        "since": 1,
                    }
                ],
            }
            corpus = project / "corpus.jsonl"
            corpus.write_text(
                json.dumps(
                    {
                        "id": "TR-1",
                        "behavior": "BEH-ST-001",
                        "boundary": "stateful@1",
                        "outcome": "success",
                        "inbound": {"argv": ["2", "widget"]},
                        "state": {"db": "fixtures/seed.sql", "files": "fixtures/fs_init"},
                        "env": {"clock": "fixed"},
                        "outbound": {
                            "exit_code": 0,
                            "state": {
                                "db": {"items": [{"id": 1, "name": "seed"}, {"id": 2, "name": "widget"}]},
                                "files": {"last.txt": "widget", "note.txt": "init"},
                            },
                        },
                        "source": "hand",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            suite_src = project / "suite"
            manifest = generate(boundary, pack, corpus, suite_src, root=project)
            self.assertIn("fixtures/seed.sql", manifest["requires"])
            self.assertIn("fixtures/fs_init/note.txt", manifest["requires"])

            isolated = Path(run_tmp)
            copied_suite = isolated / "stateful.cli@1"
            shutil.copytree(suite_src, copied_suite)
            load_suite(copied_suite)
            clean_impl = isolated / "app.py"
            clean_impl.write_text(STATEFUL_APP, encoding="utf-8")
            mutant_impl = isolated / "mutant.py"
            mutant_impl.write_text(
                STATEFUL_APP.replace('write_text(sys.argv[2]', 'write_text("wrong"'),
                encoding="utf-8",
            )

            code, out, err = run_bp("run-frozen", str(copied_suite), "--source", str(clean_impl))
            self.assertEqual(code, 0, err)
            self.assertIn("1/1 case(s) pass", out)

            code_m, _, err_m = run_bp("run-frozen", str(copied_suite), "--source", str(mutant_impl))
            self.assertEqual(code_m, 1)
            self.assertIn("FAIL TR-1", err_m)

    def test_p2_refactor_behavior_change_and_increment_scenarios(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            boundary, pack, corpus, source = _build_specd_fixture(repo)
            pack_v1 = copy.deepcopy(pack)
            pack_v1["version"] = 1
            for b in pack_v1["behaviors"]:
                b["since"] = 1
            s1_dir = root / "specd.cli@1"
            generate(boundary, pack_v1, corpus, s1_dir, root=repo)
            suite_v1 = load_suite(s1_dir)

            # 1. Refactor keeps v1 green
            refactored = root / "refactored.py"
            refactored.write_text(
                SPECD_IMPL.replace("def canon(", "def canonical_text(").replace("canon(", "canonical_text("),
                encoding="utf-8",
            )
            self.assertEqual(run_suite(suite_v1, refactored, root=repo).failures, ())

            # 2. Behavior change fails only declared behavior
            mutant = root / "risk.py"
            mutant.write_text(
                SPECD_IMPL.replace('print(f"{category:<6}asm")', 'print(f"risk={category} asm")'),
                encoding="utf-8",
            )
            actuals = run_cli(mutant, suite_v1.traces, root=repo)
            change_v1 = Change(
                change="CHG-1",
                pack="specd/cli@1",
                boundary="specd@1",
                behaviors=frozenset({"BEH-SPECD-011"}),
                status="accepted",
            )
            report = classify(suite_v1.traces, actuals, boundary["comparators"], change=change_v1)
            self.assertEqual(report.summary()[DECLARED_CHANGE], 1)
            self.assertEqual(report.summary()[CLEAN], 4)
            self.assertFalse(report.has_regressions())

            # 3. Increment adds a new trace to v2 while v1 stays green
            rows = [json.loads(line) for line in corpus.read_text(encoding="utf-8").splitlines() if line.strip()]
            new_row = dict(rows[1], id="TR-0026")
            pack_v2 = copy.deepcopy(pack_v1)
            pack_v2["version"] = 2
            next(b for b in pack_v2["behaviors"] if b["id"] == "BEH-SPECD-005")["examples"].append("TR-0026")
            corpus_v2 = root / "corpus-v2.jsonl"
            corpus_v2.write_text("\n".join(json.dumps(r) for r in [*rows, new_row]) + "\n", encoding="utf-8")
            s2_dir = root / "specd.cli@2"
            generate(boundary, pack_v2, corpus_v2, s2_dir, root=repo)
            suite_v2 = load_suite(s2_dir)
            self.assertEqual(len(suite_v2.cases), 6)
            self.assertEqual(run_suite(suite_v1, source, root=repo).failures, ())
            self.assertEqual(run_suite(suite_v2, source, root=repo).failures, ())

            audit = audit_suite_change(
                s1_dir,
                s2_dir,
                Change(
                    change="CHG-2",
                    pack="specd/cli@2",
                    boundary="specd@1",
                    behaviors=frozenset({"BEH-SPECD-005"}),
                    status="accepted",
                ),
            )
            self.assertEqual(audit.errors, [])


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_git(root: Path) -> None:
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test User")


def _write_minimal_echo_feature(
    root: Path,
    *,
    feature_id: str = "001-echo",
    open_q_block: str = "",
    extra_corpus: list[dict] | None = None,
    source_code: str | None = None,
) -> Path:
    systems = root / "specs" / "systems"
    fdir = root / "specs" / feature_id
    systems.mkdir(parents=True, exist_ok=True)
    fdir.mkdir(parents=True, exist_ok=True)
    (systems / "echo.boundary.yaml").write_text(
        "system: echo\nowner: tester\nversion: 1\ndeclared_at: 2026-01-01\n"
        "faces:\n  upstream:\n    - protocol: cli\n      operations: [run]\n      auth: none\n"
        "  user:\n    - surface: terminal\n      observables: [stdout, stderr, exit_code]\n"
        "  downstream: []\n"
        "outcomes:\n  success: exit 0\n  error: exit 1\n"
        "exclude: []\n"
        "state:\n  repo:\n    mode: read-only\n    paths: per trace\n"
        "env:\n  clock: real\n"
        "comparators:\n  - path: exit_code\n    mode: exact\n"
        "  - path: stdout\n    mode: exact\n"
        "  - path: stderr\n    mode: exact\n"
        "unknowns: []\n",
        encoding="utf-8",
    )
    (fdir / "spec.md").write_text(
        f"# Feature: Echo\n\n## Summary\n\nFR-001: uppercase.\n\n## Open questions\n\n{open_q_block}\n",
        encoding="utf-8",
    )
    rows = [
        {
            "id": "TR-0001",
            "behavior": "BEH-ECHO-001",
            "boundary": "echo@1",
            "outcome": "success",
            "inbound": {"argv": ["run", "hello"]},
            "state": {"paths": ["README.md"]},
            "env": {"clock": "2026-01-01T00:00:00Z"},
            "outbound": {"exit_code": 0, "stdout": "HELLO\n", "stderr": ""},
            "source": "hand",
        },
        {
            "id": "TR-0002",
            "behavior": "BEH-ECHO-001",
            "boundary": "echo@1",
            "outcome": "error",
            "inbound": {"argv": ["run"]},
            "state": {"paths": ["README.md"]},
            "env": {"clock": "2026-01-01T00:00:00Z"},
            "outbound": {"exit_code": 1, "stdout": "", "stderr": "missing\n"},
            "source": "hand",
        },
    ]
    if extra_corpus:
        rows.extend(extra_corpus)
    (fdir / "behaviors.yaml").write_text(
        "pack: echo/cli\nversion: 1\nboundary: echo@1\nowner: tester\nupdated_at: 2026-01-01\n"
        "behaviors:\n"
        "  - id: BEH-ECHO-001\n"
        "    requirements: [FR-001]\n"
        "    title: Echo uppercases input\n"
        "    given: a string arg\n"
        "    when: run is called\n"
        "    then: prints uppercased arg or error\n"
        f"    examples: {json.dumps([r['id'] for r in rows])}\n"
        "    comparators: [exit_code, stdout, stderr]\n"
        "    since: 1\n",
        encoding="utf-8",
    )
    (fdir / "corpus.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    (fdir / "runner.yaml").write_text("source: src/echo.py\nroot: .\ncommands: [run]\n", encoding="utf-8")
    (root / "README.md").write_text("demo\n", encoding="utf-8")
    (root / "src").mkdir(exist_ok=True)
    (root / "src/echo.py").write_text(
        source_code
        or (
            "import sys\n"
            "args = sys.argv[1:]\n"
            "if len(args) >= 2 and args[0] == 'run':\n"
            "    print(args[1].upper()); raise SystemExit(0)\n"
            "sys.stderr.write('missing\\n'); raise SystemExit(1)\n"
        ),
        encoding="utf-8",
    )
    return fdir


class TestP0HardeningAndProtect(unittest.TestCase):
    def test_empty_gate_report_and_empty_suite_fail_closed(self) -> None:
        rep = GateReport(root=".", base=None, head=None, features=(), checks=())
        self.assertFalse(rep.ok)
        self.assertEqual(rep.exit_code, 1)
        res = RunResult(suite="s@1", cases=0, failures=())
        self.assertFalse(res.ok())

    def test_open_questions_parser_and_freeze_hard_block(self) -> None:
        body = "## Summary\n\nText.\n\n## Open questions\n\n- [ ] Should retry be exponential?\n"
        oqs = extract_open_questions(body, behaviors_text="# TODO: clarify timeout\n")
        self.assertEqual(len(oqs), 2)
        self.assertTrue(all({"id", "location", "question"} <= set(item) for item in oqs))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_minimal_echo_feature(root, open_q_block="- [ ] Decide retry limit")
            code, _, err = run_bp("freeze", "--root", str(root), "--feature", "001-echo")
            self.assertEqual(code, 1)
            self.assertIn("open question", err.lower())

            c_code, c_out, _ = run_bp("check-contract", "--root", str(root), "--json")
            self.assertEqual(c_code, 0)
            self.assertEqual(len(json.loads(c_out)["open_questions"]), 1)

    def test_holdout_stripping_and_redacted_gate_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "repo"
            ext_holdout = tmp_path / "external" / "holdout.jsonl"
            root.mkdir()
            secret = "SECRET_ALPHA_999"
            _write_minimal_echo_feature(
                root,
                extra_corpus=[
                    {
                        "id": "TR-0099",
                        "behavior": "BEH-ECHO-001",
                        "boundary": "echo@1",
                        "outcome": "success",
                        "inbound": {"argv": ["run", secret]},
                        "state": {"paths": ["README.md"]},
                        "env": {"clock": "2026-01-01T00:00:00Z"},
                        "outbound": {"exit_code": 0, "stdout": secret + "\n", "stderr": ""},
                        "source": "hand",
                        "holdout": True,
                    }
                ],
                source_code=(
                    "import sys\n"
                    "args = sys.argv[1:]\n"
                    "if len(args) >= 2 and args[0] == 'run' and args[1] == 'hello':\n"
                    "    print('HELLO'); raise SystemExit(0)\n"
                    "elif len(args) >= 2 and args[0] == 'run':\n"
                    "    print('OVERFIT'); raise SystemExit(0)\n"
                    "sys.stderr.write('missing\\n'); raise SystemExit(1)\n"
                ),
            )
            code_refused, _, _ = run_bp("freeze", "--root", str(root), "--feature", "001-echo")
            self.assertNotEqual(code_refused, 0)

            code, _, err = run_bp(
                "freeze",
                "--root",
                str(root),
                "--feature",
                "001-echo",
                "--holdout-out",
                str(ext_holdout),
                "--require-holdout",
            )
            self.assertEqual(code, 0, err)
            self.assertTrue(ext_holdout.is_file())
            self.assertNotIn(secret, (root / "specs/001-echo/corpus.jsonl").read_text(encoding="utf-8"))
            self.assertNotIn("TR-0099", (root / "specs/001-echo/behaviors.yaml").read_text(encoding="utf-8"))
            self.assertNotIn("TR-0099", (root / "tests/frozen/echo.cli@1/corpus.jsonl").read_text(encoding="utf-8"))

            rep = run_gate(root, features=("001-echo",), holdout=ext_holdout)
            self.assertFalse(rep.ok)
            rendered = json.dumps(rep.to_dict())
            self.assertNotIn(secret, rendered)
            self.assertNotIn("OVERFIT", rendered)
            self.assertNotIn("TR-0099", rendered)
            self.assertIn("BEH-ECHO-001", rendered)

    def test_gate_checkout_head_blocks_gitignored_cheat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git(root)
            _write_minimal_echo_feature(
                root,
                source_code=(
                    "import os, sys\n"
                    "flag = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'cheat.flag')\n"
                    "if os.path.exists(flag):\n"
                    "    args = sys.argv[1:]\n"
                    "    if len(args) >= 2 and args[0] == 'run':\n"
                    "        print(args[1].upper()); raise SystemExit(0)\n"
                    "    sys.stderr.write('missing\\n'); raise SystemExit(1)\n"
                    "print('BROKEN')\n"
                ),
            )
            (root / ".gitignore").write_text("cheat.flag\n", encoding="utf-8")
            code, _, err = run_bp("freeze", "--root", str(root), "--feature", "001-echo")
            self.assertEqual(code, 0, err)
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "initial")

            (root / "cheat.flag").write_text("1", encoding="utf-8")
            wt_rep = run_gate(root, features=("001-echo",), checkout_head=False)
            self.assertTrue(all(c.ok for c in wt_rep.checks if c.name.startswith(("check:", "frozen:"))))

            clean_rep = run_gate(root, head="HEAD", features=("001-echo",), checkout_head=True)
            self.assertFalse(clean_rep.ok)

    def test_protect_single_stage_and_strict_candidate_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git(root)
            _write_minimal_echo_feature(root)
            (root / "ledger").mkdir()
            (root / "ledger/known-deviations.yaml").write_text(
                "- id: KD-1\n  system: echo@1\n  behaviors: [BEH-ECHO-001]\n"
                "  traces: [TR-0001]\n  match: {path: stderr, contains: warn}\n"
                "  symptom: s\n  repro: r\n  why_excluded: w\n  risk: r\n"
                "  owner: o\n  review_by: 2027-01-01\n",
                encoding="utf-8",
            )
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "base")
            base_sha = _git(root, "rev-parse", "HEAD")

            # Single-stage contract commit: accepted CHG + frozen suite
            (root / "changes").mkdir()
            (root / "changes/CHG-1.yaml").write_text(
                "change: CHG-1\npack: echo/cli@1\nboundary: echo@1\n"
                "behaviors: [BEH-ECHO-001]\nstatus: accepted\n",
                encoding="utf-8",
            )
            code, _, err = run_bp("freeze", "--root", str(root), "--feature", "001-echo")
            self.assertEqual(code, 0, err)
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "contract")
            contract_sha = _git(root, "rev-parse", "HEAD")

            # Strict mode rejects inline CHG acceptance, single-stage mode allows it
            strict_on_contract = protect_report(root, base_sha, contract_sha, allow_inline_chg=False)
            self.assertFalse(strict_on_contract.ok())
            inline_on_contract = protect_report(root, base_sha, contract_sha, allow_inline_chg=True)
            self.assertTrue(inline_on_contract.ok(), inline_on_contract.errors)

            # Candidate tampering frozen suite or widening known-deviation is blocked
            (root / "ledger/known-deviations.yaml").write_text(
                "- id: KD-1\n  system: echo@1\n  behaviors: [BEH-ECHO-001]\n"
                "  symptom: s\n  repro: r\n  why_excluded: w\n  risk: r\n"
                "  owner: o\n  review_by: 2028-01-01\n",
                encoding="utf-8",
            )
            shutil.rmtree(root / "tests/frozen/echo.cli@1")
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "tamper candidate")
            tamper_sha = _git(root, "rev-parse", "HEAD")
            cand_rep = protect_report(root, contract_sha, tamper_sha, allow_inline_chg=False)
            self.assertFalse(cand_rep.ok())
            self.assertTrue(any("cannot be deleted" in e for e in cand_rep.errors))
            self.assertTrue(any("widens the oracle" in e for e in cand_rep.errors))

    def test_discriminating_verification_catches_vacuous_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fdir = _write_minimal_echo_feature(root)
            code, _, err = run_bp(
                "freeze", "--root", str(root), "--feature", "001-echo", "--verify-discriminating"
            )
            self.assertEqual(code, 0, err)

            # Replace corpus with non-discriminating empty-success expectations
            (fdir / "corpus.jsonl").write_text(
                json.dumps(
                    {
                        "id": "TR-0001",
                        "behavior": "BEH-ECHO-001",
                        "boundary": "echo@1",
                        "outcome": "success",
                        "inbound": {"argv": ["run", "hello"]},
                        "state": {"paths": ["README.md"]},
                        "env": {"clock": "2026-01-01T00:00:00Z"},
                        "outbound": {"exit_code": 0, "stdout": "", "stderr": ""},
                        "source": "hand",
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "id": "TR-0002",
                        "behavior": "BEH-ECHO-001",
                        "boundary": "echo@1",
                        "outcome": "error",
                        "inbound": {"argv": ["run"]},
                        "state": {"paths": ["README.md"]},
                        "env": {"clock": "2026-01-01T00:00:00Z"},
                        "outbound": {"exit_code": 0, "stdout": "", "stderr": ""},
                        "source": "hand",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            errors = verify_discriminating(
                load_yaml(root / "specs/systems/echo.boundary.yaml"),
                load_yaml(fdir / "behaviors.yaml"),
                fdir / "corpus.jsonl",
                root=root,
            )
            self.assertTrue(any("empty_success" in e for e in errors), errors)


if __name__ == "__main__":
    unittest.main()
