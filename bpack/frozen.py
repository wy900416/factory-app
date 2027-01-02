"""Frozen behavior suites: model, generation, execution, and change audit."""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
import tempfile
from collections.abc import Iterable, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from bpack.classify import Change
from bpack.compare import Difference, behavior_comparators_map, compare
from bpack.corpus import CorpusError, Trace, load_corpus, select_traces
from bpack.runner import run_traces
from bpack.validate import boundary_id, validate

GENERATOR = "engine.frozen.generator@1"
FILES = ("boundary.json", "pack.json", "cases.json", "corpus.jsonl")
ROOT_MARKER = ".bp-root"
IMPLEMENTATION_KEYS = ("source", "implementation", "runner")


class SuiteError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


def _default(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(f"not JSON-serializable: {type(value).__name__}")


def canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=_default)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def slug(pack_id: str, version) -> str:
    return f"{pack_id.replace('/', '.')}@{version}"


def suite_hash(manifest: dict) -> str:
    body = {
        "suite": manifest["suite"],
        "pack": manifest["pack"],
        "boundary": manifest["boundary"],
        "generator": manifest["generator"],
        "files": manifest["files"],
    }
    if manifest.get("requires"):
        body["requires"] = manifest["requires"]
    return sha256_text(canonical_json(body))


@dataclass(frozen=True)
class Case:
    behavior: str
    trace: str
    since: int | str | None = None
    verifier: str = "trace"


@dataclass(frozen=True)
class Suite:
    path: Path
    manifest: dict
    boundary: dict
    pack: dict
    cases: tuple[Case, ...]
    traces: tuple[Trace, ...]
    requires: dict[str, str] = field(default_factory=dict)
    _trace_index: dict[str, Trace] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_trace_index", {trace.id: trace for trace in self.traces})

    @property
    def suite_id(self) -> str:
        return self.manifest["suite"]

    def resolve_root(self, root: str | Path | None = None) -> Path:
        if root is None:
            return self.path if self.requires else Path(".")
        base = Path(root).resolve()
        missing = [
            rel for rel in (self.requires or {})
            if rel != ROOT_MARKER and not (base / rel).is_file()
        ]
        if missing:
            raise SuiteError([f"missing fixture: {rel} (under {base})" for rel in sorted(missing)])
        return base

    @contextmanager
    def execution_root(self, root: str | Path | None = None):
        if root is not None or not self.requires:
            yield self.resolve_root(root)
            return

        with tempfile.TemporaryDirectory(prefix="bp-suite-") as tmp:
            base = Path(tmp)
            for relative in sorted(self.requires):
                if relative == ROOT_MARKER:
                    continue
                source = self.path / relative
                target = base / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
            env = self.boundary.get("env") or {}
            if str(env.get("git") or "").casefold() == "present":
                (base / ".git").mkdir()
            yield base

    def trace(self, trace_id: str) -> Trace:
        found = self._trace_index.get(trace_id)
        if found is None:
            raise SuiteError([f"trace {trace_id!r} is not in the suite corpus"])
        return found

    @property
    def behavior_ids(self) -> set[str]:
        return {case.behavior for case in self.cases}


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SuiteError([f"{path}: {exc}"]) from exc
    except json.JSONDecodeError as exc:
        raise SuiteError([f"{path}: invalid JSON ({exc.msg})"]) from exc
    if not isinstance(value, dict):
        raise SuiteError([f"{path}: expected an object"])
    return value


