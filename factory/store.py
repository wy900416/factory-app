"""Persistent run store under <target-repo>/.factory/runs/<id>/."""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from factory.models import RunState, json_safe, utc_now_iso

RUN_SUBDIRS = ("prompts", "transcripts", "gate-reports", "holdout", "workspaces")
RUN_ID_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-(\d{4})$")


class StoreError(RuntimeError):
    """Raised when a run cannot be created, loaded, or updated."""


class RunStore:
    """Manages state.json, events.jsonl, and run artifacts on disk."""

    def __init__(self, repo_root: str | Path) -> None:
        self.repo_root = Path(repo_root).expanduser().resolve()
        self.runs_dir = self.repo_root / ".factory" / "runs"

    def run_dir(self, run_id: str) -> Path:
        if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
            raise StoreError(f"invalid run id: {run_id!r}")
        return self.runs_dir / run_id

    def allocate_run_id(self, *, day: str | None = None) -> str:
        prefix = day or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        highest = 0
        for child in self.runs_dir.iterdir():
            if not child.is_dir():
                continue
            match = RUN_ID_RE.match(child.name)
            if match and match.group(1) == prefix:
                highest = max(highest, int(match.group(2)))
        return f"{prefix}-{highest + 1:04d}"

    def create_run(
        self,
        mode: str,
        *,
        run_id: str | None = None,
        request_path: str | None = None,
        feature_id: str | None = None,
        source_path: str | None = None,
        base_commit: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> RunState:
        rid = run_id or self.allocate_run_id()
        directory = self.run_dir(rid)
        if directory.exists():
            raise StoreError(f"run already exists: {rid}")
        directory.mkdir(parents=True, exist_ok=False)
        for name in RUN_SUBDIRS:
            (directory / name).mkdir(parents=True, exist_ok=True)
        state = RunState(
            run_id=rid,
            mode=mode,
            request_path=request_path,
            feature_id=feature_id,
            source_path=source_path,
            base_commit=base_commit,
            metadata=dict(metadata or {}),
        )
        self.save_state(state)
        self.append_event(
            rid,
            "run_created",
            stage=state.stage,
            data={"mode": mode, "request_path": request_path, "feature_id": feature_id},
        )
        return state

    def save_state(self, state: RunState) -> Path:
        directory = self.run_dir(state.run_id)
        directory.mkdir(parents=True, exist_ok=True)
        state.touch()
        target = directory / "state.json"
        payload = json.dumps(state.to_dict(), ensure_ascii=False, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".state.", suffix=".tmp", dir=str(directory))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return target

    def load_state(self, run_id: str) -> RunState:
        path = self.run_dir(run_id) / "state.json"
        if not path.is_file():
            raise StoreError(f"run not found: {run_id}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise StoreError(f"cannot read state for {run_id}: {exc}") from exc
        if not isinstance(data, dict):
            raise StoreError(f"invalid state.json for {run_id}")
        return RunState.from_dict(data)

    def _next_seq(self, events_path: Path) -> int:
        if not events_path.is_file():
            return 1
        count = 0
        with events_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    count += 1
        return count + 1

    def append_event(
        self,
        run_id: str,
        event: str,
        *,
        stage: str = "",
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        directory = self.run_dir(run_id)
        directory.mkdir(parents=True, exist_ok=True)
        events_path = directory / "events.jsonl"
        record: dict[str, Any] = {
            "ts": utc_now_iso(),
            "seq": self._next_seq(events_path),
            "event": event,
            "stage": stage,
            "data": json_safe(data or {}),
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with events_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
        return record

    def read_events(self, run_id: str) -> list[dict[str, Any]]:
        events_path = self.run_dir(run_id) / "events.jsonl"
        if not events_path.is_file():
            return []
        events: list[dict[str, Any]] = []
        for number, line in enumerate(events_path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise StoreError(f"{events_path}:{number}: invalid JSON ({exc})") from exc
        return events

    def list_runs(self) -> list[RunState]:
        if not self.runs_dir.is_dir():
            return []
        states: list[RunState] = []
        for child in sorted(self.runs_dir.iterdir()):
            if not child.is_dir() or not (child / "state.json").is_file():
                continue
            states.append(self.load_state(child.name))
        return states

    def write_prompt(self, run_id: str, filename: str, content: str) -> Path:
        path = self.run_dir(run_id) / "prompts" / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
        return path

    def write_gate_report(self, run_id: str, filename: str, payload: dict[str, Any] | str) -> Path:
        path = self.run_dir(run_id) / "gate-reports" / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(payload, str):
            text = payload
        else:
            text = json.dumps(json_safe(payload), ensure_ascii=False, indent=2) + "\n"
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def transcript_path(self, run_id: str, filename: str) -> Path:
        path = self.run_dir(run_id) / "transcripts" / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def workspace_path(self, run_id: str, name: str) -> Path:
        path = self.run_dir(run_id) / "workspaces" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def holdout_dir(self, run_id: str) -> Path:
        path = self.run_dir(run_id) / "holdout"
        path.mkdir(parents=True, exist_ok=True)
        return path
