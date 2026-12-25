"""Migrated and self-contained CLI/HTTP/Kafka surface reconciliation tests (Batch 2B)."""

from __future__ import annotations

import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import yaml

from bpack.cli import main as bp_main
from bpack.corpus import Trace, load_corpus
from bpack.reconcile import (
    command_exclusions,
    declared_commands,
    reconcile,
    scan_cli_commands,
    scan_cli_commands_file,
    scan_http_routes,
    scan_kafka_topics,
)


def _sample_cli_source() -> str:
    return (
        "import argparse\n"
        "def build():\n"
        "    parser = argparse.ArgumentParser()\n"
        "    sub = parser.add_subparsers(dest='command')\n"
        "    for name in ('check', 'hash', 'ctx', 'render', 'index', 'digest'):\n"
        "        pass\n"
        "    sub.add_parser('check')\n"
        "    sub.add_parser('hash')\n"
        "    sub.add_parser('ctx')\n"
        "    sub.add_parser('render')\n"
        "    sub.add_parser('index')\n"
        "    sub.add_parser('digest')\n"
        "    return parser\n"
    )


def _sample_boundary() -> dict:
    return {
        "system": "specd",
        "owner": "team",
        "version": 1,
        "declared_at": "2026-12-04",
        "faces": {
            "upstream": [
                {
                    "protocol": "cli",
                    "operations": ["check", "hash", "ctx", "render", "index", "digest"],
                    "auth": "none",
                }
            ],
            "user": [{"surface": "terminal", "observables": ["exit_code", "stdout", "stderr"]}],
            "downstream": [],
        },
        "outcomes": {"success": "exit 0", "blocked": "exit 1"},
        "exclude": [],
        "state": {"repo-tree": {"mode": "read-only", "paths": "per trace"}},
        "env": {"clock": "fixed"},
        "comparators": [
            {"path": "exit_code", "mode": "exact"},
            {"path": "stdout", "mode": "exact"},
            {"path": "stderr", "mode": "exact"},
        ],
        "unknowns": [],
    }


def _sample_pack() -> dict:
    return {
        "pack": "specd/cli",
        "version": 1,
        "boundary": "specd@1",
        "owner": "team",
        "updated_at": "2026-12-04",
        "behaviors": [
            {
                "id": "BEH-SPECD-001",
                "title": "check ok",
                "given": "valid workspace",
                "when": "check",
                "then": "exit 0",
                "examples": ["TR-0001"],
                "comparators": ["exit_code", "stdout", "stderr"],
                "since": 1,
            },
            {
                "id": "BEH-SPECD-002",
                "title": "check blocked",
                "given": "broken workspace",
                "when": "check",
                "then": "exit 1",
                "examples": ["TR-0002"],
                "comparators": ["exit_code", "stdout", "stderr"],
                "since": 1,
            },
        ],
    }


def _sample_rows() -> list[dict]:
    return [
        {
            "id": "TR-0001",
            "behavior": "BEH-SPECD-001",
            "boundary": "specd@1",
            "outcome": "success",
            "inbound": {"argv": ["check"]},
            "state": {"paths": ["fixtures/ok"]},
            "env": {"clock": "fixed"},
            "outbound": {"exit_code": 0, "stdout": "ok\n", "stderr": ""},
            "source": "hand",
        },
        {
            "id": "TR-0002",
            "behavior": "BEH-SPECD-002",
            "boundary": "specd@1",
            "outcome": "blocked",
            "inbound": {"argv": ["hash"]},
            "state": {"paths": ["fixtures/ok"]},
            "env": {"clock": "fixed"},
            "outbound": {"exit_code": 1, "stdout": "", "stderr": "blocked\n"},
            "source": "hand",
        },
    ]