def load_suite(path: str | Path) -> Suite:
    root = Path(path)
    errors: list[str] = []
    manifest = _read_json(root / "manifest.json")

    for key in ("suite", "pack", "boundary", "generator", "created_at", "files", "suite_hash"):
        if key not in manifest:
            errors.append(f"{root}/manifest.json: missing `{key}`")
    if errors:
        raise SuiteError(errors)

    files = manifest["files"]
    if not isinstance(files, dict) or set(files) != set(FILES):
        raise SuiteError([f"{root}/manifest.json: files must list exactly {list(FILES)}"])

    for name in FILES:
        file_path = root / name
        if not file_path.is_file():
            errors.append(f"{root}: missing {name}")
        elif sha256_file(file_path) != files[name]:
            errors.append(f"{root}/{name}: sha256 does not match the manifest")

    requires = manifest.get("requires")
    if requires is None:
        requires = {}
    elif not isinstance(requires, dict):
        errors.append(f"{root}/manifest.json: `requires` must be a mapping")
        requires = {}
    else:
        for relative, digest in sorted(requires.items()):
            if not isinstance(relative, str) or not relative or not isinstance(digest, str):
                errors.append(f"{root}/manifest.json: invalid requires entry {relative!r}")
                continue
            candidate = Path(relative)
            if candidate.is_absolute() or ".." in candidate.parts:
                errors.append(f"{root}/manifest.json: unsafe requires path {relative!r}")
                continue
            fixture = root / relative
            if not fixture.is_file():
                errors.append(f"{root}: missing fixture: {relative}")
            elif sha256_file(fixture) != digest:
                errors.append(f"{root}/{relative}: fixture hash does not match the manifest")
        if requires and ROOT_MARKER not in requires:
            errors.append(f"{root}/manifest.json: self-contained suite needs {ROOT_MARKER!r}")
    if errors:
        raise SuiteError(errors)

    actual = suite_hash(manifest)
    if actual != manifest["suite_hash"]:
        raise SuiteError([f"{root}: suite_hash mismatch (manifest {manifest['suite_hash']}, actual {actual})"])

    boundary = _read_json(root / "boundary.json")
    pack = _read_json(root / "pack.json")
    cases_doc = _read_json(root / "cases.json")
    case_rows = cases_doc.get("cases")
    if not isinstance(case_rows, list) or not case_rows:
        raise SuiteError([f"{root}/cases.json: cases must be a non-empty list"])
    try:
        corpus_text = (root / "corpus.jsonl").read_text(encoding="utf-8")
    except OSError as exc:
        raise SuiteError([f"{root}/corpus.jsonl: {exc}"]) from exc
    try:
        traces = load_corpus(
            f"{root}/corpus.jsonl", boundary=boundary, pack=pack,
            text=corpus_text, check_paths=False,
        )
    except CorpusError as exc:
        raise SuiteError([f"{root}/corpus.jsonl: {e}" for e in exc.errors]) from exc

    behaviors = {behavior["id"]: behavior for behavior in pack.get("behaviors") or []}
    by_id = {trace.id: trace for trace in traces}
    cases: list[Case] = []
    seen: set[str] = set()
    for index, row in enumerate(case_rows):
        where = f"{root}/cases.json[{index}]"
        if not isinstance(row, dict) or not row.get("behavior") or not row.get("trace"):
            errors.append(f"{where}: need behavior and trace")
            continue
        behavior = behaviors.get(row["behavior"])
        if behavior is None:
            errors.append(f"{where}: unknown behavior {row['behavior']!r}")
            continue
        row_verifier = str(row.get("verifier") or "trace").strip().lower()
        if row_verifier == "test-adapter":
            expected_tests = {f"test:{str(t).strip()}" for t in _behavior_tests(behavior)}
            if row["trace"] not in expected_tests:
                errors.append(f"{where}: mapped test case {row['trace']!r} is not declared in behavior {row['behavior']!r}")
                continue
        else:
            trace = by_id.get(row["trace"])
            if trace is None:
                errors.append(f"{where}: trace {row['trace']!r} is not in the corpus")
                continue
            if trace.behavior != row["behavior"]:
                errors.append(f"{where}: trace {row['trace']!r} belongs to {trace.behavior!r}")
                continue
        if row.get("since") != behavior.get("since"):
            errors.append(f"{where}: since {row.get('since')!r} does not match behavior.since {behavior.get('since')!r}")
        if row["trace"] in seen:
            errors.append(f"{where}: duplicate trace {row['trace']!r}")
        seen.add(row["trace"])
        cases.append(Case(row["behavior"], row["trace"], row.get("since"), row_verifier))

    covered = {case.behavior for case in cases}
    for behavior in behaviors:
        if behavior not in covered:
            errors.append(f"{root}: behavior {behavior!r} has no case")

    if errors:
        raise SuiteError(errors)
    return Suite(root, manifest, boundary, pack, tuple(cases), tuple(traces), requires)


