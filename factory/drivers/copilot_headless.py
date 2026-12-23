"""GitHub Copilot CLI headless driver."""

from __future__ import annotations

from typing import Any, Sequence

from factory.drivers.base import AgentResult, AgentTask, run_subprocess_driver


class CopilotHeadlessDriver:
    """Invokes Copilot CLI in headless prompt mode (`copilot -p <prompt>`)."""

    name = "copilot-headless"
    vendor = "github"

    def __init__(
        self,
        *,
        executable: str = "copilot",
        model: str | None = None,
        extra_args: Sequence[str] = (),
        options: dict[str, Any] | None = None,
    ) -> None:
        opts = options or {}
        self.executable = str(opts.get("executable") or executable)
        self.model = opts.get("model", model)
        raw_extra = opts.get("extra_args", extra_args)
        self.extra_args = tuple(str(x) for x in raw_extra) if raw_extra else ()

    def build_command(self, task: AgentTask) -> list[str]:
        cmd = [self.executable, "-p", task.prompt]
        if self.model:
            cmd += ["--model", str(self.model)]
        if task.tool_policy.available_tools:
            cmd += ["--available-tools", ",".join(task.tool_policy.available_tools)]
        if task.tool_policy.excluded_tools:
            cmd += ["--excluded-tools", ",".join(task.tool_policy.excluded_tools)]
        cmd.extend(self.extra_args)
        return cmd

    def run(self, task: AgentTask) -> AgentResult:
        return run_subprocess_driver(
            self.build_command(task),
            task,
            driver_name=self.name,
        )
