"""Migrated and self-contained boundary & pack YAML validation tests (Batch 2A)."""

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
from bpack.validate import ValidationError, load_yaml, validate, validate_boundary, validate_pack


def sample_boundary() -> dict:
    return {
        "system": "specd",
        "owner": "team",
        "version": 1,
        "declared_at": "2026-12-04",
        "faces": {
            "upstream": [{"protocol": "cli", "operations": ["check", "index"], "auth": "none"}],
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


def sample_pack() -> dict:
    return {
        "pack": "specd/cli",
        "version": 1,
        "boundary": "specd@1",
        "owner": "team",
        "updated_at": "2026-12-04",
        "behaviors": [
            {
                "id": "BEH-SPECD-001",
                "title": "check workspace",
                "requirements": ["FR-001"],
                "given": "valid repo",
                "when": "check runs",
                "then": "exits 0",
                "examples": ["TR-0001"],
                "invariants": [],
                "comparators": ["exit_code", "stdout", "stderr"],
                "since": 1,
            }
        ],
    }


class ValidateBoundaryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.boundary = sample_boundary()
        self.pack = sample_pack()

    def errors(self) -> list[str]:
        return validate(self.boundary, self.pack)

    def assert_error(self, fragment: str) -> None:
        errors = self.errors()
        self.assertTrue(any(fragment in error for error in errors), errors)

    def test_valid_documents_pass(self) -> None:
        self.assertEqual(self.errors(), [])
        self.assertEqual(validate_boundary(self.boundary), [])

    def test_load_yaml_rejects_invalid_or_non_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.yaml"
            bad.write_text("- item1\n- item2\n", encoding="utf-8")
            with self.assertRaises(ValidationError):
                load_yaml(bad)
            syntax = Path(tmp) / "syntax.yaml"
            syntax.write_text("a: [\n", encoding="utf-8")
            with self.assertRaises(ValidationError):
                load_yaml(syntax)

    def test_unknowns_must_be_empty(self) -> None:
        self.boundary["unknowns"] = ["who owns the cache?"]
        self.assert_error("unknowns")

    def test_unknown_state_mode(self) -> None:
        self.boundary["state"]["repo-tree"]["mode"] = "sometimes"
        self.assert_error("mode must be one of")

    def test_inside_needs_snapshot_reset_or_kind_target(self) -> None:
        self.boundary["state"]["repo-tree"] = {"mode": "inside"}
        self.assert_error("inside needs")
        self.boundary["state"]["repo-tree"] = {"mode": "inside", "kind": "sqlite", "target": "../escape.db"}
        self.assert_error("relative path inside the workspace")
        self.boundary["state"]["repo-tree"] = {"mode": "inside", "kind": "sqlite", "target": "data/app.db"}
        self.assertEqual(self.errors(), [])

    def test_outside_needs_replay_and_contract(self) -> None:
        self.boundary["state"]["repo-tree"] = {"mode": "outside"}
        self.assert_error("outside needs")

    def test_shared_needs_contract(self) -> None:
        self.boundary["state"]["repo-tree"] = {"mode": "shared"}
        self.assert_error("shared needs")

    def test_read_only_needs_paths(self) -> None:
        self.boundary["state"]["repo-tree"] = {"mode": "read-only"}
        self.assert_error("read-only needs")

    def test_exclude_needs_risk_owner(self) -> None:
        self.boundary["exclude"].append({"what": "x", "why": "y"})
        self.assert_error("risk_owner")

    def test_bad_comparator(self) -> None:
        self.boundary["comparators"].append({"path": "x", "mode": "fuzzy"})
        self.assert_error("unknown mode")

    def test_bad_clock(self) -> None:
        self.boundary["env"]["clock"] = {"mode": "sometimes"}
        self.assert_error("clock.mode")

    def test_downstream_http_and_kafka_declarations(self) -> None:
        self.boundary["faces"]["downstream"] = [
            {"name": "pay", "kind": "http"},
        ]
        self.assert_error("base_url_env")
        self.boundary["faces"]["downstream"] = [
            {"name": "bus", "kind": "kafka"},
        ]
        self.assert_error("bootstrap_env")
        self.boundary["faces"]["downstream"] = [
            {"name": "pay", "kind": "http", "base_url_env": "SHARED_ENV"},
            {"name": "bus", "kind": "kafka", "bootstrap_env": "SHARED_ENV"},
        ]
        self.assert_error("duplicate")


class ValidatePackTest(unittest.TestCase):
    def setUp(self) -> None:
        self.boundary = sample_boundary()
        self.pack = sample_pack()

    def assert_error(self, fragment: str) -> None:
        errors = validate_pack(self.pack, self.boundary)
        self.assertTrue(any(fragment in error for error in errors), errors)

    def test_pack_boundary_must_match(self) -> None:
        self.pack["boundary"] = "specd@9"
        self.assert_error("does not match")

    def test_duplicate_behavior_id(self) -> None:
        self.pack["behaviors"].append(copy.deepcopy(self.pack["behaviors"][0]))
        self.assert_error("duplicate behavior id")

    def test_behavior_needs_examples(self) -> None:
        self.pack["behaviors"][0]["examples"] = []
        self.assert_error("examples")

    def test_behavior_comparator_must_be_declared(self) -> None:
        self.pack["behaviors"][0]["comparators"] = ["not_declared"]
        self.assert_error("not declared in the boundary")

    def test_missing_since(self) -> None:
        del self.pack["behaviors"][0]["since"]
        self.assert_error("since")


class CheckContractCliValidationTest(unittest.TestCase):
    def _setup_workspace(self, root: Path, boundary: dict, pack: dict) -> None:
        (root / "specs" / "systems").mkdir(parents=True)
        (root / "specs" / "001-demo").mkdir(parents=True)
        (root / "specs" / "systems" / "specd.boundary.yaml").write_text(
            yaml.safe_dump(boundary), encoding="utf-8"
        )
        (root / "specs" / "001-demo" / "behaviors.yaml").write_text(
            yaml.safe_dump(pack), encoding="utf-8"
        )
        rows = [
            {
                "id": "TR-0001",
                "behavior": "BEH-SPECD-001",
                "boundary": "specd@1",
                "outcome": "success",
                "inbound": {"argv": ["check"]},
                "state": {"paths": []},
                "env": {"clock": "fixed"},
                "outbound": {"exit_code": 0, "stdout": "ok\n", "stderr": ""},
                "source": "hand",
            }
        ]
        b_copy = dict(boundary, outcomes={"success": "exit 0"})
        (root / "specs" / "systems" / "specd.boundary.yaml").write_text(
            yaml.safe_dump(b_copy), encoding="utf-8"
        )
        (root / "specs" / "001-demo" / "corpus.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
        )

    def test_bp_check_contract_accepts_valid_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._setup_workspace(root, sample_boundary(), sample_pack())
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                code = bp_main(["check-contract", "--root", str(root)])
            self.assertEqual(code, 0)
            self.assertIn("0 error(s)", out.getvalue())

    def test_bp_check_contract_rejects_invalid_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_boundary = sample_boundary()
            bad_boundary["unknowns"] = ["unresolved"]
            self._setup_workspace(root, bad_boundary, sample_pack())
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                code = bp_main(["check-contract", "--root", str(root)])
            self.assertEqual(code, 1)
            self.assertIn("unknowns", err.getvalue())

    def test_bp_check_contract_rejects_invalid_chg_missing_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._setup_workspace(root, sample_boundary(), sample_pack())
            (root / "changes").mkdir()
            (root / "changes" / "CHG-1.yml").write_text(
                yaml.safe_dump({"behaviors": ["BEH-SPECD-001"], "status": "proposed"}),
                encoding="utf-8",
            )
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                code = bp_main(["check-contract", "--root", str(root)])
            self.assertEqual(code, 1)
            stderr = err.getvalue()
            self.assertIn("changes/CHG-1.yml", stderr)
            self.assertIn("missing `change`", stderr)
            self.assertIn("missing `pack`", stderr)
            self.assertIn("missing `boundary`", stderr)

    def test_bp_check_contract_validates_chg_cross_references(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._setup_workspace(root, sample_boundary(), sample_pack())
            (root / "changes").mkdir()
            (root / "changes" / "CHG-1.yaml").write_text(
                yaml.safe_dump({
                    "change": "CHG-1",
                    "pack": "specd/cli@1",
                    "boundary": "wrong@1",
                    "behaviors": ["BEH-SPECD-001", "BEH-UNKNOWN"],
                    "status": "proposed",
                }),
                encoding="utf-8",
            )
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                code = bp_main(["check-contract", "--root", str(root), "--json"])
            self.assertEqual(code, 1)
            rep = json.loads(out.getvalue())
            codes = {i["code"] for i in rep["changes"]}
            self.assertIn("change.boundary_mismatch", codes)
            self.assertIn("change.unknown_behaviors", codes)

    def test_bp_check_contract_checks_proposed_pack_but_allows_historical_accepted_chg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._setup_workspace(root, sample_boundary(), sample_pack())
            (root / "changes").mkdir()
            # Historical accepted CHG for older pack version is allowed.
            (root / "changes" / "CHG-1.yaml").write_text(
                yaml.safe_dump({
                    "change": "CHG-1",
                    "pack": "specd/cli@0",
                    "boundary": "specd@1",
                    "behaviors": ["BEH-OLD"],
                    "status": "accepted",
                }),
                encoding="utf-8",
            )
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code_ok = bp_main(["check-contract", "--root", str(root)])
            self.assertEqual(code_ok, 0)

            # Proposed CHG referencing a non-existent pack must fail before approval.
            (root / "changes" / "CHG-2.yaml").write_text(
                yaml.safe_dump({
                    "change": "CHG-2",
                    "pack": "nonexistent/cli@1",
                    "boundary": "specd@1",
                    "behaviors": ["BEH-SPECD-001"],
                    "status": "proposed",
                }),
                encoding="utf-8",
            )
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                code_bad = bp_main(["check-contract", "--root", str(root), "--json"])
            self.assertEqual(code_bad, 1)
            rep = json.loads(out.getvalue())
            self.assertTrue(any(i["code"] == "change.unknown_pack" for i in rep["changes"]))

    def test_discover_prompt_documents_chg_required_fields(self) -> None:
        from bpack.contracts import build_discover_prompt

        prompt = build_discover_prompt("001-baseline", "src/app.py")
        self.assertIn("changes/CHG-*.yaml", prompt)
        for key in ("`change`", "`pack`", "`boundary`", "`behaviors`", "`status`"):
            self.assertIn(key, prompt)


if __name__ == "__main__":
    unittest.main()
