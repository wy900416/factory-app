"""Existing integration-test adapter (JUnit XML / Maven / Gradle / pytest / command).

Lets `bpack` and `factory` reuse application-provided verification infrastructure
(e.g. `@SpringBootTest`, `@EmbeddedKafka`, `mvn test`, `pytest --junitxml`) as a
first-class fail-closed gate check, while honoring `runner.yaml` `services:` and
`env:` lifecycle configuration.
"""

from __future__ import annotations

import shlex
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bpack.services import ExternalServicesContext


@dataclass(frozen=True)
class TestCaseResult:
    classname: str
    name: str
    status: str  # passed | failed | error | skipped
    detail: str = ""
    behaviors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "classname": self.classname,
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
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
    output_tail: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "adapter": self.adapter,
            "command": list(self.command),
            "exit_code": self.exit_code,
            "summary": {
                "total": self.total,
                "passed": self.passed,
                "failed": self.failed,
                "errors": self.errors,
                "skipped": self.skipped,
            },
            "detail": self.detail,
            "output_tail": self.output_tail,
            "cases": [c.to_dict() for c in self.cases],
        }


def parse_junit_xml_reports(
    report_path: Path,
    *,
    test_behaviors: dict[str, Any] | None = None,
) -> list[TestCaseResult]:
    """Parse one JUnit XML file or all `*.xml` files under a report directory."""
    xml_files: list[Path] = []
    if report_path.is_file():
        xml_files = [report_path]
    elif report_path.is_dir():
        xml_files = sorted(report_path.rglob("*.xml"))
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
            if failure is not None:
                status = "failed"
                detail = (failure.attrib.get("message") or (failure.text or "")).strip()[:300]
            elif error is not None:
                status = "error"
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
                if pattern and str(pattern) in full_id:
                    if isinstance(beh_val, list):
                        matched_behs.extend(str(b) for b in beh_val)
                    else:
                        matched_behs.append(str(beh_val))
            cases.append(TestCaseResult(
                classname=classname,
                name=name,
                status=status,
                detail=detail,
                behaviors=tuple(dict.fromkeys(matched_behs)),
            ))
    return cases


def _normalize_test_command(raw_cmd: Any) -> list[str]:
    if isinstance(raw_cmd, str):
        return shlex.split(raw_cmd)
    if isinstance(raw_cmd, list):
        return [str(x) for x in raw_cmd if str(x) != ""]
    return []


def run_test_adapter(
    contract,
    workspace_root: str | Path,
) -> TestAdapterReport:
    """Execute the `runner.yaml` integration-test adapter with external services lifecycle."""
    from bpack.runner import build_env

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
            detail=f"test_cwd {raw_cwd!r} escapes workspace {ws}",
        )
    if not test_cwd.is_dir():
        return TestAdapterReport(
            ok=False,
            adapter=adapter,
            command=tuple(cmd),
            exit_code=2,
            detail=f"test_cwd does not exist: {test_cwd}",
        )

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
            detail=f"test_command timed out after {timeout:g}s",
        )
    except (OSError, ValueError) as exc:
        return TestAdapterReport(
            ok=False,
            adapter=adapter,
            command=tuple(cmd),
            exit_code=2,
            detail=f"failed to run test_command: {exc}",
        )

    raw_out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    output_tail = raw_out[-1200:] if len(raw_out) > 1200 else raw_out

    report_path_raw = runner.get("report_path")
    cases: list[TestCaseResult] = []
    if adapter == "junit-xml" or report_path_raw:
        r_path = (
            (test_cwd / str(report_path_raw)).resolve()
            if report_path_raw
            else None
        )
        if r_path is None:
            for candidate in (
                test_cwd / "target" / "surefire-reports",
                test_cwd / "target" / "failsafe-reports",
                test_cwd / "build" / "test-results" / "test",
            ):
                if candidate.is_dir():
                    r_path = candidate
                    break
        if r_path is not None and r_path.exists():
            cases = parse_junit_xml_reports(r_path, test_behaviors=runner.get("test_behaviors"))

    total = len(cases)
    passed = sum(1 for c in cases if c.status == "passed")
    failed = sum(1 for c in cases if c.status == "failed")
    errored = sum(1 for c in cases if c.status == "error")
    skipped = sum(1 for c in cases if c.status == "skipped")

    if adapter == "junit-xml":
        ok = proc.returncode == 0 and total > 0 and failed == 0 and errored == 0
        if proc.returncode != 0:
            detail = f"test_command exited {proc.returncode}"
        elif total == 0:
            detail = "no JUnit XML test cases found (fail-closed)"
        else:
            detail = f"{passed}/{total} passed, {failed} failed, {errored} error(s), {skipped} skipped"
    else:
        ok = proc.returncode == 0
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
        output_tail=output_tail,
        detail=detail,
    )
