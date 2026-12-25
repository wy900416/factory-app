"""Migrated and self-contained comparator registry unit tests (Batch 2A)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bpack.compare import ComparatorError, compare, resolve, validate_comparator
from bpack.corpus import load_corpus


def comparator(path: str, mode: str, **extra) -> dict:
    spec = {"path": path, "mode": mode}
    spec.update(extra)
    return spec


class ExactTest(unittest.TestCase):
    def test_equal_values_pass(self) -> None:
        self.assertEqual(compare({"a": 1}, {"a": 1}, [comparator("a", "exact")]), [])

    def test_different_values_fail(self) -> None:
        diffs = compare({"a": 1}, {"a": 2}, [comparator("a", "exact")])
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0].path, "a")
        self.assertEqual(diffs[0].mode, "exact")
        self.assertIn("exact", str(diffs[0]))

    def test_nested_and_list_index_path(self) -> None:
        expected = {"response": {"status": 200, "items": [{"code": "A"}]}}
        actual = {"response": {"status": 201, "items": [{"code": "A"}]}}
        diffs = compare(expected, actual, [comparator("response.status", "exact")])
        self.assertEqual(len(diffs), 1)
        self.assertEqual(
            compare(expected, actual, [comparator("response.items.0.code", "exact")]),
            [],
        )

    def test_dotted_literal_key_resolution(self) -> None:
        obs = {"headers": {"x.trace.id": "abc"}}
        self.assertEqual(resolve(obs, "headers.x.trace.id"), "abc")


class NormalizedTest(unittest.TestCase):
    def test_mask_timestamp(self) -> None:
        spec = comparator("at", "normalized", rule="mask-timestamp")
        self.assertEqual(
            compare({"at": "2026-01-01T00:00:00Z"}, {"at": "2026-06-01T12:00:00+08:00"}, [spec]),
            [],
        )
        diffs = compare({"at": "2026-01-01T00:00:00Z"}, {"at": "not-a-time"}, [spec])
        self.assertEqual(len(diffs), 1)

    def test_mask_timestamp_rejects_non_string(self) -> None:
        spec = comparator("at", "normalized", rule="mask-timestamp")
        with self.assertRaises(ComparatorError):
            compare({"at": 123}, {"at": "2026-01-01T00:00:00Z"}, [spec])

    def test_mask_json_field_only_touches_the_value(self) -> None:
        spec = comparator(
            "stdout",
            "normalized",
            rule="mask-json-field",
            field="generated_at",
            clock=True,
            reason="clock",
            owner="t",
        )
        expected = {"stdout": '{"generated_at": "2026-01-01T00:00:00Z", "spec_count": 1}\n'}
        actual = {"stdout": '{"generated_at": "2026-12-04T00:11:21+00:00", "spec_count": 1}\n'}
        self.assertEqual(compare(expected, actual, [spec]), [])

    def test_mask_json_field_still_catches_other_bytes(self) -> None:
        spec = comparator(
            "stdout",
            "normalized",
            rule="mask-json-field",
            field="generated_at",
            clock=True,
            reason="clock",
            owner="t",
        )
        expected = {"stdout": '{"generated_at": "2026-01-01T00:00:00Z", "spec_count": 1}\n'}
        actual = {"stdout": '{"generated_at": "2026-01-01T00:00:00Z", "spec_count": 2}\n'}
        diffs = compare(expected, actual, [spec])
        self.assertEqual(len(diffs), 1)

    def test_mask_json_field_key_rename_fails(self) -> None:
        spec = comparator(
            "stdout",
            "normalized",
            rule="mask-json-field",
            field="generated_at",
            clock=True,
            reason="clock",
            owner="t",
        )
        expected = {"stdout": '{"generated_at": "2026-01-01T00:00:00Z"}\n'}
        actual = {"stdout": '{"created_at": "2026-01-01T00:00:00Z"}\n'}
        self.assertEqual(len(compare(expected, actual, [spec])), 1)

    def test_mask_json_field_only_first_line(self) -> None:
        spec = comparator(
            "stdout",
            "normalized",
            rule="mask-json-field",
            field="generated_at",
            clock=True,
            reason="clock",
            owner="t",
        )
        expected = {
            "stdout": '{"generated_at": "2026-01-01T00:00:00Z"}\n{"generated_at": "2026-01-01T00:00:00Z"}\n'
        }
        actual = {
            "stdout": '{"generated_at": "2026-01-01T00:00:00Z"}\n{"generated_at": "2027-01-01T00:00:00Z"}\n'
        }
        self.assertEqual(len(compare(expected, actual, [spec])), 1)

    def test_mask_json_field_requires_field_and_string(self) -> None:
        bad_spec = comparator("stdout", "normalized", rule="mask-json-field")
        with self.assertRaises(ComparatorError):
            compare({"stdout": "{}"}, {"stdout": "{}"}, [bad_spec])
        good_spec = comparator("stdout", "normalized", rule="mask-json-field", field="ts")
        with self.assertRaises(ComparatorError):
            compare({"stdout": 42}, {"stdout": "{}"}, [good_spec])


class InvariantTest(unittest.TestCase):
    def test_unique(self) -> None:
        spec = comparator("effects", "invariant", rule="unique")
        self.assertEqual(compare({"effects": []}, {"effects": [{"id": "a"}, {"id": "b"}]}, [spec]), [])
        diffs = compare({"effects": []}, {"effects": [{"id": "a"}, {"id": "a"}]}, [spec])
        self.assertEqual(len(diffs), 1)
        self.assertEqual(len(compare({"effects": []}, {"effects": "not-list"}, [spec])), 1)

    def test_sorted(self) -> None:
        spec = comparator("ids", "invariant", rule="sorted")
        self.assertEqual(compare({"ids": []}, {"ids": ["a", "b"]}, [spec]), [])
        self.assertEqual(len(compare({"ids": []}, {"ids": ["b", "a"]}, [spec])), 1)
        self.assertEqual(len(compare({"ids": []}, {"ids": [1, "a"]}, [spec])), 1)

    def test_non_empty(self) -> None:
        spec = comparator("ids", "invariant", rule="non-empty")
        self.assertEqual(compare({"ids": []}, {"ids": ["a"]}, [spec]), [])
        self.assertEqual(len(compare({"ids": []}, {"ids": []}, [spec])), 1)


class MembershipTest(unittest.TestCase):
    def test_uuid(self) -> None:
        spec = comparator("id", "membership", rule="uuid")
        self.assertEqual(
            compare({"id": "<uuid>"}, {"id": "3f2504e0-4f89-11d3-9a0c-0305e82c3301"}, [spec]),
            [],
        )
        self.assertEqual(len(compare({"id": "<uuid>"}, {"id": "x"}, [spec])), 1)

    def test_base62_6(self) -> None:
        spec = comparator("code", "membership", rule="base62-6")
        self.assertEqual(compare({"code": "000000"}, {"code": "Ab9Xz1"}, [spec]), [])
        self.assertEqual(len(compare({"code": "000000"}, {"code": "short"}, [spec])), 1)

    def test_one_of(self) -> None:
        spec = comparator("status", "membership", rule="one-of", values=["ok", "pending"])
        self.assertEqual(compare({"status": "x"}, {"status": "ok"}, [spec]), [])
        self.assertEqual(len(compare({"status": "x"}, {"status": "bad"}, [spec])), 1)
        empty_spec = comparator("status", "membership", rule="one-of", values=[])
        self.assertEqual(len(compare({"status": "x"}, {"status": "ok"}, [empty_spec])), 1)


class DistributionalTest(unittest.TestCase):
    def test_numeric_gates(self) -> None:
        self.assertEqual(compare({"v": 0}, {"v": 120}, [comparator("v", "distributional", rule="lt:200")]), [])
        self.assertEqual(len(compare({"v": 0}, {"v": 250}, [comparator("v", "distributional", rule="lt:200")])), 1)
        self.assertEqual(compare({"v": 0}, {"v": 200}, [comparator("v", "distributional", rule="le:200")]), [])
        self.assertEqual(compare({"v": 0}, {"v": 10.5}, [comparator("v", "distributional", rule="gt:10")]), [])
        self.assertEqual(compare({"v": 0}, {"v": -5}, [comparator("v", "distributional", rule="ge:-5")]), [])

    def test_non_numeric_fails(self) -> None:
        spec = comparator("latency", "distributional", rule="lt:200")
        self.assertEqual(len(compare({"latency": 0}, {"latency": "fast"}, [spec])), 1)


class SequenceTest(unittest.TestCase):
    def test_ordered(self) -> None:
        spec = comparator("events", "sequence", rule="ordered")
        self.assertEqual(compare({"events": ["a", "b"]}, {"events": ["a", "b"]}, [spec]), [])
        self.assertEqual(len(compare({"events": ["a", "b"]}, {"events": ["b", "a"]}, [spec])), 1)

    def test_multiset(self) -> None:
        spec = comparator("events", "sequence", rule="multiset")
        self.assertEqual(compare({"events": ["a", "b"]}, {"events": ["b", "a"]}, [spec]), [])
        self.assertEqual(len(compare({"events": ["a", "a"]}, {"events": ["a", "b"]}, [spec])), 1)


class ValidationTest(unittest.TestCase):
    def test_missing_path_raises(self) -> None:
        with self.assertRaises(ComparatorError):
            compare({"a": 1}, {"b": 1}, [comparator("a", "exact")])
        with self.assertRaises(ComparatorError):
            resolve({"a": 1}, "a.b")
        with self.assertRaises(ComparatorError):
            resolve("not-a-dict", "a")  # type: ignore[arg-type]

    def test_non_dict_or_empty_path_rejected(self) -> None:
        with self.assertRaises(ComparatorError):
            validate_comparator("bad")  # type: ignore[arg-type]
        with self.assertRaises(ComparatorError):
            validate_comparator({"path": "", "mode": "exact"})

    def test_unknown_mode(self) -> None:
        with self.assertRaises(ComparatorError):
            validate_comparator(comparator("a", "fuzzy"))

    def test_exact_must_not_have_a_rule(self) -> None:
        with self.assertRaises(ComparatorError):
            validate_comparator(comparator("a", "exact", rule="x"))

    def test_normalized_needs_a_known_rule(self) -> None:
        with self.assertRaises(ComparatorError):
            validate_comparator(comparator("a", "normalized"))
        with self.assertRaises(ComparatorError):
            validate_comparator(comparator("a", "normalized", rule="nope"))

    def test_invariant_and_membership_need_known_rule(self) -> None:
        with self.assertRaises(ComparatorError):
            validate_comparator(comparator("a", "invariant", rule="unknown"))
        with self.assertRaises(ComparatorError):
            validate_comparator(comparator("a", "membership", rule="unknown"))

    def test_clock_needs_reason_and_owner(self) -> None:
        with self.assertRaises(ComparatorError):
            validate_comparator(comparator("a", "normalized", rule="mask-timestamp", clock=True))
        validate_comparator(
            comparator("a", "normalized", rule="mask-timestamp", clock=True, reason="r", owner="o")
        )

    def test_distributional_needs_a_numeric_gate(self) -> None:
        with self.assertRaises(ComparatorError):
            validate_comparator(comparator("a", "distributional", rule="p99<200"))

    def test_sequence_needs_a_known_rule(self) -> None:
        with self.assertRaises(ComparatorError):
            validate_comparator(comparator("a", "sequence", rule="idempotent"))


class SelfContainedBoundaryCorpusCompareTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "fixtures" / "sample").mkdir(parents=True)
        self.boundary = {
            "system": "specd",
            "owner": "team",
            "version": 1,
            "declared_at": "2026-12-04",
            "faces": {
                "upstream": [{"protocol": "cli", "operations": ["index", "check"], "auth": "none"}],
                "user": [{"surface": "terminal", "observables": ["exit_code", "stdout", "stderr"]}],
                "downstream": [],
            },
            "outcomes": {"success": "exit 0", "blocked": "exit 1"},
            "exclude": [],
            "state": {"repo-tree": {"mode": "read-only", "paths": "per trace"}},
            "env": {"clock": "fixed"},
            "comparators": [
                {"path": "exit_code", "mode": "exact"},
                {
                    "path": "stdout",
                    "mode": "normalized",
                    "rule": "mask-json-field",
                    "field": "generated_at",
                    "clock": True,
                    "reason": "index emits wall-clock timestamp",
                    "owner": "team",
                },
                {"path": "stderr", "mode": "exact"},
            ],
            "unknowns": [],
        }
        self.pack = {
            "pack": "specd/cli",
            "version": 1,
            "boundary": "specd@1",
            "owner": "team",
            "updated_at": "2026-12-04",
            "behaviors": [
                {
                    "id": "BEH-SPECD-001",
                    "title": "index json",
                    "given": "fixture",
                    "when": "index",
                    "then": "prints json",
                    "examples": ["TR-0017"],
                    "comparators": ["exit_code", "stdout", "stderr"],
                    "since": 1,
                },
                {
                    "id": "BEH-SPECD-002",
                    "title": "check blocked",
                    "given": "fixture",
                    "when": "check",
                    "then": "exits 1",
                    "examples": ["TR-0018"],
                    "comparators": ["exit_code", "stdout", "stderr"],
                    "since": 1,
                },
            ],
        }
        rows = [
            {
                "id": "TR-0017",
                "behavior": "BEH-SPECD-001",
                "boundary": "specd@1",
                "outcome": "success",
                "inbound": {"argv": ["index"]},
                "state": {"paths": ["fixtures/sample"]},
                "env": {"clock": "fixed"},
                "outbound": {
                    "exit_code": 0,
                    "stdout": '{"generated_at": "2026-12-04T00:11:21+00:00", "spec_count": 1}\n',
                    "stderr": "",
                },
                "source": "hand",
            },
            {
                "id": "TR-0018",
                "behavior": "BEH-SPECD-002",
                "boundary": "specd@1",
                "outcome": "blocked",
                "inbound": {"argv": ["check"]},
                "state": {"paths": ["fixtures/sample"]},
                "env": {"clock": "fixed"},
                "outbound": {"exit_code": 1, "stdout": "", "stderr": "blocked\n"},
                "source": "hand",
            },
        ]
        corpus_path = self.root / "corpus.jsonl"
        corpus_path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        self.traces = load_corpus(
            corpus_path, boundary=self.boundary, pack=self.pack, check_paths=True, root=self.root
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_every_comparator_validates(self) -> None:
        for spec in self.boundary["comparators"]:
            validate_comparator(spec)

    def test_each_expected_outbound_matches_itself(self) -> None:
        for trace in self.traces:
            self.assertEqual(
                compare(trace.outbound, trace.outbound, self.boundary["comparators"]),
                [],
                trace.id,
            )

    def test_index_timestamp_is_masked(self) -> None:
        trace = next(t for t in self.traces if t.id == "TR-0017")
        actual = dict(trace.outbound)
        actual["stdout"] = actual["stdout"].replace(
            "2026-12-04T00:11:21+00:00", "2027-01-01T00:00:00+00:00"
        )
        self.assertEqual(compare(trace.outbound, actual, self.boundary["comparators"]), [])

    def test_index_other_fields_are_exact(self) -> None:
        trace = next(t for t in self.traces if t.id == "TR-0017")
        actual = dict(trace.outbound)
        actual["stdout"] = actual["stdout"].replace('"spec_count": 1', '"spec_count": 2')
        diffs = compare(trace.outbound, actual, self.boundary["comparators"])
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0].path, "stdout")


if __name__ == "__main__":
    unittest.main()
