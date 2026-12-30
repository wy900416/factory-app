"""Subprocess-isolated `bpack` gate runner.

Security invariant (merged repo != merged process):
`factory` NEVER imports `bpack` in-process for verification. Every invocation
runs in a fresh Python `-I` (isolated mode) subprocess pinned to the trusted
`bpack` installation root (`cwd=bp_home`) with a minimal environment allowlist.
Target repositories can NEVER shadow `bpack` via `sys.path[0]`, `PYTHONPATH`,
or malicious `bpack/`/`cli/` files inside the candidate tree.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence


class GateError(RuntimeError):
    """Base error for trusted bpack invocations."""


class GateConfigError(GateError):
    """Invalid bp_home or commit pin mismatch."""


class GateExecutionError(GateError):
    """Unusable bpack execution (exit code 2, timeout, or invalid JSON)."""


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
    coverage_complete: bool = True
    coverage: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(check.ok for check in self.checks)

    @property
    def tests_passed(self) -> bool:
        test_checks = [
            c for c in self.checks
            if c.name.startswith(("check:", "frozen:", "holdout:", "test-adapter:"))
        ]
        return bool(test_checks) and all(c.ok for c in test_checks)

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
            "tests_passed": self.tests_passed,
            "coverage_complete": self.coverage_complete and self.ok,
            "exit_code": self.exit_code,
            "features": list(self.features),
            "summary": {
                "total": len(self.checks),
                "passed": passed,
                "failed": len(self.checks) - passed,
            },
            "coverage": dict(self.coverage),
            "checks": [check.to_dict() for check in self.checks],
        }


@dataclass(frozen=True)
class ContractCheckReport:
    ok: bool
    errors: int
    warnings: int
    raw: dict[str, Any]
    open_questions: tuple[dict[str, Any], ...] = ()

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
class ReconcileReport:
    ok: bool
    traces: int
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    raw: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return self.raw


@dataclass(frozen=True)
class DiscriminatingReport:
    ok: bool
    feature: str
    errors: tuple[str, ...]
    raw: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return self.raw


@dataclass(frozen=True)
class CoverageCheckReport:
    ok: bool
    coverage_complete: bool
    status: str
    summary: dict[str, Any]
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    exclusions_requiring_signoff: tuple[str, ...]
    raw: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return self.raw


@dataclass(frozen=True)
class ProtectReport:
    ok: bool
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    raw: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return self.raw


def default_bp_home() -> Path:
    """Resolve the trusted directory containing the installed `bpack` package."""
    # Prefer the sibling package root of this trusted installation.
    candidate = Path(__file__).resolve().parent.parent
    if (candidate / "bpack" / "cli.py").is_file():
        return candidate
    raise GateConfigError(f"cannot locate trusted bpack package under {candidate}")


_ISOLATED_BOOTSTRAP = (
    "import sys; "
    "sys.path.insert(0, sys.argv[1]); "
    "from bpack.cli import main; "
    "raise SystemExit(main(sys.argv[2:]))"
)


class GateRunner:
    """Executes `bpack` CLI commands inside an isolated Python `-I` subprocess."""

    def __init__(
        self,
        bp_home: str | Path | None = None,
        *,
        bp_commit: str | None = None,
        bp_pin_strict: bool = False,
        python_executable: str | None = None,
        gradle_max_workers: int | None = None,
        gradle_no_daemon: bool = False,
        runner_max_workers: int | None = None,
        audit_cache_dir: str | Path | None = None,
    ) -> None:
        self.bp_home = (
            Path(bp_home).expanduser().resolve()
            if bp_home is not None
            else default_bp_home()
        )
        self.bp_commit = bp_commit
        self.bp_pin_strict = bp_pin_strict
        self.python_executable = python_executable or sys.executable
        self.gradle_max_workers = gradle_max_workers
        self.gradle_no_daemon = gradle_no_daemon
        self.runner_max_workers = runner_max_workers
        self.audit_cache_dir = Path(audit_cache_dir).expanduser().resolve() if audit_cache_dir is not None else None

    def _trusted_env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        for key in (
            "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE",
            "TMPDIR", "TMP", "TEMP", "SystemRoot",
            "JAVA_HOME", "JDK_HOME", "JRE_HOME",
            "M2_HOME", "MAVEN_HOME", "MAVEN_OPTS",
            "GRADLE_HOME", "GRADLE_USER_HOME", "GRADLE_OPTS",
            "CARGO_HOME", "RUSTUP_HOME", "GOROOT", "GOPATH",
            "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
            "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
            "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
            "BP_GRADLE_MAX_WORKERS", "BP_GRADLE_NO_DAEMON", "BP_MAX_WORKERS", "BP_AUDIT_CACHE_DIR",
        ):
            if key in os.environ:
                env[key] = os.environ[key]
        if self.gradle_max_workers is not None:
            env["BP_GRADLE_MAX_WORKERS"] = str(self.gradle_max_workers)
        if self.gradle_no_daemon:
            env["BP_GRADLE_NO_DAEMON"] = "1"
        if self.runner_max_workers is not None:
            env["BP_MAX_WORKERS"] = str(self.runner_max_workers)
        if self.audit_cache_dir is not None:
            env["BP_AUDIT_CACHE_DIR"] = str(self.audit_cache_dir)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def _run_bp(self, argv: Sequence[str], *, timeout_s: int = 300) -> subprocess.CompletedProcess[str]:
        if not (self.bp_home / "bpack" / "cli.py").is_file():
            raise GateConfigError(f"invalid bp_home {self.bp_home}: missing bpack/cli.py")
        cmd = [
            self.python_executable,
            "-I",
            "-c",
            _ISOLATED_BOOTSTRAP,
            str(self.bp_home),
            *argv,
        ]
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
            raise GateExecutionError(f"bp timed out after {timeout_s}s: {' '.join(argv)}") from exc
        except OSError as exc:
            raise GateExecutionError(f"failed to invoke bp: {exc}") from exc

    def _parse_json(self, proc: subprocess.CompletedProcess[str], label: str) -> dict[str, Any]:
        stdout = (proc.stdout or "").strip()
        if not stdout:
            detail = (proc.stderr or "").strip() or f"exit {proc.returncode}"
            raise GateExecutionError(f"{label} returned empty output ({detail})")
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise GateExecutionError(f"{label} returned invalid JSON ({exc}): {stdout[:400]}") from exc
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
        if not (self.bp_home / "bpack" / "cli.py").is_file():
            raise GateConfigError(f"invalid bp_home {self.bp_home}: missing bpack/cli.py")
        proc = self._run_bp(["--version"], timeout_s=30)
        if proc.returncode != 0:
            raise GateConfigError(f"bp --version failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
        version = (proc.stdout or proc.stderr).strip()

        head_commit: str | None = None
        git_head = self._git_bp("rev-parse", "HEAD")
        if git_head.returncode == 0:
            head_commit = git_head.stdout.strip()

        warning: str | None = None
        if self.bp_commit:
            if head_commit is None:
                raise GateConfigError(f"bp_home {self.bp_home} is not a git repo; cannot verify bp_commit={self.bp_commit}")
            if not (head_commit.startswith(self.bp_commit) or self.bp_commit.startswith(head_commit)):
                anc = self._git_bp("merge-base", "--is-ancestor", self.bp_commit, head_commit)
                if anc.returncode != 0:
                    raise GateConfigError(
                        f"bp_home commit {head_commit[:12]} does not match or descend from pinned {self.bp_commit}"
                    )
                if self.bp_pin_strict:
                    raise GateConfigError(
                        f"bp_home commit {head_commit[:12]} does not strictly match pinned {self.bp_commit}"
                    )
                warning = f"bp_home is at {head_commit[:12]}, newer than pinned bp_commit {self.bp_commit}"

        return BpInfo(
            bp_home=str(self.bp_home),
            version=version,
            commit=head_commit,
            pinned_commit=self.bp_commit,
            warning=warning,
        )

    def init_workspace(self, root: str | Path, owner: str) -> dict[str, Any]:
        proc = self._run_bp(["init", "--root", str(Path(root).resolve()), "--owner", owner, "--json"])
        if proc.returncode != 0:
            raise GateExecutionError(f"bp init failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
        return self._parse_json(proc, "bp init")

    def new_feature(self, root: str | Path, title: str, owner: str, *, slug: str | None = None) -> str:
        argv = ["new", title, "--root", str(Path(root).resolve()), "--owner", owner, "--json"]
        if slug:
            argv += ["--slug", slug]
        proc = self._run_bp(argv)
        if proc.returncode != 0:
            raise GateExecutionError(f"bp new failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
        data = self._parse_json(proc, "bp new")
        feature = str(data.get("feature") or "").strip()
        if not feature:
            raise GateExecutionError(f"bp new returned empty feature id: {data}")
        return feature

    def check_contract(self, root: str | Path, features: Sequence[str] = ()) -> ContractCheckReport:
        argv = ["check-contract", *features, "--root", str(Path(root).resolve()), "--json"]
        proc = self._run_bp(argv)
        if proc.returncode not in (0, 1):
            raise GateExecutionError(f"bp check-contract failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
        data = self._parse_json(proc, "bp check-contract")
        summary = data.get("summary") or {}
        errors = int(summary.get("errors") or 0)
        warnings = int(summary.get("warnings") or 0)
        oqs = tuple(item for item in (data.get("open_questions") or []) if isinstance(item, dict))
        return ContractCheckReport(
            ok=proc.returncode == 0 and errors == 0,
            errors=errors,
            warnings=warnings,
            raw=data,
            open_questions=oqs,
        )

    def contract_prompt(self, root: str | Path, feature: str) -> str:
        proc = self._run_bp(["prompt", feature, "--root", str(Path(root).resolve())])
        if proc.returncode != 0:
            raise GateExecutionError(f"bp prompt failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
        return proc.stdout

    def discover(self, root: str | Path, feature: str, *, source: str | None = None) -> str:
        argv = ["discover", "--root", str(Path(root).resolve()), "--feature", feature]
        if source:
            argv += ["--source", source]
        proc = self._run_bp(argv)
        if proc.returncode != 0:
            raise GateExecutionError(f"bp discover failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
        return proc.stdout

    def discover_surface(self, root: str | Path, *, source: str | None = None) -> dict[str, Any]:
        argv = ["discover", "--root", str(Path(root).resolve()), "--json"]
        if source:
            argv += ["--source", source]
        proc = self._run_bp(argv)
        if proc.returncode != 0:
            raise GateExecutionError(
                f"bp discover --json failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        return self._parse_json(proc, "bp discover --json")

    def coverage(
        self,
        root: str | Path,
        *,
        feature: str,
        source: str | None = None,
        required_frs: Sequence[str] = (),
        discovered_surface: dict[str, Any] | None = None,
        timeout_s: int = 120,
    ) -> CoverageCheckReport:
        argv = ["coverage", "--root", str(Path(root).resolve()), "--feature", feature, "--format", "json"]
        if source:
            argv += ["--source", source]
        for fr in required_frs:
            if fr:
                argv += ["--required-fr", str(fr)]
        if discovered_surface is not None:
            argv += ["--discovered-surface-json", json.dumps(discovered_surface, ensure_ascii=False)]
        proc = self._run_bp(argv, timeout_s=timeout_s)
        if proc.returncode not in (0, 1):
            raise GateExecutionError(
                f"bp coverage failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        data = self._parse_json(proc, "bp coverage")
        return CoverageCheckReport(
            ok=bool(data.get("ok", proc.returncode == 0)),
            coverage_complete=bool(data.get("coverage_complete", False)),
            status=str(data.get("status") or ""),
            summary=dict(data.get("summary") or {}),
            errors=tuple(str(x) for x in (data.get("errors") or ())),
            warnings=tuple(str(x) for x in (data.get("warnings") or ())),
            exclusions_requiring_signoff=tuple(str(x) for x in (data.get("exclusions_requiring_signoff") or ())),
            raw=data,
        )

    def freeze(
        self,
        root: str | Path,
        feature: str,
        *,
        out: str | Path | None = None,
        holdout_out: str | Path | None = None,
        require_holdout: bool = False,
        verify_discriminating: bool = False,
    ) -> str:
        argv = ["freeze", "--root", str(Path(root).resolve()), "--feature", feature]
        if out is not None:
            argv += ["--out", str(Path(out).resolve())]
        if holdout_out is not None:
            argv += ["--holdout-out", str(Path(holdout_out).resolve())]
        if require_holdout:
            argv.append("--require-holdout")
        if verify_discriminating:
            argv.append("--verify-discriminating")
        proc = self._run_bp(argv)
        if proc.returncode != 0:
            raise GateExecutionError(f"bp freeze failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
        return (proc.stdout or "").strip()

    def check(self, root: str | Path, *, feature: str, timeout_s: int = 300) -> CheckReport:
        argv = ["check", "--root", str(Path(root).resolve()), "--feature", feature, "--format", "json"]
        proc = self._run_bp(argv, timeout_s=timeout_s)
        if proc.returncode not in (0, 1):
            raise GateExecutionError(f"bp check failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
        return CheckReport(ok=proc.returncode == 0, exit_code=proc.returncode, raw=self._parse_json(proc, "bp check"))

    def reconcile(self, root: str | Path, *, feature: str, timeout_s: int = 120) -> ReconcileReport:
        argv = ["reconcile", "--root", str(Path(root).resolve()), "--feature", feature, "--format", "json"]
        proc = self._run_bp(argv, timeout_s=timeout_s)
        if proc.returncode not in (0, 1):
            raise GateExecutionError(f"bp reconcile failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
        data = self._parse_json(proc, "bp reconcile")
        return ReconcileReport(
            ok=bool(data.get("ok", proc.returncode == 0)),
            traces=int(data.get("traces") or 0),
            errors=tuple(str(i) for i in (data.get("errors") or ())),
            warnings=tuple(str(i) for i in (data.get("warnings") or ())),
            raw=data,
        )

    def check_discriminating(self, root: str | Path, *, feature: str, timeout_s: int = 300) -> DiscriminatingReport:
        argv = ["check-discriminating", "--root", str(Path(root).resolve()), "--feature", feature, "--format", "json"]
        proc = self._run_bp(argv, timeout_s=timeout_s)
        if proc.returncode not in (0, 1):
            raise GateExecutionError(
                f"bp check-discriminating failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        data = self._parse_json(proc, "bp check-discriminating")
        return DiscriminatingReport(
            ok=bool(data.get("ok", proc.returncode == 0)),
            feature=str(data.get("feature") or feature),
            errors=tuple(str(i) for i in (data.get("errors") or ())),
            raw=data,
        )

    def test_adapter(self, root: str | Path, *, feature: str, timeout_s: int = 600) -> dict[str, Any]:
        argv = ["test-adapter", "--root", str(Path(root).resolve()), "--feature", feature, "--format", "json"]
        proc = self._run_bp(argv, timeout_s=timeout_s)
        if proc.returncode not in (0, 1):
            raise GateExecutionError(
                f"bp test-adapter failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        return self._parse_json(proc, "bp test-adapter")

    def protect(
        self,
        root: str | Path,
        *,
        base: str,
        head: str = "HEAD",
        allow_inline_chg: bool = False,
        timeout_s: int = 120,
    ) -> ProtectReport:
        argv = ["protect", "--root", str(Path(root).resolve()), "--base", base, "--head", head, "--format", "json"]
        if allow_inline_chg:
            argv.append("--allow-inline-chg")
        proc = self._run_bp(argv, timeout_s=timeout_s)
        if proc.returncode not in (0, 1):
            raise GateExecutionError(f"bp protect failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
        data = self._parse_json(proc, "bp protect")
        return ProtectReport(
            ok=bool(data.get("ok", proc.returncode == 0)),
            errors=tuple(str(i) for i in (data.get("errors") or ())),
            warnings=tuple(str(i) for i in (data.get("warnings") or ())),
            raw=data,
        )

    def gate(
        self,
        root: str | Path,
        *,
        base: str | None = None,
        head: str | None = None,
        allow_inline_chg: bool = False,
        features: Sequence[str] = (),
        checkout_head: bool = False,
        holdout: str | Path | None = None,
        timeout_s: int = 600,
    ) -> GateReport:
        argv = ["gate", "--root", str(Path(root).resolve()), "--format", "json"]
        if base:
            argv += ["--base", base]
        if head:
            argv += ["--head", head]
        if allow_inline_chg:
            argv.append("--allow-inline-chg")
        for fid in features:
            if fid:
                argv += ["--feature", fid]
        if checkout_head:
            argv.append("--checkout-head")
        elif head is None:
            argv.append("--no-checkout-head")
        if holdout is not None:
            argv += ["--holdout", str(Path(holdout).resolve())]
        proc = self._run_bp(argv, timeout_s=timeout_s)
        if proc.returncode not in (0, 1):
            raise GateExecutionError(f"bp gate failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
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
            coverage_complete=bool(data.get("coverage_complete", True)),
            coverage=dict(data.get("coverage") or {}),
        )