def sanitize_boundary(boundary: dict) -> dict:
    doc = copy.deepcopy(boundary)
    for key in IMPLEMENTATION_KEYS:
        doc.pop(key, None)
    for face in (doc.get("faces") or {}).get("upstream") or []:
        if isinstance(face, dict):
            face.pop("entry", None)
    return doc


def sanitize_pack(pack: dict) -> dict:
    doc = copy.deepcopy(pack)
    for key in IMPLEMENTATION_KEYS:
        doc.pop(key, None)
    for behavior in doc.get("behaviors") or []:
        if isinstance(behavior, dict):
            behavior.pop("requirements", None)
    return doc


def collect_required_files(traces, root: str | Path) -> dict[str, Path]:
    root = Path(root).resolve()
    required: dict[str, Path] = {}
    for trace in traces:
        declared = list(trace.state_paths) + [
            ref for ref in trace.state_stores.values() if ref != "empty"
        ]
        for relative in declared:
            candidate = Path(relative)
            if candidate.is_absolute():
                raise SuiteError([f"trace {trace.id}: state path must be relative: {relative!r}"])
            resolved = (root / candidate).resolve()
            try:
                rel = resolved.relative_to(root).as_posix()
            except ValueError as exc:
                raise SuiteError([f"trace {trace.id}: state path escapes the root: {relative!r}"]) from exc
            if rel in ("", "."):
                raise SuiteError([
                    f"trace {trace.id}: state path must name a fixture, not the repository root"
                ])
            if not resolved.exists():
                raise SuiteError([f"trace {trace.id}: missing fixture: {relative}"])
            if resolved.is_file():
                required[rel] = resolved
            elif resolved.is_dir():
                for child in sorted(resolved.rglob("*")):
                    if child.is_file() and "__pycache__" not in child.parts and ".git" not in child.parts:
                        required[child.relative_to(root).as_posix()] = child
            else:
                raise SuiteError([f"trace {trace.id}: unsupported state path: {relative!r}"])
    return required


def capture_fixtures(traces, root: str | Path, out_dir: str | Path) -> dict[str, str]:
    required = collect_required_files(traces, root)
    out_dir = Path(out_dir)
    requires: dict[str, str] = {}
    for relative, source in sorted(required.items()):
        target = out_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        requires[relative] = sha256_file(target)
    marker = out_dir / ROOT_MARKER
    marker.write_text("", encoding="utf-8", newline="\n")
    requires[ROOT_MARKER] = sha256_file(marker)
    return requires


def _behavior_is_test(behavior: dict) -> bool:
    ev = behavior.get("evidence")
    if isinstance(ev, dict):
        return str(ev.get("kind") or "").strip().lower() == "test"
    return str(behavior.get("verifier") or "trace").strip().lower() == "test-adapter"


def _behavior_tests(behavior: dict) -> list[str]:
    ev = behavior.get("evidence")
    raw = ev.get("tests") if isinstance(ev, dict) and "tests" in ev else behavior.get("tests")
    if not isinstance(raw, list):
        return []
    return [str(t).strip() for t in raw if isinstance(t, str) and str(t).strip()]


def _behavior_tag(behavior: dict) -> str | None:
    ev = behavior.get("evidence")
    if isinstance(ev, dict) and ev.get("tag"):
        return str(ev["tag"]).strip()
    if behavior.get("tag"):
        return str(behavior["tag"]).strip()
    return None


def _behavior_examples(behavior: dict) -> list[str]:
    ev = behavior.get("evidence")
    raw = ev.get("examples") if isinstance(ev, dict) and "examples" in ev else behavior.get("examples")
    if not isinstance(raw, list):
        return []
    return [str(e) for e in raw if isinstance(e, str) and e]


