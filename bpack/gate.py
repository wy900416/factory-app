"""Unified fail-closed verification gate (`bp gate`)."""

from __future__ import annotations

import io
import subprocess
import tarfile
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from bpack.check import evaluate_check
from bpack.classify import ChangeError, ClassificationError, DeviationError, change_from_dict
from bpack.compare import ComparatorError
from bpack.contracts import (
    ContractError,
    check_contracts,
    discover_features,
    load_contract,
    resolve_feature,
)
from bpack.corpus import CorpusError
from bpack.frozen import SuiteError, load_frozen_manifest_v2, load_suite, run_suite
from bpack.protect import build_change_partition_report, report as protection_report
from bpack.runner import RunnerError, ensure_contract_built
from bpack.test_adapter import (
    CONTRACT_RED_ALLOWED_EXCEPTIONS,
    mapped_test_behaviors,
    run_test_adapter,
    trace_verified_behaviors,
)
from bpack.validate import ValidationError, load_yaml, validate

GATE_MODES = ("merge", "contract-red")
ISOLATION_LOCAL_LABEL = "UNISOLATED (dev-only, non-mergeable)"
ISOLATION_CI_LABEL = "ISOLATED"


@dataclass(frozen=True)
class GateCheck:
    name: str
    ok: bool
    detail: str
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "ok": self.ok,
            "detail": self.detail,
            "errors": list(self.errors),
        }


@dataclass(frozen=True)
class GateReport:
    root: str
    base: str | None
    head: str | None
    features: tuple[str, ...]
    checks: tuple[GateCheck, ...] = field(default_factory=tuple)
    mode: str = "merge"
    retry_count: int = 0
    isolation: str = ISOLATION_LOCAL_LABEL
    partitions: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(check.ok for check in self.checks)

    @property
    def tests_passed(self) -> bool:
        test_checks = [
            c for c in self.checks
            if c.name.startswith(("check:", "frozen:", "test-adapter:"))
        ]
        return bool(test_checks) and all(c.ok for c in test_checks)

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else 1

    def to_dict(self) -> dict:
        passed = sum(1 for check in self.checks if check.ok)
        return {
            "root": self.root,
            "base": self.base,
            "head": self.head,
            "mode": self.mode,
            "retry_count": self.retry_count,
            "isolation": self.isolation,
            "ok": self.ok,
            "tests_passed": self.tests_passed,
            "exit_code": self.exit_code,
            "features": list(self.features),
            "summary": {
                "total": len(self.checks),
                "passed": passed,
                "failed": len(self.checks) - passed,
            },
            "partitions": self.partitions,
            "checks": [check.to_dict() for check in self.checks],
        }

    def to_markdown(self) -> str:
        lines = [
            "# Gate report",
            "",
            f"- root: `{self.root}`",
            f"- mode: `{self.mode}`",
            f"- isolation: {self.isolation}",
            f"- retry_count: {self.retry_count}",
            f"- status: {'PASS' if self.ok else 'FAIL'}",
            f"- tests passed: {'YES' if self.tests_passed else 'NO'}",
            f"- features: {', '.join(self.features) or '-'}",
            "",
            "| check | status | detail |",
            "|---|---|---|",
        ]
        for check in self.checks:
            status = "PASS" if check.ok else "FAIL"
            detail = check.detail.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| `{check.name}` | {status} | {detail} |")
        if self.partitions:
            lines.extend([
                "",
                "## Test & mapping change report",
                "",
                f"1. **Tier-1 violations**: {len(self.partitions.get('tier1_violations') or [])}",
                f"2. **Tier-2 unapproved modifications**: {len(self.partitions.get('tier2_unapproved_modifications') or [])}",
                f"3. **Escalation approved test edits**: {len(self.partitions.get('approved_test_edits') or [])}",
                f"4. **Added test/fixture files (Tier-2 A)**: {len(self.partitions.get('added_test_files') or [])}",
            ])
            for path in self.partitions.get("added_test_files") or []:
                lines.append(f"   - `{path}`")
            for entry in self.partitions.get("approved_test_edits") or []:
                lines.append(
                    f"   - approved: `{entry.get('path')}` "
                    f"(behavior: {entry.get('conflict_behavior', '-')}, chg: {entry.get('source_chg', '-')})"
                )
        return "\n".join(lines) + "\n"


