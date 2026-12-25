"""Migrated CLI/HTTP/non-Python runner, isolated fs/sqlite state, and HTTP replay tests (Batch 2B)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import socket
import sys
import tempfile
import time
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from bpack.check import evaluate_check
from bpack.cli import main as bp_main
from bpack.compare import compare
from bpack.contracts import load_contract
from bpack.corpus import CorpusError, Trace, load_corpus
from bpack.frozen import generate, load_suite, run_suite
from bpack.http_runner import is_http_boundary, run_http
from bpack.reconcile import reconcile, scan_http_routes
from bpack.replay import ReplayContext
from bpack.runner import RunnerError, build_env, is_python_runner, run_cli
from bpack.validate import load_yaml, validate_boundary


def run_bp(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = bp_main(list(argv))
    return code, out.getvalue(), err.getvalue()


def _cli_trace(*argv: str, state_paths=None, trace_id: str = "T1") -> Trace:
    return Trace(
        id=trace_id,
        behavior="BEH-TEST",
        boundary="test@1",
        outcome="success",
        inbound={"argv": list(argv)},
        state={"paths": list(state_paths or [])},
        env={"clock": "real"},
        outbound={},
        source="hand",
    )


class RunnerHardeningTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "impl.py"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write(self, text: str) -> Path:
        self.source.write_text(text, encoding="utf-8")
        return self.source

    def test_timeout_is_enforced(self) -> None:
        self.write("import time\ntime.sleep(5)\n")
        with self.assertRaises(RunnerError) as ctx:
            run_cli(self.source, [_cli_trace("go")], self.root, timeout=0.15)
        self.assertIn("timed out", str(ctx.exception))

    def test_non_positive_timeout_is_rejected(self) -> None:
        self.write("print('ok')\n")
        with self.assertRaises(RunnerError):
            run_cli(self.source, [_cli_trace("go")], self.root, timeout=0)

    def test_environment_is_allowlisted(self) -> None:
        self.write("import os\nprint(os.environ.get('BP_SECRET', 'absent'))\n")
        with mock.patch.dict(os.environ, {"BP_SECRET": "leak"}):
            actuals = run_cli(self.source, [_cli_trace("go")], self.root)
        self.assertEqual(actuals["T1"]["stdout"], "absent\n")

    def test_explicit_env_can_be_added(self) -> None:
        self.write("import os\nprint(os.environ.get('BP_MODE', 'absent'))\n")
        actuals = run_cli(self.source, [_cli_trace("go")], self.root, env={"BP_MODE": "test"})
        self.assertEqual(actuals["T1"]["stdout"], "test\n")

    def test_read_only_state_is_checked_before_and_after(self) -> None:
        data = self.root / "data.txt"
        data.write_text("before\n", encoding="utf-8")
        self.write(
            "import pathlib, sys\n"
            "pathlib.Path(sys.argv[1]).write_text('after\\n')\n"
            "print('ok')\n"
        )
        with self.assertRaises(RunnerError) as ctx:
            run_cli(self.source, [_cli_trace(str(data), state_paths=[str(data)])], self.root)
        self.assertIn("read-only state changed", str(ctx.exception))

    def test_unchanged_read_only_state_passes_including_parallel_batch(self) -> None:
        data = self.root / "data.txt"
        data.write_text("before\n", encoding="utf-8")
        self.write("import sys\nprint(sys.argv[1])\n")
        traces = [
            _cli_trace("one", state_paths=["data.txt"], trace_id="T1"),
            _cli_trace("two", state_paths=["data.txt"], trace_id="T2"),
        ]
        actuals = run_cli(self.source, traces, self.root, max_workers=2)
        self.assertEqual(actuals["T1"]["stdout"], "one\n")
        self.assertEqual(actuals["T2"]["stdout"], "two\n")

    def test_state_verification_can_be_disabled_for_recorded_runs(self) -> None:
        data = self.root / "data.txt"
        data.write_text("before\n", encoding="utf-8")
        self.write("print('ok')\n")
        actuals = run_cli(
            self.source,
            [_cli_trace("go", state_paths=[str(data)])],
            self.root,
            verify_state=False,
        )
        self.assertEqual(actuals["T1"]["exit_code"], 0)

    def test_missing_argv_is_rejected(self) -> None:
        self.write("print('ok')\n")
        broken = _cli_trace()
        with self.assertRaises(RunnerError):
            run_cli(self.source, [broken], self.root)

    def test_build_env_keeps_path_and_forces_deterministic_values(self) -> None:
        env = build_env()
        self.assertIn("PATH", env)
        self.assertEqual(env["TZ"], "UTC")
        self.assertEqual(env["PYTHONHASHSEED"], "0")

    def test_explicit_command_prefix_and_direct_execution(self) -> None:
        script = self.root / "impl.tool"
        script.write_text("import sys\nprint(sys.argv[1])\n", encoding="utf-8")
        self.assertFalse(is_python_runner(script, [sys.executable]))
        self.assertTrue(is_python_runner(self.source, None))
        actuals = run_cli(
            script,
            [_cli_trace("hello")],
            self.root,
            command_prefix=[sys.executable],
        )
        self.assertEqual(actuals["T1"]["stdout"], "hello\n")

        direct = run_cli(
            sys.executable,
            [_cli_trace("--version")],
            self.root,
            command_prefix=[],
        )
        self.assertEqual(direct["T1"]["exit_code"], 0)
        self.assertIn("Python", direct["T1"]["stdout"])


SQLITE_APP = """\
import pathlib, sqlite3, sys

db_path = pathlib.Path("app.db")
cmd = sys.argv[1]
conn = sqlite3.connect(db_path)
conn.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, name TEXT)")
if cmd == "add":
    conn.execute("INSERT INTO items (id, name) VALUES (?, ?)", (int(sys.argv[2]), sys.argv[3]))
    conn.commit()
    print("added")
elif cmd == "tamper":
    pathlib.Path(sys.argv[2]).write_text("tampered\\n", encoding="utf-8")
    print("tampered")
conn.close()
"""

FS_APP = """\
import pathlib, sys

base = pathlib.Path("data")
base.mkdir(parents=True, exist_ok=True)
cmd = sys.argv[1]
if cmd == "write":
    (base / sys.argv[2]).write_text(sys.argv[3], encoding="utf-8")
    print("wrote")
