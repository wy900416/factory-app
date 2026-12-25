"""Migrated and self-contained 4-class classification & known-deviation tests (Batch 2A)."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path

from bpack.classify import (
    AMBIGUITY,
    CLEAN,
    DECLARED_CHANGE,
    KNOWN_DEVIATION,
    REGRESSION,
    Change,
    ChangeError,
    ClassificationError,
    DeviationError,
    change_from_dict,
    classify,
    known_deviation_entries,
    load_change,
    load_deviations,
)
from bpack.compare import Difference
from bpack.corpus import Trace

COMPARATORS = [
    {"path": "exit_code", "mode": "exact"},
    {"path": "stdout", "mode": "exact"},
    {"path": "stderr", "mode": "exact"},
]


def make_trace(tid: str = "TR-1", behavior: str = "BEH-1", stdout: str = "ok\n") -> Trace:
    return Trace(
        id=tid,
        behavior=behavior,
        boundary="demo@1",
        outcome="success",
        inbound={"argv": ["run"]},
        state={"paths": []},
        env={"clock": "fixed"},
        outbound={"exit_code": 0, "stdout": stdout, "stderr": ""},
        source="hand",
    )


def make_change(**over) -> Change:
    values = dict(
        change="CHG-1",
        pack="demo/cli@1",
        boundary="demo@1",
        behaviors=frozenset({"BEH-1"}),
        status="accepted",
    )
    values.update(over)
    return Change(**values)


class ClassifyTest(unittest.TestCase):
    def test_clean(self) -> None:
        traces = [make_trace()]
        report = classify(traces, {t.id: t.outbound for t in traces}, COMPARATORS)
        self.assertEqual(report.results[0].klass, CLEAN)
        self.assertTrue(report.results[0].clean)
        self.assertFalse(report.has_regressions())
        self.assertEqual(report.exit_code, 0)

    def test_regression_outside_any_change(self) -> None:
        traces = [make_trace()]
        actual = {t.id: dict(t.outbound, stdout="changed\n") for t in traces}
        report = classify(traces, actual, COMPARATORS)
        self.assertEqual(report.results[0].klass, REGRESSION)
        self.assertEqual(report.results[0].action, "block")
        self.assertFalse(report.results[0].clean)
        self.assertTrue(report.has_regressions())
        self.assertEqual(report.exit_code, 1)

    def test_declared_change_accepted(self) -> None:
        traces = [make_trace()]
        actual = {t.id: dict(t.outbound, stdout="changed\n") for t in traces}
        report = classify(traces, actual, COMPARATORS, change=make_change())
        self.assertEqual(report.results[0].klass, DECLARED_CHANGE)
        self.assertEqual(report.results[0].action, "accept")
        self.assertFalse(report.has_regressions())
        self.assertEqual(report.change_status, "accepted")
        self.assertEqual(report.exit_code, 0)

    def test_declared_change_proposed_holds(self) -> None:
        traces = [make_trace()]
        actual = {t.id: dict(t.outbound, stdout="changed\n") for t in traces}
        report = classify(traces, actual, COMPARATORS, change=make_change(status="proposed"))
        self.assertEqual(report.results[0].klass, DECLARED_CHANGE)
        self.assertEqual(report.results[0].action, "hold")
        self.assertTrue(report.has_unapproved_changes)
        self.assertEqual(report.exit_code, 1)
        allowed = classify(
            traces,
            actual,
            COMPARATORS,
            change=make_change(status="proposed"),
            require_accepted=False,
        )
        self.assertEqual(allowed.exit_code, 0)

    def test_known_deviation(self) -> None:
        traces = [make_trace()]
        actual = {t.id: dict(t.outbound, stdout="changed\n") for t in traces}
        report = classify(
            traces,
            actual,
            COMPARATORS,
            known_deviations=[{"id": "KD-001", "behaviors": ["BEH-1"]}],
        )
        self.assertEqual(report.results[0].klass, KNOWN_DEVIATION)
        self.assertEqual(report.results[0].known_deviation, "KD-001")
        self.assertFalse(report.has_regressions())

    def test_known_deviation_match_narrows_the_excuse(self) -> None:
        traces = [make_trace()]
        actual = {t.id: dict(t.outbound, stdout="changed-42\n") for t in traces}
        for match_spec in (
            {"path": "stdout", "contains": "changed"},
            {"path": "stdout", "regex": r"changed-\d+"},
            {"path": "stdout", "equals": "changed-42\n"},
        ):
            matching = classify(
                traces,
                actual,
                COMPARATORS,
                known_deviations=[{"id": "KD-001", "behaviors": ["BEH-1"], "match": match_spec}],
            )
            self.assertEqual(matching.results[0].klass, KNOWN_DEVIATION)
        missing = classify(
            traces,
            actual,
            COMPARATORS,
            known_deviations=[
                {"id": "KD-001", "behaviors": ["BEH-1"], "match": {"path": "stdout", "contains": "unrelated"}}
            ],
        )
        self.assertEqual(missing.results[0].klass, REGRESSION)

    def test_known_deviation_traces_narrows_the_excuse(self) -> None:
        traces = [make_trace()]
        actual = {t.id: dict(t.outbound, stdout="changed\n") for t in traces}
        outside = classify(
            traces,
            actual,
            COMPARATORS,
            known_deviations=[{"id": "KD-001", "behaviors": ["BEH-1"], "traces": ["TR-OTHER"]}],
        )
        self.assertEqual(outside.results[0].klass, REGRESSION)
        inside = classify(
            traces,
            actual,
            COMPARATORS,
            known_deviations=[{"id": "KD-001", "behaviors": ["BEH-1"], "traces": ["TR-1"]}],
        )
        self.assertEqual(inside.results[0].klass, KNOWN_DEVIATION)

    def test_known_deviation_match_must_cover_every_difference(self) -> None:
        traces = [make_trace()]
        actual = {t.id: dict(t.outbound, stdout="changed\n", stderr="also changed\n") for t in traces}
        report = classify(
            traces,
            actual,
            COMPARATORS,
            known_deviations=[
                {"id": "KD-001", "behaviors": ["BEH-1"], "match": {"path": "stdout", "contains": "changed"}}
            ],
        )
        self.assertEqual(report.results[0].klass, REGRESSION)

    def test_ambiguity_wins(self) -> None:
        traces = [make_trace()]
        divergences = {"TR-1": [Difference("stdout", "exact", "a", "b", "runs differ")]}
        report = classify(
            traces,
            {t.id: t.outbound for t in traces},
            COMPARATORS,
            divergences=divergences,
        )
        self.assertEqual(report.results[0].klass, AMBIGUITY)
        self.assertEqual(report.results[0].action, "open behavior question")

    def test_empty_or_duplicate_traces_rejected(self) -> None:
        with self.assertRaises(ClassificationError):
            classify([], {}, COMPARATORS)
        dup = [make_trace("TR-1"), make_trace("TR-1")]
        with self.assertRaises(ClassificationError):
            classify(dup, {"TR-1": dup[0].outbound}, COMPARATORS)

    def test_missing_actual_is_rejected(self) -> None:
        traces = [make_trace()]
        with self.assertRaises(ClassificationError):
            classify(traces, {}, COMPARATORS)

    def test_extra_actual_is_rejected(self) -> None:
        traces = [make_trace()]
        actual = {t.id: t.outbound for t in traces}
        actual["TR-9"] = actual["TR-1"]
        with self.assertRaises(ClassificationError):
            classify(traces, actual, COMPARATORS)

    def test_change_behavior_not_in_corpus_is_rejected(self) -> None:
        traces = [make_trace()]
        change = make_change(behaviors=frozenset({"BEH-NOPE"}))
        with self.assertRaises(ClassificationError):
            classify(traces, {t.id: t.outbound for t in traces}, COMPARATORS, change=change)

    def test_boundary_mismatch_is_rejected(self) -> None:
        traces = [make_trace()]
        change = make_change(boundary="demo@2")
        with self.assertRaises(ClassificationError):
            classify(traces, {t.id: t.outbound for t in traces}, COMPARATORS, change=change)


class ReportRenderingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.traces = [make_trace()]
        self.actual = {t.id: dict(t.outbound, stdout="changed\n") for t in self.traces}
        self.report = classify(
            self.traces,
            self.actual,
            COMPARATORS,
            change=make_change(),
            total_traces=5,
        )

    def test_to_dict(self) -> None:
        data = self.report.to_dict()
        self.assertEqual(data["boundary"], "demo@1")
        self.assertEqual(data["pack"], "demo/cli@1")
        self.assertEqual(data["change"], "CHG-1")
        self.assertEqual(data["summary"][DECLARED_CHANGE], 1)
        self.assertEqual(data["selection"], {"selected": 1, "total": 5})
        self.assertEqual(data["results"][0]["trace"], "TR-1")
        self.assertEqual(data["results"][0]["differences"][0]["path"], "stdout")

    def test_to_markdown(self) -> None:
        text = self.report.to_markdown()
        self.assertIn("# Diff report", text)
        self.assertIn("1/5 (filtered)", text)
        self.assertIn("TR-1", text)
        self.assertIn("declared change", text)


class ChangeAndKnownDeviationLoadingTest(unittest.TestCase):
    def test_load_change_from_yaml_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "CHG-1.yaml"
            p.write_text(
                "change: CHG-1\n"
                "pack: specd/cli@1\n"
                "boundary: specd@1\n"
                "behaviors: [BEH-SPECD-011]\n"
                "status: proposed\n"
                "reason: refine output\n",
                encoding="utf-8",
            )
            change = load_change(p)
        self.assertEqual(change.change, "CHG-1")
        self.assertEqual(change.behaviors, frozenset({"BEH-SPECD-011"}))
        self.assertEqual(change.status, "proposed")
        self.assertFalse(change.approved)

    def test_missing_field_or_duplicate_behavior_is_rejected(self) -> None:
        with self.assertRaises(ChangeError):
            change_from_dict({"change": "CHG-1", "pack": "p", "boundary": "b", "behaviors": ["x"]})
        with self.assertRaises(ChangeError):
            change_from_dict(
                {"change": "CHG-1", "pack": "p", "boundary": "b", "behaviors": ["x", "x"], "status": "accepted"}
            )

    def test_bad_status_is_rejected(self) -> None:
        with self.assertRaises(ChangeError):
            change_from_dict(
                {"change": "CHG-1", "pack": "p", "boundary": "b", "behaviors": ["x"], "status": "merged"}
            )

    def test_traces_and_match_are_parsed_in_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.yaml"
            path.write_text(
                "- id: KD-9\n"
                "  system: demo@1\n"
                "  behaviors: [BEH-1]\n"
                "  traces: [TR-1]\n"
                "  match: {path: stderr, regex: 'Traceback.*'}\n"
                "  symptom: s\n"
                "  repro: r\n"
                "  why_excluded: w\n"
                "  risk: r\n"
                "  owner: o\n"
                "  review_by: 2027-01-01\n",
                encoding="utf-8",
            )
            deviation = load_deviations(path)[0]
        self.assertEqual(deviation.traces, ("TR-1",))
        self.assertEqual(deviation.match, {"path": "stderr", "regex": "Traceback.*"})
        self.assertFalse(deviation.due(date(2026, 12, 31)))
        self.assertTrue(deviation.due(date(2027, 1, 1)))

    def test_bad_match_and_empty_traces_are_rejected(self) -> None:
        base = (
            "- id: KD-9\n  system: s@1\n  behaviors: [BEH-1]\n  symptom: s\n"
            "  repro: r\n  why_excluded: w\n  risk: r\n  owner: o\n"
            "  review_by: 2027-01-01\n"
        )
        cases = {
            "no operator": base + "  match: {path: stderr}\n",
            "no path": base + "  match: {contains: x}\n",
            "bad regex": base + "  match: {path: stderr, regex: '['}\n",
            "unknown key": base + "  match: {path: stderr, contains: x, extra: y}\n",
            "empty traces": base + "  traces: []\n",
        }
        for name, text in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "ledger.yaml"
                path.write_text(text, encoding="utf-8")
                with self.assertRaises(DeviationError):
                    load_deviations(path)

    def test_closed_entries_are_not_due_and_ignored(self) -> None:
        traces = [make_trace()]
        boundary = {"system": "demo", "comparators": COMPARATORS}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.yaml"
            path.write_text(
                "- id: KD-9\n"
                "  system: demo@1\n"
                "  behaviors: [BEH-1]\n"
                "  symptom: s\n"
                "  repro: r\n"
                "  why_excluded: w\n"
                "  risk: r\n"
                "  owner: o\n"
                "  review_by: 2020-01-01\n"
                "  status: closed\n",
                encoding="utf-8",
            )
            deviations = load_deviations(path)
            self.assertFalse(deviations[0].due(date(2027, 1, 1)))
            entries = known_deviation_entries(
                path,
                all_traces=traces,
                boundary=boundary,
                behavior_ids={"BEH-1"},
                today=date(2027, 1, 1),
            )
            self.assertEqual(entries, [])

    def test_due_open_deviation_raises_and_unknown_refs_raise(self) -> None:
        traces = [make_trace()]
        boundary = {"system": "demo", "comparators": COMPARATORS}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.yaml"
            path.write_text(
                "- id: KD-1\n"
                "  system: demo@1\n"
                "  behaviors: [BEH-1]\n"
                "  traces: [TR-1]\n"
                "  match: {path: stderr, contains: err}\n"
                "  symptom: s\n"
                "  repro: r\n"
                "  why_excluded: w\n"
                "  risk: r\n"
                "  owner: o\n"
                "  review_by: 2027-02-01\n",
                encoding="utf-8",
            )
            valid = known_deviation_entries(
                path,
                all_traces=traces,
                boundary=boundary,
                behavior_ids={"BEH-1"},
                today=date(2027, 1, 15),
            )
            self.assertEqual(len(valid), 1)
            with self.assertRaises(DeviationError):
                known_deviation_entries(
                    path,
                    all_traces=traces,
                    boundary=boundary,
                    behavior_ids={"BEH-1"},
                    today=date(2027, 2, 1),
                )
            with self.assertRaises(ClassificationError):
                known_deviation_entries(
                    path,
                    all_traces=traces,
                    boundary=boundary,
                    behavior_ids={"BEH-OTHER"},
                    today=date(2027, 1, 15),
                )

    def test_missing_field_or_bad_date_in_ledger_rejected(self) -> None:
        for text in (
            "- id: KD-9\n  system: s@1\n",
            "- id: KD-9\n  system: s@1\n  behaviors: [BEH-1]\n  symptom: s\n  repro: r\n"
            "  why_excluded: w\n  risk: r\n  owner: o\n  review_by: soon\n",
        ):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "ledger.yaml"
                path.write_text(text, encoding="utf-8")
                with self.assertRaises(DeviationError):
                    load_deviations(path)


if __name__ == "__main__":
    unittest.main()
