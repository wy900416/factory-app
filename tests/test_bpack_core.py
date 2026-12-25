"""Core unit & integration tests for the merged bpack verifier package."""

from __future__ import annotations

import json
import unittest
from datetime import date

import yaml

from bpack.check import evaluate_check
from bpack.classify import (
    AMBIGUITY,
    DECLARED_CHANGE,
    KNOWN_DEVIATION,
    REGRESSION,
    Change,
    DeviationError,
    classify,
    known_deviation_entries,
)
from bpack.compare import Difference, compare
from bpack.contracts import check_contracts, extract_open_questions, trace_matrix
from bpack.corpus import Trace
from bpack.discriminating import verify_discriminating
from bpack.frozen import (
    SuiteError,
    audit_suite_change,
    generate,
    load_suite,
    run_suite,
    strip_holdout_traces,
)
from bpack.gate import run_gate
from tests.helpers import TempWorkspace, init_git_repo, write_sample_contract


class BpackCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()

    def tearDown(self) -> None:
        self.tw.cleanup()

    def test_all_six_comparator_modes(self) -> None:
        comparators = [
            {"path": "exit_code", "mode": "exact"},
            {"path": "stdout", "mode": "normalized", "rule": "mask-timestamp"},
            {"path": "meta.id", "mode": "invariant", "rule": "non-empty"},
            {"path": "meta.status", "mode": "membership", "rule": "one-of", "values": ["ok", "queued"]},
            {"path": "meta.latency", "mode": "distributional", "rule": "le:1.5"},
            {"path": "meta.events", "mode": "sequence", "rule": "multiset"},
        ]
        expected = {
            "exit_code": 0,
            "stdout": "run at 2026-01-01T00:00:00Z ok",
            "meta": {"id": "abc", "status": "ok", "latency": 1.0, "events": ["a", "b"]},
        }
        actual_pass = {
            "exit_code": 0,
            "stdout": "run at 2026-12-25T12:34:56Z ok",
            "meta": {"id": "xyz", "status": "queued", "latency": 1.2, "events": ["b", "a"]},
        }
        self.assertEqual(compare(expected, actual_pass, comparators), [])

        actual_fail = {
            "exit_code": 1,
            "stdout": "different",
            "meta": {"id": "", "status": "error", "latency": 2.0, "events": ["a"]},
        }
        diffs = compare(expected, actual_fail, comparators)
        paths = {d.path for d in diffs}
        self.assertEqual(
            paths,
            {"exit_code", "stdout", "meta.id", "meta.status", "meta.latency", "meta.events"},
        )

    def test_four_class_diff_and_known_deviation_expiry(self) -> None:
        comparators = [{"path": "stdout", "mode": "exact"}]
        trace = Trace(
            id="TR-1",
            behavior="BEH-1",
            boundary="s@1",
            outcome="ok",
            inbound={"argv": []},
            state={},
            env={},
            outbound={"stdout": "expected"},
            source="hand",
        )
        actuals = {"TR-1": {"stdout": "actual"}}

        # 1. No CHG, no KD -> regression.
        r_reg = classify([trace], actuals, comparators)
        self.assertEqual(r_reg.results[0].klass, REGRESSION)
        self.assertEqual(r_reg.exit_code, 1)

        # 2. Accepted CHG covering BEH-1 -> declared change (exit 0).
        chg = Change(
            change="CHG-1", pack="s/cli@1", boundary="s@1",
            behaviors=frozenset({"BEH-1"}), reason="update", owner="tony", status="accepted",
        )
        r_decl = classify([trace], actuals, comparators, change=chg)
        self.assertEqual(r_decl.results[0].klass, DECLARED_CHANGE)
        self.assertEqual(r_decl.exit_code, 0)

        # 3. Divergences across candidate implementations -> ambiguity.
        r_amb = classify(
            [trace],
            actuals,
            comparators,
            divergences={"TR-1": [Difference("stdout", "exact", "a", "b", "divergent")]},
        )
        self.assertEqual(r_amb.results[0].klass, AMBIGUITY)

        # 4. Open non-expired KD -> known deviation; expired KD -> raises DeviationError.
        kd_file = self.tw.tmp / "known-deviations.yaml"
        kd_file.write_text(
            yaml.safe_dump(
                [
                    {
                        "id": "KD-1",
                        "system": "s",
                        "behaviors": ["BEH-1"],
                        "traces": ["TR-1"],
                        "symptom": "mismatch",
                        "repro": "TR-1",
                        "why_excluded": "upstream bug",
                        "risk": "low",
                        "owner": "tony",
                        "review_by": "2026-12-31",
                        "status": "open",
                    }
                ],
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        boundary_doc = {"system": "s", "comparators": comparators}
        active_entries = known_deviation_entries(
            kd_file,
            all_traces=[trace],
            boundary=boundary_doc,
            behavior_ids={"BEH-1"},
            today=date(2026, 6, 1),
        )
        r_kd = classify([trace], actuals, comparators, known_deviations=active_entries)
        self.assertEqual(r_kd.results[0].klass, KNOWN_DEVIATION)
        self.assertEqual(r_kd.exit_code, 0)

        with self.assertRaises(DeviationError):
            known_deviation_entries(
                kd_file,
                all_traces=[trace],
                boundary=boundary_doc,
                behavior_ids={"BEH-1"},
                today=date(2027, 1, 1),
            )

    def test_trace_matrix_open_questions_frozen_tamper_and_holdout_redaction(self) -> None:
        repo = init_git_repo(self.tw.tmp / "repo")
        write_sample_contract(repo, "001-demo", include_holdout=True, open_question="Should blank input fail?")
        fdir = repo / "specs" / "001-demo"

        # Trace matrix preserves FR -> BEH -> TR mapping without SDD markdown tables.
        mat = trace_matrix(repo, fdir)
        self.assertIn("FR-001", mat["requirements"])
        self.assertEqual(mat["requirements"]["FR-001"]["behaviors"], ["BEH-SAMPLE-001"])
        self.assertEqual(mat["requirements"]["FR-001"]["traces"], ["TR-0001", "TR-0002"])

        oqs = extract_open_questions((fdir / "spec.md").read_text(encoding="utf-8"))
        self.assertEqual(len(oqs), 1)
        self.assertIn("blank input", oqs[0]["question"])

        # Resolve open question, strip holdout, freeze, verify tamper detection.
        write_sample_contract(repo, "001-demo", include_holdout=True, open_question=None)
        chk = check_contracts(repo, ["001-demo"])
        self.assertEqual(chk["summary"]["errors"], 0)

        holdout_out = self.tw.tmp / "private-holdout.jsonl"
        stripped = strip_holdout_traces(fdir, holdout_out, require_holdout=True)
        self.assertEqual(stripped["stripped_now"], 1)
        self.assertNotIn("secret", (fdir / "corpus.jsonl").read_text(encoding="utf-8"))
        self.assertIn("secret", holdout_out.read_text(encoding="utf-8"))

        boundary = yaml.safe_load((repo / "specs" / "systems" / "sample.boundary.yaml").read_text(encoding="utf-8"))
        pack = yaml.safe_load((fdir / "behaviors.yaml").read_text(encoding="utf-8"))
        self.assertEqual(verify_discriminating(boundary, pack, fdir / "corpus.jsonl", root=repo), [])

        suite_dir = repo / "tests" / "frozen" / "sample.cli@1"
        generate(boundary, pack, fdir / "corpus.jsonl", suite_dir, root=repo)
        suite = load_suite(suite_dir)
        res = run_suite(suite, repo / "src" / "app.py", repo)
        self.assertTrue(res.ok())

        # Tampering with frozen corpus.jsonl breaks SHA-256 manifest verification.
        orig_corpus = (suite_dir / "corpus.jsonl").read_text(encoding="utf-8")
        (suite_dir / "corpus.jsonl").write_text("{}\n", encoding="utf-8")
        with self.assertRaises(SuiteError):
            load_suite(suite_dir)

        # Restore valid suite, overfit implementation, verify holdout gate fails with ZERO leakage.
        (suite_dir / "corpus.jsonl").write_text(orig_corpus, encoding="utf-8")
        (repo / "src" / "app.py").write_text("print('echo:hello')\n", encoding="utf-8")
        gate_rep = run_gate(repo, features=["001-demo"], holdout=str(holdout_out))
        self.assertFalse(gate_rep.ok)
        holdout_checks = [c for c in gate_rep.checks if c.name.startswith("holdout:")]
        self.assertEqual(len(holdout_checks), 1)
        self.assertFalse(holdout_checks[0].ok)
        # Zero leakage: secret holdout input/output MUST NOT appear in gate output!
        serialized = json.dumps(gate_rep.to_dict())
        self.assertNotIn("secret", serialized)

    def test_audit_suite_change_blocks_comparator_loosening(self) -> None:
        repo = init_git_repo(self.tw.tmp / "audit-repo")
        write_sample_contract(repo, "001-demo")
        fdir = repo / "specs" / "001-demo"
        boundary = yaml.safe_load((repo / "specs" / "systems" / "sample.boundary.yaml").read_text(encoding="utf-8"))
        pack1 = yaml.safe_load((fdir / "behaviors.yaml").read_text(encoding="utf-8"))
        s1 = repo / "tests" / "frozen" / "sample.cli@1"
        generate(boundary, pack1, fdir / "corpus.jsonl", s1, root=repo)

        # Version 2 loosens stdout comparator from exact -> normalized (must be blocked!).
        boundary2 = yaml.safe_load((repo / "specs" / "systems" / "sample.boundary.yaml").read_text(encoding="utf-8"))
        boundary2["comparators"][1] = {"path": "stdout", "mode": "normalized", "rule": "mask-timestamp"}
        pack2 = yaml.safe_load((fdir / "behaviors.yaml").read_text(encoding="utf-8"))
        pack2["version"] = 2
        s2 = repo / "tests" / "frozen" / "sample.cli@2"
        generate(boundary2, pack2, fdir / "corpus.jsonl", s2, root=repo)

        chg = Change(
            change="CHG-2", pack="sample/cli@2", boundary="sample@1",
            behaviors=frozenset({"BEH-SAMPLE-001"}), reason="loosen", owner="tony", status="accepted",
        )
        audit = audit_suite_change(s1, s2, chg)
        self.assertFalse(audit.ok())
        self.assertTrue(any("comparator 'stdout' changed" in e for e in audit.errors), audit.errors)

    def test_http_service_runner_sqlite_store_and_offline_downstream_replay(self) -> None:
        root = self.tw.tmp / "http-app"
        root.mkdir()
        (root / "seed.sql").write_text(
            "CREATE TABLE items (name TEXT);\nINSERT INTO items VALUES ('alpha');\n",
            encoding="utf-8",
        )
        (root / "server.py").write_text(
            "import json, os, sqlite3, urllib.request\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "PORT = int(os.environ['PORT'])\n"
            "EXT = os.environ['EXT_URL']\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def log_message(self, *a): pass\n"
            "    def do_GET(self):\n"
            "        if self.path == '/health':\n"
            "            self.send_response(200); self.end_headers(); self.wfile.write(b'ok'); return\n"
            "        conn = sqlite3.connect('app.db')\n"
            "        rows = [r[0] for r in conn.execute('SELECT name FROM items ORDER BY name')]\n"
            "        conn.close()\n"
            "        ext = urllib.request.urlopen(EXT + '/tag').read().decode('utf-8')\n"
            "        body = json.dumps({'items': rows, 'tag': ext}).encode('utf-8')\n"
            "        self.send_response(200)\n"
            "        self.send_header('Content-Type', 'application/json')\n"
            "        self.end_headers()\n"
            "        self.wfile.write(body)\n"
            "HTTPServer(('127.0.0.1', PORT), H).serve_forever()\n",
            encoding="utf-8",
        )

        boundary = {
            "system": "svc",
            "version": 1,
            "owner": "tony",
            "declared_at": "2026-12-23",
            "faces": {
                "upstream": [{"protocol": "http", "operations": ["GET /items"], "auth": "none"}],
                "user": [],
                "downstream": [{"name": "tagger", "kind": "http", "mode": "outside", "base_url_env": "EXT_URL"}],
            },
            "outcomes": {"ok": "200"},
            "state": {
                "db": {"kind": "sqlite", "mode": "inside", "target": "app.db"},
            },
            "env": {"clock": {"mode": "real"}, "network": "none"},
            "comparators": [
                {"path": "response.status", "mode": "exact"},
                {"path": "response.body", "mode": "exact"},
            ],
            "exclude": [],
            "unknowns": [],
        }
        pack = {
            "pack": "svc/http",
            "version": 1,
            "boundary": "svc@1",
            "owner": "tony",
            "updated_at": "2026-12-23",
            "behaviors": [
                {
                    "id": "BEH-SVC-001",
                    "title": "List items with downstream tag",
                    "requirements": ["FR-001"],
                    "examples": ["TR-0001"],
                    "given": "seeded sqlite db and tagger stub",
                    "when": "GET /items",
                    "then": "returns items and downstream tag",
                    "comparators": ["response.status", "response.body"],
                    "invariants": [],
                    "since": "svc/http@1",
                }
            ],
        }
        corpus = root / "corpus.jsonl"
        corpus.write_text(
            json.dumps(
                {
                    "id": "TR-0001",
                    "behavior": "BEH-SVC-001",
                    "boundary": "svc@1",
                    "outcome": "ok",
                    "inbound": {"method": "GET", "path": "/items"},
                    "state": {"db": "seed.sql"},
                    "env": {"clock": "2026-01-01T00:00:00Z"},
                    "downstream": [
                        {
                            "service": "tagger",
                            "match": {"method": "GET", "path": "/tag"},
                            "respond": {"status": 200, "body": "v1"},
                        }
                    ],
                    "outbound": {
                        "response": {
                            "status": 200,
                            "body": json.dumps({"items": ["alpha"], "tag": "v1"}),
                        }
                    },
                    "source": "hand",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        outcome = evaluate_check(
            boundary,
            pack,
            corpus,
            source=root / "server.py",
            runner_config={"protocol": "http", "port_env": "PORT", "health_path": "/health"},
            root=root,
        )
        self.assertEqual(outcome.report.exit_code, 0, outcome.report.to_markdown())
        self.assertEqual(outcome.report.summary()["clean"], 1)


if __name__ == "__main__":
    unittest.main()