def _selector_matches_case_id(selector: str, case_id: str) -> bool:
    """Match a class-level or Class#method selector against a normalized `Class#method` case id."""
    sel = selector.strip()
    if not sel:
        return False
    if "#" in case_id:
        tc_cls, tc_method = case_id.rsplit("#", 1)
    else:
        tc_cls, tc_method = case_id, ""

    if "#" in sel or "::" in sel:
        sep = "#" if "#" in sel else "::"
        s_cls, s_method = sel.rsplit(sep, 1)
        s_cls = s_cls.strip().replace("/", ".").removesuffix(".java").removesuffix(".py").removesuffix(".ts")
        s_method = s_method.strip()
        simple = s_cls.rsplit(".", 1)[-1]
        cls_ok = (
            tc_cls == s_cls
            or tc_cls == simple
            or tc_cls.endswith("." + simple)
            or tc_cls.endswith("$" + simple)
            or tc_cls.endswith("." + s_cls)
        )
        if not cls_ok:
            return False
        return (
            tc_method == s_method
            or tc_method.startswith(s_method + "(")
            or tc_method.startswith(s_method + "[")
        )

    s_cls = sel.replace("/", ".").removesuffix(".java").removesuffix(".py").removesuffix(".ts")
    simple = s_cls.rsplit(".", 1)[-1]
    return (
        tc_cls == s_cls
        or tc_cls == simple
        or tc_cls.endswith("." + simple)
        or tc_cls.endswith("$" + simple)
        or tc_cls.endswith("." + s_cls)
    )


def _find_test_file_for_selector(root: Path, selector: str) -> Path | None:
    """Locate the test source file matching a selector path or Java/Kotlin/Python/TS class name."""
    sel = selector.strip().split("#", 1)[0].split("::", 1)[0].strip()
    if not sel:
        return None
    direct = root / sel
    if direct.is_file():
        return direct
    rel_stem = sel.replace(".", "/")
    for prefix in ("", "src/test/java", "src/test/kotlin", "test", "tests"):
        base_dir = (root / prefix) if prefix else root
        for ext in (".java", ".kt", ".py"):
            candidate = base_dir / f"{rel_stem}{ext}"
            if candidate.is_file():
                return candidate
    if "." in sel:
        py_mod_rel = sel.rsplit(".", 1)[0].replace(".", "/")
        for prefix in ("", "tests", "test"):
            base_dir = (root / prefix) if prefix else root
            candidate = base_dir / f"{py_mod_rel}.py"
            if candidate.is_file():
                return candidate
    simple = sel.replace("/", ".").removesuffix(".java").removesuffix(".kt").rsplit(".", 1)[-1]
    for pattern in (
        f"**/src/test/**/{simple}.java",
        f"**/src/test/**/{simple}.kt",
        f"**/src/test/**/{simple}.*",
    ):
        for match in sorted(root.glob(pattern)):
            if match.is_file():
                return match
    return None


def expand_behavior_cases(
    pack: dict,
    *,
    executed_cases: Sequence[str] = (),
    inventory_cases: Sequence[str] = (),
) -> dict[str, dict]:
    """Expand `kind: test` behaviors into `ClassName#methodName` entries for `manifest.json`."""
    universe: list[str] = list(dict.fromkeys([*executed_cases, *inventory_cases]))
    mapped: dict[str, dict] = {}
    for beh in pack.get("behaviors") or []:
        if not isinstance(beh, dict) or not beh.get("id") or not _behavior_is_test(beh):
            continue
        bid = str(beh["id"])
        selectors = _behavior_tests(beh)
        tag = _behavior_tag(beh)
        expanded: list[str] = []
        for sel in selectors:
            matched = [cid for cid in universe if _selector_matches_case_id(sel, cid)]
            if matched:
                expanded.extend(matched)
            elif "#" in sel or "::" in sel:
                expanded.append(sel)
        entry: dict = {
            "selectors": selectors,
            "expanded_cases": sorted(dict.fromkeys(expanded)),
        }
        if tag:
            entry["tag"] = tag
        mapped[bid] = entry
    return mapped


