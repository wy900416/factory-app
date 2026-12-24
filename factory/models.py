"""Shared data models and JSON-safe serialization for factory-app."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

MODES = ("ADOPT", "GREENFIELD", "INCREMENT", "MODIFY")

STAGES = (
    "INTAKE",
    "CLASSIFY",
    "CONTRACT",
    "SPEC_REVIEW",
    "PROBE",
    "APPROVAL",
    "LAND_CONTRACT",
    "IMPLEMENT",
    "VERIFY",
    "DELIVER",
    "ESCALATED",
)

RUN_STATUSES = (
    "running",
    "waiting_human",
    "delivered",
    "escalated",
    "failed",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def json_safe(value: Any) -> Any:
    """Recursively convert date/datetime/set/tuple values into JSON-serializable types."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [json_safe(item) for item in value]
    return value


@dataclass(frozen=True)
class DecisionOption:
    id: str
    label: str
    source: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "label": self.label,
        }
        if self.source:
            out["source"] = self.source
        if self.detail:
            out["detail"] = self.detail
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DecisionOption:
        return cls(
            id=str(data["id"]),
            label=str(data["label"]),
            source=str(data.get("source") or ""),
            detail=str(data.get("detail") or ""),
        )


@dataclass(frozen=True)
class DecisionItem:
    id: str
    question: str
    options: tuple[DecisionOption, ...]
    behavior: str = ""
    trace: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "behavior": self.behavior,
            "question": self.question,
            "options": [option.to_dict() for option in self.options],
        }
        if self.trace:
            out["trace"] = self.trace
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DecisionItem:
        options = tuple(
            DecisionOption.from_dict(item)
            for item in (data.get("options") or [])
        )
        return cls(
            id=str(data["id"]),
            behavior=str(data.get("behavior") or ""),
            question=str(data["question"]),
            options=options,
            trace=str(data.get("trace") or ""),
        )


@dataclass(frozen=True)
class Escalation:
    run_id: str
    reason: str
    summary: str
    decisions: tuple[DecisionItem, ...] = ()
    change_scope: dict[str, Any] | None = None
    behaviors_summary: tuple[dict[str, Any], ...] = ()
    created_at: str = field(default_factory=utc_now_iso)
    event: str = "HUMAN_ESCALATION"
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "event": self.event,
            "run": self.run_id,
            "reason": self.reason,
            "summary": self.summary,
            "decisions": [decision.to_dict() for decision in self.decisions],
            "change_scope": json_safe(self.change_scope),
            "behaviors_summary": json_safe(list(self.behaviors_summary)),
            "created_at": self.created_at,
        }
        if self.details:
            payload["details"] = json_safe(self.details)
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Escalation:
        return cls(
            event=str(data.get("event") or "HUMAN_ESCALATION"),
            run_id=str(data.get("run") or ""),
            reason=str(data.get("reason") or ""),
            summary=str(data.get("summary") or ""),
            decisions=tuple(
                DecisionItem.from_dict(item)
                for item in (data.get("decisions") or [])
            ),
            change_scope=data.get("change_scope"),
            behaviors_summary=tuple(data.get("behaviors_summary") or ()),
            created_at=str(data.get("created_at") or utc_now_iso()),
            details=dict(data.get("details") or {}),
        )