elif cmd == "write-bin":
    (base / sys.argv[2]).write_bytes(b"\\xff\\xfe")
    print("wrote-bin")
"""


def _sqlite_boundary() -> dict:
    return {
        "system": "orders",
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
            "ro": {"mode": "read-only", "paths": "per trace"},
            "orders_db": {"mode": "inside", "kind": "sqlite", "target": "app.db"},
        },
        "env": {"clock": "fixed"},
        "comparators": [
            {"path": "exit_code", "mode": "exact"},
            {"path": "stdout", "mode": "exact"},
            {"path": "state.orders_db.items", "mode": "exact"},
        ],
        "unknowns": [],
    }


def _sqlite_pack() -> dict:
    return {
        "pack": "orders/cli",
        "version": 1,
        "boundary": "orders@1",
        "owner": "tester",
        "updated_at": "2026-12-23",
        "behaviors": [
            {
                "id": "BEH-ORD-001",
                "title": "add item",
                "given": "seed db",
                "when": "add",
                "then": "row persisted",
                "examples": ["TR-1", "TR-2"],
                "invariants": [],
                "comparators": ["exit_code", "stdout", "state.orders_db.items"],
                "since": 1,
            }
        ],
    }


def _fs_boundary() -> dict:
    return {
        "system": "files",
        "owner": "tester",
        "version": 1,
        "declared_at": "2026-12-23",
        "faces": {
            "upstream": [{"protocol": "cli", "operations": ["write"], "auth": "none"}],
            "user": [{"surface": "terminal", "observables": ["stdout", "exit_code"]}],
            "downstream": [],
        },
        "outcomes": {"success": "exit 0"},
        "exclude": [],
        "state": {
            "files": {"mode": "inside", "kind": "fs", "target": "data"},
        },
        "env": {"clock": "fixed"},
        "comparators": [
            {"path": "exit_code", "mode": "exact"},
            {"path": "state.files", "mode": "exact"},
        ],
        "unknowns": [],
    }


def _fs_pack() -> dict:
    return {
        "pack": "files/cli",
        "version": 1,
        "boundary": "files@1",
        "owner": "tester",
        "updated_at": "2026-12-23",
        "behaviors": [
            {
                "id": "BEH-FS-001",
                "title": "write file",
                "given": "fs dir",
                "when": "write",
                "then": "file stored",
                "examples": ["TR-1", "TR-2", "TR-3"],
                "invariants": [],
                "comparators": ["exit_code", "state.files"],
                "since": 1,
            }
        ],
    }


class StatefulRunnerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "fixtures").mkdir(parents=True)
        (self.root / "fixtures/seed.sql").write_text(
            "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT);\n"
            "INSERT INTO items (id, name) VALUES (1, 'seed');\n",
            encoding="utf-8",
        )
        (self.root / "fixtures/ro.txt").write_text("immutable\n", encoding="utf-8")
        (self.root / "fixtures/fs_seed").mkdir()
        (self.root / "fixtures/fs_seed/init.txt").write_text("hello", encoding="utf-8")
        self.sqlite_app = self.root / "sqlite_app.py"
        self.sqlite_app.write_text(SQLITE_APP, encoding="utf-8")
        self.fs_app = self.root / "fs_app.py"
        self.fs_app.write_text(FS_APP, encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_corpus(self, rows: list[dict], name: str = "corpus.jsonl") -> Path:
        path = self.root / name
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    def test_validate_inside_kind_and_target(self) -> None:
        self.assertEqual(validate_boundary(_sqlite_boundary()), [])
        bad = _sqlite_boundary()
        bad["state"]["orders_db"] = {"mode": "inside", "kind": "postgres", "target": "app.db"}
        errors = validate_boundary(bad)
        self.assertTrue(any("kind" in err for err in errors), errors)
        bad["state"]["orders_db"] = {"mode": "inside", "kind": "sqlite", "target": "../escape.db"}
        errors = validate_boundary(bad)
        self.assertTrue(any("target" in err for err in errors), errors)

    def test_sqlite_traces_are_isolated_and_mixed_with_read_only(self) -> None:
        boundary = _sqlite_boundary()
        pack = _sqlite_pack()
        corpus = self._write_corpus([
            {
                "id": "TR-1",
                "behavior": "BEH-ORD-001",
                "boundary": "orders@1",
                "outcome": "success",
                "inbound": {"argv": ["add", "2", "alpha"]},
                "state": {"paths": ["fixtures/ro.txt"], "orders_db": "fixtures/seed.sql"},
                "env": {"clock": "fixed"},
                "outbound": {
                    "exit_code": 0,
                    "stdout": "added\n",
                    "state": {"orders_db": {"items": [{"id": 1, "name": "seed"}, {"id": 2, "name": "alpha"}]}},
                },
                "source": "hand",
            },
            {
                "id": "TR-2",
                "behavior": "BEH-ORD-001",
                "boundary": "orders@1",
                "outcome": "success",
                "inbound": {"argv": ["add", "3", "beta"]},
                "state": {"orders_db": "empty"},
                "env": {"clock": "fixed"},
                "outbound": {
                    "exit_code": 0,
                    "stdout": "added\n",
                    "state": {"orders_db": {"items": [{"id": 3, "name": "beta"}]}},
                },
                "source": "hand",
            },
        ])
        traces = load_corpus(corpus, boundary=boundary, pack=pack, check_paths=True, root=self.root)
        self.assertTrue(reconcile(boundary, pack, traces).ok())
        outcome = evaluate_check(boundary, pack, corpus, source=self.sqlite_app, root=self.root)
        self.assertEqual(outcome.report.exit_code, 0)
        self.assertEqual(outcome.report.summary()["clean"], 2)

    def test_sqlite_post_run_mismatch_classifies_regression_and_declared_change(self) -> None:
        boundary = _sqlite_boundary()
        pack = _sqlite_pack()
        corpus = self._write_corpus([
            {
                "id": "TR-1",
                "behavior": "BEH-ORD-001",
                "boundary": "orders@1",
                "outcome": "success",
                "inbound": {"argv": ["add", "2", "actual"]},
                "state": {"orders_db": "fixtures/seed.sql"},
                "env": {"clock": "fixed"},
                "outbound": {
                    "exit_code": 0,
                    "stdout": "added\n",
                    "state": {"orders_db": {"items": [{"id": 1, "name": "seed"}, {"id": 2, "name": "expected"}]}},
                },
                "source": "hand",
            },
            {
                "id": "TR-2",
                "behavior": "BEH-ORD-001",
                "boundary": "orders@1",
                "outcome": "success",
                "inbound": {"argv": ["add", "3", "beta"]},
                "state": {"orders_db": "empty"},
                "env": {"clock": "fixed"},
                "outbound": {
                    "exit_code": 0,
                    "stdout": "added\n",
                    "state": {"orders_db": {"items": [{"id": 3, "name": "beta"}]}},
                },
                "source": "hand",
            },
        ])
        reg = evaluate_check(boundary, pack, corpus, source=self.sqlite_app, root=self.root)
        self.assertEqual(reg.report.exit_code, 1)
        self.assertEqual(reg.report.summary()["regression"], 1)

        change = self.root / "CHG-1.yaml"
        change.write_text(
            "change: CHG-1\n"
            "pack: orders/cli@1\n"
            "boundary: orders@1\n"
            "behaviors: [BEH-ORD-001]\n"
            "reason: update item name\n"
            "owner: tester\n"
            "status: accepted\n"
            "declared_at: 2026-12-23\n",
            encoding="utf-8",
        )
        declared = evaluate_check(
            boundary, pack, corpus, source=self.sqlite_app, root=self.root, change_path=change
        )
        self.assertEqual(declared.report.exit_code, 0)
        self.assertEqual(declared.report.summary()["declared change"], 1)

    def test_read_only_tamper_alongside_inside_store_raises_runner_error(self) -> None:
        boundary = _sqlite_boundary()
        pack = _sqlite_pack()
        corpus = self._write_corpus([
            {
                "id": "TR-1",
                "behavior": "BEH-ORD-001",
                "boundary": "orders@1",
                "outcome": "success",
                "inbound": {"argv": ["tamper", "fixtures/ro.txt"]},
                "state": {"paths": ["fixtures/ro.txt"], "orders_db": "fixtures/seed.sql"},
                "env": {"clock": "fixed"},
                "outbound": {"exit_code": 0, "stdout": "tampered\n", "state": {"orders_db": {"items": []}}},
                "source": "hand",
            },
            {
                "id": "TR-2",
                "behavior": "BEH-ORD-001",
                "boundary": "orders@1",
                "outcome": "success",
                "inbound": {"argv": ["add", "2", "ok"]},
                "state": {"orders_db": "empty"},
                "env": {"clock": "fixed"},
                "outbound": {"exit_code": 0, "stdout": "added\n", "state": {"orders_db": {"items": []}}},
                "source": "hand",
            },
        ])
        traces = load_corpus(corpus, boundary=boundary, pack=pack, check_paths=True, root=self.root)
        with self.assertRaises(RunnerError) as ctx:
            run_cli(self.sqlite_app, traces, self.root, boundary=boundary)
        self.assertIn("read-only state changed", str(ctx.exception))
        self.assertEqual((self.root / "fixtures/ro.txt").read_text(encoding="utf-8"), "immutable\n")

    def test_fs_isolation_binary_hash_and_dotted_comparator_paths(self) -> None:
        boundary = _fs_boundary()
        pack = _fs_pack()
        expected_hash = "sha256:" + hashlib.sha256(b"\xff\xfe").hexdigest()
        corpus = self._write_corpus([
            {
                "id": "TR-1",
                "behavior": "BEH-FS-001",
                "boundary": "files@1",
                "outcome": "success",
                "inbound": {"argv": ["write", "out.txt", "first"]},
                "state": {"files": "fixtures/fs_seed"},
                "env": {"clock": "fixed"},
                "outbound": {
                    "exit_code": 0,
                    "state": {"files": {"init.txt": "hello", "out.txt": "first"}},
                },
                "source": "hand",
            },
            {
                "id": "TR-2",
                "behavior": "BEH-FS-001",
                "boundary": "files@1",
                "outcome": "success",
                "inbound": {"argv": ["write", "second.txt", "clean"]},
                "state": {"files": "fixtures/fs_seed"},
                "env": {"clock": "fixed"},
                "outbound": {
                    "exit_code": 0,
                    "state": {"files": {"init.txt": "hello", "second.txt": "clean"}},
                },
                "source": "hand",
            },
            {
                "id": "TR-3",
                "behavior": "BEH-FS-001",
                "boundary": "files@1",
                "outcome": "success",
                "inbound": {"argv": ["write-bin", "blob.bin"]},
                "state": {"files": "empty"},
                "env": {"clock": "fixed"},
                "outbound": {
                    "exit_code": 0,
                    "state": {"files": {"blob.bin": expected_hash}},
                },
                "source": "hand",
            },
        ])
        outcome = evaluate_check(boundary, pack, corpus, source=self.fs_app, root=self.root)
        self.assertEqual(outcome.report.exit_code, 0)
        self.assertEqual(outcome.report.summary()["clean"], 3)

        diffs = compare(
            {"state": {"files": {"out.txt": "first"}, "orders_db": {"orders": [{"id": 1}]}}},
            {"state": {"files": {"out.txt": "first"}, "orders_db": {"orders": [{"id": 1}]}}},
            [
                {"path": "state.files.out.txt", "mode": "exact"},
                {"path": "state.orders_db.orders", "mode": "exact"},
            ],
        )
        self.assertEqual(diffs, [])

    def test_missing_inside_fixture_rejected_by_check_paths(self) -> None:
        boundary = _sqlite_boundary()
        pack = _sqlite_pack()
        corpus = self._write_corpus([
            {
                "id": "TR-1",
                "behavior": "BEH-ORD-001",
                "boundary": "orders@1",
                "outcome": "success",
                "inbound": {"argv": ["add", "2", "x"]},
                "state": {"orders_db": "fixtures/missing.sql"},
                "env": {"clock": "fixed"},
                "outbound": {"exit_code": 0, "stdout": "added\n", "state": {"orders_db": {"items": []}}},
                "source": "hand",
            },
            {
                "id": "TR-2",
                "behavior": "BEH-ORD-001",
                "boundary": "orders@1",
                "outcome": "success",
                "inbound": {"argv": ["add", "3", "y"]},
                "state": {"orders_db": "empty"},
                "env": {"clock": "fixed"},
                "outbound": {"exit_code": 0, "stdout": "added\n", "state": {"orders_db": {"items": []}}},
                "source": "hand",
            },
        ])
        with self.assertRaises(CorpusError) as ctx:
            load_corpus(corpus, boundary=boundary, pack=pack, check_paths=True, root=self.root)
        self.assertIn("missing fixture", str(ctx.exception))


SERVICE_SOURCE = """\
import json
import os
import sqlite3
import sys
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

