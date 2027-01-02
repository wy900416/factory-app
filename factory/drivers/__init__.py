"""Agent driver registry (copilot-headless, grok-headless, script, mock)."""

from __future__ import annotations

from typing import Any

from factory.config import FactoryConfig
from factory.drivers.base import AgentDriver, AgentResult, AgentTask, DriverPolicyError, ToolPolicy
from factory.drivers.copilot_headless import CopilotHeadlessDriver
from factory.drivers.grok_headless import GrokHeadlessDriver
from factory.drivers.mock import CallbackDriver, ScriptDriver

__all__ = [
    "AgentDriver",
    "AgentResult",
    "AgentTask",
    "CallbackDriver",
    "CopilotHeadlessDriver",
    "DriverPolicyError",
    "GrokHeadlessDriver",
    "ScriptDriver",
    "ToolPolicy",
    "create_driver",
]


def create_driver(name: str, config: FactoryConfig | None = None) -> AgentDriver:
    opts: dict[str, Any] = {}
    if config is not None:
        opts = dict(config.drivers.options.get(name) or {})

    if name == "copilot-headless":
        return CopilotHeadlessDriver(options=opts)
    if name == "grok-headless":
        return GrokHeadlessDriver(options=opts)
    if name == "script":
        return ScriptDriver(options=opts)
    raise ValueError(
        f"unknown driver {name!r}; expected one of: copilot-headless, grok-headless, script"
    )