def write_frozen_manifest_v2(
    root: str | Path,
    feature: str,
    pack: dict,
    *,
    contract_commit_base: str = "",
    executed_cases: Sequence[str] = (),
    inventory_cases: Sequence[str] = (),
    extra_tier1_files: Sequence[str] = (),
    out_path: str | Path | None = None,
) -> dict:
    """Write v2 `tests/frozen/manifest.json` with expanded cases and Tier-1 SHA-256 digests.

    `executed_cases_baseline` records the actual live `executed_cases` observed
    at freeze time (never self-referentially copied from `expanded_cases`).
    Fails closed if `kind: test` behaviors exist but `executed_cases` is empty
    or any mapped behavior expands to 0 live executed test methods.
    """
    repo = Path(root).resolve()
    live_baseline = sorted(dict.fromkeys(str(c).strip() for c in executed_cases if str(c).strip()))
    mapped = expand_behavior_cases(
        pack,
        executed_cases=live_baseline,
        inventory_cases=inventory_cases,
    )
    if mapped:
        if not live_baseline:
            raise SuiteError([
                f"{feature}: cannot freeze `kind: test` behaviors without non-empty live `executed_cases` (fail-closed)"
            ])
        live_set = set(live_baseline)
        freeze_errors: list[str] = []
        for bid, info in sorted(mapped.items()):
            exp = info.get("expanded_cases") or []
            if not exp:
                freeze_errors.append(f"{bid}: selectors {info.get('selectors')} matched 0 executed test methods")
            else:
                unexecuted = [c for c in exp if c not in live_set]
                if unexecuted:
                    freeze_errors.append(f"{bid}: expanded test method(s) did not execute at freeze: {unexecuted}")
        if freeze_errors:
            raise SuiteError(freeze_errors)

    digests: dict[str, str] = {}
    for info in mapped.values():
        for sel in info.get("selectors") or ():
            found = _find_test_file_for_selector(repo, sel)
            if found is not None and found.is_file():
                rel = found.resolve().relative_to(repo).as_posix()
                digests[rel] = f"sha256:{sha256_file(found)}"
    for rel_extra in extra_tier1_files:
        p = repo / rel_extra
        if p.is_file():
            rel = p.resolve().relative_to(repo).as_posix()
            digests[rel] = f"sha256:{sha256_file(p)}"
    api_sig = repo / "specs" / feature / "api-signatures.json"
    if api_sig.is_file():
        digests[api_sig.relative_to(repo).as_posix()] = f"sha256:{sha256_file(api_sig)}"

    manifest = {
        "schema_version": 2,
        "feature": feature,
        "pack": f"{pack.get('pack', '')}@{pack.get('version', '')}",
        "contract_commit_base": contract_commit_base,
        "mapped_behaviors": mapped,
        "executed_cases_baseline": live_baseline,
        "tier1_digests": dict(sorted(digests.items())),
    }
    serialized = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if out_path is not None:
        target = Path(out_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(serialized, encoding="utf-8", newline="\n")
        return manifest

    frozen_dir = repo / "tests" / "frozen"
    frozen_dir.mkdir(parents=True, exist_ok=True)
    per_feature_target = frozen_manifest_v2_path(repo, feature)
    per_feature_target.write_text(serialized, encoding="utf-8", newline="\n")

    legacy_target = frozen_dir / "manifest.json"
    legacy_target.write_text(serialized, encoding="utf-8", newline="\n")
    return manifest


def frozen_manifest_v2_path(root: str | Path, feature: str) -> Path:
    return Path(root).resolve() / "tests" / "frozen" / f"{feature}.manifest.json"


def resolve_frozen_manifest_v2(root: str | Path, feature: str) -> dict | None:
    """Load feature-scoped `<feature>.manifest.json`, falling back to legacy `manifest.json` if matching."""
    repo = Path(root).resolve()
    per_feat = frozen_manifest_v2_path(repo, feature)
    if per_feat.is_file():
        return load_frozen_manifest_v2(per_feat)
    legacy = repo / "tests" / "frozen" / "manifest.json"
    if legacy.is_file():
        doc = load_frozen_manifest_v2(legacy)
        if not doc.get("feature") or doc.get("feature") == feature:
            return doc
    return None


def load_frozen_manifest_v2(path: str | Path) -> dict:
    """Load and lightly validate a v2 `tests/frozen/manifest.json`."""
    data = _read_json(Path(path))
    if data.get("schema_version") != 2:
        raise SuiteError([f"{path}: expected schema_version == 2, got {data.get('schema_version')!r}"])
    for key in ("feature", "pack", "mapped_behaviors", "executed_cases_baseline", "tier1_digests"):
        if key not in data:
            raise SuiteError([f"{path}: missing `{key}`"])
    return data


def generate(
    boundary: dict,
    pack: dict,
    corpus_path: str | Path,
    out_dir: str | Path,
    *,
    root: str | Path = ".",
    created_at: str | None = None,
) -> dict:
    errors = validate(boundary, pack)
    if errors:
        raise SuiteError(errors)

    corpus_path = Path(corpus_path)
    if corpus_path.is_file():
        try:
            raw_text = corpus_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SuiteError([f"{corpus_path}: {exc}"]) from exc
    else:
        raw_text = ""
    traces = load_corpus(
        corpus_path, boundary=boundary, pack=pack,
        check_paths=True, root=root, text=raw_text,
    )
    raw_rows = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
    by_id = {trace.id: trace for trace in traces}
    if len(raw_rows) != len(traces):
        raise SuiteError([f"{corpus_path}: raw row count does not match loaded traces"])

    cases: list[dict] = []
    for behavior in pack["behaviors"]:
        if _behavior_is_test(behavior):
            for test_sel in _behavior_tests(behavior):
                cases.append({
                    "behavior": behavior["id"],
                    "trace": f"test:{test_sel}",
                    "verifier": "test-adapter",
                    "since": behavior.get("since"),
                })
            continue
        for example in _behavior_examples(behavior):
            trace = by_id.get(example)
            if trace is None:
                raise SuiteError([f"behavior {behavior['id']!r}: example {example!r} is not in corpus"])
            if trace.behavior != behavior["id"]:
                raise SuiteError([
                    f"behavior {behavior['id']!r}: example {example!r} belongs to {trace.behavior!r}"
                ])
            cases.append({
                "behavior": behavior["id"],
                "trace": example,
                "since": behavior.get("since"),
            })

    out_dir = Path(out_dir)
    if out_dir.exists() and any(out_dir.iterdir()):
        raise SuiteError([
            f"{out_dir}: suite already exists; refusing to overwrite "
            "(bump `version` in behaviors.yaml and update the change scope before freezing a new suite)"
        ])

    boundary_doc = json.loads(canonical_json(sanitize_boundary(boundary)))
    pack_doc = json.loads(canonical_json(sanitize_pack(pack)))
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "boundary.json").write_text(canonical_json(boundary_doc), encoding="utf-8", newline="\n")
    (out_dir / "pack.json").write_text(canonical_json(pack_doc), encoding="utf-8", newline="\n")
    (out_dir / "cases.json").write_text(canonical_json({"cases": cases}), encoding="utf-8", newline="\n")
    (out_dir / "corpus.jsonl").write_text(
        ("\n".join(canonical_json(row) for row in raw_rows) + "\n") if raw_rows else "",
        encoding="utf-8",
        newline="\n",
    )
    requires = capture_fixtures(traces, root, out_dir)

    manifest = {
        "suite": slug(pack["pack"], pack["version"]),
        "pack": f"{pack['pack']}@{pack['version']}",
        "boundary": boundary_id(boundary),
        "generator": GENERATOR,
        "created_at": created_at or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "files": {name: sha256_file(out_dir / name) for name in FILES},
        "requires": requires,
    }
    manifest["suite_hash"] = suite_hash(manifest)
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n",
    )
    return manifest


