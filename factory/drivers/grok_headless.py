"""xAI Grok Build headless driver."""

from __future__ import annotations

import json
from typing import Any, Sequence

from factory.drivers.base import AgentResult, AgentTask, DriverPolicyError, run_subprocess_driver


def _parse_grok_output(stdout: str, stderr: str) -> tuple[str, dict[str, Any] | None]:
    stripped = stdout.strip()
    if stripped:
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            pass
        else:
            if isinstance(payload, dict):
                text = (
                    payload.get("summary")
                    or payload.get("result")
                    or payload.get("message")
                    or payload.get("output")
                    or stripped
                )
                usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else None
                return str(text)[:1000], usage
    fallback = stripped or stderr.strip()
    return fallback[-1000:] if len(fallback) > 1000 else fallback, None


class GrokHeadlessDriver:
    """Invokes Grok Build in headless mode (`grok -p <prompt> --directory <workdir>`)."""

    name = "grok-headless"
    vendor = "xai"

    def __init__(
        self,
        *,
        executable: str = "grok",
        model: str | None = None,
        extra_args: Sequence[str] = (),
        output_format: str | None = "json",
        options: dict[str, Any] | None = None,
    ) -> None:
        opts = options or {}
        self.executable = str(opts.get("executable") or executable)
        self.model = opts.get("model", model)
        self.output_format = opts.get("output_format", output_format)
        raw_extra = opts.get("extra_args", extra_args)
        self.extra_args = tuple(str(x) for x in raw_extra) if raw_extra else ()
        raw_ro = opts.get("readonly_args")
        self.readonly_args = tuple(str(x) for x in raw_ro) if raw_ro else ()

    def build_command(self, task: AgentTask) -> list[str]:
        if not task.tool_policy.allow_write and not self.readonly_args and not task.tool_policy.sandbox_runner:
            raise DriverPolicyError(
                "grok-headless cannot enforce read-only ToolPolicy natively; "
                "configure `drivers.options.grok-headless.readonly_args` or `policy.sandbox_runner`"
            )
        cmd = [self.executable, "-p", task.prompt, "--directory", str(task.workdir)]
        if self.output_format:
            cmd += ["--output-format", str(self.output_format)]
        if self.model:
            cmd += ["--model", str(self.model)]
        if not task.tool_policy.allow_write and self.readonly_args:
            cmd.extend(self.readonly_args)
        cmd.extend(self.extra_args)
        return cmd

    def run(self, task: AgentTask) -> AgentResult:
        return run_subprocess_driver(
            self.build_command(task),
            task,
            driver_name=self.name,
            summary_parser=_parse_grok_output,
        )
