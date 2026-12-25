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
from bpack.classify import ChangeError, ClassificationError, DeviationError
from bpack.compare import ComparatorError
from bpack.contracts import (
    ContractError,
    check_contracts,
    discover_features,
    load_contract,
    resolve_feature,
)
from bpack.corpus import CorpusError, load_corpus
from bpack.frozen import SuiteError, load_suite, run_suite
from bpack.http_runner import is_http_boundary
from bpack.kafka_runner import is_kafka_boundary
from bpack.protect import report as protection_report
from bpack.reconcile import reconcile as run_reconcile
from bpack.reconcile import scan_cli_commands_file, scan_http_routes_file, scan_kafka_topics_file
from bpack.runner import RunnerError, is_python_runner
from bpack.validate import ValidationError, load_yaml, validate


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

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(check.ok for check in self.checks)

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else 1

    def to_dict(self) -> dict:
        passed = sum(1 for check in self.checks if check.ok)
        return {
            "root": self.root,
            "base": self.base,
            "head": self.head,
            "ok": self.ok,
            "exit_code": self.exit_code,
            "features": list(self.features),
            "summary": {
                "total": len(self.checks),
                "passed": passed,
                "failed": len(self.checks) - passed,
            },
            "checks": [check.to_dict() for check in self.checks],
        }

    def to_markdown(self) -> str:
        lines = [
            "# Gate report",
            "",
            f"- root: `{self.root}`",
            f"- status: {'PASS' if self.ok else 'FAIL'}",
            f"- features: {', '.join(self.features) or '-'}",
            "",
            "| check | status | detail |",
            "|---|---|---|",
        ]
        for check in self.checks:
            status = "PASS" if check.ok else "FAIL"
            detail = check.detail.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| `{check.name}` | {status} | {detail} |")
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


def _resolve_holdout_file(holdout_arg: Path, feature_id: str, total_features: int) -> Path | None:
    if holdout_arg.is_file():
        return holdout_arg if total_features == 1 else None
    if holdout_arg.is_dir():
        for candidate in (holdout_arg / f"{feature_id}.jsonl", holdout_arg / "holdout.jsonl"):
            if candidate.is_file():
                return candidate
    return None


