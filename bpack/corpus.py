"""Corpus JSONL loader, validator, and trace selector."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from bpack.compare import ComparatorError, comparators_for_behavior, resolve, validate_comparator

REQUIRED_FIELDS = (
    "id",
    "behavior",
    "boundary",
    "outcome",
    "inbound",
    "state",
    "env",
    "outbound",
    "source",
)
SOURCES = {"prod", "test", "hand"}


class CorpusError(ValueError):
    """Raised with every validation error found in a corpus file."""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


class SelectionError(ValueError):
    """The requested trace selection is invalid or empty."""


@dataclass(frozen=True)
class Trace:
    id: str
    behavior: str
    boundary: str
    outcome: str
    inbound: dict
    state: dict
    env: dict
    outbound: dict
    source: str
    sanitized: bool = False
    captured_at: str | None = None
    downstream: list = field(default_factory=list)
    effects: list = field(default_factory=list)

    @property
    def state_paths(self) -> tuple[str, ...]:
        paths = self.state.get("paths")
        return tuple(paths) if isinstance(paths, list) else ()

    @property
    def state_stores(self) -> dict[str, str]:
        return {
            str(store): str(ref)
            for store, ref in self.state.items()
            if store != "paths" and isinstance(ref, str)
        }


def boundary_id(boundary: dict) -> str:
    return f"{boundary['system']}@{boundary['version']}"


def _declared_outcomes(boundary: dict) -> set[str]:
    outcomes = boundary.get("outcomes") or {}
    return set(outcomes)


def _read_only_stores(boundary: dict) -> set[str]:
    state = boundary.get("state") or {}
    return {
        name
        for name, decl in state.items()
        if isinstance(decl, dict) and decl.get("mode") == "read-only"
    }


def _check_state(raw: dict, boundary: dict, where: str) -> list[str]:
    errors: list[str] = []
    state = raw.get("state")
    if not isinstance(state, dict) or not state:
        return [f"{where}: missing or empty `state`"]
    read_only = _read_only_stores(boundary)
    declared = boundary.get("state") or {}
    if "paths" in state:
        if not read_only:
            errors.append(f"{where}: state.paths used but boundary declares no read-only store")
        paths = state["paths"]
        if not isinstance(paths, list) or not all(isinstance(p, str) and p for p in paths):
            errors.append(f"{where}: state.paths must be a list of paths")
    for store, ref in state.items():
        if store == "paths":
            continue
        if store not in declared:
            errors.append(f"{where}: store {store!r} is not declared in boundary.state")
        if not isinstance(ref, str) or not ref:
            errors.append(f"{where}: state[{store!r}] must be a non-empty snapshot ref")
    return errors


def _check_env(raw: dict, where: str) -> list[str]:
    env = raw.get("env")
    if not isinstance(env, dict) or not env:
        return [f"{where}: missing or empty `env`"]
    if "clock" not in env:
        return [f"{where}: env must declare `clock`"]
    return []


def _check_downstream(raw: dict, boundary: dict, where: str) -> list[str]:
    downstream = raw.get("downstream")
    if downstream is None:
        return []
    if not isinstance(downstream, list):
        return [f"{where}: downstream must be a list"]
    declared_faces = (boundary.get("faces") or {}).get("downstream") or []
    declared_kinds = {
        str(face["name"]): str(face.get("kind") or "")
        for face in declared_faces
        if isinstance(face, dict) and face.get("name")
    }
    declared_names = set(declared_kinds)
    errors: list[str] = []
    for index, stub in enumerate(downstream):
        item_where = f"{where}: downstream[{index}]"
        if not isinstance(stub, dict):
            errors.append(f"{item_where} must be an object")
            continue
        service = stub.get("service")
        if not isinstance(service, str) or not service.strip():
            errors.append(f"{item_where}: missing non-empty `service`")
        elif declared_names and service not in declared_names:
            errors.append(
                f"{item_where}: service {service!r} is not declared in boundary.faces.downstream"
            )
        if isinstance(service, str) and declared_kinds.get(service) == "kafka":
            if "topic" in stub and (not isinstance(stub["topic"], str) or not stub["topic"].strip()):
                errors.append(f"{item_where}: kafka downstream `topic` must be a non-empty string")
            if "error_code" in stub and (
                not isinstance(stub["error_code"], int) or isinstance(stub["error_code"], bool)
            ):
                errors.append(f"{item_where}: kafka downstream `error_code` must be an integer")
            continue
        if isinstance(service, str) and declared_kinds.get(service) == "tcp":
            match = stub.get("match")
            if match is not None and not isinstance(match, dict):
                errors.append(f"{item_where}: tcp downstream `match` must be an object")
            elif isinstance(match, dict):
                if "hex" in match:
                    try:
                        bytes.fromhex(str(match["hex"]).strip())
                    except ValueError:
                        errors.append(f"{item_where}: tcp match.hex must be valid hex")
            respond = stub.get("respond")
            if not isinstance(respond, dict):
                errors.append(f"{item_where}: tcp downstream `respond` must be an object")
            else:
                if respond.get("fault") is not None and respond.get("fault") != "close":
                    errors.append(f"{item_where}: tcp respond.fault must be 'close'")
                if "hex" in respond and respond["hex"] is not None:
                    try:
                        bytes.fromhex(str(respond["hex"]).strip())
                    except ValueError:
                        errors.append(f"{item_where}: tcp respond.hex must be valid hex")
                if "delay_ms" in respond:
                    delay = respond["delay_ms"]
                    if not isinstance(delay, (int, float)) or isinstance(delay, bool) or delay < 0:
                        errors.append(f"{item_where}: tcp respond.delay_ms must be a non-negative number")
            continue
        match = stub.get("match")
        if not isinstance(match, dict):
            errors.append(f"{item_where}: `match` must be an object")
        else:
            if "method" in match and (not isinstance(match["method"], str) or not match["method"].strip()):
                errors.append(f"{item_where}: match.method must be a non-empty string")
            if "path" in match and (not isinstance(match["path"], str) or not match["path"].startswith("/")):
                errors.append(f"{item_where}: match.path must be a string starting with '/'")
            if "body" in match and not isinstance(match["body"], str):
                errors.append(f"{item_where}: match.body must be a string")
            if "headers" in match and not isinstance(match["headers"], dict):
                errors.append(f"{item_where}: match.headers must be an object")
        respond = stub.get("respond")
        if not isinstance(respond, dict):
            errors.append(f"{item_where}: `respond` must be an object")
        else:
            fault = respond.get("fault")
            if fault is not None:
                if fault != "close":
                    errors.append(f"{item_where}: respond.fault must be 'close', got {fault!r}")
            else:
                status = respond.get("status")
                if not isinstance(status, int) or isinstance(status, bool) or not (100 <= status <= 599):
                    errors.append(
                        f"{item_where}: respond.status must be an integer between 100 and 599"
                    )
            if "headers" in respond and (
                not isinstance(respond["headers"], dict)
                or not all(isinstance(k, str) and isinstance(v, str) for k, v in respond["headers"].items())
            ):
                errors.append(f"{item_where}: respond.headers must map strings to strings")
            if "body" in respond and not isinstance(respond["body"], str):
                errors.append(f"{item_where}: respond.body must be a string")
            if "delay_ms" in respond:
                delay = respond["delay_ms"]
                if not isinstance(delay, (int, float)) or isinstance(delay, bool) or delay < 0:
                    errors.append(f"{item_where}: respond.delay_ms must be a non-negative number")
    return errors


def _infer_protocol_for_validation(
    inbound: dict,
    boundary: dict,
    runner_config: dict | None = None,
) -> str | None:
    if isinstance(runner_config, dict) and runner_config.get("protocol"):
        return str(runner_config["protocol"]).strip().lower()
    protos: list[str] = []
    for face in (boundary.get("faces") or {}).get("upstream") or []:
        if isinstance(face, dict):
            p = str(face.get("protocol") or "").strip().lower()
            if p and p not in protos:
                protos.append(p)
    if len(protos) == 1:
        return protos[0]
    explicit = inbound.get("protocol")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().lower()
    if "topic" in inbound or "messages" in inbound:
        return "kafka"
    if "requests" in inbound or ("method" in inbound and "path" in inbound):
        return "http"
    if "argv" in inbound:
        return "cli"
    return None


def _check_http_request(req: object, where: str) -> list[str]:
    if not isinstance(req, dict):
        return [f"{where} must be an object"]
    errs: list[str] = []
    method = req.get("method")
    path = req.get("path")
    if not isinstance(method, str) or not method.strip():
        errs.append(f"{where}: HTTP request missing non-empty `method`")
    if not isinstance(path, str) or not path.startswith("/"):
        errs.append(f"{where}: HTTP request `path` must start with '/'")
    if "headers" in req and not isinstance(req["headers"], dict):
        errs.append(f"{where}: HTTP request `headers` must be an object")
    return errs


def _check_http_response(resp: object, where: str) -> list[str]:
    if not isinstance(resp, dict):
        return [f"{where} must be an object"]
    errs: list[str] = []
    if "status" in resp:
        st = resp["status"]
        if not isinstance(st, int) or isinstance(st, bool) or not (100 <= st <= 599):
            errs.append(f"{where}.status must be an integer between 100 and 599")
    if "headers" in resp and not isinstance(resp["headers"], dict):
        errs.append(f"{where}.headers must be an object")
    if "body" in resp and not isinstance(resp["body"], str):
        errs.append(f"{where}.body must be a string")
    return errs


def _check_protocol_io(
    raw: dict,
    boundary: dict,
    behavior_comp_paths: set[str],
    where: str,
    runner_config: dict | None = None,
) -> list[str]:
    inbound = raw["inbound"]
    outbound = raw["outbound"]
    proto = _infer_protocol_for_validation(inbound, boundary, runner_config)
    if proto is None:
        protos = [
            str(f.get("protocol") or "").strip().lower()
            for f in (boundary.get("faces") or {}).get("upstream") or []
            if isinstance(f, dict) and f.get("protocol")
        ]
        if len(set(protos)) > 1:
            return [
                f"{where}: cannot infer protocol for multi-protocol boundary ({', '.join(dict.fromkeys(protos))}); "
                "use `argv` (cli), `method`+`path`/`requests` (http), `topic`/`messages` (kafka), or set `inbound.protocol`"
            ]
        return []

    errors: list[str] = []
    if proto == "cli":
        argv = inbound.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            errors.append(f"{where}: CLI inbound.argv must be a non-empty list of strings")
        if "exit_code" in outbound and (
            not isinstance(outbound["exit_code"], int) or isinstance(outbound["exit_code"], bool)
        ):
            errors.append(f"{where}: CLI outbound.exit_code must be an integer")
        for key in ("stdout", "stderr"):
            if key in outbound and not isinstance(outbound[key], str):
                errors.append(f"{where}: CLI outbound.{key} must be a string")
    elif proto == "http":
        if "requests" in inbound:
            reqs = inbound["requests"]
            if not isinstance(reqs, list) or not reqs:
                errors.append(f"{where}: HTTP inbound.requests must be a non-empty list")
            else:
                for idx, req in enumerate(reqs):
                    errors.extend(_check_http_request(req, f"{where}: inbound.requests[{idx}]"))
                if "responses" in outbound:
                    resps = outbound["responses"]
                    if not isinstance(resps, list):
                        errors.append(f"{where}: HTTP outbound.responses must be a list")
                    elif len(resps) != len(reqs):
                        errors.append(
                            f"{where}: HTTP outbound.responses length ({len(resps)}) "
                            f"must match inbound.requests length ({len(reqs)})"
                        )
                    else:
                        for idx, resp in enumerate(resps):
                            errors.extend(_check_http_response(resp, f"{where}: outbound.responses[{idx}]"))
        else:
            errors.extend(_check_http_request(inbound, f"{where}: inbound"))
        if "response" in outbound:
            errors.extend(_check_http_response(outbound["response"], f"{where}: outbound.response"))
        elif (
            any(k in outbound for k in ("status", "body"))
            and not any(p in behavior_comp_paths for p in ("status", "body"))
        ):
            errors.append(
                f"{where}: HTTP outbound must wrap response fields under `response` "
                "(e.g. `outbound.response.status`), not top-level `status`/`body`"
            )
    elif proto == "kafka":
        if "messages" in inbound:
            msgs = inbound["messages"]
            if not isinstance(msgs, list) or not msgs:
                errors.append(f"{where}: Kafka inbound.messages must be a non-empty list")
            else:
                for idx, msg in enumerate(msgs):
                    if not isinstance(msg, dict):
                        errors.append(f"{where}: inbound.messages[{idx}] must be an object")
                    elif not isinstance(msg.get("topic"), str) or not msg["topic"].strip():
                        errors.append(f"{where}: inbound.messages[{idx}] missing non-empty `topic`")
        else:
            topic = inbound.get("topic")
            if not isinstance(topic, str) or not topic.strip():
                errors.append(f"{where}: Kafka inbound must provide non-empty `topic` or `messages`")
        if "messages" in outbound and "produced" not in outbound and "messages" not in behavior_comp_paths:
            errors.append(f"{where}: Kafka outbound uses `produced` (list of messages), not `messages`")
        if "exit_code" in outbound and (
            not isinstance(outbound["exit_code"], int) or isinstance(outbound["exit_code"], bool)
        ):
            errors.append(f"{where}: Kafka outbound.exit_code must be an integer")
        if "produced" in outbound:
            prod = outbound["produced"]
            if not isinstance(prod, list) or not all(isinstance(item, dict) for item in prod):
                errors.append(f"{where}: Kafka outbound.produced must be a list of objects")
        if "committed_offsets" in outbound and not isinstance(outbound["committed_offsets"], dict):
            errors.append(f"{where}: Kafka outbound.committed_offsets must be an object")
        for key in ("stdout", "stderr"):
            if key in outbound and not isinstance(outbound[key], str):
                errors.append(f"{where}: Kafka outbound.{key} must be a string")
    return errors


def _check_outbound_comparators(
    outbound: dict,
    comp_specs: list[dict],
    where: str,
    behavior_id_str: str,
) -> list[str]:
    errors: list[str] = []
    for spec in comp_specs:
        try:
            validate_comparator(spec)
            value = resolve(outbound, spec["path"])
        except ComparatorError as exc:
            errors.append(f"{where}: {behavior_id_str}: {exc}")
            continue
        if spec.get("mode") == "normalized" and spec.get("rule") in ("mask-timestamp", "mask-json-field"):
            if not isinstance(value, str):
                errors.append(
                    f"{where}: {behavior_id_str}: comparator {spec['path']!r} ({spec.get('rule')}) "
                    f"needs a string in outbound, got {type(value).__name__}"
                )
    return errors


def load_corpus(
    path: str | Path,
    *,
    boundary: dict,
    pack: dict,
    check_paths: bool = False,
    root: str | Path = ".",
    text: str | None = None,
    subset: bool = False,
    runner_config: dict | None = None,
) -> list[Trace]:
    """Load and validate one JSONL corpus against its boundary and pack."""
    b_id = boundary_id(boundary)
    errors: list[str] = []
    traces: list[Trace] = []

    if boundary.get("unknowns"):
        errors.append(f"{b_id}: boundary.unknowns is non-empty; no equivalence claim is allowed")
    if pack.get("boundary") != b_id:
        errors.append(f"pack.boundary {pack.get('boundary')!r} does not match {b_id!r}")

    behaviors: dict[str, dict] = {}
    has_trace_behavior = False
    has_adapter_behavior = False
    adapter_covered_outcomes: set[str] = set()
    for beh in pack.get("behaviors") or []:
        bid = beh.get("id")
        if not bid:
            errors.append("pack: a behavior is missing `id`")
            continue
        if bid in behaviors:
            errors.append(f"pack: duplicate behavior id {bid!r}")
        behaviors[bid] = beh
        ev = beh.get("evidence")
        is_adapter = (
            str(ev.get("kind") or "").strip().lower() == "test"
            if isinstance(ev, dict)
            else str(beh.get("verifier") or "trace").strip().lower() == "test-adapter"
        )
        if is_adapter:
            has_adapter_behavior = True
            for o in beh.get("outcomes") or []:
                if isinstance(o, str) and o.strip():
                    adapter_covered_outcomes.add(o.strip())
        else:
            has_trace_behavior = True
            has_examples = (
                bool(ev.get("examples"))
                if isinstance(ev, dict)
                else bool(beh.get("examples"))
            )
            if not has_examples:
                errors.append(f"pack: behavior {bid!r} has no examples")

    outcomes = _declared_outcomes(boundary)
    coverage: dict[str, int] = {o: (1 if o in adapter_covered_outcomes else 0) for o in outcomes}
    seen_ids: dict[str, int] = {}
    raw_by_id: dict[str, dict] = {}

    if text is None and not Path(path).is_file() and has_adapter_behavior and not has_trace_behavior:
        lines: list[str] = []
    else:
        try:
            text = text if text is not None else Path(path).read_text(encoding="utf-8")
            lines = text.splitlines()
        except OSError as exc:
            raise CorpusError([f"{path}: {exc}"]) from exc

    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        where = f"{path}:{n}"
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append(f"{where}: invalid JSON ({exc.msg})")
            continue
        if not isinstance(raw, dict):
            errors.append(f"{where}: trace must be a JSON object")
            continue

        missing = [f for f in REQUIRED_FIELDS if f not in raw]
        if missing:
            errors.append(f"{where}: missing required field(s): {', '.join(missing)}")
            continue

        tid = raw["id"]
        if not isinstance(tid, str) or not tid:
            errors.append(f"{where}: id must be a non-empty string")
            continue
        if tid in seen_ids:
            errors.append(f"{where}: duplicate trace id {tid!r} (first at line {seen_ids[tid]})")
            continue
        seen_ids[tid] = n
        raw_by_id[tid] = raw

        if raw["boundary"] != b_id:
            errors.append(f"{where}: boundary {raw['boundary']!r} does not match {b_id!r}")
        beh = raw["behavior"]
        if beh not in behaviors:
            errors.append(f"{where}: behavior {beh!r} is not in the pack")
        outcome = raw["outcome"]
        if outcome not in outcomes:
            errors.append(f"{where}: outcome {outcome!r} is not declared in boundary.outcomes")
        else:
            coverage[outcome] += 1
        source = raw["source"]
        if source not in SOURCES:
            errors.append(f"{where}: source must be one of {sorted(SOURCES)}, got {source!r}")
        if source == "prod" and raw.get("sanitized") is not True:
            errors.append(f"{where}: prod trace must set sanitized: true")
        if not isinstance(raw["inbound"], dict):
            errors.append(f"{where}: inbound must be an object")
        if not isinstance(raw["outbound"], dict):
            errors.append(f"{where}: outbound must be an object")
        if isinstance(raw["inbound"], dict) and isinstance(raw["outbound"], dict):
            beh_doc = behaviors.get(beh)
            beh_comp_paths: set[str] = set()
            comp_specs: list[dict] = []
            if beh_doc is not None:
                raw_paths = beh_doc.get("comparators")
                if isinstance(raw_paths, list):
                    beh_comp_paths = {str(p) for p in raw_paths}
                try:
                    comp_specs = comparators_for_behavior(boundary, beh_doc)
                except ComparatorError:
                    comp_specs = []
            errors.extend(_check_protocol_io(raw, boundary, beh_comp_paths, where, runner_config=runner_config))
            if comp_specs:
                errors.extend(_check_outbound_comparators(raw["outbound"], comp_specs, where, str(beh)))
        errors.extend(_check_state(raw, boundary, where))
        errors.extend(_check_env(raw, where))
        errors.extend(_check_downstream(raw, boundary, where))

        traces.append(Trace(
            id=tid,
            behavior=beh,
            boundary=raw["boundary"],
            outcome=outcome,
            inbound=raw["inbound"],
            state=raw["state"],
            env=raw["env"],
            outbound=raw["outbound"],
            source=source,
            sanitized=bool(raw.get("sanitized", False)),
            captured_at=raw.get("captured_at"),
            downstream=list(raw.get("downstream") or []),
            effects=list(raw.get("effects") or []),
        ))

    if not subset:
        for bid, beh in behaviors.items():
            for example in beh.get("examples") or []:
                if example not in raw_by_id:
                    errors.append(f"pack: behavior {bid!r} example {example!r} is not in the corpus")
                elif raw_by_id[example].get("behavior") != bid:
                    errors.append(
                        f"pack: behavior {bid!r} example {example!r} belongs to "
                        f"{raw_by_id[example].get('behavior')!r}"
                    )

        if has_trace_behavior:
            for outcome, count in coverage.items():
                if count == 0:
                    errors.append(f"{b_id}: declared outcome {outcome!r} has no corpus trace")

    if not traces and not errors and (has_trace_behavior or not has_adapter_behavior):
        errors.append(f"{path}: corpus contains 0 traces (fail-closed)")

    if check_paths:
        base = Path(root)
        for trace in traces:
            for rel in trace.state_paths:
                if not (base / rel).exists():
                    errors.append(f"trace {trace.id}: missing fixture: {rel!r} (under {root})")
            for store, ref in trace.state_stores.items():
                if ref == "empty":
                    continue
                ref_path = Path(ref)
                if ref_path.is_absolute() or ".." in ref_path.parts:
                    errors.append(
                        f"trace {trace.id}: state[{store!r}] fixture must be relative inside root: {ref!r}"
                    )
                elif not (base / ref_path).exists():
                    errors.append(f"trace {trace.id}: missing fixture: {ref!r} (under {root})")

    if errors:
        raise CorpusError(errors)
    return traces


def _values(items: Iterable[str] | str | None) -> set[str]:
    if items is None:
        return set()
    if isinstance(items, str):
        items = [items]
    return {str(item).strip() for item in items if str(item).strip()}


def select_traces(
    traces: Sequence[Trace],
    *,
    trace_ids: Iterable[str] | str | None = None,
    behaviors: Iterable[str] | str | None = None,
    limit: int | None = None,
    known_behaviors: Iterable[str] | None = None,
) -> list[Trace]:
    """Return selected traces in input order, failing closed on unknown ids."""
    if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 1):
        raise SelectionError("--limit must be a positive integer")

    ordered = list(traces)
    wanted_traces = _values(trace_ids)
    wanted_behaviors = _values(behaviors)
    available_traces = {trace.id for trace in ordered}
    available_behaviors = (
        {str(value) for value in known_behaviors}
        if known_behaviors is not None
        else {trace.behavior for trace in ordered}
    )

    unknown_traces = sorted(wanted_traces - available_traces)
    if unknown_traces:
        raise SelectionError(f"unknown trace(s): {', '.join(unknown_traces)}")
    unknown_behaviors = sorted(wanted_behaviors - available_behaviors)
    if unknown_behaviors:
        raise SelectionError(f"unknown behavior(s): {', '.join(unknown_behaviors)}")

    selected = ordered
    if wanted_traces:
        selected = [trace for trace in selected if trace.id in wanted_traces]
    if wanted_behaviors:
        selected = [trace for trace in selected if trace.behavior in wanted_behaviors]
    if limit is not None:
        selected = selected[:limit]
    if not selected:
        raise SelectionError("trace selection matched no traces")
    return selected