@dataclass(frozen=True)
class Failure:
    trace: str
    behavior: str
    differences: tuple[Difference, ...]


@dataclass(frozen=True)
class RunResult:
    suite: str
    cases: int
    failures: tuple[Failure, ...]
    total_cases: int | None = None
    actuals: dict[str, dict] = field(default_factory=dict)
    selected: tuple[str, ...] = ()

    def ok(self) -> bool:
        return self.cases > 0 and not self.failures


def run_suite(
    suite: Suite,
    source: str | Path,
    root: str | Path | None = None,
    *,
    interpreter: Sequence[str] | None = None,
    runner_config: dict | None = None,
    env: dict[str, str] | None = None,
    trace_ids: Iterable[str] | str | None = None,
    behaviors: Iterable[str] | str | None = None,
    limit: int | None = None,
    services_root: str | Path | None = None,
) -> RunResult:
    trace_suite_cases = [case for case in suite.cases if case.verifier != "test-adapter"]
    adapter_suite_cases = [case for case in suite.cases if case.verifier == "test-adapter"]
    if not trace_suite_cases and adapter_suite_cases and not trace_ids:
        wanted_behs = (
            {str(b).strip() for b in ([behaviors] if isinstance(behaviors, str) else behaviors) if str(b).strip()}
            if behaviors
            else None
        )
        matched_adapter = [
            c for c in adapter_suite_cases
            if wanted_behs is None or c.behavior in wanted_behs
        ]
        if limit is not None:
            matched_adapter = matched_adapter[:limit]
        if not matched_adapter:
            raise SuiteError(["0 frozen cases selected/executed (fail-closed)"])
        return RunResult(
            suite.suite_id,
            len(matched_adapter),
            (),
            total_cases=len(suite.cases),
            actuals={},
            selected=tuple(c.trace for c in matched_adapter),
        )

    ordered = [suite.trace(case.trace) for case in trace_suite_cases]
    selected = select_traces(
        ordered,
        trace_ids=trace_ids,
        behaviors=behaviors,
        limit=limit,
        known_behaviors=suite.behavior_ids,
    )
    selected_ids = {trace.id for trace in selected}
    cases = [case for case in trace_suite_cases if case.trace in selected_ids]
    if not cases:
        raise SuiteError(["0 frozen cases selected/executed (fail-closed)"])
    by_id = {trace.id: trace for trace in selected}
    with suite.execution_root(root) as base:
        actuals = run_traces(
            source,
            selected,
            base,
            boundary=suite.boundary,
            command_prefix=interpreter,
            env=env,
            runner_config=runner_config,
            services_root=services_root,
        )
    comparators = suite.boundary["comparators"]
    beh_comps = behavior_comparators_map(suite.boundary, suite.pack)
    failures: list[Failure] = []
    for case in cases:
        trace = by_id[case.trace]
        active_comps = beh_comps.get(case.behavior, comparators)
        differences = tuple(compare(trace.outbound, actuals[trace.id], active_comps))
        if differences:
            failures.append(Failure(case.trace, case.behavior, differences))
    return RunResult(
        suite.suite_id,
        len(cases),
        tuple(failures),
        total_cases=len(suite.cases),
        actuals=actuals,
        selected=tuple(case.trace for case in cases),
    )


