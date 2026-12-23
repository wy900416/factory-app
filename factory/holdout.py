"""M3 holdout trace extraction and private anti-overfitting verification."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from factory.gate import CheckReport, GateRunner


@dataclass(frozen=True)
class HoldoutExtraction:
    holdout_path: Path | None
    count: int
    trace_ids: tuple[str, ...] = ()


def extract_holdout_traces(feature_dir: str | Path, holdout_dir: str | Path) -> HoldoutExtraction:
    """Strip holdout traces out of public corpus.jsonl/behaviors.yaml into private holdout_dir.

    Supports two conventions:
    1. Traces in `corpus.jsonl` carrying `"holdout": true`.
    2. A separate `holdout.jsonl` file inside `feature_dir` (removed from public tree).
    """
    fdir = Path(feature_dir).resolve()
    hdir = Path(holdout_dir).resolve()
    corpus_path = fdir / "corpus.jsonl"
    behaviors_path = fdir / "behaviors.yaml"
    separate_holdout = fdir / "holdout.jsonl"

    holdout_rows: list[dict[str, Any]] = []
    public_lines: list[str] = []
    holdout_ids: set[str] = set()

    if corpus_path.is_file():
        for line in corpus_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if isinstance(row, dict) and row.get("holdout") is True:
                clean_row = {k: v for k, v in row.items() if k != "holdout"}
                holdout_rows.append(clean_row)
                if clean_row.get("id"):
                    holdout_ids.add(str(clean_row["id"]))
            else:
                public_lines.append(line)

    if separate_holdout.is_file():
        for line in separate_holdout.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if isinstance(row, dict):
                clean_row = {k: v for k, v in row.items() if k != "holdout"}
                holdout_rows.append(clean_row)
                if clean_row.get("id"):
                    holdout_ids.add(str(clean_row["id"]))
        separate_holdout.unlink()

    if not holdout_rows:
        return HoldoutExtraction(holdout_path=None, count=0, trace_ids=())

    # Rewrite public corpus.jsonl without holdout traces.
    if corpus_path.is_file():
        corpus_path.write_text(
            ("\n".join(public_lines) + "\n") if public_lines else "",
            encoding="utf-8",
            newline="\n",
        )

    # Remove holdout trace ids from public behaviors.yaml examples.
    if behaviors_path.is_file() and holdout_ids:
        pack = yaml.safe_load(behaviors_path.read_text(encoding="utf-8"))
        if isinstance(pack, dict):
            changed = False
            for beh in pack.get("behaviors") or []:
                if not isinstance(beh, dict):
                    continue
                examples = beh.get("examples")
                if isinstance(examples, list):
                    filtered = [e for e in examples if str(e) not in holdout_ids]
                    if len(filtered) != len(examples):
                        beh["examples"] = filtered
                        changed = True
            if changed:
                behaviors_path.write_text(
                    yaml.safe_dump(pack, sort_keys=False, allow_unicode=True),
                    encoding="utf-8",
                    newline="\n",
                )

    hdir.mkdir(parents=True, exist_ok=True)
    out_path = hdir / "holdout.jsonl"
    out_path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in holdout_rows) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return HoldoutExtraction(
        holdout_path=out_path,
        count=len(holdout_rows),
        trace_ids=tuple(sorted(holdout_ids)),
    )


def _find_boundary_path(root: Path, boundary_ref: str) -> Path:
    systems = root / "specs" / "systems"
    if not systems.is_dir():
        raise FileNotFoundError(f"missing boundary directory: {systems}")
    for path in sorted(systems.glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if isinstance(data, dict) and f"{data.get('system')}@{data.get('version')}" == boundary_ref:
            return path
    raise FileNotFoundError(f"boundary {boundary_ref!r} not found under {systems}")


def verify_holdout(
    gate: GateRunner,
    impl_ws: str | Path,
    feature_id: str,
    holdout_path: str | Path,
) -> CheckReport:
    """Verify candidate implementation against private holdout traces via trusted bp."""
    root = Path(impl_ws).resolve()
    feature_dir = root / "specs" / feature_id
    behaviors_path = feature_dir / "behaviors.yaml"
    runner_path = feature_dir / "runner.yaml"

    pack = yaml.safe_load(behaviors_path.read_text(encoding="utf-8")) or {}
    boundary_path = _find_boundary_path(root, str(pack.get("boundary") or ""))
    runner = yaml.safe_load(runner_path.read_text(encoding="utf-8")) or {}
    source = str(runner.get("source") or "")
    if not source:
        raise ValueError(f"{feature_id}: runner.yaml missing `source` for holdout check")

    runner_cfg: dict[str, Any] = {}
    for key in ("protocol", "serve_args", "port_env", "health_path", "startup_timeout"):
        if key in runner and runner[key] is not None:
            runner_cfg[key] = runner[key]

    return gate.check(
        root,
        boundary=boundary_path,
        pack=behaviors_path,
        corpus=Path(holdout_path).resolve(),
        source=source,
        runner_config=runner_cfg or None,
    )
