"""Phase 3 E2E Drills: Scenario A (HTTP + SQLite adopt/increment) & Scenario B (Kafka Worker)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import yaml

from bpack.cli import main as bp_main
from factory.cli import main as factory_main
from tests.helpers import TempWorkspace, git, init_git_repo

REPO_ROOT = Path(__file__).resolve().parent.parent

LEGACY_TASKHUB_HTTP_SOURCE = """\
import json
import os
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROUTES = [
    "GET /health",
    "POST /tasks",
    "GET /tasks",
]

DB_PATH = "tasks.db"

def open_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS tasks ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "title TEXT NOT NULL, "
        "done INTEGER NOT NULL DEFAULT 0)"
    )
    return conn

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _json(self, status, payload):
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"ok": True})
        elif self.path == "/tasks":
            conn = open_db()
            rows = [
                {"id": r[0], "title": r[1], "done": r[2]}
                for r in conn.execute("SELECT id, title, done FROM tasks ORDER BY id")
            ]
            conn.close()
            self._json(200, {"tasks": rows})
        else:
            self._json(404, {"error": "not_found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        if self.path == "/tasks":
            title = str(payload.get("title") or "").strip()
            if not title:
                self._json(400, {"error": "title_required"})
                return
            conn = open_db()
            cur = conn.execute("INSERT INTO tasks (title, done) VALUES (?, 0)", (title,))
            conn.commit()
            tid = cur.lastrowid
            conn.close()
            self._json(201, {"id": tid, "title": title, "done": 0})
        else:
            self._json(404, {"error": "not_found"})

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
"""

SCENARIO_A_AGENT_SCRIPT = """\
import json
import os
import sys
from pathlib import Path
import yaml

role = os.environ["FACTORY_ROLE"]
wd = Path(os.environ["FACTORY_WORKDIR"])
state_file = Path(sys.argv[1])
st = json.loads(state_file.read_text(encoding="utf-8")) if state_file.is_file() else {}
prompt_text = Path(os.environ["FACTORY_PROMPT_FILE"]).read_text(encoding="utf-8")

def save_state():
    state_file.write_text(json.dumps(st), encoding="utf-8")

if role == "recon":
    print(json.dumps({
        "schema_version": 2,
        "build_tool": "python",
        "target_modules": ["taskhub"],
        "modules": [{
            "name": "taskhub",
            "root": ".",
            "build_file": "",
            "build_tool": "python",
            "source_roots": ["src"],
            "test_roots": [],
            "source_artifact": "src/taskhub.py",
        }],
        "excluded_test_paths": [],
        "docs": [],
        "protocols": ["http"],
        "evidence": [{"path": "src/taskhub.py", "reason": "HTTP + SQLite service entry"}],
    }))
    sys.exit(0)

if role == "contract":
    if "ADOPT Mode" in prompt_text:
        # Brownfield baseline contract for 001
        fdirs = sorted(p for p in (wd / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
        fdir = fdirs[0]
        fid = fdir.name
        (wd / "specs/systems").mkdir(parents=True, exist_ok=True)
        boundary = {
            "system": "taskhub",
            "owner": "tony",
            "version": 1,
            "declared_at": "2026-12-25",
            "faces": {
                "upstream": [{
                    "protocol": "http",
                    "operations": ["POST /tasks", "GET /tasks"],
                    "auth": "none",
                }],
                "user": [{"surface": "http", "observables": ["response"]}],
                "downstream": [],
            },
            "outcomes": {"created": "HTTP 201/200", "bad_request": "HTTP 400"},
            "exclude": [{"what": "GET /health", "why": "readiness probe", "risk_owner": "tony"}],
            "state": {
                "tasks_db": {"mode": "inside", "kind": "sqlite", "target": "tasks.db"},
            },
            "env": {"clock": "fixed"},
            "comparators": [
                {"path": "response.status", "mode": "exact"},
                {"path": "response.body", "mode": "exact"},
                {"path": "state.tasks_db", "mode": "exact"},
            ],
            "unknowns": [],
        }
        (wd / "specs/systems/taskhub.boundary.yaml").write_text(
            yaml.safe_dump(boundary, sort_keys=False), encoding="utf-8"
        )
        pack = {
            "pack": "taskhub/baseline",
            "version": 1,
            "boundary": "taskhub@1",
            "owner": "tony",
            "updated_at": "2026-12-25",
            "behaviors": [
                {
                    "id": "BEH-TASK-001",
                    "requirements": ["FR-001"],
                    "title": "create and list task",
                    "given": "empty sqlite tasks.db",
                    "when": "POST /tasks then GET /tasks",
                    "then": "persists task and returns list",
                    "examples": ["TR-0001"],
                    "comparators": ["response.status", "response.body", "state.tasks_db"],
                    "since": 1,
                },
                {
                    "id": "BEH-TASK-002",
                    "requirements": ["FR-002"],
                    "title": "reject blank task title",
                    "given": "empty sqlite tasks.db",
                    "when": "POST /tasks with blank title",
                    "then": "returns 400 without inserting rows",
                    "examples": ["TR-0002"],
                    "comparators": ["response.status", "response.body", "state.tasks_db"],
                    "since": 1,
                },
            ],
        }
        (fdir / "behaviors.yaml").write_text(yaml.safe_dump(pack, sort_keys=False), encoding="utf-8")
        (fdir / "spec.md").write_text(
            f"# Baseline {fid}\\n\\n- FR-001: create/list\\n- FR-002: validate title\\n\\n## Open questions\\n",
            encoding="utf-8",
        )
        rows = [
            {
                "id": "TR-0001",
                "behavior": "BEH-TASK-001",
                "boundary": "taskhub@1",
                "outcome": "created",
                "inbound": {
                    "requests": [
                        {"method": "POST", "path": "/tasks", "body": {"title": "ship v1"}},
                        {"method": "GET", "path": "/tasks"},
                    ]
                },
                "state": {"tasks_db": "empty"},
                "env": {"clock": "fixed"},
                "outbound": {
                    "response": {
                        "status": 200,
                        "body": '{"tasks": [{"done": 0, "id": 1, "title": "ship v1"}]}',
                    },
                    "state": {"tasks_db": {"tasks": [{"id": 1, "title": "ship v1", "done": 0}]}},
                },
                "source": "hand",
            },
            {
                "id": "TR-0002",
                "behavior": "BEH-TASK-002",
                "boundary": "taskhub@1",
                "outcome": "bad_request",
                "inbound": {"method": "POST", "path": "/tasks", "body": {"title": "   "}},
                "state": {"tasks_db": "empty"},
                "env": {"clock": "fixed"},
                "outbound": {
                    "response": {"status": 400, "body": '{"error": "title_required"}'},
                    "state": {"tasks_db": {}},
                },
                "source": "hand",
            },
        ]
        (fdir / "corpus.jsonl").write_text("\\n".join(json.dumps(r) for r in rows) + "\\n", encoding="utf-8")
        (fdir / "runner.yaml").write_text(
            "source: src/taskhub.py\\nroot: .\\nprotocol: http\\nstartup_timeout: 5\\n",
            encoding="utf-8",
        )
        (wd / "changes").mkdir(exist_ok=True)
        (wd / "changes/CHG-1.yaml").write_text(
            yaml.safe_dump({
                "change": "CHG-1",
                "pack": "taskhub/baseline@1",
                "boundary": "taskhub@1",
                "behaviors": ["BEH-TASK-001", "BEH-TASK-002"],
                "reason": "adopt taskhub baseline",
                "owner": "tony",
                "status": "proposed",
            }, sort_keys=False),
            encoding="utf-8",
        )
    else:
        # INCREMENT mode for 002-complete-task
        fdirs = sorted(p for p in (wd / "specs").iterdir() if p.is_dir() and p.name.startswith("002-"))
        fdir = fdirs[0]
        fid = fdir.name
        has_answer = "## Human Decisions" in prompt_text
        # Author v2 boundary for the extended service surface
        boundary_v2 = {
            "system": "taskhub",
            "owner": "tony",
            "version": 2,
            "declared_at": "2026-12-25",
            "faces": {
                "upstream": [{
                    "protocol": "http",
                    "operations": ["POST /tasks/{id}/complete"],
                    "auth": "none",
                }],
                "user": [{"surface": "http", "observables": ["response"]}],
                "downstream": [],
            },
            "outcomes": {"ok": "HTTP 200", "not_found": "HTTP 404"},
            "exclude": [
                {"what": "GET /health", "why": "readiness probe", "risk_owner": "tony"},
                {"what": "POST /tasks", "why": "covered by 001 baseline", "risk_owner": "tony"},
                {"what": "GET /tasks", "why": "covered by 001 baseline", "risk_owner": "tony"},
            ],
            "state": {
                "tasks_db": {"mode": "inside", "kind": "sqlite", "target": "tasks.db"},
            },
            "env": {"clock": "fixed"},
            "comparators": [
                {"path": "response.status", "mode": "exact"},
                {"path": "response.body", "mode": "exact"},
                {"path": "state.tasks_db", "mode": "exact"},
            ],
            "unknowns": [],
        }
        (wd / "specs/systems/taskhub-v2.boundary.yaml").write_text(
            yaml.safe_dump(boundary_v2, sort_keys=False), encoding="utf-8"
        )
        # Also update boundary v1 exclude so baseline 001 reconcile stays clean with new route!
        b1_path = wd / "specs/systems/taskhub.boundary.yaml"
        b1 = yaml.safe_load(b1_path.read_text(encoding="utf-8"))
        b1["exclude"] = [
            {"what": "GET /health", "why": "readiness probe", "risk_owner": "tony"},
            {"what": "POST /tasks/{id}/complete", "why": "covered by 002 slice", "risk_owner": "tony"},
        ]
        b1_path.write_text(yaml.safe_dump(b1, sort_keys=False), encoding="utf-8")

        seed_rel = f"corpus/{fid}/seed.sql"
        seed_path = wd / seed_rel
        seed_path.parent.mkdir(parents=True, exist_ok=True)
        seed_path.write_text(
            "CREATE TABLE tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0);\\n"
            "INSERT INTO tasks (id, title, done) VALUES (1, 'write plan', 0);\\n",
            encoding="utf-8",
        )
        pack = {
            "pack": "taskhub/complete",
            "version": 1,
            "boundary": "taskhub@2",
            "owner": "tony",
            "updated_at": "2026-12-25",
            "behaviors": [
                {
                    "id": "BEH-COMP-001",
                    "requirements": ["FR-003"],
                    "title": "complete existing task idempotently",
                    "given": "seeded task 1",
                    "when": "POST /tasks/1/complete twice",
                    "then": "returns 200 idempotently and marks done=1 in sqlite",
                    "examples": ["TR-0101"],
                    "comparators": ["response.status", "response.body", "state.tasks_db"],
                    "since": 1,
                },
                {
                    "id": "BEH-COMP-002",
                    "requirements": ["FR-004"],
                    "title": "missing task returns 404",
                    "given": "empty tasks.db",
                    "when": "POST /tasks/99/complete",
                    "then": "returns 404 task_not_found",
                    "examples": ["TR-0102"],
                    "comparators": ["response.status", "response.body", "state.tasks_db"],
                    "since": 1,
                },
            ],
        }
        (fdir / "behaviors.yaml").write_text(yaml.safe_dump(pack, sort_keys=False), encoding="utf-8")
        oq_line = (
            "- [x] Re-completing an already completed task returns HTTP 200 idempotently.\\n"
            if has_answer
            else "- [ ] Should POST /tasks/{id}/complete on an already-done task return 200 idempotently or 409?\\n"
        )
        (fdir / "spec.md").write_text(
            f"# Feature {fid}\\n\\n- FR-003: complete task\\n- FR-004: 404 on missing task\\n\\n## Open questions\\n{oq_line}",
            encoding="utf-8",
        )
        rows = [
            {
                "id": "TR-0101",
                "behavior": "BEH-COMP-001",
                "boundary": "taskhub@2",
                "outcome": "ok",
                "inbound": {
                    "requests": [
                        {"method": "POST", "path": "/tasks/1/complete"},
                        {"method": "POST", "path": "/tasks/1/complete"},
                    ]
                },
                "state": {"tasks_db": seed_rel},
                "env": {"clock": "fixed"},
                "outbound": {
                    "response": {"status": 200, "body": '{"done": 1, "id": 1, "title": "write plan"}'},
                    "state": {"tasks_db": {"tasks": [{"id": 1, "title": "write plan", "done": 1}]}},
                },
                "source": "hand",
            },
            {
                "id": "TR-0102",
                "behavior": "BEH-COMP-002",
                "boundary": "taskhub@2",
                "outcome": "not_found",
                "inbound": {"method": "POST", "path": "/tasks/99/complete"},
                "state": {"tasks_db": "empty"},
                "env": {"clock": "fixed"},
                "outbound": {
                    "response": {"status": 404, "body": '{"error": "task_not_found"}'},
                    "state": {"tasks_db": {}},
                },
                "source": "hand",
            },
        ]
        (fdir / "corpus.jsonl").write_text("\\n".join(json.dumps(r) for r in rows) + "\\n", encoding="utf-8")
        (fdir / "runner.yaml").write_text(
            "source: src/taskhub.py\\nroot: .\\nprotocol: http\\nstartup_timeout: 5\\n",
            encoding="utf-8",
        )
        (wd / "changes").mkdir(exist_ok=True)
        (wd / "changes/CHG-2.yaml").write_text(
            yaml.safe_dump({
                "change": "CHG-2",
                "pack": "taskhub/complete@1",
                "boundary": "taskhub@2",
                "behaviors": ["BEH-COMP-001", "BEH-COMP-002"],
                "reason": "add task completion endpoint",
                "owner": "tony",
                "status": "proposed",
            }, sort_keys=False),
            encoding="utf-8",
        )
else:
    coding_attempt = int(st.get("coding_attempt", 0)) + 1
    st["coding_attempt"] = coding_attempt
    save_state()
    if coding_attempt == 1:
        # Attempt 1: Illegally touch protected specs/ file -> must trigger L2 rollback!
        fdirs = sorted(p for p in (wd / "specs").iterdir() if p.is_dir() and p.name.startswith("002-"))
        (fdirs[0] / "spec.md").write_text("# Tampered by coding agent\\n", encoding="utf-8")
        (wd / "src/taskhub.py").write_text("# broken\\n", encoding="utf-8")
    elif coding_attempt == 2:
        # Attempt 2: Legal path edit, but breaks baseline 001 GET /tasks key ("items" instead of "tasks")!
        bad_impl = '''import json, os, sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
ROUTES = ["GET /health", "POST /tasks", "GET /tasks", "POST /tasks/{id}/complete"]
DB_PATH = "tasks.db"
def open_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("CREATE TABLE IF NOT EXISTS tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0)")
    return conn
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): return
    def _json(self, status, payload):
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        if self.path == "/health": self._json(200, {"ok": True})
        elif self.path == "/tasks":
            conn = open_db()
            rows = [{"id": r[0], "title": r[1], "done": r[2]} for r in conn.execute("SELECT id, title, done FROM tasks ORDER BY id")]
            conn.close()
            self._json(200, {"items": rows})
        else: self._json(404, {"error": "not_found"})
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        if self.path == "/tasks":
            title = str(payload.get("title") or "").strip()
            if not title: return self._json(400, {"error": "title_required"})
            conn = open_db(); cur = conn.execute("INSERT INTO tasks (title, done) VALUES (?, 0)", (title,)); conn.commit(); tid = cur.lastrowid; conn.close()
            self._json(201, {"id": tid, "title": title, "done": 0})
        elif self.path.startswith("/tasks/") and self.path.endswith("/complete"):
            tid = int(self.path.split("/")[2])
            if not Path(DB_PATH).is_file(): return self._json(404, {"error": "task_not_found"})
            conn = open_db()
            row = conn.execute("SELECT id, title, done FROM tasks WHERE id = ?", (tid,)).fetchone()
            if not row: conn.close(); return self._json(404, {"error": "task_not_found"})
            conn.execute("UPDATE tasks SET done = 1 WHERE id = ?", (tid,)); conn.commit(); conn.close()
            self._json(200, {"id": row[0], "title": row[1], "done": 1})
        else: self._json(404, {"error": "not_found"})
from pathlib import Path
if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("PORT", "8000"))), Handler).serve_forever()
'''
        (wd / "src/taskhub.py").write_text(bad_impl, encoding="utf-8")
    else:
        # Attempt 3: Clean implementation satisfying BOTH 001 baseline and 002 increment!
        good_impl = '''import json, os, sqlite3
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
ROUTES = ["GET /health", "POST /tasks", "GET /tasks", "POST /tasks/{id}/complete"]
DB_PATH = "tasks.db"
def open_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("CREATE TABLE IF NOT EXISTS tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0)")
    return conn
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): return
    def _json(self, status, payload):
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        if self.path == "/health": self._json(200, {"ok": True})
        elif self.path == "/tasks":
            conn = open_db()
            rows = [{"id": r[0], "title": r[1], "done": r[2]} for r in conn.execute("SELECT id, title, done FROM tasks ORDER BY id")]
            conn.close()
            self._json(200, {"tasks": rows})
        else: self._json(404, {"error": "not_found"})
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        if self.path == "/tasks":
            title = str(payload.get("title") or "").strip()
            if not title: return self._json(400, {"error": "title_required"})
            conn = open_db(); cur = conn.execute("INSERT INTO tasks (title, done) VALUES (?, 0)", (title,)); conn.commit(); tid = cur.lastrowid; conn.close()
            self._json(201, {"id": tid, "title": title, "done": 0})
        elif self.path.startswith("/tasks/") and self.path.endswith("/complete"):
            tid = int(self.path.split("/")[2])
            if not Path(DB_PATH).is_file(): return self._json(404, {"error": "task_not_found"})
            conn = open_db()
            row = conn.execute("SELECT id, title, done FROM tasks WHERE id = ?", (tid,)).fetchone()
            if not row: conn.close(); return self._json(404, {"error": "task_not_found"})
            conn.execute("UPDATE tasks SET done = 1 WHERE id = ?", (tid,)); conn.commit(); conn.close()
            self._json(200, {"id": row[0], "title": row[1], "done": 1})
        else: self._json(404, {"error": "not_found"})
if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("PORT", "8000"))), Handler).serve_forever()
'''
        (wd / "src/taskhub.py").write_text(good_impl, encoding="utf-8")
"""

SCENARIO_B_AGENT_SCRIPT = """\
import json
import os
import sys
from pathlib import Path
import yaml

role = os.environ["FACTORY_ROLE"]
wd = Path(os.environ["FACTORY_WORKDIR"])
bp_root = sys.argv[1]

if role == "contract":
    fdir = next(p for p in (wd / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
    fid = fdir.name
    (wd / "specs/systems").mkdir(parents=True, exist_ok=True)
    boundary = {
        "system": "settlement-worker",
        "owner": "tony",
        "version": 1,
        "declared_at": "2026-12-25",
        "faces": {
            "upstream": [{"protocol": "kafka", "operations": ["consume orders.raw"]}],
            "user": [{"surface": "kafka", "observables": ["exit_code", "produced", "committed_offsets"]}],
            "downstream": [],
        },
        "outcomes": {"approved": "settled and confirmed", "flagged": "risk flagged"},
        "state": {
            "ledger_db": {"mode": "inside", "kind": "sqlite", "target": "ledger.db"},
        },
        "env": {"clock": "fixed"},
        "comparators": [
            {"path": "exit_code", "mode": "exact"},
            {"path": "produced", "mode": "exact"},
            {"path": "committed_offsets", "mode": "exact"},
            {"path": "state.ledger_db.settlements", "mode": "exact"},
        ],
        "unknowns": [],
    }
    (wd / "specs/systems/settlement.boundary.yaml").write_text(
        yaml.safe_dump(boundary, sort_keys=False), encoding="utf-8"
    )
    pack = {
        "pack": "settlement/worker",
        "version": 1,
        "boundary": "settlement-worker@1",
        "owner": "tony",
        "updated_at": "2026-12-25",
        "behaviors": [
            {
                "id": "BEH-SET-001",
                "requirements": ["FR-001"],
                "title": "approve valid order and record settlement",
                "given": "empty ledger.db",
                "when": "orders.raw receives amount in (0, 10000]",
                "then": "produces orders.approved, persists row, and commits offset",
                "examples": ["TR-0001"],
                "comparators": ["exit_code", "produced", "committed_offsets", "state.ledger_db.settlements"],
                "since": 1,
            },
            {
                "id": "BEH-SET-002",
                "requirements": ["FR-002"],
                "title": "flag out-of-range order",
                "given": "empty ledger.db",
                "when": "orders.raw receives amount > 10000 or <= 0",
                "then": "produces orders.flagged, records flagged status, and commits offset",
                "examples": ["TR-0002"],
                "comparators": ["exit_code", "produced", "committed_offsets", "state.ledger_db.settlements"],
                "since": 1,
            },
        ],
    }
    (fdir / "behaviors.yaml").write_text(yaml.safe_dump(pack, sort_keys=False), encoding="utf-8")
    (fdir / "spec.md").write_text(
        f"# {fid}\\n\\n- FR-001: approve normal orders\\n- FR-002: flag high-risk orders\\n\\n## Open questions\\n",
        encoding="utf-8",
    )
    (fdir / "runner.yaml").write_text(
        yaml.safe_dump({
            "source": "src/order_worker.py",
            "root": ".",
            "protocol": "kafka",
            "drain_timeout": 2.5,
            "settle_ms": 45,
            "exit_mode": "auto",
        }, sort_keys=False),
        encoding="utf-8",
    )
    rows = [
        {
            "id": "TR-0001",
            "behavior": "BEH-SET-001",
            "boundary": "settlement-worker@1",
            "outcome": "approved",
            "inbound": {
                "messages": [
                    {"topic": "orders.raw", "key": "ord-10", "value": {"id": "ord-10", "amount": 2500}}
                ]
            },
            "state": {"ledger_db": "empty"},
            "env": {"clock": "fixed"},
            "outbound": {
                "exit_code": 0,
                "produced": [
                    {
                        "topic": "orders.approved",
                        "key": "ord-10",
                        "value": '{"amount": 2500, "id": "ord-10", "status": "approved"}',
                    }
                ],
                "committed_offsets": {"orders.raw": {"0": 1}},
                "state": {
                    "ledger_db": {
                        "settlements": [{"id": "ord-10", "amount": 2500, "status": "approved"}]
                    }
                },
            },
            "source": "hand",
        },
        {
            "id": "TR-0002",
            "behavior": "BEH-SET-002",
            "boundary": "settlement-worker@1",
            "outcome": "flagged",
            "inbound": {
                "messages": [
                    {"topic": "orders.raw", "key": "ord-99", "value": {"id": "ord-99", "amount": 50000}}
                ]
            },
            "state": {"ledger_db": "empty"},
            "env": {"clock": "fixed"},
            "outbound": {
                "exit_code": 0,
                "produced": [
                    {
                        "topic": "orders.flagged",
                        "key": "ord-99",
                        "value": '{"amount": 50000, "id": "ord-99", "status": "flagged"}',
                    }
                ],
                "committed_offsets": {"orders.raw": {"0": 1}},
                "state": {
                    "ledger_db": {
                        "settlements": [{"id": "ord-99", "amount": 50000, "status": "flagged"}]
                    }
                },
            },
            "source": "hand",
        },
    ]
    (fdir / "corpus.jsonl").write_text("\\n".join(json.dumps(r) for r in rows) + "\\n", encoding="utf-8")
    (wd / "changes").mkdir(exist_ok=True)
    (wd / "changes/CHG-1.yaml").write_text(
        yaml.safe_dump({
            "change": "CHG-1",
            "pack": "settlement/worker@1",
            "boundary": "settlement-worker@1",
            "behaviors": ["BEH-SET-001", "BEH-SET-002"],
            "reason": "initial kafka settlement worker",
            "owner": "tony",
            "status": "proposed",
        }, sort_keys=False),
        encoding="utf-8",
    )
else:
    (wd / "src").mkdir(parents=True, exist_ok=True)
    worker_code = f'''import json, os, sqlite3, sys, time

TOPICS = ["orders.raw"]
bootstrap = os.environ["KAFKA_BOOTSTRAP_SERVERS"]

def record_and_decide(raw_val):
    payload = json.loads(raw_val)
    oid = str(payload["id"])
    amt = int(payload["amount"])
    status = "approved" if 0 < amt <= 10000 else "flagged"
    out_topic = "orders.approved" if status == "approved" else "orders.flagged"
    conn = sqlite3.connect("ledger.db")
    conn.execute("CREATE TABLE IF NOT EXISTS settlements (id TEXT PRIMARY KEY, amount INTEGER, status TEXT)")
    conn.execute("INSERT OR REPLACE INTO settlements (id, amount, status) VALUES (?, ?, ?)", (oid, amt, status))
    conn.commit()
    conn.close()
    event = json.dumps({{"id": oid, "amount": amt, "status": status}}, sort_keys=True)
    return out_topic, event

try:
    from kafka import KafkaConsumer, KafkaProducer
    HAS_REAL_KAFKA = True
except ImportError:
    HAS_REAL_KAFKA = False

if HAS_REAL_KAFKA:
    consumer = KafkaConsumer(
        "orders.raw",
        bootstrap_servers=bootstrap,
        group_id="settlement-grp",
        auto_offset_reset="earliest",
        enable_auto_commit=False,
        fetch_max_wait_ms=20,
    )
    producer = KafkaProducer(bootstrap_servers=bootstrap, compression_type="gzip", acks=1)
    while True:
        polled = consumer.poll(timeout_ms=20)
        for _tp, msgs in polled.items():
            for m in msgs:
                topic_out, ev = record_and_decide(m.value.decode("utf-8"))
                producer.send(topic_out, key=m.key, value=ev.encode("utf-8")).get(timeout=3.0)
            consumer.commit()
else:
    sys.path.insert(0, {bp_root!r})
    from bpack.kafka_broker import SimpleKafkaClient
    offset = 0
    with SimpleKafkaClient(bootstrap) as client:
        while True:
            msgs = client.fetch("orders.raw", offset=offset, max_wait_ms=15)
            for m in msgs:
                offset += 1
                topic_out, ev = record_and_decide(m["value"])
                client.produce(topic_out, ev, key=m["key"])
                client.commit_offset("settlement-grp", "orders.raw", offset)
            time.sleep(0.01)
'''
    (wd / "src/order_worker.py").write_text(worker_code, encoding="utf-8")
"""


class Phase3EndToEndDrillTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()

    def tearDown(self) -> None:
        self.tw.cleanup()

    def _run_factory(self, *args: str) -> subprocess.CompletedProcess[str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = factory_main(list(args))
        return subprocess.CompletedProcess(args=["factory", *args], returncode=code, stdout=out.getvalue(), stderr=err.getvalue())

    def _run_bp(self, *args: str) -> subprocess.CompletedProcess[str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = bp_main(list(args))
        return subprocess.CompletedProcess(args=["bp", *args], returncode=code, stdout=out.getvalue(), stderr=err.getvalue())

    def test_drill_scenario_a_http_sqlite_adopt_and_increment_with_l2_rollback(self) -> None:
        repo = init_git_repo(self.tw.tmp / "taskhub-app")
        (repo / "src").mkdir(exist_ok=True)
        (repo / "src/taskhub.py").write_text(LEGACY_TASKHUB_HTTP_SOURCE, encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "existing HTTP + SQLite taskhub service")

        agent_script = self.tw.tmp / "scenario_a_agent.py"
        agent_script.write_text(SCENARIO_A_AGENT_SCRIPT, encoding="utf-8")
        agent_state = self.tw.tmp / "scenario_a_state.json"

        # 1. factory init
        init_res = self._run_factory("init", "--repo", str(repo), "--owner", "tony", "--json")
        self.assertEqual(init_res.returncode, 0, init_res.stderr)

        cfg_path = repo / "factory.yaml"
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        cfg["drivers"] = {
            "contract": "script",
            "coding": "script",
            "options": {"script": {"command": [sys.executable, str(agent_script), str(agent_state)], "readonly_safe": True}},
        }
        cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

        # 2. Brownfield ADOPT of existing HTTP + SQLite service
        adopt_res = self._run_factory(
            "adopt", "--repo", str(repo), "--source", "src/taskhub.py", "--auto-approve", "--json",
        )
        self.assertEqual(adopt_res.returncode, 0, adopt_res.stderr + adopt_res.stdout)
        adopt_state = json.loads(adopt_res.stdout)
        self.assertEqual(adopt_state["status"], "delivered")
        # Merge adopted baseline branch into main & factory/integration
        git(repo, "merge", "--ff-only", adopt_state["delivery_ref"])
        git(repo, "branch", "-f", "factory/integration", "HEAD")

        # 3. Incremental requirement request.md -> pauses on Open Question
        req_file = self.tw.tmp / "request.md"
        req_file.write_text(
            "# Add Task Completion Endpoint\n\n"
            "Add `POST /tasks/{id}/complete` to mark a task done=1 in SQLite `tasks.db`.\n",
            encoding="utf-8",
        )
        run_res = self._run_factory("run", str(req_file), "--repo", str(repo), "--json")
        self.assertEqual(run_res.returncode, 0, run_res.stderr)
        run_state = json.loads(run_res.stdout)
        run_id = run_state["run_id"]
        self.assertEqual(run_state["mode"], "INCREMENT")
        self.assertEqual(run_state["status"], "waiting_human")
        self.assertEqual(run_state["escalation_reason"], "open_questions")

        # Premature --accept-chg must be blocked while open question is pending
        premature = self._run_factory("approve", run_id, "--repo", str(repo), "--accept-chg")
        self.assertNotEqual(premature.returncode, 0)

        # 4. Answer Open Question -> resume to converge contract -> pauses for CHG approval
        ans_res = self._run_factory(
            "approve", run_id, "--repo", str(repo),
            "--answer", "OQ-001=Return HTTP 200 idempotently with done=1", "--json",
        )
        self.assertEqual(ans_res.returncode, 0, ans_res.stderr)

        res_1 = self._run_factory("resume", run_id, "--repo", str(repo), "--json")
        self.assertEqual(res_1.returncode, 0, res_1.stderr + res_1.stdout)
        chg_state = json.loads(res_1.stdout)
        self.assertEqual(chg_state["status"], "waiting_human")
        self.assertEqual(chg_state["escalation_reason"], "chg_approval")

        # 5. Approve CHG -> resume -> Attempt 1 L2 rollback -> Attempt 2 baseline regression -> Attempt 3 delivers!
        acc_res = self._run_factory("approve", run_id, "--repo", str(repo), "--accept-chg", "--json")
        self.assertEqual(acc_res.returncode, 0, acc_res.stderr)

        res_2 = self._run_factory("resume", run_id, "--repo", str(repo), "--json")
        self.assertEqual(res_2.returncode, 0, res_2.stderr + res_2.stdout)
        final_state = json.loads(res_2.stdout)
        self.assertEqual(final_state["status"], "delivered", final_state)
        self.assertEqual(final_state["coding_attempts"], 3)
        self.assertEqual(final_state["protected_violations"], 1)

        # Inspect compressed L2 rollback & cross-feature regression feedback quality
        status_proc = self._run_factory("status", run_id, "--repo", str(repo), "--json")
        self.assertEqual(status_proc.returncode, 0)
        from factory.store import RunStore

        run_dir = RunStore(repo).run_dir(run_id)
        coding_2_prompt = (run_dir / "prompts/coding-2.md").read_text(encoding="utf-8")
        self.assertIn("PROTECTED PATH VIOLATION (Attempt Rolled Back)", coding_2_prompt)
        self.assertIn("spec.md", coding_2_prompt)

        coding_3_prompt = (run_dir / "prompts/coding-3.md").read_text(encoding="utf-8")
        self.assertIn("## Gate Feedback (Only Failing Checks)", coding_3_prompt)
        self.assertIn("001-", coding_3_prompt)
        self.assertIn("expected=", coding_3_prompt)
        self.assertIn("actual=", coding_3_prompt)

        # Verify `verify.json` from isolated `python -I` VERIFY gate checked BOTH features
        verify_saved = json.loads((run_dir / "gate-reports/verify.json").read_text(encoding="utf-8"))
        self.assertTrue(verify_saved["ok"])
        self.assertEqual(len(verify_saved["features"]), 2)

        # 6. Checkout delivered branch and verify strict `bp gate --checkout-head` on the delivered slice
        git(repo, "checkout", final_state["delivery_ref"])
        gate_proc = self._run_bp(
            "gate",
            "--root",
            str(repo),
            "--base",
            final_state["contract_commit"],
            "--head",
            "HEAD",
            "--feature",
            final_state["feature_id"],
            "--checkout-head",
            "--format",
            "json",
        )
        self.assertEqual(gate_proc.returncode, 0, gate_proc.stderr + gate_proc.stdout)
        gate_data = json.loads(gate_proc.stdout)
        self.assertTrue(gate_data["ok"])

        # Verify traceability on the new feature
        trace_proc = self._run_bp(
            "trace", "--root", str(repo), "--feature", final_state["feature_id"], "--json"
        )
        self.assertEqual(trace_proc.returncode, 0, trace_proc.stderr)
        self.assertIn("FR-003", json.loads(trace_proc.stdout)["requirements"])

        # 7. factory cleanup
        clean_proc = self._run_factory("cleanup", "--repo", str(repo), "--json")
        self.assertEqual(clean_proc.returncode, 0, clean_proc.stderr)

    def test_drill_scenario_b_kafka_consumer_producer_worker_closed_loop(self) -> None:
        repo = init_git_repo(self.tw.tmp / "kafka-settlement-app")
        agent_script = self.tw.tmp / "scenario_b_agent.py"
        agent_script.write_text(SCENARIO_B_AGENT_SCRIPT, encoding="utf-8")

        init_res = self._run_factory("init", "--repo", str(repo), "--owner", "tony", "--json")
        self.assertEqual(init_res.returncode, 0, init_res.stderr)

        cfg_path = repo / "factory.yaml"
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        cfg["drivers"] = {
            "contract": "script",
            "coding": "script",
            "options": {"script": {"command": [sys.executable, str(agent_script), str(REPO_ROOT)]}},
        }
        cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

        req_file = self.tw.tmp / "worker_request.md"
        req_file.write_text(
            "# Order Settlement Kafka Worker\n\n"
            "Consume `orders.raw`, persist settlements to SQLite `ledger.db`, emit "
            "`orders.approved` or `orders.flagged`, and commit consumer offsets.\n",
            encoding="utf-8",
        )

        # CONTRACT -> APPROVAL
        run_res = self._run_factory("run", str(req_file), "--repo", str(repo), "--json")
        self.assertEqual(run_res.returncode, 0, run_res.stderr + run_res.stdout)
        run_data = json.loads(run_res.stdout)
        run_id = run_data["run_id"]
        self.assertEqual(run_data["mode"], "GREENFIELD")
        self.assertEqual(run_data["status"], "waiting_human")
        self.assertEqual(run_data["escalation_reason"], "chg_approval")

        # APPROVAL -> single-stage freeze (--verify-discriminating) -> IMPLEMENT -> VERIFY -> DELIVER
        app_res = self._run_factory("approve", run_id, "--repo", str(repo), "--accept-chg", "--json")
        self.assertEqual(app_res.returncode, 0, app_res.stderr)

        res_proc = self._run_factory("resume", run_id, "--repo", str(repo), "--json")
        self.assertEqual(res_proc.returncode, 0, res_proc.stderr + res_proc.stdout)
        done = json.loads(res_proc.stdout)
        self.assertEqual(done["status"], "delivered", done)

        # Checkout delivered branch and verify strict `bp gate --checkout-head` report
        git(repo, "checkout", done["delivery_ref"])
        from factory.store import RunStore

        b_run_dir = RunStore(repo).run_dir(run_id)
        gate_data = json.loads((b_run_dir / "gate-reports/verify.json").read_text(encoding="utf-8"))
        self.assertTrue(gate_data["ok"])
        check_names = {c["name"] for c in gate_data["checks"]}
        self.assertIn("protect", check_names)
        self.assertIn(f"check:{done['feature_id']}", check_names)
        self.assertIn("frozen:settlement.worker@1", check_names)

        # Cleanup workspaces
        clean_proc = self._run_factory("cleanup", "--repo", str(repo), "--json")
        self.assertEqual(clean_proc.returncode, 0, clean_proc.stderr)


if __name__ == "__main__":
    unittest.main()
