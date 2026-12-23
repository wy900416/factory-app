"""Prompt template loader for factory-app roles."""

from __future__ import annotations

from pathlib import Path

PROMPTS_DIR = Path(__file__).resolve().parent


def render_prompt(template_name: str, values: dict[str, str]) -> str:
    path = PROMPTS_DIR / template_name
    text = path.read_text(encoding="utf-8")
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    return text