ROUTES = [
    "GET /health",
    "POST /tasks",
    "GET /tasks",
    "POST /tasks/{id}/complete",
]

DB = "tasks.db"

def db():
    conn = sqlite3.connect(DB)
    conn.execute("CREATE TABLE IF NOT EXISTS tasks (id INTEGER PRIMARY KEY, title TEXT, done INTEGER)")
    return conn

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _send(self, status, payload):
        raw = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"ok": True})
        elif self.path == "/tasks":
            conn = db()
            rows = [{"id": r[0], "title": r[1], "done": r[2]} for r in conn.execute("SELECT id, title, done FROM tasks ORDER BY id")]
            conn.close()
            self._send(200, {"tasks": rows})
        elif self.path == "/hang":
            time.sleep(5.0)
        elif self.path == "/boom":
            self._send(500, {"error": "boom"})
        else:
            self._send(404, {"error": "not_found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        if self.path == "/tasks":
            conn = db()
            cur = conn.execute("INSERT INTO tasks (title, done) VALUES (?, 0)", (body["title"],))
            conn.commit()
            tid = cur.lastrowid
            conn.close()
            self._send(201, {"id": tid, "title": body["title"], "done": 0})
        elif self.path.startswith("/tasks/") and self.path.endswith("/complete"):
            tid = int(self.path.split("/")[2])
            conn = db()
            conn.execute("UPDATE tasks SET done = 1 WHERE id = ?", (tid,))
            conn.commit()
            conn.close()
            base = os.environ["WEBHOOK_BASE_URL"]
            req = urllib.request.Request(
                base + "/notify",
                data=json.dumps({"id": tid, "done": True}, sort_keys=True).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                resp.read()
            self._send(200, {"id": tid, "done": 1})
        else:
            self._send(404, {"error": "not_found"})

def main():
    port = None
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])
    else:
        port = int(os.environ["PORT"])
    server = HTTPServer(("127.0.0.1", port), Handler)
    server.serve_forever()

if __name__ == "__main__":
    main()
"""

HTTP_BOUNDARY_YAML = """\
system: mini
owner: tester
version: 1
declared_at: 2026-12-23
faces:
  upstream:
    - protocol: http
      operations:
        - "POST /tasks"
        - "GET /tasks"
        - "POST /tasks/{id}/complete"
      auth: none
  user:
    - surface: http
      observables: [response]
  downstream:
    - name: webhook
      kind: http
      base_url_env: WEBHOOK_BASE_URL
outcomes:
  created: "HTTP 201"
  ok: "HTTP 200"
exclude:
  - what: "GET /health"
    why: "internal readiness probe"
    risk_owner: tester
state:
  tasks_db:
    mode: inside
    kind: sqlite
    target: tasks.db
env:
  clock: fixed
comparators:
  - path: response.status
    mode: exact
  - path: response.body
    mode: exact
  - path: state.tasks_db.tasks
    mode: exact
  - path: downstream
    mode: exact
unknowns: []
"""

HTTP_BEHAVIORS_YAML = """\
pack: mini/http
version: 1
boundary: mini@1
owner: tester
updated_at: 2026-12-23
behaviors:
  - id: BEH-MINI-001
    requirements: [FR-001]
    title: create and read task
    given: empty tasks db
    when: POST /tasks then GET /tasks
    then: task persisted and returned
    examples: [TR-0001]
    invariants: []
    comparators: [response.status, response.body, state.tasks_db.tasks, downstream]
    since: 1
  - id: BEH-MINI-002
    requirements: [FR-001]
    title: complete task and notify webhook
    given: seeded task 1
    when: POST /tasks/1/complete
    then: sqlite updated and webhook called
    examples: [TR-0002]
    invariants: []
    comparators: [response.status, response.body, state.tasks_db.tasks, downstream]
    since: 1
"""


class HttpRunnerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "specs" / "systems").mkdir(parents=True)
        self.feature_dir = self.root / "specs" / "001-demo"
        self.feature_dir.mkdir(parents=True)
        (self.root / "corpus" / "fixtures").mkdir(parents=True)
        (self.root / "legacy").mkdir(parents=True)
        (self.root / "specs/systems/mini.boundary.yaml").write_text(HTTP_BOUNDARY_YAML, encoding="utf-8")
        (self.feature_dir / "behaviors.yaml").write_text(HTTP_BEHAVIORS_YAML, encoding="utf-8")
        (self.feature_dir / "spec.md").write_text("# Demo\n\n## Open questions\n", encoding="utf-8")
        rows = [
            {
                "id": "TR-0001",
                "behavior": "BEH-MINI-001",
                "boundary": "mini@1",
                "outcome": "created",
                "inbound": {
                    "requests": [
                        {"method": "POST", "path": "/tasks", "body": {"title": "alpha"}},
                        {"method": "GET", "path": "/tasks"},
                    ],
                },
                "state": {"tasks_db": "empty"},
                "env": {"clock": "fixed"},
                "downstream": [],
                "outbound": {
                    "response": {"status": 200, "body": '{"tasks": [{"done": 0, "id": 1, "title": "alpha"}]}'},
                    "state": {"tasks_db": {"tasks": [{"id": 1, "title": "alpha", "done": 0}]}},
                    "downstream": [],
                },
                "source": "hand",
            },
            {
                "id": "TR-0002",
                "behavior": "BEH-MINI-002",
                "boundary": "mini@1",
                "outcome": "ok",
                "inbound": {"method": "POST", "path": "/tasks/1/complete"},
                "state": {"tasks_db": "corpus/fixtures/seed.sql"},
                "env": {"clock": "fixed"},
                "downstream": [
                    {
                        "service": "webhook",
                        "match": {"method": "POST", "path": "/notify"},
                        "respond": {"status": 200, "body": '{"ok":true}'},
                    }
                ],
                "outbound": {
                    "response": {"status": 200, "body": '{"done": 1, "id": 1}'},
                    "state": {"tasks_db": {"tasks": [{"id": 1, "title": "seed", "done": 1}]}},
                    "downstream": [
                        {
                            "service": "webhook",
                            "method": "POST",
                            "path": "/notify",
                            "body": '{"done": true, "id": 1}',
                        }
                    ],
                },
                "source": "hand",
            },
        ]
        (self.feature_dir / "corpus.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
        )
        (self.root / "corpus/fixtures/seed.sql").write_text(
            "CREATE TABLE tasks (id INTEGER PRIMARY KEY, title TEXT, done INTEGER);\n"
            "INSERT INTO tasks (id, title, done) VALUES (1, 'seed', 0);\n",
            encoding="utf-8",
        )
        (self.root / "legacy/mini.py").write_text(SERVICE_SOURCE, encoding="utf-8")
        (self.feature_dir / "runner.yaml").write_text(
            "source: legacy/mini.py\n"
            "root: .\n"
            "protocol: http\n"
            'serve_args: ["--port", "{port}"]\n'
            "health_path: /health\n"
            "startup_timeout: 5\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_end_to_end_check_reconcile_freeze_run_frozen_and_diff(self) -> None:
        code, out, err = run_bp("check", "--root", str(self.root), "--feature", "001-demo")
        self.assertEqual(code, 0, err + out)
        self.assertEqual(json.loads(out)["summary"]["clean"], 2)

        code, out, err = run_bp("reconcile", "--root", str(self.root), "--feature", "001-demo")
        self.assertEqual(code, 0, err + out)
        self.assertIn("0 error(s)", out)

        code, out, err = run_bp(
            "freeze", "--root", str(self.root), "--feature", "001-demo", "--verify-discriminating"
        )
        self.assertEqual(code, 0, err)
        suite_dir = self.root / "tests/frozen/mini.http@1"
        code, f_out, f_err = run_bp(
            "run-frozen",
            str(suite_dir),
            "--root",
            str(self.root),
            "--source",
            "legacy/mini.py",
            "--runner-config-json",
            json.dumps(
                {
                    "protocol": "http",
                    "serve_args": ["--port", "{port}"],
                    "health_path": "/health",
                }
            ),
        )
        self.assertEqual(code, 0, f_err)
        self.assertIn("2/2 case(s) pass", f_out)

        mutant = self.root / "legacy/mini_bad.py"
        mutant.write_text(SERVICE_SOURCE.replace("SET done = 1", "SET done = 0"), encoding="utf-8")
        code, out, err = run_bp(
            "diff",
            "--root",
            str(self.root),
            "--feature",
            "001-demo",
            "--impl",
            "good=legacy/mini.py",
            "--impl",
            "bad=legacy/mini_bad.py",
        )
        self.assertEqual(code, 1, err)
        self.assertEqual(json.loads(out)["divergent_behaviors"], ["BEH-MINI-002"])

    def test_port_env_tcp_readiness_and_crash_timeout_cleanup(self) -> None:
        boundary = {"faces": {"upstream": [{"protocol": "http", "operations": ["GET /tasks"]}]}}
        self.assertTrue(is_http_boundary(boundary))
        self.assertFalse(is_http_boundary({"faces": {"upstream": [{"protocol": "cli"}]}}))

        ok_trace = Trace(
            id="T-OK",
            behavior="B",
            boundary="mini@1",
            outcome="ok",
            inbound={"method": "GET", "path": "/boom"},
            state={},
            env={"clock": "fixed"},
            outbound={},
            source="hand",
        )
        actuals = run_http(self.root / "legacy/mini.py", [ok_trace], self.root, boundary=boundary)
        self.assertEqual(actuals["T-OK"]["response"]["status"], 500)

        hang_trace = Trace(
            id="T-HANG",
            behavior="B",
            boundary="mini@1",
            outcome="ok",
            inbound={"method": "GET", "path": "/hang"},
            state={},
            env={"clock": "fixed"},
            outbound={},
            source="hand",
        )
        with self.assertRaises(RunnerError) as ctx:
            run_http(
                self.root / "legacy/mini.py",
                [hang_trace],
                self.root,
                boundary=boundary,
                timeout=0.3,
            )
        self.assertIn("failed", str(ctx.exception))

        crash = self.root / "legacy/crash.py"
        crash.write_text("import sys\nprint('bad startup', file=sys.stderr)\nsys.exit(3)\n", encoding="utf-8")
        with self.assertRaises(RunnerError) as ctx:
            run_http(crash, [ok_trace], self.root, boundary=boundary, runner_config={"startup_timeout": 2})
        self.assertIn("exited before ready (code 3)", str(ctx.exception))
        self.assertIn("bad startup", str(ctx.exception))

    def test_http_route_scanning_and_non_python_reconciliation(self) -> None:
        routes = scan_http_routes(SERVICE_SOURCE)
        self.assertEqual(routes, {"GET /health", "POST /tasks", "GET /tasks", "POST /tasks/{id}/complete"})

        dec_routes = scan_http_routes(
            '@app.route("/items", methods=["GET", "POST"])\n'
            "def items(): pass\n"
            '@app.delete("/items/{id}")\n'
            "def del_item(): pass\n"
        )
        self.assertEqual(dec_routes, {"GET /items", "POST /items", "DELETE /items/{id}"})

        boundary = load_yaml(self.root / "specs/systems/mini.boundary.yaml")
        pack = load_yaml(self.feature_dir / "behaviors.yaml")
        traces = load_corpus(self.feature_dir / "corpus.jsonl", boundary=boundary, pack=pack)

        missing = reconcile(boundary, pack, traces, actual_commands={"GET /tasks", "POST /tasks"})
        self.assertTrue(any("POST /tasks/{id}/complete" in e and "absent" in e for e in missing.errors))

        only_first = [t for t in traces if t.id == "TR-0001"]
        uncovered = reconcile(boundary, pack, only_first, actual_commands=routes)
        self.assertTrue(any("POST /tasks/{id}/complete" in e and "no corpus trace" in e for e in uncovered.errors))

        (self.root / "legacy/mini.tool").write_text(SERVICE_SOURCE, encoding="utf-8")
        (self.feature_dir / "runner.yaml").write_text(
            f"source: legacy/mini.tool\nroot: .\nprotocol: http\ninterpreter: [{json.dumps(sys.executable)}]\n",
            encoding="utf-8",
        )
        code, _, err = run_bp("reconcile", "--root", str(self.root), "--feature", "001-demo")
        self.assertEqual(code, 2)
        self.assertIn("must declare `commands`, `routes`, or `topics`", err)

        (self.feature_dir / "runner.yaml").write_text(
            f"source: legacy/mini.tool\nroot: .\nprotocol: http\ninterpreter: [{json.dumps(sys.executable)}]\n"
            "routes:\n  - 'GET /health'\n  - 'POST /tasks'\n  - 'GET /tasks'\n  - 'POST /tasks/{id}/complete'\n",
            encoding="utf-8",
        )
        code, out, err = run_bp("reconcile", "--root", str(self.root), "--feature", "001-demo")
        self.assertEqual(code, 0, err + out)


WEBHOOK_CLIENT = """\
import os, sys, urllib.error, urllib.request

base = os.environ["WEBHOOK_BASE_URL"]
mode = sys.argv[1]

def post(path, body):
    req = urllib.request.Request(
        base + path,
        data=body.encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Source": "app"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")

if mode == "ok":
    status, body = post("/notify", '{"event":"done"}')
    print(f"{status}:{body}")
elif mode == "retry":
    s1, _ = post("/notify", '{"attempt":1}')
    s2, b2 = post("/notify", '{"attempt":2}')
    print(f"{s1}->{s2}:{b2}")
elif mode == "extra":
    s1, _ = post("/notify", '{"event":"done"}')
    s2, _ = post("/extra", '{}')
    print(f"{s1}:{s2}")
elif mode == "noop":
    print("skipped")
elif mode == "close":
    try:
        post("/notify", '{"event":"drop"}')
        print("unexpected")
    except Exception as exc:
        print(f"closed:{type(exc).__name__}")
elif mode == "delay":
    import time
    t0 = time.monotonic()
    s1, _ = post("/notify", '{"event":"slow"}')
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    print(f"{s1}:slow={elapsed_ms >= 80}")
elif mode == "sleep":
    import time
    post("/notify", '{"event":"before-hang"}')
    time.sleep(5.0)
"""


def _replay_boundary(*, record_headers=None) -> dict:
    face = {"name": "webhook", "kind": "http", "base_url_env": "WEBHOOK_BASE_URL"}
    if record_headers is not None:
        face["record_headers"] = list(record_headers)
    return {
        "system": "notifier",
        "owner": "tester",
        "version": 1,
        "declared_at": "2026-12-23",
        "faces": {
            "upstream": [{"protocol": "cli", "operations": ["ok"], "auth": "none"}],
            "user": [{"surface": "terminal", "observables": ["stdout", "exit_code"]}],
            "downstream": [face],
        },
        "outcomes": {"success": "exit 0"},
        "exclude": [],
        "state": {"ro": {"mode": "read-only", "paths": "per trace"}},
        "env": {"clock": "fixed"},
        "comparators": [
            {"path": "exit_code", "mode": "exact"},
            {"path": "stdout", "mode": "exact"},
            {"path": "downstream", "mode": "exact"},
        ],
        "unknowns": [],
    }


def _replay_pack(examples=("TR-1",)) -> dict:
    return {
        "pack": "notifier/cli",
        "version": 1,
        "boundary": "notifier@1",
        "owner": "tester",
        "updated_at": "2026-12-23",
        "behaviors": [
            {
                "id": "BEH-NOT-001",
                "title": "send webhook",
                "given": "stubbed webhook",
                "when": "notifier runs",
                "then": "expected calls recorded",
                "examples": list(examples),
                "invariants": [],
                "comparators": ["exit_code", "stdout", "downstream"],
                "since": 1,
            }
        ],
    }


class DownstreamReplayTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "fixtures").mkdir()
        (self.root / "fixtures/in.txt").write_text("ok", encoding="utf-8")
        self.source = self.root / "client.py"
        self.source.write_text(WEBHOOK_CLIENT, encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _corpus(self, rows: list[dict]) -> Path:
        path = self.root / "corpus.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    def test_validate_boundary_and_corpus_downstream(self) -> None:
        self.assertEqual(validate_boundary(_replay_boundary()), [])
        bad = _replay_boundary()
        del bad["faces"]["downstream"][0]["base_url_env"]
        self.assertTrue(any("base_url_env" in err for err in validate_boundary(bad)))

        bad_corpus = self._corpus([
            {
                "id": "TR-1",
                "behavior": "BEH-NOT-001",
                "boundary": "notifier@1",
                "outcome": "success",
                "inbound": {"argv": ["ok"]},
                "state": {"paths": ["fixtures/in.txt"]},
                "env": {"clock": "fixed"},
                "downstream": [
                    {
                        "service": "unknown",
                        "match": {"method": "POST", "path": "/notify"},
                        "respond": {"status": 200, "body": "{}"},
                    }
                ],
                "outbound": {"exit_code": 0, "stdout": "", "downstream": []},
                "source": "hand",
            }
        ])
        with self.assertRaises(CorpusError) as ctx:
            load_corpus(bad_corpus, boundary=_replay_boundary(), pack=_replay_pack())
        self.assertIn("not declared", str(ctx.exception))

    def test_happy_path_retry_fault_close_and_delay(self) -> None:
        boundary = _replay_boundary(record_headers=["X-Source"])
        pack = _replay_pack(["TR-1", "TR-2", "TR-3", "TR-4"])
        corpus = self._corpus([
            {
                "id": "TR-1",
                "behavior": "BEH-NOT-001",
                "boundary": "notifier@1",
                "outcome": "success",
                "inbound": {"argv": ["ok"]},
                "state": {"paths": ["fixtures/in.txt"]},
                "env": {"clock": "fixed"},
                "downstream": [
                    {
                        "service": "webhook",
                        "match": {"method": "POST", "path": "/notify"},
                        "respond": {
                            "status": 200,
                            "headers": {"Content-Type": "application/json"},
                            "body": '{"ok":true}',
                        },
                    }
                ],
                "outbound": {
                    "exit_code": 0,
                    "stdout": '200:{"ok":true}\n',
                    "downstream": [
                        {
                            "service": "webhook",
                            "method": "POST",
                            "path": "/notify",
                            "body": '{"event":"done"}',
                            "headers": {"x-source": "app"},
                        }
                    ],
                },
                "source": "hand",
            },
            {
                "id": "TR-2",
                "behavior": "BEH-NOT-001",
                "boundary": "notifier@1",
                "outcome": "success",
                "inbound": {"argv": ["retry"]},
                "state": {"paths": ["fixtures/in.txt"]},
                "env": {"clock": "fixed"},
                "downstream": [
                    {
                        "service": "webhook",
                        "match": {"method": "POST", "path": "/notify"},
                        "respond": {"status": 503, "body": "busy"},
                    },
                    {
                        "service": "webhook",
                        "match": {"method": "POST", "path": "/notify"},
                        "respond": {"status": 200, "body": "recovered"},
                    },
                ],
                "outbound": {
                    "exit_code": 0,
                    "stdout": "503->200:recovered\n",
                    "downstream": [
                        {
                            "service": "webhook",
                            "method": "POST",
                            "path": "/notify",
                            "body": '{"attempt":1}',
                            "headers": {"x-source": "app"},
                        },
                        {
                            "service": "webhook",
                            "method": "POST",
                            "path": "/notify",
                            "body": '{"attempt":2}',
                            "headers": {"x-source": "app"},
                        },
                    ],
                },
                "source": "hand",
            },
            {
                "id": "TR-3",
                "behavior": "BEH-NOT-001",
                "boundary": "notifier@1",
                "outcome": "success",
                "inbound": {"argv": ["close"]},
                "state": {"paths": ["fixtures/in.txt"]},
                "env": {"clock": "fixed"},
                "downstream": [
                    {
                        "service": "webhook",
                        "match": {"method": "POST", "path": "/notify"},
                        "respond": {"fault": "close"},
                    }
                ],
                "outbound": {
                    "exit_code": 0,
                    "stdout": "closed:RemoteDisconnected\n",
                    "downstream": [
                        {
                            "service": "webhook",
                            "method": "POST",
                            "path": "/notify",
                            "body": '{"event":"drop"}',
                            "headers": {"x-source": "app"},
                        }
                    ],
                },
                "source": "hand",
            },
            {
                "id": "TR-4",
                "behavior": "BEH-NOT-001",
                "boundary": "notifier@1",
                "outcome": "success",
                "inbound": {"argv": ["delay"]},
                "state": {"paths": ["fixtures/in.txt"]},
                "env": {"clock": "fixed"},
                "downstream": [
                    {
                        "service": "webhook",
                        "match": {"method": "POST", "path": "/notify"},
                        "respond": {"status": 200, "body": "ok", "delay_ms": 90},
                    }
                ],
                "outbound": {
                    "exit_code": 0,
                    "stdout": "200:slow=True\n",
                    "downstream": [
                        {
                            "service": "webhook",
                            "method": "POST",
                            "path": "/notify",
                            "body": '{"event":"slow"}',
                            "headers": {"x-source": "app"},
                        }
                    ],
                },
                "source": "hand",
            },
        ])
        outcome = evaluate_check(boundary, pack, corpus, source=self.source, root=self.root)
        self.assertEqual(outcome.report.exit_code, 0, outcome.report.to_dict())
        self.assertEqual(outcome.report.summary()["clean"], 4)

    def test_extra_call_gets_599_and_missing_call_regresses(self) -> None:
        boundary = _replay_boundary()
        pack = _replay_pack(["TR-1", "TR-2"])
        corpus = self._corpus([
            {
                "id": "TR-1",
                "behavior": "BEH-NOT-001",
                "boundary": "notifier@1",
                "outcome": "success",
                "inbound": {"argv": ["extra"]},
                "state": {"paths": ["fixtures/in.txt"]},
                "env": {"clock": "fixed"},
                "downstream": [
                    {
                        "service": "webhook",
                        "match": {"method": "POST", "path": "/notify"},
                        "respond": {"status": 200, "body": "ok"},
                    }
                ],
                "outbound": {
                    "exit_code": 0,
                    "stdout": "200:599\n",
                    "downstream": [
                        {"service": "webhook", "method": "POST", "path": "/notify", "body": '{"event":"done"}'}
                    ],
                },
                "source": "hand",
            },
            {
                "id": "TR-2",
                "behavior": "BEH-NOT-001",
                "boundary": "notifier@1",
                "outcome": "success",
                "inbound": {"argv": ["noop"]},
                "state": {"paths": ["fixtures/in.txt"]},
                "env": {"clock": "fixed"},
                "downstream": [],
                "outbound": {
                    "exit_code": 0,
                    "stdout": "skipped\n",
                    "downstream": [
                        {"service": "webhook", "method": "POST", "path": "/notify", "body": '{"event":"done"}'}
                    ],
                },
                "source": "hand",
            },
        ])
        outcome = evaluate_check(boundary, pack, corpus, source=self.source, root=self.root)
        self.assertEqual(outcome.report.exit_code, 1)
        self.assertEqual(outcome.report.summary()["regression"], 2)
        self.assertEqual(outcome.actuals["TR-1"]["stdout"], "200:599\n")

    def test_timeout_shuts_down_replay_socket_cleanly(self) -> None:
        boundary = _replay_boundary()
        trace = Trace(
            id="TR-HANG",
            behavior="BEH-NOT-001",
            boundary="notifier@1",
            outcome="success",
            inbound={"argv": ["sleep"]},
            state={"paths": ["fixtures/in.txt"]},
            env={"clock": "fixed"},
            outbound={},
            source="hand",
            downstream=[
                {
                    "service": "webhook",
                    "match": {"method": "POST", "path": "/notify"},
                    "respond": {"status": 200, "body": "ok"},
                }
            ],
        )
        with ReplayContext(boundary, trace) as env:
            parsed = urllib.parse.urlparse(env["WEBHOOK_BASE_URL"])
            port = parsed.port
            assert port is not None
            with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                pass
        time.sleep(0.05)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=0.5)

        with self.assertRaises(RunnerError) as ctx:
            run_cli(self.source, [trace], self.root, boundary=boundary, timeout=0.2)
        self.assertIn("timed out", str(ctx.exception))

    def test_frozen_suite_runs_offline_with_downstream_replay(self) -> None:
        boundary = _replay_boundary()
        pack = _replay_pack(["TR-1"])
        corpus = self._corpus([
            {
                "id": "TR-1",
                "behavior": "BEH-NOT-001",
                "boundary": "notifier@1",
                "outcome": "success",
                "inbound": {"argv": ["ok"]},
                "state": {"paths": ["fixtures/in.txt"]},
                "env": {"clock": "fixed"},
                "downstream": [
                    {
                        "service": "webhook",
                        "match": {"method": "POST", "path": "/notify"},
                        "respond": {"status": 200, "body": '{"ok":true}'},
                    }
                ],
                "outbound": {
                    "exit_code": 0,
                    "stdout": '200:{"ok":true}\n',
                    "downstream": [
                        {"service": "webhook", "method": "POST", "path": "/notify", "body": '{"event":"done"}'}
                    ],
                },
                "source": "hand",
            }
        ])
        suite_dir = self.root / "notifier.cli@1"
        generate(boundary, pack, corpus, suite_dir, root=self.root)
        code, out, err = run_bp(
            "run-frozen", str(suite_dir), "--root", str(self.root), "--source", str(self.source)
        )
        self.assertEqual(code, 0, err)
        self.assertIn("1/1 case(s) pass", out)


NON_PYTHON_TOOL = """\
import sys

if len(sys.argv) < 2 or sys.argv[1] != "run":
    print("bad usage", file=sys.stderr)
    raise SystemExit(2)
print("ok")
"""


class ConfigurableNonPythonRunnerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "specs" / "systems").mkdir(parents=True)
        self.feature_dir = self.root / "specs" / "001-demo"
        self.feature_dir.mkdir(parents=True)
        (self.root / "legacy").mkdir()
        (self.root / "legacy" / "demo.tool").write_text(NON_PYTHON_TOOL, encoding="utf-8")
        (self.root / "specs/systems/demo.boundary.yaml").write_text(
            "system: demo\n"
            "owner: tester\n"
            "version: 1\n"
            "declared_at: 2026-12-23\n"
            "faces:\n"
            "  upstream:\n"
            "    - protocol: cli\n"
            "      operations: [run]\n"
            "      auth: none\n"
            "  user:\n"
            "    - surface: terminal\n"
            "      observables: [exit_code, stdout, stderr]\n"
            "  downstream: []\n"
            "outcomes:\n"
            "  success: exit 0\n"
            "exclude: []\n"
            "state:\n"
            "  ro:\n"
            "    mode: read-only\n"
            "    paths: per trace\n"
            "env:\n"
            "  clock: fixed\n"
            "comparators:\n"
            "  - path: exit_code\n"
            "    mode: exact\n"
            "  - path: stdout\n"
            "    mode: exact\n"
            "  - path: stderr\n"
            "    mode: exact\n"
            "unknowns: []\n",
            encoding="utf-8",
        )
        (self.feature_dir / "behaviors.yaml").write_text(
            "pack: demo/cli\n"
            "version: 1\n"
            "boundary: demo@1\n"
            "owner: tester\n"
            "updated_at: 2026-12-23\n"
            "behaviors:\n"
            "  - id: BEH-DEMO-001\n"
            "    requirements: [FR-001]\n"
            "    title: run tool\n"
            "    given: nothing\n"
            "    when: run\n"
            "    then: prints ok\n"
            "    examples: [TR-1]\n"
            "    comparators: [exit_code, stdout, stderr]\n"
            "    since: 1\n",
            encoding="utf-8",
        )
        (self.feature_dir / "corpus.jsonl").write_text(
            json.dumps(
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
                }
            )
            + "\n",
            encoding="utf-8",
        )
        self.runner = self.feature_dir / "runner.yaml"
        self.runner.write_text(
            f"source: legacy/demo.tool\nroot: .\ninterpreter: [{json.dumps(sys.executable)}]\ncommands: [run]\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_contract_loads_interpreter_and_explicit_commands(self) -> None:
        contract = load_contract(self.root, self.feature_dir)
        assert contract is not None
        self.assertEqual(contract.errors, [])
        self.assertEqual(contract.interpreter, [sys.executable])
        self.assertEqual(contract.implementation_commands, ["run"])

    def test_check_reconcile_and_frozen_suite_use_configured_interpreter(self) -> None:
        code, out, err = run_bp("check", "--feature", "001-demo", "--root", str(self.root))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["summary"]["clean"], 1)

        code, out, err = run_bp("reconcile", "--feature", "001-demo", "--root", str(self.root))
        self.assertEqual(code, 0, err)
        self.assertIn("0 error(s)", out)

        code, _, err = run_bp("freeze", "--feature", "001-demo", "--root", str(self.root))
        self.assertEqual(code, 0, err)
        suite = load_suite(self.root / "tests/frozen/demo.cli@1")
        result = run_suite(suite, self.root / "legacy/demo.tool", interpreter=[sys.executable])
        self.assertEqual(result.failures, ())

    def test_non_python_reconcile_requires_explicit_commands(self) -> None:
        self.runner.write_text(
            f"source: legacy/demo.tool\nroot: .\ninterpreter: [{json.dumps(sys.executable)}]\n",
            encoding="utf-8",
        )
        code, _, err = run_bp("check", "--feature", "001-demo", "--root", str(self.root))
        self.assertEqual(code, 0, err)

        code, _, err = run_bp("reconcile", "--feature", "001-demo", "--root", str(self.root))
        self.assertEqual(code, 2)
        self.assertIn("must declare `commands`", err)

    def test_non_mapping_runner_yaml_and_empty_prefix_item_rejected(self) -> None:
        self.runner.write_text("- not-a-mapping\n", encoding="utf-8")
        contract = load_contract(self.root, self.feature_dir)
        assert contract is not None
        self.assertTrue(any("must be a YAML mapping" in e for e in contract.errors))

        with self.assertRaises(RunnerError):
            run_cli(self.root / "legacy/demo.tool", [_cli_trace("run")], self.root, command_prefix=[""])


if __name__ == "__main__":
    unittest.main()