@dataclass
class RunState:
    run_id: str
    mode: str
    stage: str = "INTAKE"
    status: str = "running"
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    request_path: str | None = None
    feature_id: str | None = None
    source_path: str | None = None
    change_path: str | None = None
    base_commit: str | None = None
    approval_commit: str | None = None
    contract_commit: str | None = None
    candidate_commit: str | None = None
    delivery_ref: str | None = None
    bp_version: str | None = None
    bp_commit: str | None = None
    contract_attempts: int = 0
    coding_attempts: int = 0
    probe_attempts: int = 0
    spec_review_attempts: int = 0
    protected_violations: int = 0
    human_minutes: float = 0.0
    waiting_since: str | None = None
    approved: bool = False
    approved_contract_digest: str | None = None
    answers: dict[str, str] = field(default_factory=dict)
    pending_decisions: list[dict[str, Any]] = field(default_factory=list)
    escalation_reason: str | None = None
    escalation_summary: str | None = None
    last_error: str | None = None
    last_gate_summary: dict[str, Any] | None = None
    gate_failure_categories: dict[str, int] = field(default_factory=dict)
    mutation_score: float | None = None
    holdout_path: str | None = None
    holdout_required: bool = False
    holdout_count: int = 0
    last_failure_signature: str | None = None
    repeat_failure_count: int = 0
    usage_summary: dict[str, Any] = field(default_factory=dict)
    stage_durations: dict[str, float] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def touch(self) -> None:
        self.updated_at = utc_now_iso()

    def to_dict(self) -> dict[str, Any]:
        return json_safe(
            {
                "run_id": self.run_id,
                "mode": self.mode,
                "stage": self.stage,
                "status": self.status,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
                "request_path": self.request_path,
                "feature_id": self.feature_id,
                "source_path": self.source_path,
                "change_path": self.change_path,
                "base_commit": self.base_commit,
                "approval_commit": self.approval_commit,
                "contract_commit": self.contract_commit,
                "candidate_commit": self.candidate_commit,
                "delivery_ref": self.delivery_ref,
                "bp_version": self.bp_version,
                "bp_commit": self.bp_commit,
                "contract_attempts": self.contract_attempts,
                "coding_attempts": self.coding_attempts,
                "probe_attempts": self.probe_attempts,
                "spec_review_attempts": self.spec_review_attempts,
                "protected_violations": self.protected_violations,
                "human_minutes": round(self.human_minutes, 3),
                "waiting_since": self.waiting_since,
                "approved": self.approved,
                "approved_contract_digest": self.approved_contract_digest,
                "answers": self.answers,
                "pending_decisions": self.pending_decisions,
                "escalation_reason": self.escalation_reason,
                "escalation_summary": self.escalation_summary,
                "last_error": self.last_error,
                "last_gate_summary": self.last_gate_summary,
                "gate_failure_categories": self.gate_failure_categories,
                "mutation_score": self.mutation_score,
                "holdout_path": self.holdout_path,
                "holdout_required": self.holdout_required,
                "holdout_count": self.holdout_count,
                "last_failure_signature": self.last_failure_signature,
                "repeat_failure_count": self.repeat_failure_count,
                "usage_summary": self.usage_summary,
                "stage_durations": self.stage_durations,
                "metadata": self.metadata,
            }
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RunState:
        return cls(
            run_id=str(data["run_id"]),
            mode=str(data["mode"]),
            stage=str(data.get("stage") or "INTAKE"),
            status=str(data.get("status") or "running"),
            created_at=str(data.get("created_at") or utc_now_iso()),
            updated_at=str(data.get("updated_at") or utc_now_iso()),
            request_path=data.get("request_path"),
            feature_id=data.get("feature_id"),
            source_path=data.get("source_path"),
            change_path=data.get("change_path"),
            base_commit=data.get("base_commit"),
            approval_commit=data.get("approval_commit"),
            contract_commit=data.get("contract_commit"),
            candidate_commit=data.get("candidate_commit"),
            delivery_ref=data.get("delivery_ref"),
            bp_version=data.get("bp_version"),
            bp_commit=data.get("bp_commit"),
            contract_attempts=int(data.get("contract_attempts") or 0),
            coding_attempts=int(data.get("coding_attempts") or 0),
            probe_attempts=int(data.get("probe_attempts") or 0),
            spec_review_attempts=int(data.get("spec_review_attempts") or 0),
            protected_violations=int(data.get("protected_violations") or 0),
            human_minutes=float(data.get("human_minutes") or 0.0),
            waiting_since=data.get("waiting_since"),
            approved=bool(data.get("approved", False)),
            approved_contract_digest=data.get("approved_contract_digest"),
            answers=dict(data.get("answers") or {}),
            pending_decisions=list(data.get("pending_decisions") or []),
            escalation_reason=data.get("escalation_reason"),
            escalation_summary=data.get("escalation_summary"),
            last_error=data.get("last_error"),
            last_gate_summary=data.get("last_gate_summary"),
            gate_failure_categories={
                str(k): int(v)
                for k, v in (data.get("gate_failure_categories") or {}).items()
            },
            mutation_score=data.get("mutation_score"),
            holdout_path=data.get("holdout_path"),
            holdout_required=bool(data.get("holdout_required", False)),
            holdout_count=int(data.get("holdout_count") or 0),
            last_failure_signature=data.get("last_failure_signature"),
            repeat_failure_count=int(data.get("repeat_failure_count") or 0),
            usage_summary=dict(data.get("usage_summary") or {}),
            stage_durations={
                str(k): float(v)
                for k, v in (data.get("stage_durations") or {}).items()
            },
            metadata=dict(data.get("metadata") or {}),
        )
