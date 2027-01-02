"""Scripted and in-process mock drivers for deterministic E2E testing."""

from __future__ import annotations

import shlex
import sys
import time
from typing import Any, Callable, Sequence

from factory.drivers.base import (
    AgentResult,
    AgentTask,
    DriverPolicyError,
    _default_transcript_path,
    run_subprocess_driver,
)


class ScriptDriver:
    """Runs an external command/script receiving FACTORY_* env vars and prompt file path."""

    name = "script"
    vendor = "local"

    def __init__(
        self,
        command: str | Sequence[str] | None = None,
        *,
        vendor: str = "local",
        options: dict[str, Any] | None = None,
    ) -> None:
        opts = options or {}
        cmd = opts.get("command", command)
        if isinstance(cmd, str):
            self.command = tuple(shlex.split(cmd))
        elif cmd:
            self.command = tuple(str(x) for x in cmd)
        else:
            self.command = ()
        self.vendor = str(opts.get("vendor") or vendor)
        self.readonly_safe = bool(opts.get("readonly_safe", False))
        if opts.get("name"):
            self.name = str(opts["name"])

    def run(self, task: AgentTask) -> AgentResult:
        if not self.command:
            raise ValueError("ScriptDriver requires `command` option")
        if not task.tool_policy.allow_write and not self.readonly_safe and not task.tool_policy.sandbox_runner:
            raise DriverPolicyError(
                "script driver cannot guarantee read-only ToolPolicy without "
                "`drivers.options.script.readonly_safe: true` or `policy.sandbox_runner`"
            )
        t_base = _default_transcript_path(task)
        prompt_file = t_base.with_suffix(".prompt.md")
        prompt_file.parent.mkdir(parents=True, exist_ok=True)
        prompt_file.write_text(task.prompt, encoding="utf-8", newline="\n")

        env = dict(task.env)
        env["FACTORY_ROLE"] = task.role
        env["FACTORY_WORKDIR"] = str(task.workdir)
        env["FACTORY_PROMPT_FILE"] = str(prompt_file)
        env["FACTORY_PYTHON"] = sys.executable

        enriched = AgentTask(
            role=task.role,
            workdir=task.workdir,
            prompt=task.prompt,
            timeout_s=task.timeout_s,
            tool_policy=task.tool_policy,
            env=env,
            transcript_path=task.transcript_path,
            env_allowlist=task.env_allowlist,
        )
        return run_subprocess_driver(self.command, enriched, driver_name=self.name)


class CallbackDriver:
    """In-process Python callback driver for fast unit and orchestrator tests."""

    def __init__(
        self,
        fn: Callable[[AgentTask], tuple[int, str] | AgentResult],
        *,
        name: str = "callback",
        vendor: str = "mock",
        supports_readonly: bool = True,
    ) -> None:
        self._fn = fn
        self.name = name
        self.vendor = vendor
        self.supports_readonly = supports_readonly
        self.calls: list[AgentTask] = []

    def run(self, task: AgentTask) -> AgentResult:
        if not task.tool_policy.allow_write and not self.supports_readonly and not task.tool_policy.sandbox_runner:
            raise DriverPolicyError(f"driver {self.name!r} does not support read-only ToolPolicy")
        self.calls.append(task)
        transcript_path = _default_transcript_path(task)
        transcript_path.parent.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        outcome = self._fn(task)
        duration_s = round(time.monotonic() - started, 3)
        if isinstance(outcome, AgentResult):
            return outcome
        exit_code, summary = outcome
        transcript_path.write_text(
            f"# driver: {self.name}\n# role: {task.role}\n# exit_code: {exit_code}\n\n{summary}\n",
            encoding="utf-8",
            newline="\n",
        )
        return AgentResult(
            exit_code=exit_code,
            transcript_path=transcript_path,
            summary=summary,
            duration_s=duration_s,
        )
