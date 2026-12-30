"""Optional controller-side private holdout for `kind: trace` boundaries (v2 Phase 3).

Per `docs/V2_PLAN.md` §3 Phase 3:
- Only applies to external black-box `kind: trace` boundaries.
- Executed strictly on the Trusted Gate Controller side against a private
  `holdout.jsonl` never mounted into the untrusted Test Sandbox.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass(frozen=True)
class TraceHoldoutResult:
    ok: bool
    total: int
    passed: int
    failed_ids: tuple[str, ...] = ()
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        # Intentionally omits expected/actual payloads so private holdout cases never leak.
        return {
            "ok": self.ok,
            "total": self.total,
            "passed": self.passed,
            "failed_count": len(self.failed_ids),
            "detail": self.detail,
        }


def load_private_trace_holdout(path: str | Path) -> list[dict[str, Any]]:
    """Load private `holdout.jsonl` rows on the controller side."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"private holdout file not found: {p}")
    rows: list[dict[str, Any]] = []
    for lineno, raw in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        data = json.loads(raw)
        if not isinstance(data, dict) or not data.get("id"):
            raise ValueError(f"{p}:{lineno}: holdout trace row must be a JSON object with `id`")
        rows.append(data)
    return rows


def run_private_trace_holdout(
    holdout_path: str | Path,
    evaluator: Callable[[dict[str, Any]], bool],
) -> TraceHoldoutResult:
    """Evaluate private holdout traces via `evaluator(trace_row) -> bool` without leaking payloads."""
    rows = load_private_trace_holdout(holdout_path)
    failed: list[str] = []
    for row in rows:
        tid = str(row["id"])
        if not evaluator(row):
            failed.append(tid)
    passed = len(rows) - len(failed)
    ok = bool(rows) and not failed
    detail = f"{passed}/{len(rows)} private holdout trace(s) passed" if rows else "0 holdout traces (fail-closed)"
    return TraceHoldoutResult(
        ok=ok,
        total=len(rows),
        passed=passed,
        failed_ids=tuple(failed),
        detail=detail,
    )
