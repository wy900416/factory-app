"""Existing integration-test adapter (JUnit XML / Maven / Gradle / pytest).

Supports `verifier: test-adapter` on `behaviors.yaml` behaviors by running
`test_command` inside managed `services:` lifecycle, requiring fresh JUnit XML
reports generated during that run, and verifying every mapped
`ClassName#methodName` selector executed and passed.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from bpack.discovery import detect_gradle_build_dir_name
from bpack.services import ExternalServicesContext

CONTRACT_RED_ALLOWED_EXCEPTIONS: frozenset[str] = frozenset({
    "AssertionError",
    "AssertionFailedError",
    "ComparisonFailure",
    "UnsupportedOperationException",
})

_COMPILE_ERROR_PATTERNS = (
    re.compile(r"Task\s+:[^\n]*compile[A-Za-z]*\s+FAILED", re.IGNORECASE),
    re.compile(r"Compilation failure", re.IGNORECASE),
    re.compile(r"cannot find symbol", re.IGNORECASE),
    re.compile(r"\[ERROR\]\s+.*\.java:\[\d+,\d+\]"),
    re.compile(r"\.java:\d+:\s+error:"),
    re.compile(r"error TS\d+:"),
)


def behavior_evidence_kind(behavior: dict[str, Any]) -> str:
    """Return 'test' or 'trace' for a behavior dict."""
    if not isinstance(behavior, dict):
        return "trace"
    ev = behavior.get("evidence")
    if isinstance(ev, dict):
        kind = str(ev.get("kind") or "").strip().lower()
        if kind in {"test", "trace"}:
            return kind
    verifier = str(behavior.get("verifier") or "").strip().lower()
    if verifier == "test-adapter":
        return "test"
    return "trace"


def behavior_test_selectors(behavior: dict[str, Any]) -> list[str]:
    """Return declared test class/method selectors for a behavior."""
    if not isinstance(behavior, dict):
        return []
    ev = behavior.get("evidence")
    raw = ev.get("tests") if isinstance(ev, dict) and "tests" in ev else behavior.get("tests")
    if not isinstance(raw, list):
        return []
    return [str(s).strip() for s in raw if isinstance(s, str) and str(s).strip()]


def behavior_test_tag(behavior: dict[str, Any]) -> str | None:
    if not isinstance(behavior, dict):
        return None
    ev = behavior.get("evidence")
    if isinstance(ev, dict) and ev.get("tag"):
        return str(ev["tag"]).strip()
    if behavior.get("tag"):
        return str(behavior["tag"]).strip()
    return None


def behavior_verifier(behavior: dict[str, Any]) -> str:
    return "test-adapter" if behavior_evidence_kind(behavior) == "test" else "trace"


def is_test_adapter_behavior(behavior: dict[str, Any]) -> bool:
    return isinstance(behavior, dict) and behavior_evidence_kind(behavior) == "test"


def mapped_test_behaviors(pack: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(pack, dict):
        return []
    return [b for b in (pack.get("behaviors") or []) if isinstance(b, dict) and is_test_adapter_behavior(b)]


def trace_verified_behaviors(pack: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(pack, dict):
        return []
    return [b for b in (pack.get("behaviors") or []) if isinstance(b, dict) and not is_test_adapter_behavior(b)]


def behavior_declared_operations(behavior: dict[str, Any]) -> list[str]:
    ops: list[str] = []
    single = behavior.get("operation")
    if isinstance(single, str) and single.strip():
        ops.append(single.strip())
    multi = behavior.get("operations")
    if isinstance(multi, list):
        for item in multi:
            if isinstance(item, str) and item.strip() and item.strip() not in ops:
                ops.append(item.strip())
    return ops


def parse_test_selector(selector: str) -> tuple[str, str] | None:
    """Parse `ClassName#methodName` or `path/to/test.py::test_fn` into `(container, method)`."""
    if not isinstance(selector, str):
        return None
    text = selector.strip()
    for sep in ("#", "::"):
        if sep in text:
            left, right = text.rsplit(sep, 1)
            left, right = left.strip(), right.strip()
            if left and right and not any(c.isspace() for c in right):
                return left, right
    return None


@dataclass(frozen=True)
class NormalizedCaseResult:
    """Language-agnostic normalized test case result for Gate decoupling."""

    case_id: str              # e.g. "com.acme.OrderServiceTest#createOrderSuccess"
    status: str               # "passed" | "failed" | "error" | "skipped"
    exception_type: str = ""  # e.g. "java.lang.UnsupportedOperationException"
    detail: str = ""

    def short_exception_type(self) -> str:
        raw = self.exception_type.strip()
        if not raw:
            return ""
        return raw.rsplit(".", 1)[-1].rsplit("$", 1)[-1]

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "status": self.status,
            "exception_type": self.exception_type,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class SuiteExecutionReport:
    """Language-agnostic normalized test suite execution report."""

    adapter: str
    command: tuple[str, ...]
    exit_code: int
    compile_ok: bool
    report_fresh: bool
    retry_count: int
    executed_cases: tuple[str, ...]
    cases: tuple[NormalizedCaseResult, ...]
    passed: int
    failed: int
    errors: int
    skipped: int
    detail: str = ""
    output_tail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter": self.adapter,
            "command": list(self.command),
            "exit_code": self.exit_code,
            "compile_ok": self.compile_ok,
            "report_fresh": self.report_fresh,
            "retry_count": self.retry_count,
            "executed_cases": list(self.executed_cases),
            "cases": [c.to_dict() for c in self.cases],
            "passed": self.passed,
            "failed": self.failed,
            "errors": self.errors,
            "skipped": self.skipped,
            "detail": self.detail,
            "output_tail": self.output_tail,
        }


@runtime_checkable
class TestRunnerAdapter(Protocol):
    """Protocol implemented by language-specific test runner adapters."""

    adapter_name: str

    def run(self, contract: Any, workspace_root: str | Path, *, retry_count: int = 0) -> SuiteExecutionReport:
        ...


@dataclass(frozen=True)
class TestCaseResult:
    classname: str
    name: str
    status: str  # passed | failed | error | skipped
    detail: str = ""
    exception_type: str = ""
    behaviors: tuple[str, ...] = ()

    @property
    def case_id(self) -> str:
        return f"{self.classname}#{self.name}" if self.classname else self.name

    def to_normalized(self) -> NormalizedCaseResult:
        return NormalizedCaseResult(
            case_id=self.case_id,
            status=self.status,
            exception_type=self.exception_type,
            detail=self.detail,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "classname": self.classname,
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "exception_type": self.exception_type,
            "behaviors": list(self.behaviors),
        }


@dataclass(frozen=True)
class TestAdapterReport:
    ok: bool
    adapter: str
    command: tuple[str, ...]
    exit_code: int
    total: int = 0
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    cases: tuple[TestCaseResult, ...] = field(default_factory=tuple)
    verified_behaviors: tuple[str, ...] = ()
    audit_errors: tuple[str, ...] = ()
    missing_mapped_tests: tuple[str, ...] = ()
    output_tail: str = ""
    detail: str = ""
    compile_ok: bool = True
    report_fresh: bool = True
    retry_count: int = 0

    def to_suite_report(self) -> SuiteExecutionReport:
        norm_cases = tuple(c.to_normalized() for c in self.cases)
        executed = tuple(dict.fromkeys(c.case_id for c in norm_cases))
        return SuiteExecutionReport(
            adapter=self.adapter,
            command=self.command,
            exit_code=self.exit_code,
            compile_ok=self.compile_ok,
            report_fresh=self.report_fresh,
            retry_count=self.retry_count,
            executed_cases=executed,
            cases=norm_cases,
            passed=self.passed,
            failed=self.failed,
            errors=self.errors,
            skipped=self.skipped,
            detail=self.detail,
            output_tail=self.output_tail,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "adapter": self.adapter,
            "command": list(self.command),
            "exit_code": self.exit_code,
            "compile_ok": self.compile_ok,
            "report_fresh": self.report_fresh,
            "retry_count": self.retry_count,
            "summary": {
                "total": self.total,
                "passed": self.passed,
                "failed": self.failed,
                "errors": self.errors,
                "skipped": self.skipped,
                "verified_behaviors": len(self.verified_behaviors),
                "audit_errors": len(self.audit_errors),
            },
            "verified_behaviors": list(self.verified_behaviors),
            "audit_errors": list(self.audit_errors),
            "missing_mapped_tests": list(self.missing_mapped_tests),
            "detail": self.detail,
            "output_tail": self.output_tail,
            "cases": [c.to_dict() for c in self.cases],
        }


# ---------------------------------------------------------------------------
# JUnit XML Report Parsing & Dynamic Adapter Execution
# ---------------------------------------------------------------------------


def _snapshot_xml_files(report_dirs: list[Path]) -> dict[Path, tuple[int, str]]:
    snap: dict[Path, tuple[int, str]] = {}
    for d in report_dirs:
        if d.is_file() and d.suffix.lower() == ".xml":
            try:
                snap[d.resolve()] = (d.stat().st_mtime_ns, hashlib.sha256(d.read_bytes()).hexdigest())
            except OSError:
                pass
        elif d.is_dir():
            for f in sorted(d.rglob("*.xml")):
                if f.is_file():
                    try:
                        snap[f.resolve()] = (f.stat().st_mtime_ns, hashlib.sha256(f.read_bytes()).hexdigest())
                    except OSError:
                        pass
    return snap


def _selector_matches_testcase(selector: str, tc: TestCaseResult) -> bool:
    parsed = parse_test_selector(selector)
    if parsed is None:
        # Class-level selector (e.g. "com.acme.OrderServiceTest" or "OrderServiceTest")
        sel = selector.strip().replace("/", ".").removesuffix(".java").removesuffix(".py").removesuffix(".ts")
        if not sel or any(c.isspace() for c in sel):
            return False
        simple_cls = sel.rsplit(".", 1)[-1]
        tc_cls = tc.classname
        return (
            tc_cls == sel
            or tc_cls == simple_cls
            or tc_cls.endswith("." + simple_cls)
            or tc_cls.endswith("$" + simple_cls)
            or tc_cls.endswith("." + sel)
        )
    container, method = parsed
    simple_cls = container.replace("/", ".").removesuffix(".py").rsplit(".", 1)[-1]
    tc_cls = tc.classname
    cls_ok = (
        tc_cls == container
        or tc_cls == simple_cls
        or tc_cls.endswith("." + simple_cls)
        or tc_cls.endswith("$" + simple_cls)
        or tc_cls.endswith("." + container.replace("/", ".").removesuffix(".py"))
    )
    if not cls_ok:
        return False
    tc_name = tc.name
    return (
        tc_name == method
        or tc_name.startswith(method + "(")
        or tc_name.startswith(method + "[")
    )


def clean_report_dirs(root: str | Path) -> list[Path]:
    """Recursively remove standard JUnit report directories under `root`."""
    base = Path(root).resolve()
    removed: list[Path] = []
    if not base.is_dir():
        return removed
    skip_dirs = {".git", ".gradle", "node_modules", ".factory"}
    for dirpath, dirnames, _ in os.walk(base, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        cur = Path(dirpath)
        rel_parts = cur.relative_to(base).parts
        if len(rel_parts) >= 2 and (
            (rel_parts[-2] == "build" and rel_parts[-1] == "test-results")
            or (rel_parts[-2] == "target" and rel_parts[-1] in ("surefire-reports", "failsafe-reports"))
        ):
            shutil.rmtree(cur, ignore_errors=True)
            removed.append(cur)
            dirnames[:] = []
    return removed


def detect_compile_ok(output_text: str, exit_code: int, total_cases: int) -> bool:
    """Heuristically distinguish compilation failure from test execution failure."""
    if total_cases > 0:
        return True
    if exit_code == 0:
        return True
    for pat in _COMPILE_ERROR_PATTERNS:
        if pat.search(output_text):
            return False
    return True


def _check_xml_files_fresh(report_paths: Sequence[Path], start_ns: int) -> bool:
    """Return True if at least one XML report exists and none predate `start_ns`."""
    found = False
    for rp in report_paths:
        files: list[Path] = []
        if rp.is_file() and rp.suffix.lower() == ".xml":
            files = [rp]
        elif rp.is_dir():
            files = [f for f in rp.rglob("*.xml") if f.is_file()]
        for f in files:
            found = True
            try:
                # Allow 1ms filesystem timestamp granularity tolerance
                if f.stat().st_mtime_ns + 1_000_000 < start_ns:
                    return False
            except OSError:
                return False
    return found


def discover_junit_report_paths(
    test_cwd: Path,
    run_root: Path,
    workspace_root: Path,
    report_path_raw: Any = None,
) -> list[Path]:
    """Discover all candidate JUnit XML report files/directories without stopping at the first match."""
    del workspace_root
    paths: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            paths.append(rp)

    bases = [test_cwd] if run_root.resolve() == test_cwd.resolve() else [test_cwd, run_root]
    if report_path_raw is not None:
        if isinstance(report_path_raw, str):
            raw_items = [report_path_raw.strip()] if report_path_raw.strip() else []
        elif isinstance(report_path_raw, list):
            raw_items = [str(x).strip() for x in report_path_raw if isinstance(x, str) and x.strip()]
        else:
            raw_items = []
        if raw_items:
            for item in raw_items:
                if any(ch in item for ch in ("*", "?", "[")):
                    parts = Path(item).parts
                    prefix_parts: list[str] = []
                    for part in parts:
                        if any(ch in part for ch in ("*", "?", "[")):
                            break
                        prefix_parts.append(part)
                    for base in bases:
                        if prefix_parts:
                            _add(base / Path(*prefix_parts))
                        for matched in sorted(base.glob(item)):
                            _add(matched)
                else:
                    if Path(item).is_absolute():
                        _add(Path(item))
                    elif run_root.resolve() == test_cwd.resolve():
                        _add(test_cwd / item)
                    else:
                        if (test_cwd / item).exists():
                            _add(test_cwd / item)
                        _add(run_root / item)
            return paths

    search_roots = [run_root] if run_root.resolve() == test_cwd.resolve() else [run_root, test_cwd]
    for sroot in search_roots:
        g_build = detect_gradle_build_dir_name(sroot)
        _add(sroot / "target" / "surefire-reports")
        _add(sroot / "target" / "failsafe-reports")
        _add(sroot / "target" / "test-results")
        _add(sroot / "build" / "test-results")
        if g_build != "build":
            _add(sroot / g_build / "test-results")
        _add(sroot / "test-reports")
        _add(sroot / "reports" / "junit")
    return paths


def parse_junit_xml_report_paths(
    report_paths: Sequence[Path],
    *,
    test_behaviors: dict[str, Any] | None = None,
    only_fresh_against: dict[Path, tuple[int, str]] | None = None,
) -> list[TestCaseResult]:
    """Parse all unique `*.xml` JUnit report files across every path in `report_paths`."""
    xml_files: list[Path] = []
    seen_xml: set[Path] = set()
    for report_path in report_paths:
        if report_path.is_file():
            rp = report_path.resolve()
            if rp not in seen_xml:
                seen_xml.add(rp)
                xml_files.append(rp)
        elif report_path.is_dir():
            for f in sorted(report_path.rglob("*.xml")):
                if f.is_file():
                    rp = f.resolve()
                    if rp not in seen_xml:
                        seen_xml.add(rp)
                        xml_files.append(rp)
    if only_fresh_against is not None:
        fresh: list[Path] = []
        for f in xml_files:
            prev = only_fresh_against.get(f)
            if prev is None:
                fresh.append(f)
                continue
            try:
                cur_sig = (f.stat().st_mtime_ns, hashlib.sha256(f.read_bytes()).hexdigest())
            except OSError:
                continue
            if cur_sig != prev:
                fresh.append(f)
        xml_files = fresh
    if not xml_files:
        return []

    mapping = test_behaviors or {}
    cases: list[TestCaseResult] = []
    for xml_file in xml_files:
        try:
            tree = ET.parse(xml_file)
        except ET.ParseError:
            continue
        root = tree.getroot()
        for tc in root.iter("testcase"):
            classname = str(tc.attrib.get("classname") or "")
            name = str(tc.attrib.get("name") or "")
            failure = tc.find("failure")
            error = tc.find("error")
            skipped = tc.find("skipped")
            exc_type = ""
            if failure is not None:
                status = "failed"
                exc_type = str(failure.attrib.get("type") or "")
                detail = (failure.attrib.get("message") or (failure.text or "")).strip()[:300]
            elif error is not None:
                status = "error"
                exc_type = str(error.attrib.get("type") or "")
                detail = (error.attrib.get("message") or (error.text or "")).strip()[:300]
            elif skipped is not None:
                status = "skipped"
                detail = (skipped.attrib.get("message") or "").strip()[:200]
            else:
                status = "passed"
                detail = ""

            matched_behs: list[str] = []
            full_id = f"{classname}.{name}" if classname else name
            for pattern, beh_val in mapping.items():
                if pattern and (str(pattern) in full_id or "#" in str(pattern)):
                    if "#" in str(pattern) or "::" in str(pattern):
                        dummy_tc = TestCaseResult(classname=classname, name=name, status=status)
                        if not _selector_matches_testcase(str(pattern), dummy_tc):
                            continue
                    elif str(pattern) not in full_id:
                        continue
                    if isinstance(beh_val, list):
                        matched_behs.extend(str(b) for b in beh_val)
                    else:
                        matched_behs.append(str(beh_val))
            cases.append(TestCaseResult(
                classname=classname,
                name=name,
                status=status,
                detail=detail,
                exception_type=exc_type,
                behaviors=tuple(dict.fromkeys(matched_behs)),
            ))
    return cases


def parse_junit_xml_reports(
    report_path: Path,
    *,
    test_behaviors: dict[str, Any] | None = None,
    only_fresh_against: dict[Path, tuple[int, str]] | None = None,
) -> list[TestCaseResult]:
    """Parse one JUnit XML file or all `*.xml` files under a report directory."""
    return parse_junit_xml_report_paths(
        [report_path],
        test_behaviors=test_behaviors,
        only_fresh_against=only_fresh_against,
    )


def _normalize_test_command(raw_cmd: Any) -> list[str]:
    if isinstance(raw_cmd, str):
        return shlex.split(raw_cmd)
    if isinstance(raw_cmd, list):
        return [str(x) for x in raw_cmd if str(x) != ""]
    return []


def run_test_adapter(
    contract,
    workspace_root: str | Path,
    *,
    clean_reports: bool = True,
    retry_count: int = 0,
) -> TestAdapterReport:
    """Execute the `runner.yaml` integration-test adapter and verify mapped selectors."""
    from bpack.runner import apply_gradle_settings, build_env

    ws = Path(workspace_root).resolve()
    runner = contract.runner or {}
    adapter = str(runner.get("adapter") or "junit-xml").strip().lower()
    raw_cmd = runner.get("test_command")
    cmd = _normalize_test_command(raw_cmd)
    if not cmd:
        return TestAdapterReport(
            ok=False,
            adapter=adapter,
            command=(),
            exit_code=2,
            compile_ok=False,
            report_fresh=False,
            retry_count=retry_count,
            detail="runner.yaml missing non-empty `test_command`",
        )

    raw_cwd = runner.get("test_cwd") or contract.run_root
    test_cwd = Path(raw_cwd).expanduser()
    test_cwd = test_cwd.resolve() if test_cwd.is_absolute() else (ws / test_cwd).resolve()
    try:
        test_cwd.relative_to(ws)
    except ValueError:
        return TestAdapterReport(
            ok=False,
            adapter=adapter,
            command=tuple(cmd),
            exit_code=2,
            compile_ok=False,
            report_fresh=False,
            retry_count=retry_count,
            detail=f"test_cwd {raw_cwd!r} escapes workspace {ws}",
        )
    if not test_cwd.is_dir():
        return TestAdapterReport(
            ok=False,
            adapter=adapter,
            command=tuple(cmd),
            exit_code=2,
            compile_ok=False,
            report_fresh=False,
            retry_count=retry_count,
            detail=f"test_cwd does not exist: {test_cwd}",
        )

    cmd = apply_gradle_settings(
        cmd,
        runner,
        root=test_cwd,
        force_no_build_cache=True,
        force_rerun_test_tasks=True,
    )

    run_root = contract.resolve_run_root(ws)
    report_path_raw = runner.get("report_path")
    if clean_reports:
        clean_report_dirs(ws)
    pre_report_paths = discover_junit_report_paths(test_cwd, run_root, ws, report_path_raw)
    before_xml = _snapshot_xml_files(pre_report_paths)
    start_ns = time.time_ns()

    timeout = float(runner.get("test_timeout") or 300.0)
    extra_env = {str(k): str(v) for k, v in (runner.get("env") or {}).items()} if isinstance(runner.get("env"), dict) else {}
    env = build_env(extra_env)
    services = runner.get("services") if isinstance(runner.get("services"), list) else ()

    try:
        with ExternalServicesContext(services, root=test_cwd, base_env=env, trace_id="test-adapter") as svc_env:
            env.update(svc_env)
            proc = subprocess.run(
                cmd,
                cwd=str(test_cwd),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
    except subprocess.TimeoutExpired:
        return TestAdapterReport(
            ok=False,
            adapter=adapter,
            command=tuple(cmd),
            exit_code=124,
            compile_ok=True,
            report_fresh=False,
            retry_count=retry_count,
            detail=f"test_command timed out after {timeout:g}s",
        )
    except (OSError, ValueError) as exc:
        return TestAdapterReport(
            ok=False,
            adapter=adapter,
            command=tuple(cmd),
            exit_code=2,
            compile_ok=False,
            report_fresh=False,
            retry_count=retry_count,
            detail=f"failed to run test_command: {exc}",
        )

    raw_out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    output_tail = raw_out[-1200:] if len(raw_out) > 1200 else raw_out

    combined_beh_map: dict[str, list[str]] = {}
    if isinstance(runner.get("test_behaviors"), dict):
        for k, v in runner["test_behaviors"].items():
            combined_beh_map.setdefault(str(k), []).extend(
                [str(x) for x in v] if isinstance(v, list) else [str(v)]
            )
    adapter_behs = mapped_test_behaviors(contract.pack)
    for beh in adapter_behs:
        bid = str(beh.get("id") or "")
        for sel in behavior_test_selectors(beh):
            if bid:
                combined_beh_map.setdefault(sel, []).append(bid)

    cases: list[TestCaseResult] = []
    report_fresh = False
    if adapter == "junit-xml" or report_path_raw or adapter_behs:
        post_report_paths = discover_junit_report_paths(test_cwd, run_root, ws, report_path_raw)
        cases = parse_junit_xml_report_paths(
            post_report_paths,
            test_behaviors=combined_beh_map,
            only_fresh_against=before_xml,
        )
        report_fresh = _check_xml_files_fresh(post_report_paths, start_ns) and bool(cases)
    else:
        report_fresh = True

    total = len(cases)
    passed = sum(1 for c in cases if c.status == "passed")
    failed = sum(1 for c in cases if c.status == "failed")
    errored = sum(1 for c in cases if c.status == "error")
    skipped = sum(1 for c in cases if c.status == "skipped")
    compile_ok = detect_compile_ok(raw_out, proc.returncode, total)

    verified_behs: list[str] = []
    missing_mapped: list[str] = []
    for beh in adapter_behs:
        bid = str(beh.get("id") or "")
        selectors = behavior_test_selectors(beh)
        beh_ok = bool(selectors)
        for sel in selectors:
            matching_cases = [tc for tc in cases if _selector_matches_testcase(sel, tc)]
            if not matching_cases:
                beh_ok = False
                missing_mapped.append(f"{bid}: mapped test {sel!r} did not appear in fresh JUnit XML report")
            elif any(tc.status != "passed" for tc in matching_cases):
                beh_ok = False
                bad_st = ", ".join(sorted({tc.status for tc in matching_cases if tc.status != "passed"}))
                missing_mapped.append(f"{bid}: mapped test {sel!r} did not pass (status: {bad_st})")
        if beh_ok:
            verified_behs.append(bid)

    mapping_errors = tuple(missing_mapped)

    if adapter == "junit-xml" or adapter_behs:
        ok = (
            proc.returncode == 0
            and compile_ok
            and report_fresh
            and total > 0
            and failed == 0
            and errored == 0
            and not mapping_errors
        )
        if not compile_ok:
            detail = f"compilation failed (exit {proc.returncode})"
        elif mapping_errors:
            detail = f"{len(mapping_errors)} mapped-test verification error(s): {mapping_errors[0]}"
        elif proc.returncode != 0:
            detail = f"test_command exited {proc.returncode}"
        elif total == 0:
            detail = "no JUnit XML test cases found in fresh reports (fail-closed)"
        elif not report_fresh:
            detail = "JUnit XML reports are stale (fail-closed)"
        else:
            beh_note = f", {len(verified_behs)} mapped behavior(s) verified" if adapter_behs else ""
            detail = f"{passed}/{total} passed, {failed} failed, {errored} error(s), {skipped} skipped{beh_note}"
    else:
        ok = proc.returncode == 0 and compile_ok and not mapping_errors
        detail = f"exit {proc.returncode}" + (f" ({passed}/{total} passed)" if total else "")

    return TestAdapterReport(
        ok=ok,
        adapter=adapter,
        command=tuple(cmd),
        exit_code=proc.returncode,
        total=total,
        passed=passed,
        failed=failed,
        errors=errored,
        skipped=skipped,
        cases=tuple(cases),
        verified_behaviors=tuple(verified_behs),
        audit_errors=mapping_errors,
        missing_mapped_tests=mapping_errors,
        output_tail=output_tail,
        detail=detail,
        compile_ok=compile_ok,
        report_fresh=report_fresh,
        retry_count=retry_count,
    )


class JUnitGradleAdapter:
    """Default `TestRunnerAdapter` implementation for Gradle/Maven JUnit XML suites."""

    adapter_name = "junit-gradle"

    def __init__(self, adapter_name: str = "junit-gradle") -> None:
        self.adapter_name = adapter_name

    def run(self, contract: Any, workspace_root: str | Path, *, retry_count: int = 0) -> SuiteExecutionReport:
        rep = run_test_adapter(contract, workspace_root, clean_reports=True, retry_count=retry_count)
        return rep.to_suite_report()
