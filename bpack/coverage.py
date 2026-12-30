"""Business behavior coverage completeness gate (`bp coverage`).

Separates **test execution passing** ("all generated traces pass") from
**business behavior coverage completeness** ("every discovered business
protocol, endpoint/topic/command, and declared `FR-*` requirement is
exercised by executable traces without silent exclusions or deviations").
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bpack.classify import load_deviations
from bpack.contracts import (
    Contract,
    discover_features,
    feature_open_questions,
    load_contract,
    resolve_feature,
    trace_matrix,
)
from bpack.corpus import CorpusError, Trace, load_corpus
from bpack.discovery import BusinessSurface, discover_business_surface, is_operational_probe
from bpack.reconcile import (
    _http_op_pattern,
    _matches_exclusion,
    _trace_http_requests,
    _trace_kafka_topics,
    command_exclusions,
    declared_operations_by_protocol,
)

FR_ID_RE = re.compile(r"\b(FR-(?:[A-Za-z0-9]+-)*\d+[A-Za-z0-9_-]*)\b")
_TEMPLATE_BOILERPLATE = "Describe the goal and requirements (`FR-001`, ...)."
_PATH_PARAM_RE = re.compile(r"\{[^/}]+\}")
_BLANKET_WILDCARDS = frozenset({"*", "**", "/*", "/**", "* *", "* /*"})


def canonical_http_route(op: str) -> str:
    parts = op.strip().split(maxsplit=1)
    if len(parts) != 2:
        return op.strip()
    verb = parts[0].upper()
    path = parts[1].strip()
    if len(path) > 1:
        path = path.rstrip("/")
    return f"{verb} {_PATH_PARAM_RE.sub('{}', path)}"


def extract_declared_requirements(*texts: str) -> tuple[str, ...]:
    """Extract ordered unique `FR-*` IDs from spec.md / REQUEST.md, ignoring template boilerplate."""
    seen: list[str] = []
    for raw in texts:
        if not raw:
            continue
        cleaned = raw.replace(_TEMPLATE_BOILERPLATE, "")
        for match in FR_ID_RE.finditer(cleaned):
            fid = match.group(1)
            if fid not in seen:
                seen.append(fid)
    return tuple(seen)


@dataclass(frozen=True)
class ExcludedOperation:
    protocol: str
    operation: str
    what: str
    why: str
    risk_owner: str
    operational_probe: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol": self.protocol,
            "operation": self.operation,
            "what": self.what,
            "why": self.why,
            "risk_owner": self.risk_owner,
            "operational_probe": self.operational_probe,
        }


@dataclass(frozen=True)
class CoverageReport:
    feature: str
    target: str
    gate_ok: bool
    coverage_complete: bool
    discovered_protocols: tuple[str, ...] = ()
    covered_protocols: tuple[str, ...] = ()
    missing_protocols: tuple[str, ...] = ()
    discovered_business_operations: dict[str, tuple[str, ...]] = field(default_factory=dict)
    covered_operations: dict[str, tuple[str, ...]] = field(default_factory=dict)
    missing_business_operations: dict[str, tuple[str, ...]] = field(default_factory=dict)
    excluded_business_operations: tuple[ExcludedOperation, ...] = ()
    excluded_operational_probes: tuple[ExcludedOperation, ...] = ()
    declared_requirements: tuple[str, ...] = ()
    covered_requirements: tuple[str, ...] = ()
    uncovered_requirements: tuple[str, ...] = ()
    unlinked_behaviors: tuple[str, ...] = ()
    known_deviations_active: tuple[str, ...] = ()
    conditional_branches_discovered: int = 0
    error_paths_discovered: int = 0
    outcomes_exercised: int = 0
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    exclusions_requiring_signoff: tuple[str, ...] = ()

    @property
    def status_label(self) -> str:
        if not self.gate_ok:
            return "incomplete_blocked"
        if not self.coverage_complete:
            return "partial_requires_signoff"
        return "complete"

    def to_dict(self) -> dict[str, Any]:
        total_biz = sum(len(v) for v in self.discovered_business_operations.values())
        missing_biz = sum(len(v) for v in self.missing_business_operations.values())
        excluded_biz = len(self.excluded_business_operations)
        covered_biz = max(0, total_biz - missing_biz - excluded_biz)
        return {
            "feature": self.feature,
            "target": self.target,
            "ok": self.gate_ok,
            "gate_ok": self.gate_ok,
            "coverage_complete": self.coverage_complete,
            "status": self.status_label,
            "summary": {
                "business_operations_discovered": total_biz,
                "business_operations_covered": covered_biz,
                "business_operations_excluded": excluded_biz,
                "business_operations_missing": missing_biz,
                "requirements_declared": len(self.declared_requirements),
                "requirements_covered": len(self.covered_requirements),
                "requirements_uncovered": len(self.uncovered_requirements),
                "known_deviations_active": len(self.known_deviations_active),
                "conditional_branches_discovered": self.conditional_branches_discovered,
                "error_paths_discovered": self.error_paths_discovered,
                "outcomes_exercised": self.outcomes_exercised,
            },
            "discovered_protocols": list(self.discovered_protocols),
            "covered_protocols": list(self.covered_protocols),
            "missing_protocols": list(self.missing_protocols),
            "discovered_business_operations": {
                k: list(v) for k, v in self.discovered_business_operations.items() if v
            },
            "covered_operations": {k: list(v) for k, v in self.covered_operations.items() if v},
            "missing_business_operations": {
                k: list(v) for k, v in self.missing_business_operations.items() if v
            },
            "excluded_business_operations": [e.to_dict() for e in self.excluded_business_operations],
            "excluded_operational_probes": [e.to_dict() for e in self.excluded_operational_probes],
            "declared_requirements": list(self.declared_requirements),
            "covered_requirements": list(self.covered_requirements),
            "uncovered_requirements": list(self.uncovered_requirements),
            "unlinked_behaviors": list(self.unlinked_behaviors),
            "known_deviations_active": list(self.known_deviations_active),
            "exclusions_requiring_signoff": list(self.exclusions_requiring_signoff),
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }

    def to_markdown(self) -> str:
        d = self.to_dict()
        s = d["summary"]
        lines = [
            f"# Business Coverage Report (`{self.feature}`)",
            "",
            f"- gate status: **{'PASS' if self.gate_ok else 'FAIL'}**",
            f"- business coverage: **{'COMPLETE' if self.coverage_complete else 'PARTIAL / INCOMPLETE'}** (`{self.status_label}`)",
            f"- business operations: {s['business_operations_covered']}/{s['business_operations_discovered']} covered"
            f" ({s['business_operations_excluded']} excluded, {s['business_operations_missing']} missing)",
            f"- requirements (`FR-*`): {s['requirements_covered']}/{s['requirements_declared']} covered",
            f"- active known deviations: {s['known_deviations_active']}",
            "",
        ]
        if self.errors:
            lines.append("## Blocking Coverage Gaps")
            for err in self.errors:
                lines.append(f"- {err}")
            lines.append("")
        if self.exclusions_requiring_signoff:
            lines.append("## Scope Reductions Requiring Human Sign-off")
            for item in self.exclusions_requiring_signoff:
                lines.append(f"- {item}")
            lines.append("")
        if self.warnings:
            lines.append("## Warnings")
            for warn in self.warnings:
                lines.append(f"- {warn}")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"


def _covered_ops_for_contract(root: Path, contract: Contract) -> tuple[dict[str, set[str]], set[str]]:
    """Return `(covered_ops_by_proto, seen_outcomes)` verified by actual corpus traces."""
    boundary = contract.boundary or {}
    pack = contract.pack or {}
    declared_by_proto = declared_operations_by_protocol(boundary, contract.runner_config() or None)
    run_root = contract.resolve_run_root(root)
    traces: list[Trace] = []
    if contract.corpus_path and contract.corpus_path.is_file() and boundary:
        try:
            traces = load_corpus(
                contract.corpus_path,
                boundary=boundary,
                pack=pack,
                check_paths=False,
                root=run_root,
                runner_config=contract.runner_config() or None,
            )
        except CorpusError:
            traces = []

    covered: dict[str, set[str]] = {}
    seen_outcomes = {t.outcome for t in traces}

    http_ops = declared_by_proto.get("http", set())
    if http_ops and traces:
        seen_reqs = _trace_http_requests(traces)
        cov_http: set[str] = set()
        for op in http_ops:
            parsed = _http_op_pattern(op)
            if parsed is None:
                continue
            verb, regex = parsed
            if any(m == verb and regex.fullmatch(p) for m, p in seen_reqs):
                cov_http.add(op)
        if cov_http:
            covered["http"] = cov_http

    kafka_ops = declared_by_proto.get("kafka", set())
    if kafka_ops and traces:
        seen_topics = _trace_kafka_topics(traces)
        cov_kafka = {t for t in kafka_ops if t in seen_topics}
        if cov_kafka:
            covered["kafka"] = cov_kafka

    cli_ops = declared_by_proto.get("cli", set())
    if cli_ops and traces:
        has_cli_trace = any(isinstance(t.inbound, dict) and bool(t.inbound.get("argv")) for t in traces)
        if has_cli_trace:
            covered["cli"] = set(cli_ops)

    # Include operations verified by `verifier: test-adapter` behaviors ONLY when they pass genuine-assertion audit!
    from bpack.reconcile import _normalize_http_op, _normalize_kafka_op
    from bpack.test_adapter import audit_mapped_tests, behavior_declared_operations, mapped_test_behaviors

    adapter_behs = mapped_test_behaviors(pack)
    if adapter_behs:
        audit_errs = audit_mapped_tests(contract, root)
        bad_beh_ids = {err.split(":", 1)[0].strip() for err in audit_errs if ":" in err}
        for beh in adapter_behs:
            bid = str(beh.get("id") or "")
            if bid in bad_beh_ids:
                continue
            for o in beh.get("outcomes") or []:
                if isinstance(o, str) and o.strip():
                    seen_outcomes.add(o.strip())
            for raw_op in behavior_declared_operations(beh):
                parts = raw_op.strip().split(maxsplit=1)
                if len(parts) == 2 and parts[1].startswith("/"):
                    norm_http = _normalize_http_op(raw_op)
                    if norm_http in http_ops or any(
                        canonical_http_route(norm_http) == canonical_http_route(h) for h in http_ops
                    ):
                        covered.setdefault("http", set()).add(norm_http)
                elif _normalize_kafka_op(raw_op) in kafka_topics_set(declared_by_proto):
                    covered.setdefault("kafka", set()).add(_normalize_kafka_op(raw_op))
                elif raw_op.strip() in cli_ops:
                    covered.setdefault("cli", set()).add(raw_op.strip())

    return covered, seen_outcomes


def kafka_topics_set(declared_by_proto: dict[str, set[str]]) -> set[str]:
    return declared_by_proto.get("kafka", set())


def _is_covered_op(proto: str, discovered_op: str, covered_ops: set[str]) -> bool:
    if discovered_op in covered_ops:
        return True
    if proto == "http":
        canon = canonical_http_route(discovered_op)
        if any(canonical_http_route(c) == canon for c in covered_ops):
            return True
        # Also allow template regex match if discovered route is concrete and contract uses `{id}`
        parts = discovered_op.split(maxsplit=1)
        if len(parts) == 2:
            d_verb, d_path = parts[0].upper(), parts[1]
            for c_op in covered_ops:
                parsed = _http_op_pattern(c_op)
                if parsed and parsed[0] == d_verb and parsed[1].fullmatch(d_path):
                    return True
    return False


def evaluate_coverage(
    root: str | Path,
    *,
    feature_id: str | None = None,
    source_override: str | None = None,
    required_frs: Sequence[str] = (),
    discovered_surface_override: BusinessSurface | dict[str, Any] | None = None,
    allow_protocol_slice: bool = False,
) -> CoverageReport:
    """Evaluate business behavior coverage completeness for a feature (including sibling slices)."""
    ws = Path(root).expanduser().resolve()
    if feature_id:
        fdir = resolve_feature(ws, feature_id)
    else:
        features = [d for d in discover_features(ws) if (d / "behaviors.yaml").is_file()]
        if not features:
            raise ValueError(f"{ws}: no feature with behaviors.yaml found")
        fdir = features[0]

    contract = load_contract(ws, fdir)
    if contract is None or contract.boundary is None:
        return CoverageReport(
            feature=fdir.name,
            target=source_override or ".",
            gate_ok=False,
            coverage_complete=False,
            errors=(f"{fdir.name}: missing valid boundary.yaml / behaviors.yaml / corpus.jsonl",),
        )

    eff_source = source_override or contract.source or None
    if isinstance(discovered_surface_override, BusinessSurface):
        surface = discovered_surface_override
    elif isinstance(discovered_surface_override, dict):
        surface = BusinessSurface.from_dict(discovered_surface_override)
    else:
        surface = discover_business_surface(ws, eff_source, run_root=contract.run_root)

    # Aggregate coverage across sibling features sharing the same system or target source/run_root
    target_system = str((contract.boundary or {}).get("system") or "")
    target_run_root = contract.resolve_run_root(ws)
    related_contracts: list[Contract] = [contract]
    for other_dir in discover_features(ws):
        if other_dir == fdir:
            continue
        other = load_contract(ws, other_dir)
        if other is None or other.boundary is None or other.errors:
            continue
        same_sys = bool(target_system and str(other.boundary.get("system") or "") == target_system)
        same_src = bool(contract.source and other.source == contract.source)
        same_root = other.resolve_run_root(ws) == target_run_root and contract.run_root != "."
        if same_sys or same_src or same_root:
            related_contracts.append(other)

    merged_covered: dict[str, set[str]] = {}
    all_exclusions: list[dict[str, str]] = []
    seen_outcomes: set[str] = set()
    for rel_c in related_contracts:
        cov_c, out_c = _covered_ops_for_contract(ws, rel_c)
        seen_outcomes.update(out_c)
        for proto, ops in cov_c.items():
            merged_covered.setdefault(proto, set()).update(ops)
        if rel_c.boundary:
            all_exclusions.extend(command_exclusions(rel_c.boundary))

    errors: list[str] = []
    warnings: list[str] = []
    signoff_items: list[str] = []

    discovered_biz_by_proto: dict[str, tuple[str, ...]] = {}
    missing_biz_by_proto: dict[str, tuple[str, ...]] = {}
    excluded_biz: list[ExcludedOperation] = []
    excluded_probes: list[ExcludedOperation] = []

    # When evaluating an explicitly targeted single-protocol slice of a multi-protocol boundary
    # (where boundary.faces.upstream honestly declares all discovered protocols), scope operation
    # checks to that slice's runner protocol.
    slice_proto: str | None = None
    if allow_protocol_slice and discovered_surface_override is None and len(related_contracts) == 1:
        raw_p = str(contract.runner.get("protocol") or "").strip().lower()
        boundary_protos = {
            str(f.get("protocol") or "").strip().lower()
            for f in ((contract.boundary or {}).get("faces") or {}).get("upstream") or []
            if isinstance(f, dict) and f.get("protocol")
        }
        all_disc_biz_protos = {
            p for p, ops in surface.operations_by_protocol.items()
            if any(not is_operational_probe(p, op) for op in ops)
        }
        if raw_p and len(boundary_protos) > 1 and all_disc_biz_protos <= boundary_protos:
            slice_proto = raw_p

    for proto in ("http", "kafka", "cli"):
        if slice_proto and proto != slice_proto:
            continue
        disc_ops = surface.operations_by_protocol.get(proto) or ()
        if not disc_ops:
            continue
        biz_ops = tuple(op for op in disc_ops if not is_operational_probe(proto, op))
        if biz_ops:
            discovered_biz_by_proto[proto] = biz_ops

        cov_for_proto = merged_covered.get(proto, set())
        missing_for_proto: list[str] = []
        for op in disc_ops:
            is_probe = is_operational_probe(proto, op)
            if _is_covered_op(proto, op, cov_for_proto):
                continue
            matches = [ex for ex in all_exclusions if _matches_exclusion(op, ex)]
            if matches:
                ex = matches[0]
                raw_pat = ex.get("raw", "").strip()
                if not is_probe and (ex["pattern"] in _BLANKET_WILDCARDS or raw_pat in _BLANKET_WILDCARDS):
                    errors.append(
                        f"blanket wildcard exclusion {ex['what']!r} cannot be used to exclude "
                        f"discovered {proto} business operation {op!r}; cover it or exclude specific paths with justification"
                    )
                    missing_for_proto.append(op)
                    continue
                item = ExcludedOperation(
                    protocol=proto,
                    operation=op,
                    what=ex["what"],
                    why=ex["why"],
                    risk_owner=ex["risk_owner"],
                    operational_probe=is_probe,
                )
                if is_probe:
                    excluded_probes.append(item)
                else:
                    excluded_biz.append(item)
                    signoff_items.append(
                        f"excluded {proto} business operation `{op}` via `{ex['what']}` "
                        f"(why: {ex['why'] or '-'}; risk_owner: {ex['risk_owner'] or '-'})"
                    )
            elif not is_probe:
                missing_for_proto.append(op)

        if missing_for_proto:
            missing_biz_by_proto[proto] = tuple(missing_for_proto)

    discovered_protocols = tuple(discovered_biz_by_proto.keys())
    covered_protocols = tuple(
        p for p in ("http", "kafka", "cli")
        if merged_covered.get(p)
    )
    missing_protocols: list[str] = []
    for proto in discovered_protocols:
        # A discovered business protocol is missing if 0 of its discovered business ops are covered
        # AND at least 1 of its business ops is missing (not even explicitly excluded).
        biz_ops = discovered_biz_by_proto.get(proto) or ()
        cov_for_proto = merged_covered.get(proto, set())
        any_covered = any(_is_covered_op(proto, op, cov_for_proto) for op in biz_ops)
        if not any_covered and missing_biz_by_proto.get(proto):
            missing_protocols.append(proto)
            errors.append(
                f"discovered upstream protocol {proto!r} has 0 covered business operations "
                f"(missing: {', '.join(missing_biz_by_proto[proto][:8])})"
            )

    for proto, miss_ops in missing_biz_by_proto.items():
        if proto in missing_protocols:
            continue
        for op in miss_ops:
            errors.append(f"discovered {proto} business operation {op!r} is not covered by any behavior/trace")

    # Requirement (`FR-*`) completeness check
    spec_path = fdir / "spec.md"
    spec_text = spec_path.read_text(encoding="utf-8") if spec_path.is_file() else ""
    req_md_path = ws / "REQUEST.md"
    req_md_text = req_md_path.read_text(encoding="utf-8") if req_md_path.is_file() else ""
    declared_reqs_list = list(extract_declared_requirements(spec_text, req_md_text))
    for ext_fr in required_frs:
        s_fr = str(ext_fr).strip()
        if s_fr and s_fr not in declared_reqs_list:
            declared_reqs_list.append(s_fr)
    declared_reqs = tuple(declared_reqs_list)

    tmat = trace_matrix(ws, fdir)
    req_map: dict[str, dict[str, list[str]]] = tmat.get("requirements") or {}
    unlinked_behaviors = tuple(str(b) for b in (tmat.get("unlinked_behaviors") or ()))

    # Defer requirement coverage check only for FRs explicitly mentioned in an open question
    oqs = feature_open_questions(fdir)
    oq_text = " ".join(q.get("question", "") for q in oqs)

    covered_reqs: list[str] = []
    uncovered_reqs: list[str] = []
    for rid in declared_reqs:
        info = req_map.get(rid)
        if info and info.get("behaviors") and info.get("traces"):
            covered_reqs.append(rid)
        elif rid in oq_text:
            warnings.append(f"requirement {rid} is pending open question resolution")
        else:
            uncovered_reqs.append(rid)
            errors.append(
                f"declared requirement {rid!r} is not covered by any behavior and executable trace"
            )
    # Also include FRs linked directly in behaviors.yaml even when spec.md didn't list them
    for rid, info in sorted(req_map.items()):
        if rid not in declared_reqs_list and info.get("behaviors") and info.get("traces"):
            covered_reqs.append(rid)

    if declared_reqs and unlinked_behaviors:
        warnings.append(
            f"behavior(s) missing `requirements: [FR-...]` link: {', '.join(unlinked_behaviors)}"
        )

    # Active known deviations check
    active_kds: list[str] = []
    kd_path = ws / "ledger" / "known-deviations.yaml"
    if kd_path.is_file():
        beh_ids = {
            str(b.get("id"))
            for rc in related_contracts
            for b in (rc.pack.get("behaviors") or [])
            if isinstance(b, dict) and b.get("id")
        }
        try:
            for dev in load_deviations(kd_path):
                if dev.status != "open":
                    continue
                dev_sys = str(dev.system or "").split("@", 1)[0]
                if (target_system and dev_sys == target_system) or (set(dev.behaviors) & beh_ids):
                    active_kds.append(dev.id)
                    signoff_items.append(
                        f"known deviation `{dev.id}` on {', '.join(dev.behaviors)}: {dev.symptom}"
                    )
        except Exception:  # noqa: BLE001
            pass

    # Branch & error-path depth warnings
    if surface.error_paths and len(seen_outcomes) < 2 and surface.has_operations():
        warnings.append(
            f"source defines {len(surface.error_paths)} error/exception path(s), "
            f"but corpus only exercises {len(seen_outcomes)} outcome(s); consider adding failure/validation traces"
        )
    if surface.conditional_branches:
        props_summary = ", ".join(
            f"{c['property']}={c['having_value']}" for c in surface.conditional_branches[:5]
        )
        warnings.append(
            f"source defines {len(surface.conditional_branches)} conditional property branch(es) ({props_summary})"
        )

    gate_ok = not errors
    coverage_complete = gate_ok and not excluded_biz and not active_kds

    return CoverageReport(
        feature=fdir.name,
        target=surface.target,
        gate_ok=gate_ok,
        coverage_complete=coverage_complete,
        discovered_protocols=discovered_protocols,
        covered_protocols=covered_protocols,
        missing_protocols=tuple(missing_protocols),
        discovered_business_operations=discovered_biz_by_proto,
        covered_operations={k: tuple(sorted(v)) for k, v in sorted(merged_covered.items()) if v},
        missing_business_operations=missing_biz_by_proto,
        excluded_business_operations=tuple(excluded_biz),
        excluded_operational_probes=tuple(excluded_probes),
        declared_requirements=declared_reqs,
        covered_requirements=tuple(covered_reqs),
        uncovered_requirements=tuple(uncovered_reqs),
        unlinked_behaviors=unlinked_behaviors,
        known_deviations_active=tuple(sorted(set(active_kds))),
        conditional_branches_discovered=len(surface.conditional_branches),
        error_paths_discovered=len(surface.error_paths),
        outcomes_exercised=len(seen_outcomes),
        errors=tuple(errors),
        warnings=tuple(warnings),
        exclusions_requiring_signoff=tuple(signoff_items),
    )
