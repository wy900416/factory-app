"""Independent specification review stage (SPEC_REVIEW).

Compares the generated contract (`spec.md`, `behaviors.yaml`, public corpus
summary) against the original human `REQUEST.md` and human `answers` in a
clean, isolated temporary directory with NO access to the Contract-Agent's
transcript, implementation source code, or private holdout corpus.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from factory.drivers.base import AgentDriver, AgentTask, ToolPolicy
from factory.models import DecisionItem, DecisionOption

JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


@dataclass(frozen=True)
class SpecReviewOutcome:
    ok: bool
    missing_requirements: tuple[str, ...] = ()
    contradictions: tuple[str, ...] = ()
    unasked_assumptions: tuple[DecisionItem, ...] = ()
    summary: str = ""
    raw: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] | None = None
    duration_s: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "missing_requirements": list(self.missing_requirements),
            "contradictions": list(self.contradictions),
            "unasked_assumptions": [d.to_dict() for d in self.unasked_assumptions],
            "summary": self.summary,
            "duration_s": self.duration_s,
        }

    def format_feedback(self) -> str:
        lines = ["## Independent Spec Review Failed", ""]
        if self.missing_requirements:
            lines.append("### Missing Requirements (present in REQUEST.md, absent in contract)")
            for item in self.missing_requirements:
                lines.append(f"- {item}")
            lines.append("")
        if self.contradictions:
            lines.append("### Contradictions (contract conflicts with REQUEST.md or human answers)")
            for item in self.contradictions:
                lines.append(f"- {item}")
            lines.append("")
        lines.append("Update the specification and contract to resolve every item above.")
        return "\n".join(lines) + "\n"


def _extract_json_object(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if stripped:
        try:
            data = json.loads(stripped)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass
    fenced = JSON_FENCE_RE.search(text)
    if fenced:
        try:
            data = json.loads(fenced.group(1))
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(text[start : end + 1])
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass
    return None


def _build_corpus_summary(corpus_path: Path) -> str:
    if not corpus_path.is_file():
        return "(no public corpus.jsonl)\n"
    rows: list[str] = []
    for line in corpus_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(
                f"- `{row.get('id', '?')}` behavior=`{row.get('behavior', '?')}` "
                f"outcome=`{row.get('outcome', '?')}`"
            )
    return "\n".join(rows) + ("\n" if rows else "(empty corpus)\n")


def run_spec_review(
    driver: AgentDriver,
    repo_root: str | Path,
    feature_id: str,
    run_dir: str | Path,
    *,
    request_text: str,
    answers: Mapping[str, str] | None = None,
    timeout_s: int = 300,
    env_allowlist: Sequence[str] = (),
    sandbox: str = "none",
    masked_paths: Sequence[str] = (),
    attempt: int = 1,
) -> SpecReviewOutcome:
    """Run an isolated reviewer against REQUEST.md + contract artifacts."""
    root = Path(repo_root).resolve()
    rdir = Path(run_dir).resolve()
    fdir = root / "specs" / feature_id

    review_dir = Path(tempfile.mkdtemp(prefix="factory-spec-review-"))
    try:
        (review_dir / "REQUEST.md").write_text(request_text, encoding="utf-8", newline="\n")
        if answers:
            ans_text = "\n".join(f"- {k}: {v}" for k, v in sorted(answers.items())) + "\n"
            (review_dir / "ANSWERS.md").write_text(ans_text, encoding="utf-8", newline="\n")
        for fname in ("spec.md", "behaviors.yaml"):
            src = fdir / fname
            if src.is_file():
                shutil.copy2(src, review_dir / fname)
        (review_dir / "corpus-summary.md").write_text(
            _build_corpus_summary(fdir / "corpus.jsonl"),
            encoding="utf-8",
            newline="\n",
        )

        prompt = (
            "# Independent Specification Review\n\n"
            "Compare `spec.md`, `behaviors.yaml`, and `corpus-summary.md` strictly against "
            "`REQUEST.md` (and `ANSWERS.md` if present). You have NO access to implementation code "
            "or authoring logs.\n\n"
            "Output ONLY a JSON object (no prose outside JSON) with keys:\n"
            '- `"ok"`: boolean (true only if all three arrays are empty)\n'
            '- `"missing_requirements"`: array of strings (requirements in REQUEST.md omitted from spec/contract)\n'
            '- `"contradictions"`: array of strings (assertions conflicting with REQUEST.md or ANSWERS.md)\n'
            '- `"unasked_assumptions"`: array of objects `{"question": "...", "options": ["...", "..."]}` '
            "for decisions not specified in REQUEST.md that the contract silently assumed\n"
        )
        transcript = rdir / "transcripts" / f"spec-review-{attempt}.log"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        task = AgentTask(
            role="reviewer",
            workdir=review_dir,
            prompt=prompt,
            timeout_s=timeout_s,
            tool_policy=ToolPolicy(
                allow_write=False,
                allow_shell=False,
                masked_paths=tuple(masked_paths),
                sandbox=sandbox,
            ),
            transcript_path=transcript,
            env_allowlist=tuple(env_allowlist),
        )
        result = driver.run(task)
        if result.exit_code != 0:
            return SpecReviewOutcome(
                ok=False,
                contradictions=(f"spec reviewer ({driver.name}) exited with code {result.exit_code}: {result.summary}",),
                summary=f"reviewer failed (exit {result.exit_code})",
                usage=result.usage,
                duration_s=result.duration_s,
            )

        data = _extract_json_object(result.summary)
        if data is None and result.transcript_path.is_file():
            data = _extract_json_object(result.transcript_path.read_text(encoding="utf-8", errors="replace"))
        if data is None:
            return SpecReviewOutcome(
                ok=False,
                contradictions=("spec reviewer did not return valid JSON report",),
                summary="invalid reviewer JSON output",
                usage=result.usage,
                duration_s=result.duration_s,
            )

        missing = tuple(str(x).strip() for x in (data.get("missing_requirements") or []) if str(x).strip())
        contradictions = tuple(str(x).strip() for x in (data.get("contradictions") or []) if str(x).strip())
        assumptions: list[DecisionItem] = []
        for idx, item in enumerate(data.get("unasked_assumptions") or [], 1):
            if isinstance(item, str) and item.strip():
                q = item.strip()
                opts = (
                    DecisionOption(id="A", label="Keep contract assumption"),
                    DecisionOption(id="B", label="Revise assumption via --answer"),
                )
            elif isinstance(item, dict) and str(item.get("question") or "").strip():
                q = str(item["question"]).strip()
                raw_opts = item.get("options") or []
                if isinstance(raw_opts, list) and len(raw_opts) >= 2:
                    opts = tuple(
                        DecisionOption(id=chr(ord("A") + i), label=str(opt))
                        for i, opt in enumerate(raw_opts[:4])
                    )
                else:
                    opts = (
                        DecisionOption(id="A", label="Keep contract assumption"),
                        DecisionOption(id="B", label="Revise assumption via --answer"),
                    )
            else:
                continue
            assumptions.append(DecisionItem(id=f"SR-{idx:03d}", question=q, options=opts))

        ok = not missing and not contradictions and not assumptions and bool(data.get("ok", True))
        parts: list[str] = []
        if missing:
            parts.append(f"{len(missing)} missing req(s)")
        if contradictions:
            parts.append(f"{len(contradictions)} contradiction(s)")
        if assumptions:
            parts.append(f"{len(assumptions)} unasked assumption(s)")
        summary = ", ".join(parts) if parts else "spec review clean"
        return SpecReviewOutcome(
            ok=ok,
            missing_requirements=missing,
            contradictions=contradictions,
            unasked_assumptions=tuple(assumptions),
            summary=summary,
            raw=data,
            usage=result.usage,
            duration_s=result.duration_s,
        )
    finally:
        shutil.rmtree(review_dir, ignore_errors=True)