@dataclass
class AuditResult:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    changed_behaviors: set[str] = field(default_factory=set)
    comparator_changes: list[str] = field(default_factory=list)

    def ok(self) -> bool:
        return not self.errors


def _case_map(suite: Suite) -> dict[str, tuple[str, object]]:
    return {case.trace: (case.behavior, case.since) for case in suite.cases}


def _trace_map(suite: Suite) -> dict[str, str]:
    return {trace.id: canonical_json(asdict(trace)) for trace in suite.traces}


def _comparator_map(suite: Suite) -> dict[str, str]:
    return {
        spec.get("path"): canonical_json(spec)
        for spec in suite.boundary.get("comparators") or []
        if isinstance(spec, dict) and spec.get("path")
    }


def _behavior_map(suite: Suite) -> dict[str, str]:
    return {
        behavior["id"]: canonical_json(behavior)
        for behavior in suite.pack.get("behaviors") or []
        if isinstance(behavior, dict) and behavior.get("id")
    }


def audit_suite_change(old_dir: str | Path, new_dir: str | Path, change: Change | None = None) -> AuditResult:
    old = load_suite(old_dir)
    new = load_suite(new_dir)
    result = AuditResult()

    if new.path.parent.name == "frozen" and new.path.parent.parent.name == "tests":
        if new.path.name != new.suite_id:
            result.errors.append(
                f"new suite at {new.path} is named {new.path.name!r}, but its manifest suite is {new.suite_id!r}"
            )
    if change is not None and change.pack != new.manifest["pack"]:
        result.errors.append(
            f"change {change.change} targets pack {change.pack}, but new suite is {new.manifest['pack']}"
        )

    if old.manifest["pack"] != new.manifest["pack"]:
        if change is None or not change.approved or change.pack != new.manifest["pack"]:
            result.errors.append(
                f"pack changed from {old.manifest['pack']} to {new.manifest['pack']} without accepted change"
            )
    if old.manifest["boundary"] != new.manifest["boundary"]:
        if change is None or not change.approved or change.boundary != new.manifest["boundary"]:
            result.errors.append(
                f"boundary changed from {old.manifest['boundary']} to {new.manifest['boundary']} without accepted change"
            )

    old_cases, new_cases = _case_map(old), _case_map(new)
    for trace in sorted(set(old_cases) - set(new_cases)):
        behavior = old_cases[trace][0]
        result.changed_behaviors.add(behavior)
        result.errors.append(f"case {trace} ({behavior}) was removed; removing a case is weakening")
    for trace in sorted(set(new_cases) - set(old_cases)):
        result.changed_behaviors.add(new_cases[trace][0])
        result.warnings.append(f"case {trace} ({new_cases[trace][0]}) was added")

    old_traces, new_traces = _trace_map(old), _trace_map(new)
    for trace in sorted(set(old_cases) & set(new_cases)):
        if old_traces.get(trace) != new_traces.get(trace) or old_cases[trace] != new_cases[trace]:
            result.changed_behaviors.add(old_cases[trace][0])

    old_behaviors, new_behaviors = _behavior_map(old), _behavior_map(new)
    for behavior in sorted(set(old_behaviors) & set(new_behaviors)):
        if old_behaviors[behavior] != new_behaviors[behavior]:
            result.changed_behaviors.add(behavior)
    result.changed_behaviors.update(set(old_behaviors) ^ set(new_behaviors))

    old_comparators, new_comparators = _comparator_map(old), _comparator_map(new)
    for path in sorted(set(old_comparators) - set(new_comparators)):
        result.comparator_changes.append(path)
        result.errors.append(f"comparator {path!r} was removed; that is weakening")
    for path in sorted(set(old_comparators) & set(new_comparators)):
        if old_comparators[path] != new_comparators[path]:
            result.comparator_changes.append(path)
            result.errors.append(f"comparator {path!r} changed; comparator changes require review")
    for path in sorted(set(new_comparators) - set(old_comparators)):
        result.comparator_changes.append(path)
        result.warnings.append(f"comparator {path!r} was added")

    if result.changed_behaviors:
        if change is None:
            result.errors.append(
                f"suite changed for {sorted(result.changed_behaviors)} without a change record"
            )
        elif not change.approved:
            result.errors.append(f"change {change.change} is {change.status}, not accepted")
        else:
            uncovered = result.changed_behaviors - set(change.behaviors)
            if uncovered:
                result.errors.append(f"change {change.change} does not cover {sorted(uncovered)}")
    return result
