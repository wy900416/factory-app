"""Declaration vs reality reconciliation (commands, HTTP routes, outcomes, behaviors, stores)."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

from bpack.corpus import Trace
from bpack.runner import is_python_runner, upstream_protocols

COMMAND_ARG_NAMES = {"cmd", "command", "action", "subcommand"}
_HTTP_DECORATOR_METHODS = frozenset({"get", "post", "put", "patch", "delete", "options", "head"})


@dataclass
class Reconciliation:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def ok(self) -> bool:
        return not self.errors


def boundary_id(boundary: dict) -> str:
    return f"{boundary.get('system')}@{boundary.get('version')}"


def _normalize_http_op(operation: str) -> str:
    parts = str(operation).strip().split(maxsplit=1)
    if len(parts) == 2:
        return f"{parts[0].upper()} {parts[1].strip()}"
    return str(operation).strip()


def _normalize_kafka_op(operation: str) -> str:
    text = str(operation).strip()
    parts = text.split(maxsplit=1)
    if len(parts) == 2 and parts[0].lower() in ("consume", "topic", "subscribe"):
        return parts[1].strip()
    return text


def declared_operations_by_protocol(
    boundary: dict,
    runner_config: dict | None = None,
) -> dict[str, set[str]]:
    """Return declared upstream operations grouped by protocol."""
    filter_proto = (
        str(runner_config["protocol"]).strip().lower()
        if isinstance(runner_config, dict) and runner_config.get("protocol")
        else None
    )
    by_proto: dict[str, set[str]] = {}
    for face in (boundary.get("faces") or {}).get("upstream") or []:
        if not isinstance(face, dict):
            continue
        proto = str(face.get("protocol") or "").strip().lower()
        if filter_proto and proto != filter_proto:
            continue
        ops = by_proto.setdefault(proto, set())
        for operation in face.get("operations") or []:
            if proto == "http":
                normalized = _normalize_http_op(str(operation))
                if normalized:
                    ops.add(normalized)
            elif proto == "kafka":
                normalized = _normalize_kafka_op(str(operation))
                if normalized:
                    ops.add(normalized)
            else:
                token = str(operation).strip().split(" ")[0].strip("[](),")
                if token:
                    ops.add(token)
    return by_proto


def declared_commands(
    boundary: dict,
    runner_config: dict | None = None,
) -> set[str]:
    commands: set[str] = set()
    for ops in declared_operations_by_protocol(boundary, runner_config).values():
        commands.update(ops)
    return commands


def command_exclusions(boundary: dict) -> list[dict]:
    exclusions = []
    for item in boundary.get("exclude") or []:
        if not isinstance(item, dict):
            continue
        what = str(item.get("what") or "").strip()
        if not what:
            continue
        pattern = what.split(maxsplit=1)[0].strip("`'\"(),[]")
        if not pattern:
            continue
        exclusions.append({
            "pattern": pattern,
            "raw": what.strip("`'\""),
            "what": what,
            "why": str(item.get("why") or "").strip(),
            "risk_owner": str(item.get("risk_owner") or "").strip(),
        })
    return exclusions


def _matches_exclusion(command: str, exclusion: dict) -> bool:
    if fnmatchcase(command, exclusion["pattern"]):
        return True
    raw = exclusion.get("raw", "")
    if " " in command and " " in raw:
        return fnmatchcase(command.upper(), raw.upper())
    return False


def _string_values(node: ast.AST | None) -> list[str]:
    if not isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return []
    return [
        item.value
        for item in node.elts
        if isinstance(item, ast.Constant) and isinstance(item.value, str)
    ]


def _call_name(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _assigned_names(node: ast.Assign | ast.AnnAssign) -> set[str]:
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    return {target.id for target in targets if isinstance(target, ast.Name)}


def _add_parser_name(call: ast.Call) -> str | None:
    if call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
        return call.args[0].value
    for keyword in call.keywords:
        if (
            keyword.arg == "name"
            and isinstance(keyword.value, ast.Constant)
            and isinstance(keyword.value.value, str)
        ):
            return keyword.value.value
    return None


def _add_parser_aliases(call: ast.Call) -> list[str]:
    for keyword in call.keywords:
        if keyword.arg == "aliases":
            return _string_values(keyword.value)
    return []


def scan_cli_commands(source_text: str) -> set[str]:
    try:
        tree = ast.parse(source_text)
    except SyntaxError as exc:
        raise ValueError(f"cannot parse CLI source: {exc.msg}") from exc

    commands: set[str] = set()
    subparser_names: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and _call_name(node.value) == "add_subparsers":
            subparser_names.update(_assigned_names(node))

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr == "add_argument":
            destination = node.args[0] if node.args else None
            if (
                isinstance(destination, ast.Constant)
                and isinstance(destination.value, str)
                and not destination.value.startswith("-")
                and destination.value in COMMAND_ARG_NAMES
            ):
                choices = next(
                    (kw.value for kw in node.keywords if kw.arg == "choices"),
                    None,
                )
                commands.update(_string_values(choices))
        elif node.func.attr == "add_parser":
            receiver = node.func.value
            is_subparser = (
                isinstance(receiver, ast.Name) and receiver.id in subparser_names
            ) or _call_name(receiver) == "add_subparsers"
            if not is_subparser:
                continue
            name = _add_parser_name(node)
            if name:
                commands.add(name)
            commands.update(_add_parser_aliases(node))

    return commands


def scan_cli_commands_file(path: str | Path) -> set[str]:
    return scan_cli_commands(Path(path).read_text(encoding="utf-8"))


def _extract_route_entry(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        parts = node.value.strip().split(maxsplit=1)
        if len(parts) == 2 and parts[1].startswith("/"):
            return f"{parts[0].upper()} {parts[1]}"
    if (
        isinstance(node, (ast.Tuple, ast.List))
        and len(node.elts) == 2
        and isinstance(node.elts[0], ast.Constant)
        and isinstance(node.elts[1], ast.Constant)
        and isinstance(node.elts[0].value, str)
        and isinstance(node.elts[1].value, str)
        and node.elts[1].value.startswith("/")
    ):
        return f"{node.elts[0].value.upper()} {node.elts[1].value}"
    return None


def scan_http_routes(source_text: str) -> set[str]:
    try:
        tree = ast.parse(source_text)
    except SyntaxError as exc:
        raise ValueError(f"cannot parse HTTP source: {exc.msg}") from exc

    routes: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            names = _assigned_names(node)
            if "ROUTES" in names and node.value is not None:
                if isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
                    for item in node.value.elts:
                        entry = _extract_route_entry(item)
                        if entry:
                            routes.add(entry)
                elif isinstance(node.value, ast.Dict):
                    for key in node.value.keys:
                        if key is not None:
                            entry = _extract_route_entry(key)
                            if entry:
                                routes.add(entry)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
                    continue
                attr = dec.func.attr.lower()
                if not dec.args or not isinstance(dec.args[0], ast.Constant) or not isinstance(dec.args[0].value, str):
                    continue
                path = dec.args[0].value
                if not path.startswith("/"):
                    continue
                if attr == "route":
                    methods_node = next(
                        (kw.value for kw in dec.keywords if kw.arg == "methods"),
                        None,
                    )
                    methods = _string_values(methods_node) if methods_node is not None else ["GET"]
                    for method in methods:
                        routes.add(f"{method.upper()} {path}")
                elif attr in _HTTP_DECORATOR_METHODS:
                    routes.add(f"{attr.upper()} {path}")
    return routes


def scan_http_routes_file(path: str | Path) -> set[str]:
    return scan_http_routes(Path(path).read_text(encoding="utf-8"))


def scan_kafka_topics(source_text: str) -> set[str]:
    try:
        tree = ast.parse(source_text)
    except SyntaxError as exc:
        raise ValueError(f"cannot parse Kafka source: {exc.msg}") from exc

    topics: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            names = _assigned_names(node)
            if names & {"TOPICS", "KAFKA_TOPICS", "INPUT_TOPICS"} and node.value is not None:
                topics.update(_string_values(node.value))
                if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                    topics.add(node.value.value)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "subscribe" and node.args:
                topics.update(_string_values(node.args[0]))
                if isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    topics.add(node.args[0].value)
    return topics


def scan_kafka_topics_file(path: str | Path) -> set[str]:
    return scan_kafka_topics(Path(path).read_text(encoding="utf-8"))


def _trace_kafka_topics(traces: list[Trace]) -> set[str]:
    observed: set[str] = set()
    for trace in traces:
        inbound = trace.inbound if isinstance(trace.inbound, dict) else {}
        entries = inbound["messages"] if isinstance(inbound.get("messages"), list) else [inbound]
        for msg in entries:
            if isinstance(msg, dict) and isinstance(msg.get("topic"), str) and msg["topic"].strip():
                observed.add(msg["topic"].strip())
    return observed


def _http_op_pattern(operation: str) -> tuple[str, re.Pattern[str]] | None:
    parts = operation.strip().split(maxsplit=1)
    if len(parts) != 2 or not parts[1].startswith("/"):
        return None
    method, template = parts[0].upper(), parts[1]
    escaped = re.escape(template)
    regex = re.sub(r"\\\{[^/}]+\\\}", r"[^/]+", escaped)
    return method, re.compile(f"^{regex}$")


def _trace_http_requests(traces: list[Trace]) -> list[tuple[str, str]]:
    observed: list[tuple[str, str]] = []
    for trace in traces:
        inbound = trace.inbound if isinstance(trace.inbound, dict) else {}
        entries = inbound["requests"] if isinstance(inbound.get("requests"), list) else [inbound]
        for req in entries:
            if not isinstance(req, dict):
                continue
            method = req.get("method")
            path = req.get("path")
            if isinstance(method, str) and method.strip() and isinstance(path, str):
                clean_path = path.split("?", 1)[0]
                observed.append((method.strip().upper(), clean_path))
    return observed


def _align_discovered_http_routes(discovered: set[str], declared: set[str]) -> set[str]:
    """Align discovered HTTP route param names (e.g. `{orderId}`) to matching declared templates (`{id}`)."""
    param_re = re.compile(r"\{[^/}]+\}")
    by_canon: dict[str, str] = {}
    for dec in declared:
        parts = dec.strip().split(maxsplit=1)
        if len(parts) == 2:
            canon = f"{parts[0].upper()} {param_re.sub('{}', parts[1].rstrip('/') or '/')}"
            by_canon.setdefault(canon, dec)
    aligned: set[str] = set()
    for op in discovered:
        parts = op.strip().split(maxsplit=1)
        if len(parts) == 2:
            canon = f"{parts[0].upper()} {param_re.sub('{}', parts[1].rstrip('/') or '/')}"
            aligned.add(by_canon.get(canon, op))
        else:
            aligned.add(op)
    return aligned


def collect_implementation_operations(
    source_path: str | Path,
    boundary: dict,
    *,
    interpreter=None,
    runner_config: dict | None = None,
    declared_cli_commands: list[str] | set[str] | None = None,
    declared_routes: list[str] | set[str] | None = None,
    declared_topics: list[str] | set[str] | None = None,
    workspace_root: str | Path | None = None,
    run_root: str | Path | None = None,
) -> set[str]:
    """Collect implemented operations across every active upstream protocol.

    Trusted source-tree discovery is ALWAYS unioned with `runner.yaml` declarations
    so an AI-authored `runner.yaml` cannot hide real endpoints, topics, or commands.
    """
    from bpack.discovery import discover_business_surface

    protocols = upstream_protocols(boundary, runner_config) or ["cli"]
    py_runner = is_python_runner(source_path, interpreter)
    declared_by_proto = declared_operations_by_protocol(boundary, runner_config)

    discovered_ops: dict[str, tuple[str, ...]] = {}
    if workspace_root is not None:
        surface = discover_business_surface(workspace_root, source_path, run_root=run_root)
        discovered_ops = surface.operations_by_protocol

    actual: set[str] = set()
    for proto in protocols:
        disc_for_proto = set(discovered_ops.get(proto) or ())
        if proto == "kafka":
            if declared_topics is not None:
                actual.update(str(t) for t in declared_topics)
                actual.update(disc_for_proto)
            elif py_runner:
                actual.update(scan_kafka_topics_file(source_path))
                actual.update(disc_for_proto)
            elif disc_for_proto:
                actual.update(disc_for_proto)
            else:
                raise ValueError("non-Python runner must declare `commands`, `routes`, or `topics` in runner.yaml")
        elif proto == "http":
            aligned_disc = _align_discovered_http_routes(disc_for_proto, declared_by_proto.get("http", set()))
            if declared_routes is not None:
                actual.update(_normalize_http_op(str(r)) for r in declared_routes)
                actual.update(aligned_disc)
            elif py_runner:
                actual.update(scan_http_routes_file(source_path))
                actual.update(aligned_disc)
            elif aligned_disc:
                actual.update(aligned_disc)
            else:
                raise ValueError("non-Python runner must declare `commands`, `routes`, or `topics` in runner.yaml")
        elif proto == "cli":
            if declared_cli_commands is not None:
                actual.update(str(c) for c in declared_cli_commands)
                actual.update(disc_for_proto)
            elif py_runner:
                actual.update(scan_cli_commands_file(source_path))
                actual.update(disc_for_proto)
            elif disc_for_proto:
                actual.update(disc_for_proto)
            else:
                raise ValueError("non-Python runner must declare `commands`, `routes`, or `topics` in runner.yaml")
        else:
            if declared_cli_commands is not None:
                actual.update(str(c) for c in declared_cli_commands)
            elif py_runner:
                actual.update(scan_cli_commands_file(source_path))
            elif disc_for_proto:
                actual.update(disc_for_proto)
            else:
                raise ValueError(
                    f"non-Python runner must declare `commands`, `routes`, or `topics` in runner.yaml for protocol {proto!r}"
                )
    return actual


def reconcile(
    boundary: dict,
    pack: dict,
    traces: list[Trace],
    *,
    actual_commands: set[str] | None = None,
    runner_config: dict | None = None,
) -> Reconciliation:
    result = Reconciliation()
    expected_boundary = boundary_id(boundary)

    declared_by_proto = declared_operations_by_protocol(boundary, runner_config)
    declared: set[str] = set()
    for ops in declared_by_proto.values():
        declared.update(ops)
    if actual_commands is not None:
        exclusions = command_exclusions(boundary)
        for command in sorted(declared):
            overlaps = [ex for ex in exclusions if _matches_exclusion(command, ex)]
            if overlaps:
                result.errors.append(
                    f"declared command {command!r} is also excluded by boundary.exclude ({overlaps[0]['what']!r})"
                )
        for command in sorted(declared - actual_commands):
            result.errors.append(f"declared command {command!r} is absent from the implementation")
        for command in sorted(actual_commands - declared):
            matches = [ex for ex in exclusions if _matches_exclusion(command, ex)]
            if matches:
                exclusion = matches[0]
                owner = exclusion["risk_owner"] or "unknown"
                detail = f"risk owner: {owner}"
                if exclusion["why"]:
                    detail += f"; why: {exclusion['why']}"
                result.warnings.append(
                    f"implementation command {command!r} is excluded by boundary.exclude: "
                    f"{exclusion['what']!r} ({detail})"
                )
            else:
                result.errors.append(f"implementation command {command!r} is not declared")

    from bpack.test_adapter import behavior_declared_operations, is_test_adapter_behavior

    adapter_behs = [
        b for b in (pack.get("behaviors") or [])
        if isinstance(b, dict) and is_test_adapter_behavior(b)
    ]
    adapter_http_requests: list[tuple[str, str]] = []
    adapter_kafka_topics: set[str] = set()
    adapter_outcomes: set[str] = set()
    for beh in adapter_behs:
        for o in beh.get("outcomes") or []:
            if isinstance(o, str) and o.strip():
                adapter_outcomes.add(o.strip())
        for raw_op in behavior_declared_operations(beh):
            parts = raw_op.strip().split(maxsplit=1)
            if len(parts) == 2 and parts[1].startswith("/"):
                adapter_http_requests.append((parts[0].upper(), parts[1].split("?", 1)[0]))
            else:
                adapter_kafka_topics.add(_normalize_kafka_op(raw_op))

    http_ops = declared_by_proto.get("http", set())
    if http_ops:
        seen_requests = _trace_http_requests(traces) + adapter_http_requests
        for operation in sorted(http_ops):
            parsed = _http_op_pattern(operation)
            if parsed is None:
                continue
            method, path_re = parsed
            if not any(
                req_method == method and path_re.fullmatch(req_path)
                for req_method, req_path in seen_requests
            ) and operation not in {_normalize_http_op(f"{m} {p}") for m, p in adapter_http_requests}:
                result.errors.append(f"declared HTTP operation {operation!r} has no corpus trace")

    kafka_topics = declared_by_proto.get("kafka", set())
    if kafka_topics:
        seen_topics = _trace_kafka_topics(traces) | adapter_kafka_topics
        for topic in sorted(kafka_topics):
            if topic not in seen_topics:
                result.errors.append(f"declared Kafka topic {topic!r} has no corpus trace")

    declared_outcomes = set(boundary.get("outcomes") or {})
    seen_outcomes = {trace.outcome for trace in traces} | adapter_outcomes
    all_behaviors = [b for b in (pack.get("behaviors") or []) if isinstance(b, dict)]
    all_adapter_only = bool(all_behaviors) and len(adapter_behs) == len(all_behaviors) and not traces
    if not all_adapter_only:
        for outcome in sorted(declared_outcomes - seen_outcomes):
            result.errors.append(f"declared outcome {outcome!r} has no corpus trace")
    for outcome in sorted(seen_outcomes - declared_outcomes):
        result.errors.append(f"corpus outcome {outcome!r} is not declared")

    adapter_behavior_ids = {b.get("id") for b in adapter_behs if b.get("id")}
    behavior_ids = {behavior.get("id") for behavior in all_behaviors if behavior.get("id")}
    seen_behaviors = {trace.behavior for trace in traces} | adapter_behavior_ids
    for behavior in sorted(behavior_ids - seen_behaviors):
        result.errors.append(f"behavior {behavior!r} has no corpus trace")
    for behavior in sorted({trace.behavior for trace in traces} - behavior_ids):
        result.errors.append(f"corpus behavior {behavior!r} is not in the pack")

    stores = boundary.get("state") or {}
    read_only = {
        name for name, decl in stores.items()
        if isinstance(decl, dict) and decl.get("mode") == "read-only"
    }
    used: set[str] = set()
    for trace in traces:
        if trace.boundary != expected_boundary:
            result.errors.append(
                f"trace {trace.id}: boundary {trace.boundary!r} is not {expected_boundary!r}"
            )
        if "paths" in trace.state:
            if not read_only:
                result.errors.append(
                    f"trace {trace.id}: read-only paths but no read-only store is declared"
                )
            used.update(read_only)
        for store in trace.state:
            if store == "paths":
                continue
            if store not in stores:
                result.errors.append(f"trace {trace.id}: store {store!r} is not declared")
            else:
                used.add(store)

    for name in sorted(set(stores) - used):
        result.warnings.append(f"declared store {name!r} has no corpus usage")
    return result
