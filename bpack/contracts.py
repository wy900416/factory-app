"""Slim contract workspace discovery, FR->BEH->TR traceability, and open-question extraction.

Replaces the heavy 3,700-line SDD Markdown table/ladder checker with direct
contract validation while preserving `behaviors.yaml` `requirements: [FR-...]`
traceability and unchecked Open Questions extraction.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bpack.corpus import CorpusError, load_corpus
from bpack.frozen import slug
from bpack.validate import ValidationError, boundary_id, load_yaml, safe_load_yaml, validate

FEATURE_DIR_RE = re.compile(r"^(\d{3})-[a-z0-9][a-z0-9-]*$")
OPEN_QUESTIONS_HEADER_RE = re.compile(r"^##\s+Open questions\s*$", re.I | re.M)
NEXT_H2_RE = re.compile(r"^##\s+", re.M)
UNCHECKED_ITEM_RE = re.compile(r"^\s*(?:[-*]|\d+\.)\s+\[\s\]\s+(.*\S)\s*$")
YAML_OQ_MARKER_RE = re.compile(r"#\s*(?:OPEN QUESTION|TBD|TODO)\s*[:：]?\s*(.*\S)?", re.I)


class ContractError(ValueError):
    """Raised when a workspace or feature contract cannot be resolved."""


@dataclass
class Contract:
    feature_id: str
    path: Path
    boundary_path: Path | None = None
    boundary: dict | None = None
    pack: dict = field(default_factory=dict)
    corpus_path: Path | None = None
    runner: dict = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def pack_id(self) -> str:
        return str(self.pack.get("pack") or "")

    @property
    def version(self):
        return self.pack.get("version")

    @property
    def suite_name(self) -> str | None:
        if not self.pack_id or self.version is None:
            return None
        return slug(self.pack_id, self.version)

    def suite_path(self, root: Path) -> Path | None:
        name = self.suite_name
        return (root / "tests" / "frozen" / name) if name else None

    @property
    def source(self) -> str:
        return str(self.runner.get("source") or "")

    @property
    def run_root(self) -> str:
        return str(self.runner.get("root") or ".")

    @property
    def interpreter(self) -> list[str] | None:
        val = self.runner.get("interpreter")
        return [str(x) for x in val] if isinstance(val, list) else None

    @property
    def implementation_commands(self) -> list[str] | None:
        val = self.runner.get("commands")
        return [str(x) for x in val] if isinstance(val, list) else None

    @property
    def implementation_routes(self) -> list[str] | None:
        val = self.runner.get("routes")
        return [str(x) for x in val] if isinstance(val, list) else None

    @property
    def implementation_topics(self) -> list[str] | None:
        val = self.runner.get("topics")
        return [str(x) for x in val] if isinstance(val, list) else None

    def runner_config(self) -> dict[str, Any]:
        cfg: dict[str, Any] = {}
        for key in (
            "protocol",
            "serve_args",
            "port_env",
            "health_path",
            "startup_timeout",
            "bootstrap_env",
            "drain_timeout",
            "settle_ms",
            "exit_mode",
        ):
            if key in self.runner and self.runner[key] is not None:
                cfg[key] = self.runner[key]
        return cfg


def discover_features(root: Path) -> list[Path]:
    specs = root / "specs"
    if not specs.is_dir():
        return []
    return sorted(
        child
        for child in specs.iterdir()
        if child.is_dir() and FEATURE_DIR_RE.match(child.name)
    )


def resolve_feature(root: Path, selector: str) -> Path:
    specs = root / "specs"
    direct = specs / selector
    if direct.is_dir() and FEATURE_DIR_RE.match(direct.name):
        return direct
    matches = [p for p in discover_features(root) if p.name == selector or p.name.startswith(f"{selector}-")]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ContractError(f"ambiguous feature selector {selector!r}: {[p.name for p in matches]}")
    raise ContractError(f"feature not found: {selector!r}")


def default_feature(root: Path) -> Path:
    features = [f for f in discover_features(root) if (f / "behaviors.yaml").is_file()]
    if len(features) == 1:
        return features[0]
    if not features:
        raise ContractError(f"{root}: no feature with behaviors.yaml found")
    raise ContractError(f"{root}: multiple features found ({[f.name for f in features]}); pass --feature")


def find_boundary(root: Path, boundary_ref: str) -> tuple[Path | None, dict | None]:
    systems_dir = root / "specs" / "systems"
    if not systems_dir.is_dir():
        return None, None
    for path in sorted(systems_dir.glob("*.yaml")):
        try:
            doc = load_yaml(path)
        except ValidationError:
            continue
        if boundary_id(doc) == boundary_ref:
            return path, doc
    return None, None


def load_contract(root: Path, feature_dir: Path) -> Contract | None:
    beh_path = feature_dir / "behaviors.yaml"
    corpus_path = feature_dir / "corpus.jsonl"
    if not beh_path.is_file() and not corpus_path.is_file():
        return None

    contract = Contract(feature_id=feature_dir.name, path=feature_dir, corpus_path=corpus_path)
    if not beh_path.is_file():
        contract.errors.append(f"{feature_dir.name}: missing behaviors.yaml")
        return contract
    if not corpus_path.is_file():
        contract.errors.append(f"{feature_dir.name}: missing corpus.jsonl")

    try:
        contract.pack = load_yaml(beh_path)
    except ValidationError as exc:
        contract.errors.extend(exc.errors)
        return contract

    boundary_ref = str(contract.pack.get("boundary") or "").strip()
    if not boundary_ref:
        contract.errors.append(f"{beh_path}: missing `boundary` reference")
    else:
        b_path, b_doc = find_boundary(root, boundary_ref)
        if b_path is None or b_doc is None:
            contract.errors.append(f"{beh_path}: boundary {boundary_ref!r} not found under specs/systems/")
        else:
            contract.boundary_path = b_path
            contract.boundary = b_doc
            contract.errors.extend(validate(b_doc, contract.pack))

    runner_path = feature_dir / "runner.yaml"
    if runner_path.is_file():
        try:
            raw_runner = safe_load_yaml(runner_path.read_text(encoding="utf-8")) or {}
            if not isinstance(raw_runner, dict):
                contract.errors.append(f"{runner_path}: must be a YAML mapping")
            else:
                contract.runner = raw_runner
        except Exception as exc:  # noqa: BLE001
            contract.errors.append(f"{runner_path}: invalid YAML ({exc})")
    return contract


def extract_open_questions(
    spec_text: str = "",
    *,
    behaviors_text: str = "",
    spec_file: str = "spec.md",
    behaviors_file: str = "behaviors.yaml",
) -> list[dict[str, str]]:
    """Extract unchecked `- [ ] ...` items under `## Open questions` and YAML OQ markers."""
    questions: list[dict[str, str]] = []
    if spec_text:
        header = OPEN_QUESTIONS_HEADER_RE.search(spec_text)
        if header:
            prefix_lines = spec_text[: header.end()].count("\n")
            rest = spec_text[header.end():]
            next_h2 = NEXT_H2_RE.search(rest)
            section = rest[: next_h2.start()] if next_h2 else rest
            for offset, line in enumerate(section.splitlines(), 1):
                match = UNCHECKED_ITEM_RE.match(line)
                if match:
                    questions.append({
                        "id": f"OQ-{len(questions) + 1:03d}",
                        "location": f"{spec_file}:{prefix_lines + offset}",
                        "question": match.group(1).strip(),
                    })
    if behaviors_text:
        for lineno, line in enumerate(behaviors_text.splitlines(), 1):
            match = YAML_OQ_MARKER_RE.search(line)
            if match:
                text = (match.group(1) or line.strip()).strip()
                questions.append({
                    "id": f"OQ-{len(questions) + 1:03d}",
                    "location": f"{behaviors_file}:{lineno}",
                    "question": text,
                })
    return questions


def feature_open_questions(feature_dir: Path) -> list[dict[str, str]]:
    spec_path = feature_dir / "spec.md"
    beh_path = feature_dir / "behaviors.yaml"
    spec_text = spec_path.read_text(encoding="utf-8") if spec_path.is_file() else ""
    beh_text = beh_path.read_text(encoding="utf-8") if beh_path.is_file() else ""
    return extract_open_questions(
        spec_text,
        behaviors_text=beh_text,
        spec_file=f"specs/{feature_dir.name}/spec.md",
        behaviors_file=f"specs/{feature_dir.name}/behaviors.yaml",
    )


def trace_matrix(root: Path, feature_dir: Path) -> dict[str, Any]:
    """Compute lightweight FR -> BEH -> TR traceability from behaviors.yaml + corpus.jsonl."""
    contract = load_contract(root, feature_dir)
    if contract is None:
        raise ContractError(f"{feature_dir.name}: no behaviors.yaml/corpus.jsonl")
    corpus_ids: set[str] = set()
    if contract.corpus_path and contract.corpus_path.is_file():
        for line in contract.corpus_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if isinstance(row, dict) and row.get("id"):
                    corpus_ids.add(str(row["id"]))
            except json.JSONDecodeError:
                continue

    by_req: dict[str, dict[str, list[str]]] = {}
    unlinked_behaviors: list[str] = []
    for beh in contract.pack.get("behaviors") or []:
        if not isinstance(beh, dict) or not beh.get("id"):
            continue
        bid = str(beh["id"])
        examples = [str(e) for e in (beh.get("examples") or []) if str(e) in corpus_ids]
        reqs = beh.get("requirements") or []
        if isinstance(reqs, str):
            reqs = [reqs]
        if not reqs:
            unlinked_behaviors.append(bid)
            continue
        for rid in reqs:
            rid_s = str(rid).strip()
            if not rid_s:
                continue
            entry = by_req.setdefault(rid_s, {"behaviors": [], "traces": []})
            if bid not in entry["behaviors"]:
                entry["behaviors"].append(bid)
            for tr in examples:
                if tr not in entry["traces"]:
                    entry["traces"].append(tr)
    return {
        "feature": feature_dir.name,
        "pack": f"{contract.pack_id}@{contract.version}" if contract.pack_id else None,
        "requirements": by_req,
        "unlinked_behaviors": unlinked_behaviors,
    }


def check_contracts(root: Path, feature_ids: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
    """Validate executable contracts + open questions without heavy Markdown formatting rules."""
    if feature_ids:
        dirs = [resolve_feature(root, fid) for fid in feature_ids]
    else:
        dirs = discover_features(root)

    feat_reports: list[dict[str, Any]] = []
    all_oqs: list[dict[str, str]] = []
    total_errors = 0
    total_warnings = 0

    for fdir in dirs:
        issues: list[dict[str, str]] = []
        oqs = feature_open_questions(fdir)
        for oq in oqs:
            all_oqs.append({"feature": fdir.name, **oq})

        contract = load_contract(root, fdir)
        if contract is None:
            issues.append({
                "level": "error",
                "code": "contract.missing",
                "message": f"{fdir.name}: missing behaviors.yaml and corpus.jsonl",
            })
        else:
            for err in contract.errors:
                issues.append({"level": "error", "code": "contract.invalid", "message": err})
            for warn in contract.warnings:
                issues.append({"level": "warning", "code": "contract.warning", "message": warn})
            if not contract.errors and contract.boundary and contract.corpus_path and contract.corpus_path.is_file():
                try:
                    run_root = (root / contract.run_root).resolve() if not Path(contract.run_root).is_absolute() else Path(contract.run_root)
                    load_corpus(
                        contract.corpus_path,
                        boundary=contract.boundary,
                        pack=contract.pack,
                        check_paths=True,
                        root=run_root,
                    )
                except CorpusError as exc:
                    for err in exc.errors:
                        issues.append({"level": "error", "code": "corpus.invalid", "message": err})

        errs = sum(1 for i in issues if i["level"] == "error")
        warns = sum(1 for i in issues if i["level"] == "warning")
        total_errors += errs
        total_warnings += warns
        feat_reports.append({
            "feature": fdir.name,
            "issues": issues,
            "open_questions": oqs,
            "errors": errs,
            "warnings": warns,
        })

    return {
        "root": str(root),
        "features": feat_reports,
        "open_questions": all_oqs,
        "summary": {
            "features": len(dirs),
            "errors": total_errors,
            "warnings": total_warnings,
            "open_questions": len(all_oqs),
        },
    }


def init_workspace(root: Path, owner: str = "unassigned") -> dict[str, Any]:
    """Create minimal specs/systems/ workspace additively (no heavy boilerplate)."""
    created: list[str] = []
    systems = root / "specs" / "systems"
    if not systems.exists():
        systems.mkdir(parents=True, exist_ok=True)
        created.append("specs/systems/")
    changes = root / "changes"
    if not changes.exists():
        changes.mkdir(parents=True, exist_ok=True)
        created.append("changes/")
    return {"root": str(root), "owner": owner, "created": created}


def create_feature(root: Path, title: str, owner: str = "unassigned", *, slug_override: str | None = None) -> Path:
    """Allocate the next NNN-slug feature directory with minimal spec.md and tasks.md."""
    specs = root / "specs"
    (specs / "systems").mkdir(parents=True, exist_ok=True)
    existing = [int(p.name[:3]) for p in discover_features(root)]
    num = max(existing, default=0) + 1
    clean_slug = slug_override or re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or "feature"
    fid = f"{num:03d}-{clean_slug}"
    fdir = specs / fid
    fdir.mkdir(parents=True, exist_ok=False)
    (fdir / "spec.md").write_text(
        f"# Feature: {title}\n\n"
        f"- feature: `{fid}`\n"
        f"- owner: `{owner}`\n\n"
        f"## Summary\n\nDescribe the goal and requirements (`FR-001`, ...).\n\n"
        f"## Open questions\n",
        encoding="utf-8",
        newline="\n",
    )
    (fdir / "tasks.md").write_text(
        f"# Tasks for {fid}\n\n- [ ] T001 Implement contract behaviors\n",
        encoding="utf-8",
        newline="\n",
    )
    return fdir


def build_contract_prompt(feature_id: str) -> str:
    return (
        f"Author the executable behavior contract for `{feature_id}`:\n"
        f"- `specs/systems/<system>.boundary.yaml` (faces [cli/http/kafka], outcomes, state, env, comparators, unknowns: [])\n"
        f"- `specs/{feature_id}/behaviors.yaml` (stable `BEH-*`, `requirements: [FR-...]`, `examples: [TR-...]`, `comparators`, `since`)\n"
        f"- `specs/{feature_id}/corpus.jsonl` (complete input/output traces covering every declared outcome)\n"
        f"- `specs/{feature_id}/runner.yaml` (`source`, `root`, and optional `protocol: http|kafka` / `drain_timeout` / `settle_ms` / `exit_mode` / `interpreter`)\n"
        f"- `specs/{feature_id}/spec.md` (concise notes + `## Open questions` for any unresolved ambiguity)\n"
    )


def build_discover_prompt(feature_id: str, source: str | None = None) -> str:
    src_note = f"Target implementation: `{source}`\n" if source else ""
    return (
        f"# Brownfield Behavior Discovery (`{feature_id}`)\n\n"
        f"{src_note}"
        f"Inspect the existing implementation (read-only; do NOT modify source code) and draft:\n"
        f"1. `specs/systems/<system>.boundary.yaml` (upstream CLI/HTTP/Kafka operations, outcomes, state `read-only`/`inside`, downstream HTTP/Kafka stubs, comparators)\n"
        f"2. `specs/{feature_id}/behaviors.yaml` (linking `requirements: [FR-...]`, `examples: [TR-...]`, discriminating traces)\n"
        f"3. `specs/{feature_id}/corpus.jsonl` (complete reproducible traces)\n"
        f"4. `specs/{feature_id}/runner.yaml`\n"
        f"5. Record any confirmed legacy bugs in `ledger/known-deviations.yaml` instead of blessing them as desired requirements.\n"
    )