def _resolve_path(value: str | Path, root: Path) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else root / path


def _export_git_tree(repo_root: Path, rev: str, dest: Path) -> None:
    verify = subprocess.run(["git", "rev-parse", "--verify", rev], cwd=repo_root, capture_output=True, check=False)
    if verify.returncode != 0:
        raise ValueError(f"unknown git revision {rev!r}")
    archive = subprocess.run(["git", "archive", "--format=tar", rev], cwd=repo_root, capture_output=True, check=False)
    if archive.returncode != 0 or not archive.stdout:
        stderr = archive.stderr.decode("utf-8", "replace").strip()
        raise ValueError(f"failed to export git tree for {rev!r}: {stderr or 'empty archive'}")
    dest_resolved = dest.resolve()
    dest_resolved.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tf:
        for member in tf.getmembers():
            member_path = PurePosixPath(member.name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ValueError(f"unsafe archive member path: {member.name!r}")
            target = (dest_resolved / Path(*member_path.parts)).resolve()
            try:
                target.relative_to(dest_resolved)
            except ValueError as exc:
                raise ValueError(f"archive member escapes destination: {member.name!r}") from exc
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                handle = tf.extractfile(member)
                if handle is None:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(handle.read())
                if member.mode & 0o111:
                    target.chmod(0o755)


def _evaluate_suite_report_merge(
    suite_rep,
    manifest: dict | None,
    *,
    require_manifest: bool = False,
) -> tuple[bool, list[str], str]:
    """Evaluate a normalized `SuiteExecutionReport` under `mode: merge`.

    Fails closed when `require_manifest=True` (any `evidence.kind == 'test'` behavior)
    and `tests/frozen/manifest.json` is absent or invalid, rather than silently skipping.
    Returns `(ok, errors, baseline_note)`.
    """
    errors: list[str] = []
    if not suite_rep.compile_ok:
        errors.append("compilation failed (compile_ok=False)")
    if not suite_rep.report_fresh:
        errors.append("test report is not fresh (report_fresh=False)")
    if suite_rep.exit_code != 0:
        errors.append(f"test command exited with {suite_rep.exit_code}")
    if suite_rep.failed > 0 or suite_rep.errors > 0:
        errors.append(f"{suite_rep.failed} failed, {suite_rep.errors} error(s)")

    if manifest is None:
        if require_manifest:
            errors.append(
                "missing tests/frozen/manifest.json for `kind: test` behaviors (fail-closed; run `bp freeze`)"
            )
            return False, errors, "manifest=missing"
        return (not errors), errors, "manifest=not-required"

    executed_set = set(suite_rep.executed_cases)
    baseline = list(manifest.get("executed_cases_baseline") or [])
    expanded: list[str] = []
    for info in (manifest.get("mapped_behaviors") or {}).values():
        if isinstance(info, dict):
            expanded.extend(str(c) for c in (info.get("expanded_cases") or []))
    required = sorted(set(expanded))
    if require_manifest and not required:
        errors.append("manifest.json contains 0 expanded mapped test cases (fail-closed)")
    missing = [cid for cid in required if cid not in executed_set]
    if missing:
        errors.append(f"missing {len(missing)} frozen expanded_case(s): {missing[0]}")
    if baseline and len(executed_set) < len(baseline):
        errors.append(
            f"executed_cases count regressed ({len(executed_set)} < baseline {len(baseline)})"
        )
    req_set = set(required)
    skipped_mapped = [
        c.case_id for c in suite_rep.cases
        if c.case_id in req_set and c.status == "skipped"
    ]
    if skipped_mapped:
        errors.append(f"mapped test(s) skipped: {', '.join(skipped_mapped)}")
    note = f"manifest=verified({len(required)} mapped, {len(executed_set)}/{len(baseline)} suite cases)"
    return (not errors), errors, note


def _src_main_diff_stats(repo: Path, base: str, head: str) -> tuple[list[str], int]:
    """Return `(changed_src_main_files, total_changed_lines)` between `base` and `head`."""
    proc_names = subprocess.run(
        ["git", "diff", "--name-only", "-z", base, head],
        cwd=str(repo), capture_output=True, check=False,
    )
    if proc_names.returncode != 0:
        return [], 0
    files = [
        p for p in (item.decode("utf-8", "replace") for item in proc_names.stdout.split(b"\0") if item)
        if "/src/main/" in f"/{p.replace(chr(92), '/')}"
    ]
    if not files:
        return [], 0
    proc_num = subprocess.run(
        ["git", "diff", "--numstat", base, head, "--", *files],
        cwd=str(repo), capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    total_lines = 0
    if proc_num.returncode == 0:
        for line in proc_num.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                for tok in parts[:2]:
                    if tok.isdigit():
                        total_lines += int(tok)
    return sorted(files), total_lines


def evaluate_contract_red_suite(
    suite_rep,
    *,
    src_main_files: Sequence[str] = (),
    src_main_lines: int = 0,
    allow_skeleton: bool = True,
    skeleton_max_lines: int = 200,
    skeleton_max_files: int = 10,
    required_cases: Sequence[str] = (),
) -> tuple[bool, list[str], str]:
    """Evaluate a `SuiteExecutionReport` under `mode: contract-red` (Branch A / Branch B).

    Returns `(ok, errors, branch_label)`.
    """
    errors: list[str] = []
    if src_main_files:
        branch = "branch-a-skeleton"
        if not allow_skeleton:
            errors.append(
                f"Branch B forbids src/main edits in Commit 1, got: {', '.join(src_main_files)}"
            )
        if len(src_main_files) > skeleton_max_files:
            errors.append(
                f"skeleton touches {len(src_main_files)} file(s), exceeding limit {skeleton_max_files}"
            )
        if src_main_lines > skeleton_max_lines:
            errors.append(
                f"skeleton diff has {src_main_lines} line(s), exceeding limit {skeleton_max_lines}"
            )
    else:
        branch = "branch-b-no-signature-change"

    if not suite_rep.compile_ok:
        errors.append("compile_ok=False (compilation failed)")
    if not suite_rep.report_fresh:
        errors.append("report_fresh=False (stale report)")
    if not suite_rep.executed_cases:
        errors.append("0 executed test cases (fail-closed)")

    if required_cases:
        req_set = set(required_cases)
        executed_set = set(suite_rep.executed_cases)
        missing = [cid for cid in required_cases if cid not in executed_set]
        if missing:
            errors.append(f"missing {len(missing)} mapped test case(s): {missing[0]}")
        target_cases = [c for c in suite_rep.cases if c.case_id in req_set]
        target_passed = sum(1 for c in target_cases if c.status == "passed")
        target_skipped = sum(1 for c in target_cases if c.status == "skipped")
        target_red = [c for c in target_cases if c.status in ("failed", "error")]
        if target_passed > 0:
            errors.append(
                f"contract-red requires passed == 0 on target mapped test(s), got {target_passed} (false green)"
            )
        if target_skipped > 0:
            errors.append(f"contract-red requires skipped == 0 on target mapped test(s), got {target_skipped}")
        if not missing and not target_red and target_passed == 0 and target_skipped == 0:
            errors.append("contract-red target mapped test(s) did not record a red failure")
        cases_to_check_exc = target_red
    else:
        if suite_rep.passed > 0:
            errors.append(f"contract-red requires passed == 0, got {suite_rep.passed} (false green)")
        if suite_rep.skipped > 0:
            errors.append(f"contract-red requires skipped == 0, got {suite_rep.skipped}")
        cases_to_check_exc = [c for c in suite_rep.cases if c.status in ("failed", "error")]

    for c in cases_to_check_exc:
        short_exc = c.short_exception_type()
        if not short_exc or short_exc not in CONTRACT_RED_ALLOWED_EXCEPTIONS:
            errors.append(
                f"{c.case_id}: disallowed failure exception {c.exception_type!r} "
                f"(allowed: {sorted(CONTRACT_RED_ALLOWED_EXCEPTIONS)})"
            )
    return (not errors), errors, branch


def _run_gate_on_root(
    git_root: Path,
    exec_root: Path,
    *,
    base: str | None = None,
    head: str | None = None,
    allow_inline_chg: bool = False,
    features: Sequence[str] = (),
    mode: str = "merge",
    retry_count: int = 0,
    isolated: bool = False,
) -> GateReport:
    if mode not in GATE_MODES:
        raise ValueError(f"unsupported gate mode {mode!r}; expected one of {GATE_MODES}")
    if not (exec_root / "specs").is_dir():
        raise ValueError(f"{exec_root}: no specs/ directory")

    checks: list[GateCheck] = []
    partitions: dict = {}
    if base:
        protect = protection_report(git_root, base, head or "HEAD", allow_inline_chg=allow_inline_chg)
        partitions = protect.partitions or build_change_partition_report(
            git_root, base, head or "HEAD", allow_inline_chg=allow_inline_chg,
        )
        checks.append(GateCheck(
            name="protect",
            ok=protect.ok(),
            detail=f"{len(protect.errors)} error(s), {len(protect.warnings)} warning(s)",
            errors=tuple(protect.errors),
        ))

    target_dirs: list[Path] = []
    if features:
        for raw_fid in features:
            try:
                target_dirs.append(resolve_feature(exec_root, raw_fid))
            except ContractError as exc:
                checks.append(GateCheck(
                    name=f"contract:{raw_fid}",
                    ok=False,
                    detail=str(exc),
                    errors=(str(exc),),
                ))
    else:
        target_dirs = [d for d in discover_features(exec_root) if (d / "behaviors.yaml").is_file()]

    target_ids = [d.name for d in target_dirs]
    contract_rep = check_contracts(exec_root, target_ids)
    c_errors: list[str] = []
    for feat in contract_rep["features"]:
        for issue in feat["issues"]:
            if issue["level"] == "error":
                c_errors.append(f"{feat['feature']}: {issue['message']}")
    for issue in contract_rep.get("changes") or []:
        if issue["level"] == "error":
            c_errors.append(f"changes: {issue['message']}")
    c_summary = contract_rep["summary"]
    checks.append(GateCheck(
        name="contract-check",
        ok=c_summary["errors"] == 0,
        detail=f"{c_summary['features']} feature(s), {c_summary['errors']} error(s)",
        errors=tuple(c_errors),
    ))

    default_ledger = exec_root / "ledger/known-deviations.yaml"
    known_path = default_ledger if default_ledger.is_file() else None

    verified_features: list[str] = []
    for fdir in target_dirs:
        feature_id = fdir.name
        contract = load_contract(exec_root, fdir)
        if contract is None:
            checks.append(GateCheck(
                name=f"contract:{feature_id}",
                ok=False,
                detail="missing behaviors.yaml/corpus.jsonl",
                errors=(f"{feature_id}: no executable contract",),
            ))
            continue

        verified_features.append(feature_id)
        if contract.errors:
            checks.append(GateCheck(
                name=f"contract:{feature_id}",
                ok=False,
                detail=f"{len(contract.errors)} contract error(s)",
                errors=tuple(contract.errors),
            ))
            continue

        has_trace_behs = bool(trace_verified_behaviors(contract.pack))
        has_adapter_behs = bool(mapped_test_behaviors(contract.pack))

        if not contract.source and has_trace_behs:
            checks.append(GateCheck(
                name=f"contract:{feature_id}",
                ok=False,
                detail="missing runner.yaml source",
                errors=(f"{feature_id}: runner.yaml must declare `source`",),
            ))
            continue

        run_root = contract.resolve_run_root(exec_root)
        if contract.source:
            try:
                source_path = ensure_contract_built(contract, exec_root)
            except (RunnerError, ContractError, OSError, ValueError) as exc:
                checks.append(GateCheck(
                    name=f"build:{feature_id}",
                    ok=False,
                    detail=str(exc),
                    errors=(str(exc),),
                ))
                continue
            if has_trace_behs and not source_path.is_file():
                checks.append(GateCheck(
                    name=f"contract:{feature_id}",
                    ok=False,
                    detail=f"missing runner.yaml source file: {contract.source}",
                    errors=(f"{feature_id}: source file not found: {contract.source}",),
                ))
                continue
        else:
            source_path = run_root

        boundary = contract.boundary if contract.boundary is not None else load_yaml(contract.boundary_path)
        pack = contract.pack
        val_errors = validate(boundary, pack)
        if val_errors:
            checks.append(GateCheck(
                name=f"check:{feature_id}",
                ok=False,
                detail=f"validation failed: {len(val_errors)} error(s)",
                errors=tuple(val_errors),
            ))
            continue

        runner_cfg = contract.runner_config()
        if mode == "merge":
            try:
                outcome = evaluate_check(
                    boundary,
                    pack,
                    contract.corpus_path,  # type: ignore[arg-type]
                    source=source_path,
                    interpreter=contract.interpreter,
                    runner_config=runner_cfg or None,
                    root=run_root,
                    known_deviations_path=known_path,
                )
                summary = outcome.report.summary()
                errs = tuple(
                    f"{res.trace_id} ({res.behavior}): {res.klass}"
                    for res in outcome.report.results
                    if res.klass == "regression"
                )
                checks.append(GateCheck(
                    name=f"check:{feature_id}",
                    ok=outcome.report.exit_code == 0,
                    detail=(
                        f"{summary['clean']} clean, {summary['regression']} regression, "
                        f"{summary['known deviation']} known deviation"
                    ),
                    errors=errs,
                ))
            except (
                ValidationError, CorpusError, ChangeError, ClassificationError,
                ComparatorError, DeviationError, RunnerError, OSError, ValueError,
            ) as exc:
                checks.append(GateCheck(name=f"check:{feature_id}", ok=False, detail=str(exc), errors=(str(exc),)))

            suite_path = contract.suite_path(exec_root)
            suite_label = contract.suite_name or feature_id
            if not suite_path or not suite_path.is_dir():
                checks.append(GateCheck(
                    name=f"frozen:{suite_label}",
                    ok=False,
                    detail=f"missing frozen suite at {suite_path}",
                    errors=(f"no frozen suite at {suite_path}",),
                ))
            else:
                try:
                    loaded_suite = load_suite(suite_path)
                    exec_root_suite = None if loaded_suite.requires else run_root
                    res = run_suite(
                        loaded_suite,
                        source_path,
                        exec_root_suite,
                        interpreter=contract.interpreter,
                        runner_config=runner_cfg or None,
                        services_root=run_root,
                    )
                    checks.append(GateCheck(
                        name=f"frozen:{loaded_suite.suite_id}",
                        ok=res.ok(),
                        detail=f"{res.cases - len(res.failures)}/{res.cases} case(s) pass",
                        errors=tuple(
                            f"{f.trace} {f.behavior}: {f.differences[0].detail}"
                            for f in res.failures
                        ),
                    ))
                except (SuiteError, RunnerError, ValueError, OSError) as exc:
                    checks.append(GateCheck(name=f"frozen:{suite_label}", ok=False, detail=str(exc), errors=(str(exc),)))

        if contract.runner.get("test_command") or has_adapter_behs:
            ta_rep = run_test_adapter(contract, exec_root, retry_count=retry_count)
            suite_rep = ta_rep.to_suite_report()
            manifest_v2: dict | None = None
            mf_path = exec_root / "tests" / "frozen" / "manifest.json"
            if mf_path.is_file():
                try:
                    manifest_v2 = load_frozen_manifest_v2(mf_path)
                except SuiteError:
                    manifest_v2 = None

            if mode == "merge":
                merge_ok, merge_errs, mf_note = _evaluate_suite_report_merge(
                    suite_rep,
                    manifest_v2,
                    require_manifest=has_adapter_behs,
                )
                case_errs = [
                    f"{c.classname}.{c.name}: {c.detail}"
                    for c in ta_rep.cases
                    if c.status in ("failed", "error")
                ]
                combined_ta_errs = [*ta_rep.audit_errors, *merge_errs, *case_errs]
                ta_ok = ta_rep.ok and merge_ok
                if not combined_ta_errs and not ta_ok:
                    combined_ta_errs.append(ta_rep.detail)
                checks.append(GateCheck(
                    name=f"test-adapter:{feature_id}",
                    ok=ta_ok,
                    detail=f"{ta_rep.detail} [{mf_note}]",
                    errors=tuple(dict.fromkeys(combined_ta_errs)),
                ))
            else:
                src_files, src_lines = _src_main_diff_stats(git_root, base, head or "HEAD") if base else ([], 0)
                req_cases: list[str] = []
                if manifest_v2 and isinstance(manifest_v2.get("mapped_behaviors"), dict):
                    mapped_behs = manifest_v2["mapped_behaviors"]
                    pack_ref = f"{pack.get('pack', '')}@{pack.get('version', '')}"
                    chg_behs: set[str] = set()
                    changes_dir = exec_root / "changes"
                    if changes_dir.is_dir():
                        for chg_f in sorted(changes_dir.glob("CHG-*.y*ml")):
                            try:
                                chg_obj = change_from_dict(load_yaml(chg_f))
                            except Exception:  # noqa: BLE001
                                continue
                            if chg_obj.pack == pack_ref and chg_obj.status in ("accepted", "proposed"):
                                chg_behs.update(chg_obj.behaviors)
                    scoped_ids = sorted(chg_behs & set(mapped_behs)) if (chg_behs & set(mapped_behs)) else sorted(mapped_behs)
                    for bid in scoped_ids:
                        info = mapped_behs.get(bid)
                        if isinstance(info, dict):
                            req_cases.extend(str(c) for c in (info.get("expanded_cases") or []))
                    req_cases = sorted(dict.fromkeys(req_cases))
                elif has_adapter_behs:
                    checks.append(GateCheck(
                        name=f"test-adapter:{feature_id}",
                        ok=False,
                        detail="missing tests/frozen/manifest.json for contract-red",
                        errors=("missing tests/frozen/manifest.json for `kind: test` contract-red check",),
                    ))
                    continue
                red_ok, red_errs, branch_label = evaluate_contract_red_suite(
                    suite_rep,
                    src_main_files=src_files,
                    src_main_lines=src_lines,
                    required_cases=req_cases,
                )
                checks.append(GateCheck(
                    name=f"test-adapter:{feature_id}",
                    ok=red_ok,
                    detail=(
                        f"contract-red ({branch_label}): {suite_rep.failed + suite_rep.errors} red, "
                        f"{suite_rep.passed} passed, {suite_rep.skipped} skipped"
                    ),
                    errors=tuple(red_errs),
                ))

    return GateReport(
        root=str(git_root),
        base=base,
        head=head if (base or head) else None,
        features=tuple(verified_features),
        checks=tuple(checks),
        mode=mode,
        retry_count=retry_count,
        isolation=ISOLATION_CI_LABEL if isolated else ISOLATION_LOCAL_LABEL,
        partitions=partitions,
    )


def run_gate(
    root: str | Path = ".",
    *,
    base: str | None = None,
    head: str | None = None,
    allow_inline_chg: bool = False,
    features: Sequence[str] = (),
    checkout_head: bool | None = None,
    mode: str = "merge",
    retry_count: int = 0,
    isolated: bool = False,
) -> GateReport:
    project_root = Path(root).expanduser().resolve()
    use_checkout = (checkout_head is True) or (checkout_head is None and head is not None)
    if use_checkout:
        target_rev = head or "HEAD"
        with tempfile.TemporaryDirectory(prefix="bp-gate-head-") as tmp:
            export_dir = Path(tmp) / "tree"
            _export_git_tree(project_root, target_rev, export_dir)
            return _run_gate_on_root(
                project_root,
                export_dir,
                base=base,
                head=target_rev,
                allow_inline_chg=allow_inline_chg,
                features=features,
                mode=mode,
                retry_count=retry_count,
                isolated=isolated,
            )
    return _run_gate_on_root(
        project_root,
        project_root,
        base=base,
        head=head,
        allow_inline_chg=allow_inline_chg,
        features=features,
        mode=mode,
        retry_count=retry_count,
        isolated=isolated,
    )
