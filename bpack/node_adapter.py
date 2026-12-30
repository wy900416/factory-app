"""Node / TypeScript `TestRunnerAdapter` for Vitest & Jest JSON reports (v2 Phase 3).

Produces the exact same language-agnostic `SuiteExecutionReport` consumed by
`bpack.gate`, requiring zero changes to Gate's merge/contract-red logic.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any

from bpack.test_adapter import NormalizedCaseResult, SuiteExecutionReport, detect_compile_ok


def _extract_error_type(message: str) -> str:
    if not message:
        return ""
    first_line = message.strip().splitlines()[0]
    for token in ("AssertionError", "TypeError", "ReferenceError", "SyntaxError", "Error"):
        if token in first_line:
            return token
    return ""


def parse_jest_vitest_json_report(
    report: dict[str, Any],
    *,
    repo_root: str | Path | None = None,
) -> list[NormalizedCaseResult]:
    """Parse Jest / Vitest `--reporter=json` output into `NormalizedCaseResult` items."""
    root_path = Path(repo_root).resolve() if repo_root else None
    cases: list[NormalizedCaseResult] = []
    for suite in report.get("testResults") or []:
        if not isinstance(suite, dict):
            continue
        raw_name = str(suite.get("name") or "")
        if root_path and raw_name:
            try:
                suite_id = Path(raw_name).resolve().relative_to(root_path).as_posix()
            except ValueError:
                suite_id = raw_name
        else:
            suite_id = raw_name

        for ar in suite.get("assertionResults") or []:
            if not isinstance(ar, dict):
                continue
            title = str(ar.get("fullName") or ar.get("title") or "").strip()
            raw_status = str(ar.get("status") or "").strip().lower()
            if raw_status == "passed":
                status = "passed"
            elif raw_status in ("failed", "fail"):
                status = "failed"
            elif raw_status in ("pending", "skipped", "todo", "disabled"):
                status = "skipped"
            else:
                status = "error"
            failures = ar.get("failureMessages") or []
            detail = "\n".join(str(m) for m in failures).strip()[:300]
            exc_type = _extract_error_type(detail) if status in ("failed", "error") else ""
            case_id = f"{suite_id}#{title}" if suite_id else title
            cases.append(NormalizedCaseResult(
                case_id=case_id,
                status=status,
                exception_type=exc_type,
                detail=detail,
            ))
    return cases


class NodeTestAdapter:
    """`TestRunnerAdapter` implementation for Vitest and Jest JSON reporters."""

    def __init__(self, adapter_name: str = "vitest") -> None:
        self.adapter_name = adapter_name

    def run(
        self,
        contract: Any,
        workspace_root: str | Path,
        *,
        retry_count: int = 0,
    ) -> SuiteExecutionReport:
        ws = Path(workspace_root).resolve()
        runner = getattr(contract, "runner", None) or {}
        raw_cmd = runner.get("test_command")
        if isinstance(raw_cmd, str):
            cmd = shlex.split(raw_cmd)
        elif isinstance(raw_cmd, list):
            cmd = [str(x) for x in raw_cmd if str(x)]
        else:
            cmd = []
        if not cmd:
            return SuiteExecutionReport(
                adapter=self.adapter_name,
                command=(),
                exit_code=2,
                compile_ok=False,
                report_fresh=False,
                retry_count=retry_count,
                executed_cases=(),
                cases=(),
                passed=0,
                failed=0,
                errors=0,
                skipped=0,
                detail="runner.yaml missing non-empty `test_command`",
            )

        raw_report = runner.get("report_path") or "test-results.json"
        report_file = Path(str(raw_report))
        if not report_file.is_absolute():
            report_file = ws / report_file
        if report_file.is_file():
            try:
                report_file.unlink()
            except OSError:
                pass

        start_ns = time.time_ns()
        timeout = float(runner.get("test_timeout") or 300.0)
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(ws),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return SuiteExecutionReport(
                adapter=self.adapter_name,
                command=tuple(cmd),
                exit_code=124,
                compile_ok=True,
                report_fresh=False,
                retry_count=retry_count,
                executed_cases=(),
                cases=(),
                passed=0,
                failed=0,
                errors=0,
                skipped=0,
                detail=f"test_command timed out after {timeout:g}s",
            )

        raw_out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        output_tail = raw_out[-1200:] if len(raw_out) > 1200 else raw_out
        cases: list[NormalizedCaseResult] = []
        report_fresh = False
        if report_file.is_file():
            try:
                report_fresh = report_file.stat().st_mtime_ns + 1_000_000 >= start_ns
                data = json.loads(report_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    cases = parse_jest_vitest_json_report(data, repo_root=ws)
            except (OSError, json.JSONDecodeError):
                report_fresh = False

        passed = sum(1 for c in cases if c.status == "passed")
        failed = sum(1 for c in cases if c.status == "failed")
        errors = sum(1 for c in cases if c.status == "error")
        skipped = sum(1 for c in cases if c.status == "skipped")
        compile_ok = detect_compile_ok(raw_out, proc.returncode, len(cases))
        executed = tuple(dict.fromkeys(c.case_id for c in cases))

        return SuiteExecutionReport(
            adapter=self.adapter_name,
            command=tuple(cmd),
            exit_code=proc.returncode,
            compile_ok=compile_ok,
            report_fresh=report_fresh and bool(cases),
            retry_count=retry_count,
            executed_cases=executed,
            cases=tuple(cases),
            passed=passed,
            failed=failed,
            errors=errors,
            skipped=skipped,
            detail=f"{passed}/{len(cases)} passed, {failed} failed, {errors} error(s), {skipped} skipped",
            output_tail=output_tail,
        )