class ScanTest(unittest.TestCase):
    def test_scan_cli_commands_choices(self) -> None:
        source = 'ap.add_argument("cmd", choices=["check", "hash", "index"])\n'
        self.assertEqual(scan_cli_commands(source), {"check", "hash", "index"})

    def test_scan_argparse_subparsers_and_aliases(self) -> None:
        source = """
def build_parser():
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("list", help="list objects")
    subparsers.add_parser(name="show")
    subparsers.add_parser("get", aliases=("view", "read"))
    return parser
"""
        self.assertEqual(
            scan_cli_commands(source),
            {"list", "show", "get", "view", "read"},
        )

    def test_scan_ignores_add_parser_outside_subparsers(self) -> None:
        source = 'factory.add_parser("not-a-cli-command")\n'
        self.assertEqual(scan_cli_commands(source), set())

    def test_scan_ignores_option_value_choices(self) -> None:
        source = 'parser.add_argument("--command", choices=["not-a-command"])\n'
        self.assertEqual(scan_cli_commands(source), set())

    def test_scan_returns_empty_without_argparse_choices(self) -> None:
        self.assertEqual(scan_cli_commands("print('hello')\n"), set())

    def test_scan_rejects_invalid_python(self) -> None:
        with self.assertRaises(ValueError):
            scan_cli_commands("def broken(:\n")
        with self.assertRaises(ValueError):
            scan_http_routes("def broken(:\n")
        with self.assertRaises(ValueError):
            scan_kafka_topics("def broken(:\n")

    def test_scan_http_routes_dict_tuples_and_kafka_topics(self) -> None:
        http_src = 'ROUTES = {("GET", "/v1/ping"): "ping", "POST /v1/echo": "echo"}\n'
        self.assertEqual(scan_http_routes(http_src), {"GET /v1/ping", "POST /v1/echo"})
        kafka_src = 'TOPICS = ["orders.created"]\nconsumer.subscribe("orders.cancelled")\n'
        self.assertEqual(scan_kafka_topics(kafka_src), {"orders.created", "orders.cancelled"})

    def test_declared_commands_cli_http_kafka(self) -> None:
        self.assertEqual(
            declared_commands(_sample_boundary()),
            {"check", "hash", "ctx", "render", "index", "digest"},
        )
        http_b = {"faces": {"upstream": [{"protocol": "http", "operations": ["post /items"]}]}}
        self.assertEqual(declared_commands(http_b), {"POST /items"})
        kafka_b = {"faces": {"upstream": [{"protocol": "kafka", "operations": ["consume orders.in"]}]}}
        self.assertEqual(declared_commands(kafka_b), {"orders.in"})


class ReconcileTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "fixtures" / "ok").mkdir(parents=True)
        (self.root / "specs" / "systems").mkdir(parents=True)
        self.feature_dir = self.root / "specs" / "001-specd"
        self.feature_dir.mkdir(parents=True)

        self.boundary = _sample_boundary()
        self.pack = _sample_pack()
        self.source_path = self.root / "specd.py"
        self.source_path.write_text(_sample_cli_source(), encoding="utf-8")

        (self.root / "specs/systems/specd.boundary.yaml").write_text(
            yaml.safe_dump(self.boundary), encoding="utf-8"
        )
        (self.feature_dir / "behaviors.yaml").write_text(yaml.safe_dump(self.pack), encoding="utf-8")
        corpus_path = self.feature_dir / "corpus.jsonl"
        corpus_path.write_text("".join(json.dumps(r) + "\n" for r in _sample_rows()), encoding="utf-8")
        (self.feature_dir / "runner.yaml").write_text("source: specd.py\nroot: .\n", encoding="utf-8")

        self.traces = load_corpus(
            corpus_path, boundary=self.boundary, pack=self.pack, check_paths=True, root=self.root
        )
        self.actual = scan_cli_commands_file(self.source_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_clean_seam_reconciles(self) -> None:
        result = reconcile(self.boundary, self.pack, self.traces, actual_commands=self.actual)
        self.assertEqual(result.errors, [])
        self.assertEqual(result.warnings, [])
        self.assertTrue(result.ok())

    def test_subparser_source_reconciles_against_declared_commands(self) -> None:
        actual = scan_cli_commands(_sample_cli_source())
        result = reconcile(self.boundary, self.pack, self.traces, actual_commands=actual)
        self.assertFalse(any("declared command" in error for error in result.errors), result.errors)

    def test_missing_implementation_command(self) -> None:
        actual = self.actual - {"hash"}
        result = reconcile(self.boundary, self.pack, self.traces, actual_commands=actual)
        self.assertTrue(any("'hash'" in error for error in result.errors), result.errors)

    def test_extra_implementation_command(self) -> None:
        actual = self.actual | {"import"}
        result = reconcile(self.boundary, self.pack, self.traces, actual_commands=actual)
        self.assertTrue(any("'import'" in error for error in result.errors), result.errors)

    def test_excluded_implementation_command_is_a_warning(self) -> None:
        self.boundary["exclude"].append(
            {
                "what": "write commands",
                "why": "this adoption covers the read face only",
                "risk_owner": "platform-team",
            }
        )
        actual = self.actual | {"write"}
        result = reconcile(self.boundary, self.pack, self.traces, actual_commands=actual)
        self.assertFalse(any("'write'" in error for error in result.errors), result.errors)
        self.assertTrue(
            any("'write'" in warning and "platform-team" in warning for warning in result.warnings),
            result.warnings,
        )

    def test_excluded_command_pattern_is_honored(self) -> None:
        self.boundary["exclude"].append(
            {
                "what": "write*",
                "why": "mutating commands are outside this read-only adoption",
                "risk_owner": "platform-team",
            }
        )
        actual = self.actual | {"write-all"}
        result = reconcile(self.boundary, self.pack, self.traces, actual_commands=actual)
        self.assertFalse(any("'write-all'" in error for error in result.errors), result.errors)
        self.assertTrue(any("'write-all'" in warning for warning in result.warnings), result.warnings)

    def test_exclusion_does_not_hide_undeclared_unmatched_command(self) -> None:
        self.boundary["exclude"].append(
            {"what": "write", "why": "not adopted", "risk_owner": "platform-team"}
        )
        actual = self.actual | {"import"}
        result = reconcile(self.boundary, self.pack, self.traces, actual_commands=actual)
        self.assertTrue(any("'import'" in error for error in result.errors), result.errors)

    def test_declared_command_cannot_also_be_excluded(self) -> None:
        self.boundary["exclude"].append(
            {"what": "hash", "why": "contradictory declaration", "risk_owner": "platform-team"}
        )
        result = reconcile(self.boundary, self.pack, self.traces, actual_commands=self.actual)
        self.assertTrue(
            any("'hash' is also excluded" in error for error in result.errors),
            result.errors,
        )

    def test_command_exclusions_extracts_exact_and_pattern_entries(self) -> None:
        boundary = {
            "exclude": [
                {"what": "write commands", "why": "read-only adoption", "risk_owner": "team"},
                {"what": "`delete*`", "why": "not adopted", "risk_owner": "team"},
                {"what": "/admin/**", "why": "route", "risk_owner": "team"},
            ]
        }
        self.assertEqual(
            [entry["pattern"] for entry in command_exclusions(boundary)],
            ["write", "delete*", "/admin/**"],
        )

    def test_declared_outcome_without_trace(self) -> None:
        self.boundary["outcomes"]["timeout"] = "no response"
        result = reconcile(self.boundary, self.pack, self.traces, actual_commands=self.actual)
        self.assertTrue(any("'timeout'" in error for error in result.errors), result.errors)

    def test_behavior_without_trace(self) -> None:
        extra = copy.deepcopy(self.pack["behaviors"][0])
        extra["id"] = "BEH-SPECD-999"
        self.pack["behaviors"].append(extra)
        result = reconcile(self.boundary, self.pack, self.traces, actual_commands=self.actual)
        self.assertTrue(any("BEH-SPECD-999" in error for error in result.errors), result.errors)

    def test_undeclared_store(self) -> None:
        trace = Trace(
            id="TR-X",
            behavior="BEH-SPECD-001",
            boundary="specd@1",
            outcome="success",
            inbound={"argv": ["check", "."]},
            state={"db": "snap"},
            env={"clock": "real"},
            outbound={"exit_code": 0, "stdout": "", "stderr": ""},
            source="hand",
        )
        result = reconcile(self.boundary, self.pack, [trace], actual_commands=self.actual)
        self.assertTrue(any("store 'db'" in error for error in result.errors), result.errors)

    def test_paths_need_a_read_only_store(self) -> None:
        self.boundary["state"]["repo-tree"] = {
            "mode": "inside",
            "snapshot": "dump",
            "reset": "truncate",
        }
        result = reconcile(self.boundary, self.pack, self.traces, actual_commands=self.actual)
        self.assertTrue(any("read-only" in error for error in result.errors), result.errors)

    def test_unused_store_is_a_warning(self) -> None:
        self.boundary["state"]["cache"] = {
            "mode": "inside",
            "snapshot": "dump",
            "reset": "truncate",
        }
        result = reconcile(self.boundary, self.pack, self.traces, actual_commands=self.actual)
        self.assertEqual(result.errors, [])
        self.assertTrue(any("'cache'" in warning for warning in result.warnings), result.warnings)

    def test_bp_reconcile_cli_returns_zero(self) -> None:
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            code = bp_main(["reconcile", "--root", str(self.root), "--feature", "001-specd"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("0 error(s)", out.getvalue())


if __name__ == "__main__":
    unittest.main()
