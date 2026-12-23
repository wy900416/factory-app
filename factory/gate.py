"""Trusted behavior-pack (`bp`) gate runner.

Security invariant: factory-app NEVER imports `cli`, `engine`, or `sdd`
in-process, and always executes `bp` with `cwd=bp_home` and
`PYTHONPATH=bp_home`. That prevents a hostile target repository from shadowing
`cli/bp.py` via `sys.path[0]`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

import yaml


class GateError(RuntimeError):
    """Base error for trusted bp invocations."""


class GateConfigError(GateError):
    """Invalid bp_home or commit pin mismatch."""


class GateExecutionError(GateError):
    """Unusable bp execution (exit code 2, timeout, or invalid JSON)."""


@dataclass(frozen=True)
class BpInfo:
    bp_home: str
    version: str
    commit: str | None
    pinned_commit: str | None
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "bp_home": self.bp_home,
            "version": self.version,
            "commit": self.commit,
            "pinned_commit": self.pinned_commit,
            "warning": self.warning,
        }


@dataclass(frozen=True)
class GateCheckItem:
    name: str
    ok: bool
    detail: str
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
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
    checks: tuple[GateCheckItem, ...] = field(default_factory=tuple)

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks)

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else 1

    def to_dict(self) -> dict[str, Any]:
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


@dataclass(frozen=True)
class SpecCheckReport:
    ok: bool
    errors: int
    warnings: int
    raw: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return self.raw


@dataclass(frozen=True)
class CheckReport:
    ok: bool
    exit_code: int
    raw: dict[str, Any]

    @property
    def summary(self) -> dict[str, int]:
        return dict(self.raw.get("summary") or {})

    @property
    def results(self) -> list[dict[str, Any]]:
        return list(self.raw.get("results") or [])

    def to_dict(self) -> dict[str, Any]:
        return self.raw


@dataclass(frozen=True)
class ProtectReport:
    ok: bool
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    requires_review: tuple[dict[str, Any], ...]
    raw: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return self.raw


@dataclass(frozen=True)
class DiffReport:
    ok: bool
    divergences: tuple[dict[str, Any], ...]
    divergent_behaviors: tuple[str, ...]
    ambiguity_rate: float
    raw: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return self.raw


CREATED_FEATURE_RE = re.compile(r"created\s+.*?[/\\](\d{3}-[A-Za-z0-9_-]+)\s*$", re.M)


class GateRunner:
    """Executes behavior-pack CLI commands from an external trusted checkout."""

    def __init__(
        self,
        bp_home: str | Path,
        *,
        bp_commit: str | None = None,
        bp_pin_strict: bool = False,
        python_executable: str | None = None,
    ) -> None:
        self.bp_home = Path(bp_home).expanduser().resolve()
        self.bp_commit = bp_commit
        self.bp_pin_strict = bp_pin_strict
        self.python_executable = python_executable or sys.executable

    def _trusted_env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        for key in (
            "PATH",
            "HOME",
            "USER",
            "LOGNAME",
            "LANG",
            "LC_ALL",
            "LC_CTYPE",
            "TMPDIR",
            "TMP",
            "TEMP",
            "SystemRoot",
        ):
            if key in os.environ:
                env[key] = os.environ[key]
        env["PYTHONPATH"] = str(self.bp_home)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def _run_module(
        self,
        module: str,
        argv: Sequence[str],
        *,
        timeout_s: int = 300,
    ) -> subprocess.CompletedProcess[str]:
        if not (self.bp_home / "cli" / "bp.py").is_file():
            raise GateConfigError(
                f"invalid bp_home {self.bp_home}: missing cli/bp.py"
            )
        cmd = [self.python_executable, "-m", module, *argv]
        try:
            return subprocess.run(
                cmd,
                cwd=str(self.bp_home),
                env=self._trusted_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise GateExecutionError(
                f"bp command timed out after {timeout_s}s: {' '.join(cmd)}"
            ) from exc
        except OSError as exc:
            raise GateExecutionError(f"failed to invoke bp: {exc}") from exc

    def _run_bp(
        self,
        argv: Sequence[str],
        *,
        timeout_s: int = 300,
    ) -> subprocess.CompletedProcess[str]:
        return self._run_module("cli", argv, timeout_s=timeout_s)

    def _parse_json(self, proc: subprocess.CompletedProcess[str], label: str) -> dict[str, Any]:
        stdout = (proc.stdout or "").strip()
        if not stdout:
            detail = (proc.stderr or "").strip() or f"exit {proc.returncode}"
            raise GateExecutionError(f"{label} returned empty output ({detail})")
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise GateExecutionError(
                f"{label} returned invalid JSON ({exc}): {stdout[:400]}"
            ) from exc
        if not isinstance(data, dict):
            raise GateExecutionError(f"{label} returned non-object JSON")
        return data

    def _git_bp(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(self.bp_home),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def verify(self) -> BpInfo:
        """Verify bp_home layout, version, and optional commit pin."""
        if not (self.bp_home / "cli" / "bp.py").is_file():
            raise GateConfigError(f"invalid bp_home {self.bp_home}: missing cli/bp.py")
        proc = self._run_bp(["--version"], timeout_s=30)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            raise GateConfigError(f"bp --version failed ({proc.returncode}): {detail}")
        version = (proc.stdout or proc.stderr).strip()

        head_commit: str | None = None
        git_head = self._git_bp("rev-parse", "HEAD")
        if git_head.returncode == 0:
            head_commit = git_head.stdout.strip()

        warning: str | None = None
        if self.bp_commit:
            if head_commit is None:
                raise GateConfigError(
                    f"bp_home {self.bp_home} is not a git repo; cannot verify bp_commit={self.bp_commit}"
                )
            if head_commit.startswith(self.bp_commit) or self.bp_commit.startswith(head_commit):
                pass
            else:
                anc = self._git_bp("merge-base", "--is-ancestor", self.bp_commit, head_commit)
                if anc.returncode != 0:
                    raise GateConfigError(
                        f"bp_home commit {head_commit[:12]} does not match or descend from "
                        f"pinned bp_commit {self.bp_commit}"
                    )
                if self.bp_pin_strict:
                    raise GateConfigError(
                        f"bp_home commit {head_commit[:12]} does not exactly match "
                        f"strictly pinned bp_commit {self.bp_commit}"
                    )
                warning = (
                    f"bp_home is at {head_commit[:12]}, newer than pinned bp_commit {self.bp_commit}"
                )

        return BpInfo(
            bp_home=str(self.bp_home),
            version=version,
            commit=head_commit,
            pinned_commit=self.bp_commit,
            warning=warning,
        )

    def adopt(
        self,
        root: str | Path,
        owner: str,
        *,
        dry_run: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        argv = ["adopt", "--root", str(Path(root).resolve()), "--owner", owner, "--json"]
        if dry_run:
            argv.append("--dry-run")
        if force:
            argv.append("--force")
        proc = self._run_bp(argv)
        if proc.returncode != 0:
            raise GateExecutionError(
                f"bp adopt failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        return self._parse_json(proc, "bp adopt")

    def spec_new(
        self,
        root: str | Path,
        title: str,
        owner: str,
        *,
        slug: str | None = None,
        phase: int = 1,
    ) -> str:
        argv = [
            "spec",
            "new",
            title,
            "--owner",
            owner,
            "--phase",
            str(phase),
            "--root",
            str(Path(root).resolve()),
        ]
        if slug:
            argv += ["--slug", slug]
        proc = self._run_bp(argv)
        if proc.returncode != 0:
            raise GateExecutionError(
                f"bp spec new failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        match = CREATED_FEATURE_RE.search(proc.stdout or "")
        if match:
            return match.group(1)
        # Fallback: inspect stdout lines for directory name.
        for line in (proc.stdout or "").splitlines():
            if line.startswith("created "):
                return Path(line.split(" ", 1)[1].strip()).name
        raise GateExecutionError(
            f"bp spec new succeeded but could not parse feature id from: {proc.stdout!r}"
        )

    def spec_status(
        self,
        root: str | Path,
        feature: str,
        status: str,
        *,
        force: bool = False,
    ) -> None:
        argv = [
            "spec",
            "status",
            feature,
            status,
            "--root",
            str(Path(root).resolve()),
        ]
        if force:
            argv.append("--force")
        proc = self._run_bp(argv)
        if proc.returncode != 0:
            raise GateExecutionError(
                f"bp spec status failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )

    def spec_check(
        self,
        root: str | Path,
        features: Sequence[str] = (),
        *,
        strict: bool = False,
    ) -> SpecCheckReport:
        argv = ["spec", "check", *features, "--root", str(Path(root).resolve()), "--json"]
        if strict:
            argv.append("--strict")
        proc = self._run_bp(argv)
        if proc.returncode not in (0, 1):
            raise GateExecutionError(
                f"bp spec check failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        data = self._parse_json(proc, "bp spec check")
        summary = data.get("summary") or {}
        errors = int(summary.get("errors") or 0)
        warnings = int(summary.get("warnings") or 0)
        ok = proc.returncode == 0 and errors == 0 and (not strict or warnings == 0)
        return SpecCheckReport(ok=ok, errors=errors, warnings=warnings, raw=data)

    def spec_prompt(
        self,
        root: str | Path,
        stage: str,
        feature: str,
        *,
        full: bool = True,
    ) -> str:
        argv = [
            "spec",
            "prompt",
            stage,
            feature,
            "--root",
            str(Path(root).resolve()),
        ]
        if full:
            argv.append("--full")
        proc = self._run_bp(argv)
        if proc.returncode != 0:
            raise GateExecutionError(
                f"bp spec prompt failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        return proc.stdout

    def discover(
        self,
        root: str | Path,
        feature: str,
        *,
        source: str | None = None,
    ) -> str:
        argv = [
            "discover",
            "--root",
            str(Path(root).resolve()),
            "--feature",
            feature,
        ]
        if source:
            argv += ["--source", source]
        proc = self._run_bp(argv)
        if proc.returncode != 0:
            raise GateExecutionError(
                f"bp discover failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        return proc.stdout

    def freeze(
        self,
        root: str | Path,
        feature: str,
        *,
        out: str | Path | None = None,
    ) -> str:
        argv = ["freeze", "--root", str(Path(root).resolve()), "--feature", feature]
        if out is not None:
            argv += ["--out", str(Path(out).resolve())]
        proc = self._run_bp(argv)
        if proc.returncode != 0:
            raise GateExecutionError(
                f"bp freeze failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        return (proc.stdout or "").strip()

    def check(
        self,
        root: str | Path,
        *,
        feature: str | None = None,
        boundary: str | Path | None = None,
        pack: str | Path | None = None,
        corpus: str | Path | None = None,
        source: str | Path | None = None,
        change: str | Path | None = None,
        allow_proposed: bool = False,
        runner_config: dict[str, Any] | None = None,
        timeout_s: int = 300,
    ) -> CheckReport:
        argv = ["check", "--root", str(Path(root).resolve()), "--format", "json"]
        if feature:
            argv += ["--feature", feature]
        if boundary:
            argv += ["--boundary", str(Path(boundary).resolve())]
        if pack:
            argv += ["--pack", str(Path(pack).resolve())]
        if corpus:
            argv += ["--corpus", str(Path(corpus).resolve())]
        if source:
            argv += ["--source", str(source)]
        if change:
            argv += ["--change", str(Path(change).resolve())]
        if allow_proposed:
            argv.append("--allow-proposed")
        if runner_config:
            argv += ["--runner-config-json", json.dumps(runner_config)]
        proc = self._run_bp(argv, timeout_s=timeout_s)
        if proc.returncode not in (0, 1):
            raise GateExecutionError(
                f"bp check failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        data = self._parse_json(proc, "bp check")
        return CheckReport(ok=proc.returncode == 0, exit_code=proc.returncode, raw=data)

    def reconcile(
        self,
        root: str | Path,
        feature: str,
        *,
        source: str | Path | None = None,
        timeout_s: int = 120,
    ) -> tuple[bool, str]:
        argv = ["reconcile", "--root", str(Path(root).resolve()), "--feature", feature]
        if source:
            argv += ["--source", str(source)]
        proc = self._run_bp(argv, timeout_s=timeout_s)
        output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        if proc.returncode not in (0, 1):
            raise GateExecutionError(f"bp reconcile failed ({proc.returncode}): {output}")
        return proc.returncode == 0, output

    def regen(
        self,
        root: str | Path,
        *,
        feature: str | None = None,
        boundary: str | Path | None = None,
        pack: str | Path | None = None,
        corpus: str | Path | None = None,
    ) -> str:
        argv = ["regen", "--root", str(Path(root).resolve())]
        if feature:
            argv += ["--feature", feature]
        if boundary:
            argv += ["--boundary", str(Path(boundary).resolve())]
        if pack:
            argv += ["--pack", str(Path(pack).resolve())]
        if corpus:
            argv += ["--corpus", str(Path(corpus).resolve())]
        proc = self._run_bp(argv)
        if proc.returncode != 0:
            raise GateExecutionError(
                f"bp regen failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        return proc.stdout

    def diff(
        self,
        root: str | Path,
        *,
        impls: dict[str, Path],
        suite: str | Path | None = None,
        feature: str | None = None,
        interpreter: Sequence[str] | None = None,
        runner_config: dict[str, Any] | None = None,
        timeout_s: int = 300,
    ) -> DiffReport:
        argv = ["diff", "--root", str(Path(root).resolve()), "--format", "json"]
        if suite:
            argv += ["--suite", str(Path(suite).resolve())]
        elif feature:
            argv += ["--feature", feature]
        for name, path in impls.items():
            argv += ["--impl", f"{name}={Path(path).resolve()}"]
        if interpreter is not None:
            argv += ["--interpreter-json", json.dumps(list(interpreter))]
        if runner_config:
            argv += ["--runner-config-json", json.dumps(runner_config)]
        proc = self._run_bp(argv, timeout_s=timeout_s)
        if proc.returncode not in (0, 1):
            raise GateExecutionError(
                f"bp diff failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        data = self._parse_json(proc, "bp diff")
        divergences = tuple(data.get("divergences") or ())
        divergent_behaviors = tuple(data.get("divergent_behaviors") or ())
        rate = float(data.get("ambiguity_rate") or 0.0)
        return DiffReport(
            ok=proc.returncode == 0 and not divergences,
            divergences=divergences,
            divergent_behaviors=divergent_behaviors,
            ambiguity_rate=rate,
            raw=data,
        )

    def protect(
        self,
        root: str | Path,
        base: str,
        head: str = "HEAD",
        *,
        timeout_s: int = 120,
    ) -> ProtectReport:
        argv = [
            "protect",
            "--root",
            str(Path(root).resolve()),
            "--base",
            base,
            "--head",
            head,
            "--format",
            "json",
        ]
        proc = self._run_bp(argv, timeout_s=timeout_s)
        if proc.returncode not in (0, 1):
            raise GateExecutionError(
                f"bp protect failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        data = self._parse_json(proc, "bp protect")
        return ProtectReport(
            ok=bool(data.get("ok", proc.returncode == 0)),
            errors=tuple(str(item) for item in (data.get("errors") or ())),
            warnings=tuple(str(item) for item in (data.get("warnings") or ())),
            requires_review=tuple(data.get("requires_review") or ()),
            raw=data,
        )

    def gate(
        self,
        root: str | Path,
        *,
        base: str | None = None,
        head: str = "HEAD",
        timeout_s: int = 600,
    ) -> GateReport:
        argv = [
            "gate",
            "--root",
            str(Path(root).resolve()),
            "--format",
            "json",
        ]
        if base:
            argv += ["--base", base, "--head", head]
        proc = self._run_bp(argv, timeout_s=timeout_s)
        if proc.returncode not in (0, 1):
            raise GateExecutionError(
                f"bp gate failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        data = self._parse_json(proc, "bp gate")
        checks = tuple(
            GateCheckItem(
                name=str(item.get("name") or ""),
                ok=bool(item.get("ok", False)),
                detail=str(item.get("detail") or ""),
                errors=tuple(str(err) for err in (item.get("errors") or ())),
            )
            for item in (data.get("checks") or ())
        )
        return GateReport(
            root=str(data.get("root") or Path(root).resolve()),
            base=data.get("base"),
            head=data.get("head"),
            features=tuple(str(f) for f in (data.get("features") or ())),
            checks=checks,
        )

    def run_frozen(
        self,
        suite_path: str | Path,
        source_path: str | Path,
        *,
        root: str | Path | None = None,
        interpreter: Sequence[str] | None = None,
        runner_config: dict[str, Any] | None = None,
        timeout_s: int = 300,
    ) -> tuple[bool, str]:
        argv = [
            "run",
            str(Path(suite_path).resolve()),
            "--source",
            str(Path(source_path).resolve()),
        ]
        if root is not None:
            argv += ["--root", str(Path(root).resolve())]
        if interpreter is not None:
            argv += ["--interpreter-json", json.dumps(list(interpreter))]
        if runner_config:
            argv += ["--runner-config-json", json.dumps(runner_config)]
        proc = self._run_module("engine.frozen", argv, timeout_s=timeout_s)
        output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        if proc.returncode not in (0, 1):
            raise GateExecutionError(f"engine.frozen run failed ({proc.returncode}): {output}")
        return proc.returncode == 0, output

    def metrics(
        self,
        root: str | Path,
        *,
        feature: str | None = None,
        suite: str | Path | None = None,
        source: str | Path | None = None,
        mutants: str | Path | None = None,
        runs: int = 0,
        timeout_s: int = 300,
    ) -> dict[str, Any]:
        argv = ["metrics", "--root", str(Path(root).resolve()), "--format", "json"]
        if suite:
            argv += ["--suite", str(Path(suite).resolve())]
        elif feature:
            argv += ["--feature", feature]
        if source:
            argv += ["--source", str(source)]
        if mutants:
            argv += ["--mutants", str(Path(mutants).resolve())]
        if runs > 0:
            argv += ["--runs", str(runs)]
        proc = self._run_bp(argv, timeout_s=timeout_s)
        if proc.returncode not in (0, 1):
            raise GateExecutionError(
                f"bp metrics failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        return self._parse_json(proc, "bp metrics")

    def _feature_suite_and_runner(self, root: Path, feature_id: str) -> tuple[Path | None, dict[str, Any]]:
        feature_dir = root / "specs" / feature_id
        behaviors_path = feature_dir / "behaviors.yaml"
        runner_path = feature_dir / "runner.yaml"
        suite_path: Path | None = None
        if behaviors_path.is_file():
            pack = yaml.safe_load(behaviors_path.read_text(encoding="utf-8")) or {}
            if isinstance(pack, dict) and pack.get("pack") and pack.get("version") is not None:
                suite_name = f"{str(pack['pack']).replace('/', '.')}@{pack['version']}"
                suite_path = root / "tests" / "frozen" / suite_name
        runner: dict[str, Any] = {}
        if runner_path.is_file():
            raw = yaml.safe_load(runner_path.read_text(encoding="utf-8")) or {}
            if isinstance(raw, dict):
                runner = raw
        return suite_path, runner

    def verify_candidate(
        self,
        root: str | Path,
        *,
        base: str | None = None,
        head: str = "HEAD",
        target_feature: str | None = None,
    ) -> GateReport:
        """Run full bp gate plus checks for a target feature not yet accepted on roadmap."""
        project_root = Path(root).expanduser().resolve()
        report = self.gate(project_root, base=base, head=head)
        if not target_feature or target_feature in report.features:
            return report

        feature_dir = project_root / "specs" / target_feature
        if not (feature_dir / "behaviors.yaml").is_file() or not (feature_dir / "corpus.jsonl").is_file():
            return report

        extra_checks: list[GateCheckItem] = []
        suite_path, runner = self._feature_suite_and_runner(project_root, target_feature)
        source_val = str(runner.get("source") or "")
        runner_cfg: dict[str, Any] = {}
        for key in ("protocol", "serve_args", "port_env", "health_path", "startup_timeout"):
            if key in runner and runner[key] is not None:
                runner_cfg[key] = runner[key]
        interpreter = runner.get("interpreter") if isinstance(runner.get("interpreter"), list) else None

        try:
            chk = self.check(project_root, feature=target_feature)
            summary = chk.summary
            errs = tuple(
                f"{res.get('trace')} ({res.get('behavior')}): {res.get('class')}"
                for res in chk.results
                if res.get("class") == "regression"
            )
            detail = (
                f"{summary.get('clean', 0)} clean, "
                f"{summary.get('regression', 0)} regression, "
                f"{summary.get('known deviation', 0)} known deviation"
            )
            extra_checks.append(
                GateCheckItem(
                    name=f"check:{target_feature}",
                    ok=chk.ok,
                    detail=detail,
                    errors=errs,
                )
            )
        except GateExecutionError as exc:
            extra_checks.append(
                GateCheckItem(
                    name=f"check:{target_feature}",
                    ok=False,
                    detail=str(exc),
                    errors=(str(exc),),
                )
            )

        try:
            rec_ok, rec_out = self.reconcile(project_root, target_feature)
            rec_errors = tuple(
                line.strip()
                for line in rec_out.splitlines()
                if line.strip() and ("error" in line.lower() or not rec_ok)
            )[:20]
            extra_checks.append(
                GateCheckItem(
                    name=f"reconcile:{target_feature}",
                    ok=rec_ok,
                    detail="ok" if rec_ok else (rec_out.splitlines()[0] if rec_out else "reconcile failed"),
                    errors=() if rec_ok else rec_errors,
                )
            )
        except GateExecutionError as exc:
            extra_checks.append(
                GateCheckItem(
                    name=f"reconcile:{target_feature}",
                    ok=False,
                    detail=str(exc),
                    errors=(str(exc),),
                )
            )

        if suite_path is not None:
            label = suite_path.name
            if not suite_path.is_dir():
                extra_checks.append(
                    GateCheckItem(
                        name=f"frozen:{label}",
                        ok=False,
                        detail=f"missing frozen suite at {suite_path}",
                        errors=(f"no frozen suite at {suite_path}",),
                    )
                )
            elif not source_val:
                extra_checks.append(
                    GateCheckItem(
                        name=f"frozen:{label}",
                        ok=False,
                        detail="missing runner.yaml source",
                        errors=(f"{target_feature}: runner.yaml must declare `source`",),
                    )
                )
            else:
                try:
                    source_path = Path(source_val)
                    if not source_path.is_absolute():
                        source_path = project_root / source_path
                    fr_ok, fr_out = self.run_frozen(
                        suite_path,
                        source_path,
                        root=project_root / str(runner.get("root") or "."),
                        interpreter=interpreter,
                        runner_config=runner_cfg or None,
                    )
                    fr_errors = () if fr_ok else tuple(line.strip() for line in fr_out.splitlines() if line.strip())[:20]
                    extra_checks.append(
                        GateCheckItem(
                            name=f"frozen:{label}",
                            ok=fr_ok,
                            detail="pass" if fr_ok else "frozen suite failed",
                            errors=fr_errors,
                        )
                    )
                except GateExecutionError as exc:
                    extra_checks.append(
                        GateCheckItem(
                            name=f"frozen:{label}",
                            ok=False,
                            detail=str(exc),
                            errors=(str(exc),),
                        )
                    )

        return GateReport(
            root=report.root,
            base=report.base,
            head=report.head,
            features=(*report.features, target_feature),
            checks=(*report.checks, *extra_checks),
        )