def _run_gate_on_root(
    git_root: Path,
    exec_root: Path,
    *,
    base: str | None = None,
    head: str | None = None,
    allow_inline_chg: bool = False,
    features: Sequence[str] = (),
    holdout: str | Path | None = None,
) -> GateReport:
    if not (exec_root / "specs").is_dir():
        raise ValueError(f"{exec_root}: no specs/ directory")

    checks: list[GateCheck] = []
    if base:
        protect = protection_report(git_root, base, head or "HEAD", allow_inline_chg=allow_inline_chg)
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
    c_summary = contract_rep["summary"]
    checks.append(GateCheck(
        name="contract-check",
        ok=c_summary["errors"] == 0,
        detail=f"{c_summary['features']} feature(s), {c_summary['errors']} error(s)",
        errors=tuple(c_errors),
    ))

    default_ledger = exec_root / "ledger/known-deviations.yaml"
    known_path = default_ledger if default_ledger.is_file() else None
    holdout_path_arg = Path(holdout).expanduser().resolve() if holdout else None
    if holdout_path_arg is not None and not holdout_path_arg.exists():
        checks.append(GateCheck(
            name="holdout",
            ok=False,
            detail=f"holdout path not found: {holdout_path_arg}",
            errors=("missing required holdout corpus",),
        ))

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

        if not contract.source:
            checks.append(GateCheck(
                name=f"contract:{feature_id}",
                ok=False,
                detail="missing runner.yaml source",
                errors=(f"{feature_id}: runner.yaml must declare `source`",),
            ))
            continue

        source_path = _resolve_path(contract.source, exec_root)
        run_root = _resolve_path(contract.run_root, exec_root)
        if not source_path.is_file():
            checks.append(GateCheck(
                name=f"contract:{feature_id}",
                ok=False,
                detail=f"missing runner.yaml source file: {contract.source}",
                errors=(f"{feature_id}: source file not found: {contract.source}",),
            ))
            continue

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
        outcome = None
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

        try:
            traces = (
                outcome.all_traces
                if outcome is not None
                else load_corpus(
                    contract.corpus_path,  # type: ignore[arg-type]
                    boundary=boundary,
                    pack=pack,
                    check_paths=True,
                    root=run_root,
                )
            )
            declared_impl = (
                contract.implementation_topics
                if contract.implementation_topics is not None
                else (
                    contract.implementation_routes
                    if contract.implementation_routes is not None
                    else contract.implementation_commands
                )
            )
            if declared_impl is not None:
                actual_commands = set(declared_impl)
            elif not is_python_runner(source_path, contract.interpreter):
                raise ValueError("non-Python runner must declare `commands`, `routes`, or `topics` in runner.yaml")
            elif is_kafka_boundary(boundary, runner_cfg):
                actual_commands = scan_kafka_topics_file(source_path)
            elif is_http_boundary(boundary, runner_cfg):
                actual_commands = scan_http_routes_file(source_path)
            else:
                actual_commands = scan_cli_commands_file(source_path)
            rec = run_reconcile(boundary, pack, traces, actual_commands=actual_commands)
            checks.append(GateCheck(
                name=f"reconcile:{feature_id}",
                ok=rec.ok(),
                detail=f"{len(traces)} trace(s), {len(rec.errors)} error(s), {len(rec.warnings)} warning(s)",
                errors=tuple(rec.errors),
            ))
        except (CorpusError, ValueError, OSError) as exc:
            checks.append(GateCheck(name=f"reconcile:{feature_id}", ok=False, detail=str(exc), errors=(str(exc),)))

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

        if holdout_path_arg is not None and holdout_path_arg.exists():
            h_file = _resolve_holdout_file(holdout_path_arg, feature_id, len(target_dirs))
            if h_file is None:
                checks.append(GateCheck(
                    name=f"holdout:{feature_id}",
                    ok=False,
                    detail=f"holdout corpus not found for {feature_id}",
                    errors=(f"{feature_id}: missing holdout corpus",),
                ))
            else:
                try:
                    h_outcome = evaluate_check(
                        boundary,
                        pack,
                        h_file,
                        source=source_path,
                        interpreter=contract.interpreter,
                        runner_config=runner_cfg or None,
                        root=run_root,
                        subset=True,
                    )
                    h_summary = h_outcome.report.summary()
                    # Zero-leakage redaction: only report behavior ID and comparator path.
                    redacted_errors = tuple(
                        f"{res.behavior}: {res.klass} "
                        f"({', '.join(d.path for d in res.differences) or 'violation'})"
                        for res in h_outcome.report.results
                        if res.klass != "clean"
                    )
                    checks.append(GateCheck(
                        name=f"holdout:{feature_id}",
                        ok=h_outcome.report.exit_code == 0,
                        detail=f"{h_summary['clean']}/{len(h_outcome.traces)} holdout trace(s) clean",
                        errors=redacted_errors,
                    ))
                except (
                    ValidationError, CorpusError, ChangeError, ClassificationError,
                    ComparatorError, DeviationError, RunnerError, OSError, ValueError,
                ) as exc:
                    checks.append(GateCheck(
                        name=f"holdout:{feature_id}",
                        ok=False,
                        detail=f"holdout execution failed ({type(exc).__name__})",
                        errors=(f"{feature_id}: holdout error ({type(exc).__name__})",),
                    ))

    return GateReport(
        root=str(git_root),
        base=base,
        head=head if (base or head) else None,
        features=tuple(verified_features),
        checks=tuple(checks),
    )


def run_gate(
    root: str | Path = ".",
    *,
    base: str | None = None,
    head: str | None = None,
    allow_inline_chg: bool = False,
    features: Sequence[str] = (),
    holdout: str | Path | None = None,
    checkout_head: bool | None = None,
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
                holdout=holdout,
            )
    return _run_gate_on_root(
        project_root,
        project_root,
        base=base,
        head=head,
        allow_inline_chg=allow_inline_chg,
        features=features,
        holdout=holdout,
    )
