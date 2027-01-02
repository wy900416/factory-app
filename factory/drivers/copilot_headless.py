"""GitHub Copilot CLI headless driver."""

from __future__ import annotations

import shlex
import tempfile
from pathlib import Path
from typing import Any, Sequence

from factory.drivers.base import (
    DEFAULT_READONLY_AVAILABLE_TOOLS,
    AgentResult,
    AgentTask,
    DriverPolicyError,
    run_subprocess_driver,
)

_PLACEHOLDERS = ("{prompt}", "{prompt_file}", "{workdir}", "{executable}", "{model}", "{available_tools}", "{excluded_tools}")


def _parse_command_option(raw: Any) -> tuple[str, ...] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        tokens = shlex.split(raw)
        if not tokens:
            raise ValueError("drivers.options.copilot-headless.command must not be empty")
        return tuple(tokens)
    if isinstance(raw, Sequence):
        tokens = [str(item) for item in raw if str(item) != ""]
        if not tokens:
            raise ValueError("drivers.options.copilot-headless.command must not be empty")
        return tuple(tokens)
    raise ValueError(
        f"drivers.options.copilot-headless.command must be a list of strings or command string, got {type(raw).__name__}"
    )


class CopilotHeadlessDriver:
    """Invokes Copilot CLI in headless prompt mode (`copilot -p <prompt>`) or via a custom wrapper.

    Supported options under `drivers.options.copilot-headless`:
    - `executable`: binary name/path (default: `"copilot"`).
    - `command`: optional wrapper command (list of strings or string).
      - Without placeholders, replaces `[executable]` as the command prefix.
      - With placeholders (`{prompt}`, `{prompt_file}`, `{workdir}`, `{executable}`,
        `{model}`, `{available_tools}`, `{excluded_tools}`), formats each token directly.
    - `prompt_mode`: `"arg"` (default, passes `-p <prompt>`) or `"stdin"` (pipes prompt to stdin).
    - `model`: optional `--model <name>`.
    - `extra_args`: extra CLI flags appended after generated arguments.
    - `debug`: if true, always print stdout/stderr tails to progress output even on exit 0.
    """

    name = "copilot-headless"
    vendor = "github"

    def __init__(
        self,
        *,
        executable: str = "copilot",
        command: Sequence[str] | str | None = None,
        prompt_mode: str = "arg",
        model: str | None = None,
        extra_args: Sequence[str] = (),
        debug: bool = False,
        options: dict[str, Any] | None = None,
    ) -> None:
        opts = options or {}
        self.executable = str(opts.get("executable") or executable)
        raw_command = opts.get("command", command)
        self.command = _parse_command_option(raw_command)
        self.prompt_mode = str(opts.get("prompt_mode") or prompt_mode)
        if self.prompt_mode not in ("arg", "stdin"):
            raise ValueError(
                f"drivers.options.copilot-headless.prompt_mode must be 'arg' or 'stdin', got {self.prompt_mode!r}"
            )
        self.model = opts.get("model", model)
        raw_extra = opts.get("extra_args", extra_args)
        self.extra_args = tuple(str(x) for x in raw_extra) if raw_extra else ()
        self.debug = bool(opts.get("debug", debug))
        self.readonly_verified = bool(opts.get("readonly_verified", False))

    def _uses_template(self) -> bool:
        if not self.command:
            return False
        return any(ph in token for token in self.command for ph in _PLACEHOLDERS)

    def build_command(
        self,
        task: AgentTask,
        *,
        prompt_file: Path | None = None,
    ) -> list[str]:
        strict_readonly = not task.tool_policy.allow_write
        effective_available = task.tool_policy.available_tools
        if strict_readonly and not effective_available:
            effective_available = DEFAULT_READONLY_AVAILABLE_TOOLS

        if self.command and self._uses_template():
            has_avail_placeholder = any("{available_tools}" in tok for tok in self.command)
            if (
                strict_readonly
                and not has_avail_placeholder
                and not self.readonly_verified
                and not task.tool_policy.sandbox_runner
            ):
                raise DriverPolicyError(
                    "copilot-headless custom command template must include `{available_tools}` "
                    "(or set `readonly_verified: true` / `policy.sandbox_runner`) for read-only tasks"
                )
            mapping = {
                "prompt": task.prompt,
                "prompt_file": str(prompt_file) if prompt_file is not None else "",
                "workdir": str(task.workdir),
                "executable": self.executable,
                "model": str(self.model or ""),
                "available_tools": ",".join(effective_available),
                "excluded_tools": ",".join(task.tool_policy.excluded_tools),
            }
            cmd = [token.format(**mapping) for token in self.command]
            cmd.extend(self.extra_args)
            return cmd

        cmd = list(self.command) if self.command else [self.executable]
        if self.prompt_mode == "arg":
            cmd += ["-p", task.prompt]
        if self.model:
            cmd += ["--model", str(self.model)]
        if effective_available:
            cmd += ["--available-tools", ",".join(effective_available)]
        if task.tool_policy.excluded_tools:
            cmd += ["--excluded-tools", ",".join(task.tool_policy.excluded_tools)]
        cmd.extend(self.extra_args)
        return cmd

    def run(self, task: AgentTask) -> AgentResult:
        needs_prompt_file = bool(
            self.command and any("{prompt_file}" in token for token in self.command)
        )
        prompt_file: Path | None = None
        tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
        if needs_prompt_file:
            tmp_ctx = tempfile.TemporaryDirectory(prefix="factory-copilot-prompt-")
            prompt_file = Path(tmp_ctx.name) / "prompt.md"
            prompt_file.write_text(task.prompt, encoding="utf-8", newline="\n")
        try:
            cmd = self.build_command(task, prompt_file=prompt_file)
            input_text = task.prompt if self.prompt_mode == "stdin" else None
            return run_subprocess_driver(
                cmd,
                task,
                driver_name=self.name,
                input_text=input_text,
                debug=self.debug,
            )
        finally:
            if tmp_ctx is not None:
                tmp_ctx.cleanup()
