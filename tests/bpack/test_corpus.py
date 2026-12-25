"""Migrated and self-contained corpus loader & trace selection tests (Batch 2A)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bpack.corpus import CorpusError, SelectionError, Trace, boundary_id, load_corpus, select_traces


def make_boundary(**over) -> dict:
    boundary = {
        "system": "demo",
        "owner": "demo-team",
        "version": 1,
        "declared_at": "2026-12-04",
        "faces": {
            "upstream": [{"protocol": "cli", "operations": ["run"], "auth": "none"}],
            "user": [{"surface": "terminal", "observables": ["stdout"]}],
            "downstream": [],
        },
        "outcomes": {"success": "exit 0"},
        "exclude": [],
        "state": {"tree": {"mode": "read-only", "paths": "per trace"}},
        "env": {"clock": "fixed"},
        "comparators": [{"path": "stdout", "mode": "exact"}],
        "unknowns": [],
    }
    boundary.update(over)
    return boundary


def make_pack(**over) -> dict:
    pack = {
        "pack": "demo/cli",
        "version": 1,
        "boundary": "demo@1",
        "owner": "demo-team",
        "updated_at": "2026-12-04",
        "behaviors": [
            {
                "id": "BEH-DEMO-001",
                "title": "run",
                "given": "a fixture",
                "when": "run",
                "then": "stdout is ok",
                "examples": ["TR-1"],
                "invariants": [],
                "comparators": ["stdout"],
                "since": 1,
            }
        ],
    }
    pack.update(over)
    return pack


def make_trace_dict(**over) -> dict:
    trace = {
        "id": "TR-1",
        "behavior": "BEH-DEMO-001",
        "boundary": "demo@1",
        "outcome": "success",
        "inbound": {"argv": ["run"]},
        "downstream": [],
        "state": {"paths": ["fixtures/a"]},
        "env": {"clock": "fixed"},
        "outbound": {"exit_code": 0, "stdout": "ok\n", "stderr": ""},
        "effects": [],
        "source": "hand",
        "sanitized": True,
        "captured_at": "2026-12-04T00:00:00Z",
    }
    trace.update(over)
    return trace


class CorpusLoaderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "fixtures" / "a").mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write(self, traces: list[dict]) -> Path:
        path = self.root / "corpus.jsonl"
        path.write_text("".join(json.dumps(t) + "\n" for t in traces), encoding="utf-8")
        return path

    def load(self, traces=None, boundary=None, pack=None, **kwargs) -> list[Trace]:
        path = self.write([make_trace_dict()] if traces is None else traces)
        return load_corpus(
            path,
            boundary=make_boundary() if boundary is None else boundary,
            pack=make_pack() if pack is None else pack,
            **kwargs,
        )

    def test_loads_a_valid_trace(self) -> None:
        traces = self.load(check_paths=True, root=self.root)
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0].id, "TR-1")
        self.assertEqual(traces[0].state_paths, ("fixtures/a",))
        self.assertEqual(boundary_id(make_boundary()), "demo@1")

    def test_zero_traces_fails_closed(self) -> None:
        path = self.root / "empty.jsonl"
        path.write_text("\n   \n", encoding="utf-8")
        with self.assertRaises(CorpusError) as ctx:
            load_corpus(path, boundary=make_boundary(), pack=make_pack(), subset=True)
        self.assertIn("0 traces", str(ctx.exception))

    def test_invalid_json_line_is_rejected(self) -> None:
        path = self.root / "bad.jsonl"
        path.write_text("{not-json\n", encoding="utf-8")
        with self.assertRaises(CorpusError) as ctx:
            load_corpus(path, boundary=make_boundary(), pack=make_pack(), subset=True)
        self.assertIn("invalid JSON", str(ctx.exception))

    def test_missing_state_is_rejected(self) -> None:
        trace = make_trace_dict()
        del trace["state"]
        with self.assertRaises(CorpusError) as ctx:
            self.load([trace])
        self.assertIn("state", str(ctx.exception))

    def test_missing_env_is_rejected(self) -> None:
        trace = make_trace_dict()
        del trace["env"]
        with self.assertRaises(CorpusError) as ctx:
            self.load([trace])
        self.assertIn("env", str(ctx.exception))

    def test_env_without_clock_is_rejected(self) -> None:
        with self.assertRaises(CorpusError) as ctx:
            self.load([make_trace_dict(env={"locale": "C"})])
        self.assertIn("clock", str(ctx.exception))

    def test_prod_trace_must_be_sanitized(self) -> None:
        with self.assertRaises(CorpusError) as ctx:
            self.load([make_trace_dict(source="prod", sanitized=False)])
        self.assertIn("sanitized", str(ctx.exception))

    def test_unknown_outcome_is_rejected(self) -> None:
        with self.assertRaises(CorpusError) as ctx:
            self.load([make_trace_dict(outcome="mystery")])
        self.assertIn("outcome", str(ctx.exception))

    def test_unknown_behavior_is_rejected(self) -> None:
        with self.assertRaises(CorpusError) as ctx:
            self.load([make_trace_dict(behavior="BEH-NOPE-001")])
        self.assertIn("not in the pack", str(ctx.exception))

    def test_duplicate_trace_id_is_rejected(self) -> None:
        with self.assertRaises(CorpusError) as ctx:
            self.load([make_trace_dict(), make_trace_dict()])
        self.assertIn("duplicate trace id", str(ctx.exception))

    def test_uncovered_outcome_is_rejected(self) -> None:
        boundary = make_boundary(outcomes={"success": "exit 0", "blocked": "exit 1"})
        with self.assertRaises(CorpusError) as ctx:
            self.load([make_trace_dict()], boundary=boundary)
        self.assertIn("'blocked'", str(ctx.exception))

    def test_boundary_mismatch_is_rejected(self) -> None:
        with self.assertRaises(CorpusError) as ctx:
            self.load([make_trace_dict(boundary="demo@2")])
        self.assertIn("does not match", str(ctx.exception))

    def test_non_empty_unknowns_block_the_load(self) -> None:
        boundary = make_boundary(unknowns=["who owns the cache?"])
        with self.assertRaises(CorpusError) as ctx:
            self.load(boundary=boundary)
        self.assertIn("unknowns", str(ctx.exception))

    def test_missing_or_cross_linked_example_is_rejected(self) -> None:
        pack = make_pack()
        pack["behaviors"][0]["examples"] = ["TR-9"]
        with self.assertRaises(CorpusError) as ctx:
            self.load(pack=pack)
        self.assertIn("TR-9", str(ctx.exception))

    def test_missing_read_only_path_is_rejected(self) -> None:
        self.load(check_paths=True, root=self.root)
        (self.root / "fixtures" / "a").rmdir()
        with self.assertRaises(CorpusError) as ctx:
            self.load(check_paths=True, root=self.root)
        self.assertIn("missing fixture", str(ctx.exception))

    def test_paths_need_a_read_only_store(self) -> None:
        boundary = make_boundary(state={"db": {"mode": "inside"}})
        with self.assertRaises(CorpusError) as ctx:
            self.load(boundary=boundary)
        self.assertIn("read-only", str(ctx.exception))

    def test_store_shaped_state_and_escape_rejection(self) -> None:
        boundary = make_boundary(state={"db": {"mode": "inside", "snapshot": "dump", "reset": "rm"}})
        (self.root / "snapshots").mkdir()
        (self.root / "snapshots" / "seed.sql").write_text("SELECT 1;\n", encoding="utf-8")
        trace = make_trace_dict(state={"db": "snapshots/seed.sql"})
        traces = self.load([trace], boundary=boundary, check_paths=True, root=self.root)
        self.assertEqual(traces[0].state_stores, {"db": "snapshots/seed.sql"})
        self.assertEqual(traces[0].state_paths, ())

        bad_trace = make_trace_dict(state={"db": "../escape.sql"})
        with self.assertRaises(CorpusError) as ctx:
            self.load([bad_trace], boundary=boundary, check_paths=True, root=self.root)
        self.assertIn("relative inside root", str(ctx.exception))

    def test_downstream_http_and_kafka_stub_validation(self) -> None:
        boundary = make_boundary(
            faces={
                "upstream": [{"protocol": "cli", "operations": ["run"], "auth": "none"}],
                "user": [{"surface": "terminal", "observables": ["stdout"]}],
                "downstream": [
                    {"name": "pay", "kind": "http", "base_url_env": "PAY_URL"},
                    {"name": "bus", "kind": "kafka", "bootstrap_env": "KAFKA_ADDR"},
                ],
            }
        )
        ok_trace = make_trace_dict(
            downstream=[
                {"service": "pay", "match": {"method": "POST", "path": "/charge"}, "respond": {"status": 200}},
                {"service": "bus", "topic": "events", "error_code": 0},
            ]
        )
        self.assertEqual(len(self.load([ok_trace], boundary=boundary)), 1)

        bad_http = make_trace_dict(
            downstream=[{"service": "pay", "match": {"path": "no-slash"}, "respond": {"status": 999}}]
        )
        with self.assertRaises(CorpusError):
            self.load([bad_http], boundary=boundary)


def _trace_obj(trace_id: str, behavior: str) -> Trace:
    return Trace(
        id=trace_id,
        behavior=behavior,
        boundary="demo@1",
        outcome="success",
        inbound={"argv": ["run", trace_id]},
        state={"paths": []},
        env={"clock": "fixed"},
        outbound={"exit_code": 0, "stdout": "", "stderr": ""},
        source="hand",
    )


class SelectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.traces = [
            _trace_obj("TR-1", "BEH-1"),
            _trace_obj("TR-2", "BEH-1"),
            _trace_obj("TR-3", "BEH-2"),
        ]

    def test_no_filter_returns_all_traces_in_order(self) -> None:
        selected = select_traces(self.traces)
        self.assertEqual([item.id for item in selected], ["TR-1", "TR-2", "TR-3"])

    def test_trace_and_behavior_filters_are_ored_then_anded(self) -> None:
        by_trace = select_traces(self.traces, trace_ids=["TR-3", "TR-1"])
        self.assertEqual([item.id for item in by_trace], ["TR-1", "TR-3"])

        by_behavior = select_traces(self.traces, behaviors=["BEH-1"])
        self.assertEqual([item.id for item in by_behavior], ["TR-1", "TR-2"])

        both = select_traces(
            self.traces,
            trace_ids=["TR-2", "TR-3"],
            behaviors=["BEH-1"],
        )
        self.assertEqual([item.id for item in both], ["TR-2"])

    def test_limit_takes_the_first_matches(self) -> None:
        selected = select_traces(self.traces, behaviors=["BEH-1", "BEH-2"], limit=2)
        self.assertEqual([item.id for item in selected], ["TR-1", "TR-2"])

    def test_unknown_ids_are_errors(self) -> None:
        with self.assertRaisesRegex(SelectionError, "unknown trace"):
            select_traces(self.traces, trace_ids=["TR-9"])
        with self.assertRaisesRegex(SelectionError, "unknown behavior"):
            select_traces(self.traces, behaviors=["BEH-9"])

    def test_limit_must_be_positive(self) -> None:
        for value in (0, -1, True):
            with self.subTest(value=value):
                with self.assertRaisesRegex(SelectionError, "positive integer"):
                    select_traces(self.traces, limit=value)  # type: ignore[arg-type]

    def test_empty_intersection_is_an_error(self) -> None:
        with self.assertRaisesRegex(SelectionError, "matched no traces"):
            select_traces(
                self.traces,
                trace_ids=["TR-1"],
                behaviors=["BEH-2"],
            )


if __name__ == "__main__":
    unittest.main()
