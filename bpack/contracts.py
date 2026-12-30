"""Slim contract workspace discovery, FR->BEH->TR traceability, and open-question extraction.

Replaces the heavy 3,700-line SDD Markdown table/ladder checker with direct
contract validation while preserving `behaviors.yaml` `requirements: [FR-...]`
traceability and unchecked Open Questions extraction.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bpack.classify import ChangeError, change_from_dict
from bpack.corpus import CorpusError, load_corpus
from bpack.frozen import slug
from bpack.validate import ValidationError, boundary_id, load_yaml, safe_load_yaml, validate

FEATURE_DIR_RE = re.compile(r"^(\d{3})-[a-z0-9][a-z0-9-]*$")
OPEN_QUESTIONS_HEADER_RE = re.compile(r"^##\s+Open questions\s*$", re.I | re.M)
NEXT_H2_RE = re.compile(r"^##\s+", re.M)
UNCHECKED_ITEM_RE = re.compile(r"^\s*(?:[-*]|\d+\.)\s+\[\s\]\s+(.*\S)\s*$")
YAML_OQ_MARKER_RE = re.compile(r"#\s*(?:OPEN QUESTION|TBD|TODO)\s*[:：]?\s*(.*\S)?", re.I)


def _strip_jar_stem_noise(stem: str) -> str:
    cleaned = re.sub(r"^original-", "", stem, flags=re.I)
    cleaned = re.sub(r"-(?:plain|sources|javadoc|tests|test)$", "", cleaned, flags=re.I)
    cleaned = re.sub(r"-SNAPSHOT$", "", cleaned, flags=re.I)
    cleaned = re.sub(r"-\d+(?:\.\d+)*[A-Za-z0-9_-]*$", "", cleaned)
    return cleaned or stem


def _resolve_jvm_artifact_candidate(
    raw_source: str,
    candidate: Path,
    run_root: Path,
    interpreter: list[str] | None,
) -> Path | None:
    """Resolve JVM JAR/WAR globs, dirs, non-runnable names, or unambiguous missing names."""
    from bpack.discovery import (
        _jar_sort_key,
        detect_gradle_build_dir_name,
        discover_runnable_jars,
        is_runnable_jar_artifact,
    )

    raw_lower = raw_source.lower()
    has_glob = any(ch in raw_source for ch in ("*", "?", "["))
    is_jvm_interp = bool(interpreter and "java" in Path(interpreter[0]).name.lower())
    is_jar_ext = candidate.suffix.lower() in (".jar", ".war")
    is_artifact_dir = candidate.is_dir() and (candidate.name in ("libs", "target") or is_jvm_interp)

    if not ((has_glob and (".jar" in raw_lower or ".war" in raw_lower)) or is_jar_ext or is_artifact_dir):
        return None

    if has_glob:
        matches: list[Path] = []
        seen: set[Path] = set()
        if not Path(raw_source).is_absolute() and run_root.is_dir():
            for m in sorted(run_root.glob(raw_source)):
                if m.is_file() and is_runnable_jar_artifact(m):
                    rm = m.resolve()
                    if rm not in seen:
                        seen.add(rm)
                        matches.append(rm)
        if candidate.parent.is_dir():
            for m in sorted(candidate.parent.glob(candidate.name)):
                if m.is_file() and is_runnable_jar_artifact(m):
                    rm = m.resolve()
                    if rm not in seen:
                        seen.add(rm)
                        matches.append(rm)
        matches.sort(key=_jar_sort_key)
        return matches[0] if matches else None

    if candidate.is_file():
        if is_runnable_jar_artifact(candidate):
            return candidate
        siblings = [
            f.resolve() for f in sorted(candidate.parent.iterdir())
            if f.is_file() and is_runnable_jar_artifact(f)
        ]
        if not siblings:
            return None
        base_stem = _strip_jar_stem_noise(candidate.stem).lower()
        stem_matches = [s for s in siblings if s.stem.lower().startswith(base_stem)]
        if stem_matches:
            stem_matches.sort(key=_jar_sort_key)
            return stem_matches[0]
        return siblings[0] if len(siblings) == 1 else None

    if candidate.is_dir():
        if candidate.name in ("libs", "target"):
            found = [
                f.resolve() for f in sorted(candidate.iterdir())
                if f.is_file() and is_runnable_jar_artifact(f)
            ]
            found.sort(key=_jar_sort_key)
        else:
            found = discover_runnable_jars(candidate, detect_gradle_build_dir_name(candidate))
        return found[0] if found else None

    # Non-existent .jar/.war path: auto-resolve unambiguous runnable artifact in parent or run_root.
    if candidate.parent.is_dir():
        cands = [
            f.resolve() for f in sorted(candidate.parent.iterdir())
            if f.is_file() and is_runnable_jar_artifact(f)
        ]
        cands.sort(key=_jar_sort_key)
    else:
        cands = discover_runnable_jars(run_root, detect_gradle_build_dir_name(run_root))
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    base_stem = _strip_jar_stem_noise(candidate.stem).lower()
    stem_matches = [c for c in cands if c.stem.lower().startswith(base_stem)]
    if len(stem_matches) == 1:
        return stem_matches[0]
    return None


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

    @property
    def build_command(self) -> list[str] | None:
        val = self.runner.get("build")
        if val is None:
            return None
        if isinstance(val, str):
            tokens = shlex.split(val)
            return tokens or None
        if isinstance(val, list):
            tokens = [str(x) for x in val if str(x) != ""]
            return tokens or None
        return None

    @property
    def build_cwd(self) -> str:
        raw = self.runner.get("build_cwd")
        if raw is not None and str(raw).strip():
            return str(raw).strip()
        return self.run_root

    @property
    def build_timeout(self) -> float:
        raw = self.runner.get("build_timeout")
        return float(raw) if raw is not None else 600.0

    def resolve_run_root(self, workspace_root: Path) -> Path:
        p = Path(self.run_root).expanduser()
        return p.resolve() if p.is_absolute() else (workspace_root.resolve() / p).resolve()

    def resolve_build_cwd(self, workspace_root: Path) -> Path:
        ws = workspace_root.resolve()
        p = Path(self.build_cwd).expanduser()
        resolved = p.resolve() if p.is_absolute() else (ws / p).resolve()
        try:
            resolved.relative_to(ws)
        except ValueError as exc:
            raise ContractError(
                f"{self.feature_id}: build_cwd {self.build_cwd!r} escapes workspace {ws}"
            ) from exc
        return resolved

    def resolve_source_path(self, workspace_root: Path, override_source: str | Path | None = None) -> Path:
        raw = str(override_source if override_source is not None else self.source)
        p = Path(raw).expanduser()
        ws = workspace_root.resolve()
        if p.is_absolute():
            base_candidate = p
            jvm_root = ws if override_source is not None else self.resolve_run_root(ws)
        elif override_source is not None:
            base_candidate = (ws / p).resolve()
            jvm_root = ws
        else:
            repo_candidate = (ws / p).resolve()
            run_root = self.resolve_run_root(ws)
            sub_candidate = (run_root / p).resolve()
            jvm_root = run_root
            if repo_candidate.is_file():
                base_candidate = repo_candidate
            elif sub_candidate.is_file():
                base_candidate = sub_candidate
            elif run_root != ws:
                try:
                    rel_run = run_root.relative_to(ws).as_posix().rstrip("/")
                    raw_posix = p.as_posix().lstrip("./")
                    base_candidate = (
                        repo_candidate
                        if (raw_posix == rel_run or raw_posix.startswith(rel_run + "/"))
                        else sub_candidate
                    )
                except ValueError:
                    base_candidate = repo_candidate
            else:
                base_candidate = repo_candidate
        jvm_resolved = _resolve_jvm_artifact_candidate(raw, base_candidate, jvm_root, self.interpreter)
        if jvm_resolved is not None and jvm_resolved.is_file():
            return jvm_resolved
        return base_candidate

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
            "env",
            "scenarios",
            "services",
            "adapter",
            "test_command",
            "test_cwd",
            "test_timeout",
            "report_path",
            "test_behaviors",
            "max_workers",
            "gradle_max_workers",
            "gradle_no_daemon",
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

    try:
        contract.pack = load_yaml(beh_path)
    except ValidationError as exc:
        contract.errors.extend(exc.errors)
        return contract

    from bpack.test_adapter import mapped_test_behaviors, trace_verified_behaviors

    has_trace_beh = bool(trace_verified_behaviors(contract.pack))
    has_adapter_beh = bool(mapped_test_behaviors(contract.pack))
    if not corpus_path.is_file() and (has_trace_beh or not has_adapter_beh):
        contract.errors.append(f"{feature_dir.name}: missing corpus.jsonl")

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
                if "build" in raw_runner and raw_runner["build"] is not None:
                    bval = raw_runner["build"]
                    if isinstance(bval, str):
                        if not bval.strip() or not shlex.split(bval):
                            contract.errors.append(f"{runner_path}: `build` must not be empty")
                    elif isinstance(bval, list):
                        if not bval or not all(isinstance(x, str) and x.strip() for x in bval):
                            contract.errors.append(
                                f"{runner_path}: `build` list must contain non-empty strings"
                            )
                    else:
                        contract.errors.append(
                            f"{runner_path}: `build` must be a command list or string"
                        )
                if "build_cwd" in raw_runner and raw_runner["build_cwd"] is not None:
                    bcwd = raw_runner["build_cwd"]
                    if not isinstance(bcwd, str) or not bcwd.strip():
                        contract.errors.append(f"{runner_path}: `build_cwd` must be a non-empty relative path")
                    elif Path(bcwd).is_absolute() or ".." in Path(bcwd).parts:
                        contract.errors.append(
                            f"{runner_path}: `build_cwd` must stay inside the repository root: {bcwd!r}"
                        )
                if "build_timeout" in raw_runner and raw_runner["build_timeout"] is not None:
                    bt = raw_runner["build_timeout"]
                    if isinstance(bt, bool) or not isinstance(bt, (int, float)) or bt <= 0:
                        contract.errors.append(f"{runner_path}: `build_timeout` must be a positive number")
                if "services" in raw_runner and raw_runner["services"] is not None:
                    from bpack.services import validate_services

                    contract.errors.extend(validate_services(raw_runner["services"], str(runner_path)))
                if "env" in raw_runner and raw_runner["env"] is not None:
                    if not isinstance(raw_runner["env"], dict):
                        contract.errors.append(f"{runner_path}: `env` must be a mapping")
                if "scenarios" in raw_runner and raw_runner["scenarios"] is not None:
                    sc = raw_runner["scenarios"]
                    if not isinstance(sc, dict):
                        contract.errors.append(f"{runner_path}: `scenarios` must be a mapping")
                    else:
                        for sc_name, sc_cfg in sc.items():
                            if not isinstance(sc_cfg, dict):
                                contract.errors.append(f"{runner_path}: scenarios.{sc_name} must be a mapping")
                                continue
                            if "env" in sc_cfg and sc_cfg["env"] is not None and not isinstance(sc_cfg["env"], dict):
                                contract.errors.append(f"{runner_path}: scenarios.{sc_name}.env must be a mapping")
                            if "args" in sc_cfg and sc_cfg["args"] is not None and not isinstance(sc_cfg["args"], list):
                                contract.errors.append(f"{runner_path}: scenarios.{sc_name}.args must be a list")
                            if "services" in sc_cfg and sc_cfg["services"] is not None and not isinstance(sc_cfg["services"], dict):
                                contract.errors.append(f"{runner_path}: scenarios.{sc_name}.services must be a mapping")
                if "test_command" in raw_runner and raw_runner["test_command"] is not None:
                    tc = raw_runner["test_command"]
                    if isinstance(tc, str):
                        if not tc.strip() or not shlex.split(tc):
                            contract.errors.append(f"{runner_path}: `test_command` must not be empty")
                    elif isinstance(tc, list):
                        if not tc or not all(isinstance(x, str) and x.strip() for x in tc):
                            contract.errors.append(
                                f"{runner_path}: `test_command` list must contain non-empty strings"
                            )
                    else:
                        contract.errors.append(f"{runner_path}: `test_command` must be a list or string")
                if "adapter" in raw_runner and raw_runner["adapter"] is not None:
                    if str(raw_runner["adapter"]).strip().lower() not in ("junit-xml", "pytest", "command"):
                        contract.errors.append(
                            f"{runner_path}: `adapter` must be one of 'junit-xml', 'pytest', 'command'"
                        )
                if "test_timeout" in raw_runner and raw_runner["test_timeout"] is not None:
                    tt = raw_runner["test_timeout"]
                    if isinstance(tt, bool) or not isinstance(tt, (int, float)) or tt <= 0:
                        contract.errors.append(f"{runner_path}: `test_timeout` must be a positive number")
                if "max_workers" in raw_runner and raw_runner["max_workers"] is not None:
                    mw = raw_runner["max_workers"]
                    if isinstance(mw, bool) or not isinstance(mw, int) or mw < 1:
                        contract.errors.append(f"{runner_path}: `max_workers` must be an integer >= 1")
                if "gradle_max_workers" in raw_runner and raw_runner["gradle_max_workers"] is not None:
                    gmw = raw_runner["gradle_max_workers"]
                    if isinstance(gmw, bool) or not isinstance(gmw, int) or gmw < 1:
                        contract.errors.append(f"{runner_path}: `gradle_max_workers` must be an integer >= 1")
                if "gradle_no_daemon" in raw_runner and raw_runner["gradle_no_daemon"] is not None:
                    if not isinstance(raw_runner["gradle_no_daemon"], bool):
                        contract.errors.append(f"{runner_path}: `gradle_no_daemon` must be a boolean")
                if "report_path" in raw_runner and raw_runner["report_path"] is not None:
                    rp = raw_runner["report_path"]
                    if isinstance(rp, str):
                        if not rp.strip():
                            contract.errors.append(f"{runner_path}: `report_path` must not be empty")
                    elif isinstance(rp, list):
                        if not rp or not all(isinstance(x, str) and x.strip() for x in rp):
                            contract.errors.append(
                                f"{runner_path}: `report_path` list must contain non-empty strings"
                            )
                    else:
                        contract.errors.append(
                            f"{runner_path}: `report_path` must be a non-empty string or list of strings"
                        )
        except Exception as exc:  # noqa: BLE001
            contract.errors.append(f"{runner_path}: invalid YAML ({exc})")
    if has_adapter_beh and not contract.runner.get("test_command"):
        contract.errors.append(
            f"{feature_dir.name}: behavior(s) declare `verifier: test-adapter`, "
            "so runner.yaml must declare non-empty `test_command`"
        )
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
        mapped_tests = (
            [str(t).strip() for t in (beh.get("tests") or []) if isinstance(t, str) and str(t).strip()]
            if str(beh.get("verifier") or "trace").strip().lower() == "test-adapter"
            else []
        )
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
            entry = by_req.setdefault(rid_s, {"behaviors": [], "traces": [], "tests": []})
            if bid not in entry["behaviors"]:
                entry["behaviors"].append(bid)
            for tr in examples:
                if tr not in entry["traces"]:
                    entry["traces"].append(tr)
            for mt in mapped_tests:
                if mt not in entry["tests"]:
                    entry["tests"].append(mt)
                if mt not in entry["traces"]:
                    entry["traces"].append(mt)
    return {
        "feature": feature_dir.name,
        "pack": f"{contract.pack_id}@{contract.version}" if contract.pack_id else None,
        "requirements": by_req,
        "unlinked_behaviors": unlinked_behaviors,
    }


def _validate_changes(
    root: Path,
    loaded_contracts: dict[str, Contract | None],
) -> list[dict[str, str]]:
    """Validate all YAML change scopes under `changes/` against schema and workspace contracts."""
    changes_dir = root / "changes"
    if not changes_dir.is_dir():
        return []

    chg_files = sorted(
        p for p in changes_dir.iterdir()
        if p.is_file() and p.suffix.lower() in (".yaml", ".yml")
    )
    if not chg_files:
        return []

    # Collect pack@version -> Contract across all workspace features so single-feature checks
    # don't falsely flag valid CHG files belonging to sibling features.
    contracts_by_pack: dict[str, Contract] = {}
    all_packs_loaded = True
    for fdir in discover_features(root):
        contract = loaded_contracts.get(fdir.name)
        if contract is None and fdir.name not in loaded_contracts:
            contract = load_contract(root, fdir)
        if contract is None or not contract.pack_id or contract.version is None:
            all_packs_loaded = False
            continue
        contracts_by_pack[f"{contract.pack_id}@{contract.version}"] = contract

    issues: list[dict[str, str]] = []
    seen_change_ids: dict[str, str] = {}
    for chg_path in chg_files:
        rel = chg_path.relative_to(root).as_posix()
        try:
            raw_text = chg_path.read_text(encoding="utf-8")
            data = safe_load_yaml(raw_text)
            change = change_from_dict(data)
        except (OSError, UnicodeDecodeError, ChangeError) as exc:
            issues.append({
                "level": "error",
                "code": "change.invalid",
                "path": rel,
                "message": f"{rel}: {exc}",
            })
            continue
        except Exception as exc:  # noqa: BLE001 - YAML parse errors
            issues.append({
                "level": "error",
                "code": "change.invalid",
                "path": rel,
                "message": f"{rel}: invalid YAML ({exc})",
            })
            continue

        if change.change in seen_change_ids:
            issues.append({
                "level": "error",
                "code": "change.duplicate_id",
                "path": rel,
                "message": (
                    f"{rel}: duplicate change id {change.change!r} "
                    f"(already declared in {seen_change_ids[change.change]})"
                ),
            })
        else:
            seen_change_ids[change.change] = rel

        matched = contracts_by_pack.get(change.pack)
        if matched is not None:
            expected_boundary = (
                boundary_id(matched.boundary)
                if matched.boundary is not None
                else str(matched.pack.get("boundary") or "").strip()
            )
            if expected_boundary and change.boundary != expected_boundary:
                issues.append({
                    "level": "error",
                    "code": "change.boundary_mismatch",
                    "path": rel,
                    "message": (
                        f"{rel}: boundary {change.boundary!r} does not match "
                        f"pack {change.pack!r} boundary {expected_boundary!r}"
                    ),
                })
            known_behaviors = {
                str(b.get("id"))
                for b in (matched.pack.get("behaviors") or [])
                if isinstance(b, dict) and b.get("id")
            }
            if known_behaviors:
                unknown_behs = sorted(set(change.behaviors) - known_behaviors)
                if unknown_behs:
                    issues.append({
                        "level": "error",
                        "code": "change.unknown_behaviors",
                        "path": rel,
                        "message": (
                            f"{rel}: unknown behavior(s) for pack {change.pack!r}: "
                            f"{', '.join(unknown_behs)}"
                        ),
                    })
        elif change.status == "proposed" and contracts_by_pack and all_packs_loaded:
            issues.append({
                "level": "error",
                "code": "change.unknown_pack",
                "path": rel,
                "message": (
                    f"{rel}: proposed change pack {change.pack!r} does not match "
                    f"any contract pack ({', '.join(sorted(contracts_by_pack))})"
                ),
            })

    return issues


def check_contracts(root: Path, feature_ids: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
    """Validate executable contracts, change scopes, and open questions."""
    if feature_ids:
        dirs = [resolve_feature(root, fid) for fid in feature_ids]
    else:
        dirs = discover_features(root)

    feat_reports: list[dict[str, Any]] = []
    all_oqs: list[dict[str, str]] = []
    loaded_contracts: dict[str, Contract | None] = {}
    total_errors = 0
    total_warnings = 0

    for fdir in dirs:
        issues: list[dict[str, str]] = []
        oqs = feature_open_questions(fdir)
        for oq in oqs:
            all_oqs.append({"feature": fdir.name, **oq})

        contract = load_contract(root, fdir)
        loaded_contracts[fdir.name] = contract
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
            if contract.boundary and contract.corpus_path and (
                contract.corpus_path.is_file() or bool(contract.pack.get("behaviors"))
            ):
                try:
                    run_root = contract.resolve_run_root(root)
                    if contract.corpus_path.is_file():
                        load_corpus(
                            contract.corpus_path,
                            boundary=contract.boundary,
                            pack=contract.pack,
                            check_paths=True,
                            root=run_root,
                            runner_config=contract.runner_config() or None,
                        )
                except CorpusError as exc:
                    for err in exc.errors:
                        issues.append({"level": "error", "code": "corpus.invalid", "message": err})

                # Static genuine-assertion & behavioral-anchor audit for `verifier: test-adapter` behaviors
                from bpack.test_adapter import audit_mapped_tests, mapped_test_behaviors

                if mapped_test_behaviors(contract.pack) and not contract.errors:
                    for a_err in audit_mapped_tests(contract, root):
                        issues.append({
                            "level": "error",
                            "code": "contract.invalid_mapped_test",
                            "message": f"{fdir.name}: {a_err}",
                        })

                # Requirement (`FR-*`) completeness check against spec.md
                from bpack.coverage import extract_declared_requirements

                spec_path = fdir / "spec.md"
                spec_text = spec_path.read_text(encoding="utf-8") if spec_path.is_file() else ""
                declared_frs = extract_declared_requirements(spec_text)
                if declared_frs:
                    tmat = trace_matrix(root, fdir)
                    req_map = tmat.get("requirements") or {}
                    oq_blob = " ".join(q.get("question", "") for q in oqs)
                    for rid in declared_frs:
                        info = req_map.get(rid)
                        if info and info.get("behaviors") and info.get("traces"):
                            continue
                        if rid in oq_blob:
                            continue
                        issues.append({
                            "level": "error",
                            "code": "contract.uncovered_requirement",
                            "message": (
                                f"{fdir.name}: declared requirement {rid!r} in spec.md has no covering "
                                "behavior (`requirements: [...]`) and executable corpus trace"
                            ),
                        })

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

    change_issues = _validate_changes(root, loaded_contracts)
    total_errors += sum(1 for i in change_issues if i["level"] == "error")
    total_warnings += sum(1 for i in change_issues if i["level"] == "warning")

    return {
        "root": str(root),
        "features": feat_reports,
        "changes": change_issues,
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


def _protocol_io_schema_doc() -> str:
    return (
        "## Exact Protocol Input/Output & Observation Schemas\n\n"
        "Every trace's `outbound` is compared **only** against the comparator paths listed in its behavior's\n"
        "`behaviors[].comparators` (projected from the `boundary.comparators` catalog).\n\n"
        "- **CLI** (`inbound` -> `outbound`):\n"
        "  - `inbound`: `{\"argv\": [\"cmd\", \"arg1\"]}` (non-empty list of strings)\n"
        "  - `outbound`: `{\"exit_code\": 0, \"stdout\": \"...\\n\", \"stderr\": \"\"}`\n"
        "- **HTTP** (`inbound` -> `outbound`):\n"
        "  - `inbound` (single): `{\"method\": \"GET\", \"path\": \"/items?a=1\", \"headers\": {...}, \"body\": ...}`\n"
        "  - `inbound` (multi): `{\"requests\": [{\"method\": \"POST\", \"path\": \"/items\", \"body\": {...}}, ...]}`\n"
        "  - `outbound`: `{\"response\": {\"status\": 200, \"headers\": {\"content-type\": \"application/json\"}, \"body\": \"{...}\"}}`\n"
        "    (multi-request also populates `outbound.responses` with every response in order; `response` is the last).\n"
        "    NOTE: HTTP `response.body` is a **string** (e.g. JSON text), NOT a nested object.\n"
        "- **Kafka** (`inbound` -> `outbound`):\n"
        "  - `inbound` (single): `{\"topic\": \"orders.created\", \"key\": \"k1\", \"value\": {...}, \"headers\": {...}}`\n"
        "  - `inbound` (batch): `{\"messages\": [{\"topic\": \"...\", \"key\": \"...\", \"value\": ...}, ...]}`\n"
        "  - `outbound`: `{\"exit_code\": 0, \"produced\": [{\"topic\": \"...\", \"key\": \"...\", \"value\": \"...\", \"headers\": {...}}], \"committed_offsets\": {\"topic\": {\"0\": 1}}, \"stdout\": \"\", \"stderr\": \"\"}`\n"
        "- **Isolated mutable state (`mode: inside`)**: when declared with `kind: fs|sqlite` and `target`, the runner adds\n"
        "  `outbound.state.<store_name>` (file map for `fs`, table row lists for `sqlite`).\n"
        "- **Downstream stubs (`mode: outside`)**: `trace.downstream` entries provide per-trace stubs\n"
        "  (HTTP: `{\"service\": \"...\", \"match\": {\"method\": \"GET\", \"path\": \"/...\"}, \"respond\": {\"status\": 200, \"body\": \"...\"}}`;\n"
        "  Kafka: `{\"service\": \"...\", \"topic\": \"...\", \"error_code\": 0}`;\n"
        "  TCP: `{\"service\": \"...\", \"match\": {\"data\": \"PING\\n\"}, \"respond\": {\"data\": \"PONG\\n\"}}` or `hex`/`fault: close`).\n"
        "  Recorded calls/messages/exchanges appear in `outbound.downstream`.\n"
        "- **Known deviations (`ledger/known-deviations.yaml`)**: list of mappings, each requiring\n"
        "  `id`, `system`, `behaviors` (list), `symptom`, `repro`, `why_excluded`, `risk`, `owner`, `review_by` (YYYY-MM-DD);\n"
        "  optional `status` (`open`|`closed`), `traces`, and `match` (`path` + one of `contains`/`regex`/`equals`).\n"
        "- **Integration-test-verified behaviors (`verifier: test-adapter`)**:\n"
        "  When a complex business behavior is already verified by an existing JUnit/pytest integration test\n"
        "  (e.g. `@SpringBootTest`, `@EmbeddedKafka`, Testcontainers) and cannot easily run as a standalone process trace,\n"
        "  declare on the behavior in `behaviors.yaml`:\n"
        "  `verifier: test-adapter`, `operation: \"POST /api/orders/cancel\"` (or `operations: [...]`),\n"
        "  `tests: [\"com.example.OrderFlowIT#shouldCancelOrder\"]` (MUST qualify `#methodName` or `::test_fn`),\n"
        "  `examples: []`, `comparators: []` (optional `outcomes: [...]`), and configure `test_command` in `runner.yaml`.\n"
        "  NOTE: `bpack` audits mapped test source code and fresh JUnit XML reports — smoke tests without genuine\n"
        "  assertions (e.g. `contextLoads()`) or tests unrelated to the declared `operation` are rejected!\n\n"
    )


def build_contract_prompt(feature_id: str) -> str:
    return (
        f"Author the executable behavior contract for `{feature_id}`:\n"
        f"- `specs/systems/<system>.boundary.yaml` (faces [cli/http/kafka], outcomes, state, env, comparators catalog, unknowns: [])\n"
        f"- `specs/{feature_id}/behaviors.yaml` (stable `BEH-*`, `requirements: [FR-...]`, `examples: [TR-...]`, per-behavior `comparators`, `since`)\n"
        f"- `specs/{feature_id}/corpus.jsonl` (complete input/output traces covering every declared outcome)\n"
        f"- `specs/{feature_id}/runner.yaml` (`source`, `root`, and optional `protocol: cli|http|kafka` / `commands` / `routes` / `topics` / `drain_timeout` / `settle_ms` / `exit_mode` / `interpreter`)\n"
        f"- `specs/{feature_id}/spec.md` (concise notes + `## Open questions` for any unresolved ambiguity)\n"
        f"- `changes/CHG-*.yaml` (mandatory keys: `change`, `pack: <pack>@<version>`, `boundary: <system>@<version>`, `behaviors: [BEH-...]`, `status: proposed`; optional: `reason`, `owner`, `declared_at`)\n\n"
        + _protocol_io_schema_doc()
    )


def build_discover_prompt(
    feature_id: str,
    source: str | None = None,
    *,
    root: str | Path | None = None,
) -> str:
    src_note = (
        f"Target implementation / subproject: `{source}`\n"
        f"(If this repository is a **monorepo**, scope discovery **strictly** to `{source}` — "
        f"do NOT include routes, topics, CLI commands, or behaviors from unrelated projects in the repo.)\n\n"
        if source
        else ""
    )
    surface_block = ""
    if root is not None:
        from bpack.discovery import discover_business_surface, format_discovered_surface_markdown

        surface = discover_business_surface(root, source)
        md = format_discovered_surface_markdown(surface)
        if md:
            surface_block = md + "\n"
    source_example = source or "src/app.py"
    return (
        f"# Brownfield Behavior Discovery (`{feature_id}`)\n\n"
        f"{src_note}"
        f"{surface_block}"
        f"Inspect the existing implementation (read-only; do NOT modify source code) and draft these files\n"
        f"following the **exact** schemas and field names below so `bp check-contract` passes.\n\n"
        f"## Required Files\n\n"
        f"1. `specs/systems/<system>.boundary.yaml`\n"
        f"2. `specs/{feature_id}/behaviors.yaml`\n"
        f"3. `specs/{feature_id}/corpus.jsonl`\n"
        f"4. `specs/{feature_id}/runner.yaml`\n"
        f"5. `changes/CHG-*.yaml` (proposed change scope referencing the pack, boundary, and behaviors)\n"
        f"6. Record any confirmed legacy bugs in `ledger/known-deviations.yaml` instead of blessing them as desired requirements.\n\n"
        f"## Schema Rules & Valid Enumerations\n\n"
        f"### 1. `specs/systems/<system>.boundary.yaml`\n"
        f"- **Mandatory top-level keys**: `system`, `owner`, `version`, `declared_at`, `faces`, `outcomes`, `state`, `env`, `comparators`, `unknowns`.\n"
        f"- `faces`: mapping with keys `upstream` (non-empty list), `user` (non-empty list), `downstream` (list; `[]` allowed).\n"
        f"  - `faces.upstream[]`: requires `protocol` (`cli` | `http` | `kafka`) and non-empty string list `operations`.\n"
        f"  - `faces.user[]`: requires `surface` (string) and non-empty string list `observables`.\n"
        f"  - `faces.downstream[]`: requires unique `name` and `kind` (`http` needs `base_url_env`, optional `record_headers`; `kafka` needs `bootstrap_env`, optional `topics`).\n"
        f"- `outcomes`: non-empty mapping of `<outcome_name>: <description>` (both non-empty strings).\n"
        f"- `state`: mapping of `<store_name>: {{mode: ...}}`. Valid `mode` values:\n"
        f"  - `read-only`: requires `paths`\n"
        f"  - `inside`: requires `snapshot` and `reset`, OR `kind` (`fs` | `sqlite`) and relative `target`\n"
        f"  - `outside`: requires `replay` and `contract`\n"
        f"  - `shared`: requires `contract`\n"
        f"- `env`: mapping requiring `clock` (`fixed` | `injectable` | `real`, or `{{mode: <one of those>}}`).\n"
        f"- `comparators`: non-empty list of objects with `path` and `mode`. Valid `mode` values:\n"
        f"  - `exact`, `normalized` (`mask-timestamp`, `mask-json-field`), `invariant` / `membership` (`unique`, `sorted`, `non-empty`, `uuid`, `base62-6`, `one-of`), `distributional`, `sequence`.\n"
        f"- `unknowns`: MUST be `[]` (empty list) to pass validation.\n\n"
        f"### 2. `specs/{feature_id}/behaviors.yaml`\n"
        f"- **Mandatory top-level keys**: `pack`, `version`, `boundary` (must equal `<system>@<version>`), `owner`, `updated_at`, `behaviors`.\n"
        f"- `behaviors[]`: non-empty list; each item requires `id` (unique, e.g. `BEH-1`), `title`, `given`, `when`, `then`, `examples` (non-empty list of trace IDs in `corpus.jsonl`), `since` (e.g. `<pack>@<version>`), `comparators` (non-empty list of paths declared in `boundary.comparators`). Also include `requirements: [FR-001]` for traceability.\n\n"
        f"### 3. `specs/{feature_id}/corpus.jsonl`\n"
        f"- One JSON object per line.\n"
        f"- **Mandatory fields**: `id`, `behavior` (matches a `BEH-*` id), `boundary` (matches `<system>@<version>`), `outcome` (key in `boundary.outcomes`), `inbound` (object), `state` (non-empty object; if `paths` is used, boundary must declare a `read-only` store), `env` (non-empty object with `clock`), `outbound` (object matching every comparator path in its behavior), `source` (`prod` | `test` | `hand`).\n\n"
        + _protocol_io_schema_doc()
        + f"### 4. `specs/{feature_id}/runner.yaml`\n"
        f"- Keys: `source` (entry file/jar, resolved relative to repo root or `runner.yaml` `root`), `root` (working directory for execution, e.g. `.` or monorepo subproject `services/order-app`), optional `build` (command list or string run automatically when `source` is missing or stale, e.g. `[\"mvn\", \"-B\", \"-DskipTests\", \"package\"]`), optional `build_cwd` (defaults to `root`; set to `.` for root multi-module builds like `mvn -B -pl services/order-app -am -DskipTests package`), optional `build_timeout` (seconds, default `600`), optional `interpreter` (command prefix list), `protocol` (`cli` | `http` | `kafka`), `commands` / `routes` / `topics`, `serve_args`, `port_env`, `health_path`, `startup_timeout`, `bootstrap_env`, `drain_timeout`, `settle_ms`, `exit_mode`.\n"
        f"- **Monorepo & compiled artifacts (Java JAR / Go / Rust)**:\n"
        f"  - For a monorepo subproject (e.g. `services/order-app`), set `root: services/order-app` so traces and relative fixtures execute inside that subproject directory, and scope `boundary.yaml` / `behaviors.yaml` strictly to that subproject.\n"
        f"  - Whenever `source` is a gitignored build artifact (like `target/app.jar` or `build/libs/app.jar`), you **MUST** declare `build:` in `runner.yaml`! Clean-tree verification (`bp gate --checkout-head`) exports a fresh `git archive` without untracked files and relies on `runner.yaml`'s `build:` command to produce the artifact.\n"
        f"- **External dependencies, scenarios & integration-test adapter (P1)**:\n"
        f"  - `services`: optional list of existing simulators/daemons started before and stopped after each trace (`name`, `command`, optional `cwd`, `env`, `port_env`, `url_env`, `health_path`, `ready_tcp`, `startup_timeout`, `stop_timeout`).\n"
        f"  - `env` / `scenarios`: define base `env:` and named scenario profiles (`enabled`, `disabled`, `failure`) under `scenarios:` with per-profile `env:`, `args:`, and `services:` overrides; select per trace via `trace.env.scenario` (plus optional `trace.env.env` / `trace.env.args` / `trace.env.services`).\n"
        f"  - `adapter` / `test_command` / `report_path` / `test_behaviors`: reuse existing JUnit/Maven/Gradle/pytest integration tests as a fail-closed `test-adapter:<feature>` gate check.\n"
        f"- **Multi-protocol applications**:\n"
        f"  - Declare **every** upstream protocol (`cli`, `http`, `kafka`) exposed by the application under `boundary.faces.upstream`, and every external dependency under `boundary.faces.downstream` (`http`, `kafka`).\n"
        f"  - To verify multiple protocols in one feature slice, **omit** `protocol:` in `runner.yaml` so `bpack` routes each trace by its `inbound` shape (`argv` -> `cli`, `method`/`path` or `requests` -> `http`, `topic` or `messages` -> `kafka`), and include all matching surface lists (`commands`, `routes`, `topics`) in `runner.yaml` (required for non-Python runners; Python runners auto-scan each active protocol when omitted).\n"
        f"  - To scope a feature slice to a single protocol on a shared multi-protocol boundary, set `protocol: cli|http|kafka` explicitly in `runner.yaml`.\n"
        f"  - Every declared HTTP operation and Kafka topic must have at least one corpus trace, and every declared outcome must have at least one corpus trace.\n"
        f"- **Language-specific guidance**:\n"
        f"  - Python CLI: `source: src/app.py`, `root: .` (defaults to `python`).\n"
        f"  - Java CLI (JAR): `root: .` (or subproject dir), `build: [\"mvn\", \"-B\", \"-DskipTests\", \"package\"]`, `source: target/app.jar`, `interpreter: [\"java\", \"-jar\"]`, `commands: [...]`.\n"
        f"  - Java / Spring Boot HTTP service (single repo or monorepo subproject): `root: services/order-app`, `build: [\"mvn\", \"-B\", \"-DskipTests\", \"package\"]` (or `build_cwd: .` with `[\"mvn\", \"-B\", \"-pl\", \"services/order-app\", \"-am\", \"-DskipTests\", \"package\"]`), `source: target/order-app.jar`, `interpreter: [\"java\", \"-jar\"]`, `protocol: http`, `port_env: SERVER_PORT`, `health_path: /actuator/health`, `startup_timeout: 60`, `routes: [...]`.\n\n"
        f"### 5. `changes/CHG-*.yaml`\n"
        f"- **Mandatory top-level keys**: `change` (e.g. `CHG-1`), `pack` (must equal `<pack>@<version>` from `behaviors.yaml`), `boundary` (must equal `<system>@<version>` from `behaviors.yaml`), `behaviors` (non-empty list of unique `BEH-*` IDs from `behaviors.yaml`), `status` (`proposed` before human approval).\n"
        f"- Recommended keys: `reason`, `owner`, `declared_at` (`YYYY-MM-DD`).\n\n"
        f"## Valid Worked Example\n\n"
        f"`specs/systems/app.boundary.yaml`:\n"
        f"```yaml\n"
        f"system: app\n"
        f"version: 1\n"
        f"owner: team\n"
        f"declared_at: '2026-01-01'\n"
        f"faces:\n"
        f"  upstream:\n"
        f"    - protocol: cli\n"
        f"      operations: [run]\n"
        f"      auth: none\n"
        f"  user:\n"
        f"    - surface: terminal\n"
        f"      observables: [exit_code, stdout, stderr]\n"
        f"  downstream: []\n"
        f"outcomes:\n"
        f"  ok: exits 0 with expected output\n"
        f"state:\n"
        f"  files:\n"
        f"    mode: read-only\n"
        f"    paths: per trace\n"
        f"    reset: none\n"
        f"env:\n"
        f"  clock:\n"
        f"    mode: real\n"
        f"  network: none\n"
        f"comparators:\n"
        f"  - path: exit_code\n"
        f"    mode: exact\n"
        f"  - path: stdout\n"
        f"    mode: exact\n"
        f"  - path: stderr\n"
        f"    mode: exact\n"
        f"exclude: []\n"
        f"unknowns: []\n"
        f"```\n\n"
        f"`specs/{feature_id}/behaviors.yaml`:\n"
        f"```yaml\n"
        f"pack: app/cli\n"
        f"version: 1\n"
        f"boundary: app@1\n"
        f"owner: team\n"
        f"updated_at: '2026-01-01'\n"
        f"behaviors:\n"
        f"  - id: BEH-1\n"
        f"    title: basic echo behavior\n"
        f"    requirements: [FR-001]\n"
        f"    examples: [TR-0001]\n"
        f"    given: a single argument\n"
        f"    when: invoked with run\n"
        f"    then: prints the expected output and exits 0\n"
        f"    comparators: [exit_code, stdout, stderr]\n"
        f"    invariants: []\n"
        f"    since: app/cli@1\n"
        f"```\n\n"
        f"`specs/{feature_id}/corpus.jsonl`:\n"
        f"```json\n"
        f"{{\"id\": \"TR-0001\", \"behavior\": \"BEH-1\", \"boundary\": \"app@1\", \"outcome\": \"ok\", \"inbound\": {{\"argv\": [\"hello\"]}}, \"state\": {{\"paths\": []}}, \"env\": {{\"clock\": \"2026-01-01T00:00:00Z\"}}, \"outbound\": {{\"exit_code\": 0, \"stdout\": \"hello\\n\", \"stderr\": \"\"}}, \"source\": \"hand\"}}\n"
        f"```\n\n"
        f"`specs/{feature_id}/runner.yaml`:\n"
        f"```yaml\n"
        f"source: {source_example}\n"
        f"root: .\n"
        f"commands: [run]\n"
        f"```\n\n"
        f"`changes/CHG-1.yaml`:\n"
        f"```yaml\n"
        f"change: CHG-1\n"
        f"pack: app/cli@1\n"
        f"boundary: app@1\n"
        f"behaviors: [BEH-1]\n"
        f"reason: adopt baseline for {feature_id}\n"
        f"owner: team\n"
        f"status: proposed\n"
        f"declared_at: '2026-01-01'\n"
        f"```\n"
    )
