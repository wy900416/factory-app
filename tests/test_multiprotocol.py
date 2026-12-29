"""Tests for multi-protocol behavior capture, dispatch, reconciliation, and verification."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from bpack.contracts import build_discover_prompt
from bpack.corpus import Trace
from bpack.discriminating import verify_discriminating
from bpack.gate import run_gate
from bpack.http_runner import is_http_boundary
from bpack.kafka_runner import is_kafka_boundary
from bpack.reconcile import (
    collect_implementation_operations,
    declared_operations_by_protocol,
    reconcile,
)
from bpack.regen import build_regen_prompt
from bpack.runner import (
    RunnerError,
    infer_inbound_protocol,
    resolve_trace_protocol,
    run_traces,
    upstream_protocols,
)


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")


_MULTI_CLI_HTTP_APP = """\
import argparse
import http.server
import json
import os
import sys

ROUTES = {"GET /ping": "ping"}


def build_parser():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("hello")
    return parser


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/ping":
            body = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):
        pass


def main():
    if "PORT" in os.environ and not sys.argv[1:]:
        port = int(os.environ["PORT"])
        http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
        return
    parser = build_parser()
    args = parser.parse_args()
    if args.command == "hello":
        sys.stdout.write("hello\\n")
        return
    sys.exit(1)


if __name__ == "__main__":
    main()
"""


def _multi_boundary(*, protocols=("cli", "http")) -> dict:
    upstream = []
    if "cli" in protocols:
        upstream.append({"protocol": "cli", "operations": ["hello"]})
    if "http" in protocols:
        upstream.append({"protocol": "http", "operations": ["GET /ping"]})
    if "kafka" in protocols:
        upstream.append({"protocol": "kafka", "operations": ["orders.created"]})
    return {
        "system": "multi",
        "owner": "team",
        "version": 1,
        "declared_at": "2026-01-01",
        "faces": {
            "upstream": upstream,
            "user": [{"surface": "api", "observables": ["exit_code", "stdout", "response"]}],
            "downstream": [],
        },
        "outcomes": {"ok": "handled cleanly"},
        "state": {"files": {"mode": "read-only", "paths": "per trace"}},
        "env": {"clock": "fixed"},
        "comparators": [
            {"path": "exit_code", "mode": "exact"},
            {"path": "stdout", "mode": "exact"},
            {"path": "response.status", "mode": "exact"},
        ],
        "unknowns": [],
    }


class TestMultiProtocolHelpers(unittest.TestCase):
    def test_explicit_runner_protocol_overrides_multi_protocol_boundary(self) -> None:
        boundary = _multi_boundary(protocols=("cli", "http", "kafka"))

        # Without runner_config, boundary exposes all three protocols.
        self.assertTrue(is_http_boundary(boundary))
        self.assertTrue(is_kafka_boundary(boundary))
        self.assertEqual(upstream_protocols(boundary), ["cli", "http", "kafka"])

        # Explicit protocol in runner_config must strictly override boundary fallback.
        self.assertTrue(is_http_boundary(boundary, {"protocol": "http"}))
        self.assertFalse(is_kafka_boundary(boundary, {"protocol": "http"}))

        self.assertTrue(is_kafka_boundary(boundary, {"protocol": "kafka"}))
        self.assertFalse(is_http_boundary(boundary, {"protocol": "kafka"}))

        self.assertFalse(is_http_boundary(boundary, {"protocol": "cli"}))
        self.assertFalse(is_kafka_boundary(boundary, {"protocol": "cli"}))

    def test_infer_and_resolve_trace_protocol(self) -> None:
        boundary = _multi_boundary(protocols=("cli", "http", "kafka"))

        t_cli = Trace("TR-1", "B1", "multi@1", "ok", {"argv": ["hello"]}, {"paths": []}, {"clock": "fixed"}, {}, "hand")
        t_http = Trace("TR-2", "B2", "multi@1", "ok", {"method": "GET", "path": "/ping"}, {"paths": []}, {"clock": "fixed"}, {}, "hand")
        t_kafka = Trace("TR-3", "B3", "multi@1", "ok", {"topic": "orders.created", "value": {}}, {"paths": []}, {"clock": "fixed"}, {}, "hand")
        t_bad = Trace("TR-4", "B4", "multi@1", "ok", {"foo": "bar"}, {"paths": []}, {"clock": "fixed"}, {}, "hand")

        self.assertEqual(infer_inbound_protocol(t_cli.inbound), "cli")
        self.assertEqual(infer_inbound_protocol(t_http.inbound), "http")
        self.assertEqual(infer_inbound_protocol(t_kafka.inbound), "kafka")
        self.assertEqual(resolve_trace_protocol(t_cli, boundary), "cli")
        self.assertEqual(resolve_trace_protocol(t_http, boundary), "http")
        self.assertEqual(resolve_trace_protocol(t_kafka, boundary), "kafka")
        self.assertEqual(resolve_trace_protocol(t_http, boundary, {"protocol": "cli"}), "cli")

        with self.assertRaises(RunnerError):
            resolve_trace_protocol(t_bad, boundary)

        http_only = _multi_boundary(protocols=("cli", "http"))
        with self.assertRaises(RunnerError):
            resolve_trace_protocol(t_kafka, http_only)


class TestMultiProtocolExecutionAndReconcile(unittest.TestCase):
    def test_run_traces_dispatches_mixed_cli_and_http(self) -> None:
        boundary = _multi_boundary(protocols=("cli", "http"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "app.py"
            app.write_text(_MULTI_CLI_HTTP_APP, encoding="utf-8")

            traces = [
                Trace(
                    "TR-CLI", "BEH-CLI", "multi@1", "ok",
                    {"argv": ["hello"]}, {"paths": []}, {"clock": "fixed"},
                    {"exit_code": 0, "stdout": "hello\n", "stderr": ""}, "hand",
                ),
                Trace(
                    "TR-HTTP", "BEH-HTTP", "multi@1", "ok",
                    {"method": "GET", "path": "/ping"}, {"paths": []}, {"clock": "fixed"},
                    {"response": {"status": 200}}, "hand",
                ),
            ]
            actuals = run_traces(app, traces, root, boundary=boundary)
            self.assertEqual(actuals["TR-CLI"]["exit_code"], 0)
            self.assertEqual(actuals["TR-CLI"]["stdout"], "hello\n")
            self.assertEqual(actuals["TR-HTTP"]["response"]["status"], 200)

    def test_reconcile_scopes_operations_per_protocol(self) -> None:
        boundary = _multi_boundary(protocols=("cli", "http", "kafka"))
        pack = {
            "pack": "multi/all",
            "version": 1,
            "boundary": "multi@1",
            "owner": "team",
            "updated_at": "2026-01-01",
            "behaviors": [
                {"id": "BEH-1", "title": "cli", "given": "g", "when": "w", "then": "t", "examples": ["TR-1"], "comparators": ["exit_code"], "since": 1},
                {"id": "BEH-2", "title": "http", "given": "g", "when": "w", "then": "t", "examples": ["TR-2"], "comparators": ["response.status"], "since": 1},
                {"id": "BEH-3", "title": "kafka", "given": "g", "when": "w", "then": "t", "examples": ["TR-3"], "comparators": ["exit_code"], "since": 1},
            ],
        }
        traces = [
            Trace("TR-1", "BEH-1", "multi@1", "ok", {"argv": ["hello"]}, {"paths": []}, {"clock": "fixed"}, {}, "hand"),
            Trace("TR-2", "BEH-2", "multi@1", "ok", {"method": "GET", "path": "/ping"}, {"paths": []}, {"clock": "fixed"}, {}, "hand"),
            Trace("TR-3", "BEH-3", "multi@1", "ok", {"topic": "orders.created", "value": {}}, {"paths": []}, {"clock": "fixed"}, {}, "hand"),
        ]

        by_proto = declared_operations_by_protocol(boundary)
        self.assertEqual(by_proto, {"cli": {"hello"}, "http": {"GET /ping"}, "kafka": {"orders.created"}})

        # Full multi-protocol reconcile succeeds with combined surface operations.
        rec = reconcile(boundary, pack, traces, actual_commands={"hello", "GET /ping", "orders.created"})
        self.assertTrue(rec.ok(), rec.errors)

        # Scoping to a single protocol via runner_config only checks that protocol's surface.
        http_pack = dict(pack, behaviors=[pack["behaviors"][1]])
        http_rec = reconcile(
            boundary, http_pack, [traces[1]], actual_commands={"GET /ping"}, runner_config={"protocol": "http"}
        )
        self.assertTrue(http_rec.ok(), http_rec.errors)

    def test_collect_implementation_operations_merges_declared_and_scanned(self) -> None:
        boundary = _multi_boundary(protocols=("cli", "http", "kafka"))
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "app.py"
            app.write_text(_MULTI_CLI_HTTP_APP + '\nTOPICS = ["orders.created"]\n', encoding="utf-8")

            # Auto-scan all three protocols on Python source.
            scanned = collect_implementation_operations(app, boundary)
            self.assertEqual(scanned, {"hello", "GET /ping", "orders.created"})

            # Non-Python runner merges all three declared lists instead of picking only topics.
            jar = Path(tmp) / "app.jar"
            jar.write_bytes(b"")
            merged = collect_implementation_operations(
                jar,
                boundary,
                interpreter=["java", "-jar"],
                declared_cli_commands=["hello"],
                declared_routes=["get /ping"],
                declared_topics=["orders.created"],
            )
            self.assertEqual(merged, {"hello", "GET /ping", "orders.created"})

    def test_prompts_mention_all_protocols(self) -> None:
        boundary = _multi_boundary(protocols=("cli", "http", "kafka"))
        pack = {"pack": "multi/all", "version": 1, "behaviors": []}
        regen = build_regen_prompt(boundary, pack, "specs/001-multi/corpus.jsonl")
        self.assertIn("`cli`, `http`, `kafka`", regen)

        discover = build_discover_prompt("001-multi", "app.py")
        self.assertIn("Multi-protocol applications", discover)
        self.assertIn("`commands`, `routes`, `topics`", discover)

    def test_verify_discriminating_routes_per_protocol(self) -> None:
        boundary = {
            "system": "multi",
            "owner": "team",
            "version": 1,
            "declared_at": "2026-01-01",
            "faces": {
                "upstream": [
                    {"protocol": "cli", "operations": ["hello"]},
                    {"protocol": "http", "operations": ["GET /ping"]},
                ],
                "user": [{"surface": "api", "observables": ["exit_code", "response"]}],
                "downstream": [],
            },
            "outcomes": {"ok": "ok"},
            "state": {"files": {"mode": "read-only", "paths": "per trace"}},
            "env": {"clock": "fixed"},
            "comparators": [{"path": "status", "mode": "exact"}],
            "unknowns": [],
        }
        pack = {
            "pack": "multi/all",
            "version": 1,
            "boundary": "multi@1",
            "owner": "team",
            "updated_at": "2026-01-01",
            "behaviors": [
                {"id": "BEH-1", "title": "cli", "given": "g", "when": "w", "then": "t", "examples": ["TR-1"], "comparators": ["status"], "since": 1},
                {"id": "BEH-2", "title": "http", "given": "g", "when": "w", "then": "t", "examples": ["TR-2"], "comparators": ["status"], "since": 1},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            corpus = Path(tmp) / "corpus.jsonl"
            corpus.write_text(
                "\n".join([
                    json.dumps({
                        "id": "TR-1", "behavior": "BEH-1", "boundary": "multi@1", "outcome": "ok",
                        "inbound": {"argv": ["hello"]}, "state": {"paths": []},
                        "env": {"clock": "fixed"}, "outbound": {"status": "ok"}, "source": "hand",
                    }),
                    json.dumps({
                        "id": "TR-2", "behavior": "BEH-2", "boundary": "multi@1", "outcome": "ok",
                        "inbound": {"method": "GET", "path": "/ping"}, "state": {"paths": []},
                        "env": {"clock": "fixed"}, "outbound": {"status": "ok"}, "source": "hand",
                    }),
                ]) + "\n",
                encoding="utf-8",
            )
            errors = verify_discriminating(boundary, pack, corpus, root=tmp)
            # Both behaviors kill their respective protocol stubs because `status` is absent on stubs.
            self.assertEqual(errors, [])

    def test_gate_passes_on_multi_protocol_feature_slices(self) -> None:
        boundary = {
            "system": "svc",
            "owner": "team",
            "version": 1,
            "declared_at": "2026-01-01",
            "faces": {
                "upstream": [
                    {"protocol": "cli", "operations": ["hello"]},
                    {"protocol": "http", "operations": ["GET /ping"]},
                ],
                "user": [{"surface": "api", "observables": ["exit_code", "stdout", "response"]}],
                "downstream": [],
            },
            "outcomes": {"ok": "ok"},
            "state": {"files": {"mode": "read-only", "paths": "per trace"}},
            "env": {"clock": "fixed"},
            "comparators": [
                {"path": "exit_code", "mode": "exact"},
                {"path": "stdout", "mode": "exact"},
            ],
            "unknowns": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text(_MULTI_CLI_HTTP_APP, encoding="utf-8")
            (root / "specs/systems").mkdir(parents=True)
            (root / "specs/systems/svc.boundary.yaml").write_text(
                yaml.safe_dump(boundary), encoding="utf-8"
            )
            cli_dir = root / "specs/001-cli"
            cli_dir.mkdir(parents=True)
            (cli_dir / "behaviors.yaml").write_text(
                yaml.safe_dump({
                    "pack": "svc/cli",
                    "version": 1,
                    "boundary": "svc@1",
                    "owner": "team",
                    "updated_at": "2026-01-01",
                    "behaviors": [{
                        "id": "BEH-1", "title": "hello", "requirements": ["FR-001"],
                        "given": "cli", "when": "hello", "then": "prints hello",
                        "examples": ["TR-1"], "comparators": ["exit_code", "stdout"], "since": 1,
                    }],
                }),
                encoding="utf-8",
            )
            (cli_dir / "corpus.jsonl").write_text(
                json.dumps({
                    "id": "TR-1", "behavior": "BEH-1", "boundary": "svc@1", "outcome": "ok",
                    "inbound": {"argv": ["hello"]}, "state": {"paths": []},
                    "env": {"clock": "fixed"},
                    "outbound": {"exit_code": 0, "stdout": "hello\n", "stderr": ""},
                    "source": "hand",
                }) + "\n",
                encoding="utf-8",
            )
            (cli_dir / "runner.yaml").write_text(
                "source: app.py\nroot: .\nprotocol: cli\n", encoding="utf-8"
            )

            from bpack.frozen import generate
            generate(boundary, yaml.safe_load((cli_dir / "behaviors.yaml").read_text()), cli_dir / "corpus.jsonl", root / "tests/frozen/svc.cli@1", root=root)
            _git(root, "init")
            _git(root, "config", "user.email", "t@example.com")
            _git(root, "config", "user.name", "T")
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "init")

            rep = run_gate(root, features=("001-cli",))
            self.assertTrue(rep.ok, [(c.name, c.detail, c.errors) for c in rep.checks if not c.ok])


if __name__ == "__main__":
    unittest.main()
