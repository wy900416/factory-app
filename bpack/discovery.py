"""Trusted source-tree business behavior discovery (Java/Spring Boot, Kotlin, Python).

Discovers upstream protocols and operations (HTTP routes, Kafka topics, CLI commands),
conditional feature-flag branches (`@ConditionalOnProperty`, `@Value`), error handlers
(`@ExceptionHandler`, `@ResponseStatus`, HTTP 4xx/5xx), downstream dependencies
(HTTP/Feign/RestTemplate/WebClient, KafkaTemplate, TCP sockets), and existing
integration tests directly from source files — independent of AI-authored `runner.yaml`
or `boundary.yaml`.
"""

from __future__ import annotations

import ast
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bpack.validate import safe_load_yaml

_SKIP_DIRS = frozenset({
    ".git", ".factory", "target", "build", "dist", "out",
    "node_modules", ".gradle", "__pycache__", ".venv", "venv",
    "specs", "changes", "ledger", "corpus",
})

_OPERATIONAL_HTTP_PATHS = frozenset({
    "/health", "/healthz", "/livez", "/readyz",
    "/actuator", "/actuator/health", "/actuator/health/liveness", "/actuator/health/readiness",
    "/actuator/info", "/actuator/metrics", "/actuator/prometheus", "/metrics",
})

_SPRING_METHOD_ANNOTATIONS = {
    "GetMapping": ("GET",),
    "PostMapping": ("POST",),
    "PutMapping": ("PUT",),
    "DeleteMapping": ("DELETE",),
    "PatchMapping": ("PATCH",),
}
_JAXRS_METHOD_ANNOTATIONS = {
    "GET": "GET",
    "POST": "POST",
    "PUT": "PUT",
    "DELETE": "DELETE",
    "PATCH": "PATCH",
}
_PLACEHOLDER_RE = re.compile(r"\$\{([^{}:]+)(?::([^{}]*))?\}")
_STRING_LIT_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
_JAVA_TYPE_DECL_RE = re.compile(r"\b(?:class|interface|record)\s+[A-Za-z_][A-Za-z0-9_]*")
_NON_RUNNABLE_JAR_RE = re.compile(r"(?:-(?:plain|sources|javadoc|tests|test)\.[jw]ar$|^original-)", re.I)
_FAT_JAR_RE = re.compile(r"-(?:all|fat|boot|exec)\.[jw]ar$", re.I)
_GRADLE_BUILD_DIR_RE = re.compile(
    r"""(?:\bbuildDir\s*=\s*(?:file\s*\(\s*)?|\bbuildDirectory\.set\s*\(\s*(?:layout\.projectDirectory\.dir\s*\(\s*|file\s*\(\s*)?)['"]([^'"$]+)['"]"""
)
_EXTRA_GRADLE_IT_TASKS = ("integrationTest", "intTest", "functionalTest")


def is_operational_probe(protocol: str, operation: str) -> bool:
    """Return True if an operation is a non-business health/readiness/metrics probe."""
    if protocol.lower() != "http":
        return False
    parts = operation.strip().split(maxsplit=1)
    if len(parts) != 2:
        return False
    method, path = parts[0].upper(), parts[1].strip().rstrip("/") or "/"
    if method not in ("GET", "HEAD"):
        return False
    return path.lower() in _OPERATIONAL_HTTP_PATHS or path.lower().startswith("/actuator/health/")


@dataclass(frozen=True)
class BusinessSurface:
    target: str
    languages: tuple[str, ...] = ()
    operations_by_protocol: dict[str, tuple[str, ...]] = field(default_factory=dict)
    conditional_branches: tuple[dict[str, Any], ...] = ()
    error_paths: tuple[dict[str, Any], ...] = ()
    downstream_hints: tuple[dict[str, Any], ...] = ()
    integration_tests: tuple[str, ...] = ()
    build_info: dict[str, Any] = field(default_factory=dict)

    @property
    def protocols(self) -> tuple[str, ...]:
        return tuple(p for p, ops in self.operations_by_protocol.items() if ops)

    def all_operations(self, *, business_only: bool = False) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for proto, ops in self.operations_by_protocol.items():
            filtered = {
                op for op in ops
                if not (business_only and is_operational_probe(proto, op))
            }
            if filtered:
                out[proto] = filtered
        return out

    def has_operations(self) -> bool:
        return any(bool(ops) for ops in self.operations_by_protocol.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "languages": list(self.languages),
            "protocols": list(self.protocols),
            "operations_by_protocol": {k: list(v) for k, v in self.operations_by_protocol.items() if v},
            "business_operations_by_protocol": {
                k: sorted(v) for k, v in self.all_operations(business_only=True).items()
            },
            "conditional_branches": [dict(x) for x in self.conditional_branches],
            "error_paths": [dict(x) for x in self.error_paths],
            "downstream_hints": [dict(x) for x in self.downstream_hints],
            "integration_tests": list(self.integration_tests),
            "build_info": dict(self.build_info),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BusinessSurface:
        ops_raw = data.get("operations_by_protocol") or {}
        return cls(
            target=str(data.get("target") or "."),
            languages=tuple(str(x) for x in (data.get("languages") or ())),
            operations_by_protocol={
                str(k): tuple(str(v) for v in vals)
                for k, vals in ops_raw.items()
                if isinstance(vals, list) and vals
            },
            conditional_branches=tuple(dict(x) for x in (data.get("conditional_branches") or ()) if isinstance(x, dict)),
            error_paths=tuple(dict(x) for x in (data.get("error_paths") or ()) if isinstance(x, dict)),
            downstream_hints=tuple(dict(x) for x in (data.get("downstream_hints") or ()) if isinstance(x, dict)),
            integration_tests=tuple(str(x) for x in (data.get("integration_tests") or ())),
            build_info=dict(data.get("build_info") or {}) if isinstance(data.get("build_info"), dict) else {},
        )


def _strip_java_comments(text: str) -> str:
    """Strip `//` and `/* ... */` comments while preserving string literals and line numbers."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text.startswith('"""', i):
            end = text.find('"""', i + 3)
            if end == -1:
                out.append(text[i:])
                break
            out.append(text[i : end + 3])
            i = end + 3
        elif text[i] in ('"', "'"):
            quote = text[i]
            out.append(quote)
            i += 1
            while i < n:
                ch = text[i]
                out.append(ch)
                i += 1
                if ch == "\\" and i < n:
                    out.append(text[i])
                    i += 1
                elif ch == quote:
                    break
        elif text.startswith("//", i):
            nl = text.find("\n", i + 2)
            if nl == -1:
                break
            out.append("\n")
            i = nl + 1
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            segment = text[i:] if end == -1 else text[i : end + 2]
            out.append("\n" * segment.count("\n"))
            if end == -1:
                break
            i = end + 2
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _flatten_yaml_props(prefix: str, obj: Any, out: dict[str, str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            _flatten_yaml_props(key, v, out)
    elif isinstance(obj, (str, int, float, bool)):
        val = str(obj).lower() if isinstance(obj, bool) else str(obj)
        if prefix and prefix not in out:
            out[prefix] = val


def _iter_spring_property_files(module_root: Path) -> list[Path]:
    search_dirs = [
        module_root / "src" / "main" / "resources",
        module_root / "src" / "main" / "resources" / "config",
        module_root / "resources",
        module_root / "config",
        module_root,
        module_root / "src" / "test" / "resources",
    ]
    # Load default application.* before profile-specific application-*.* so main defaults win first.
    prop_files: list[Path] = []
    for d in search_dirs:
        if not d.is_dir():
            continue
        for pat in (
            "application.properties", "application.yml", "application.yaml",
            "application-*.properties", "application-*.yml", "application-*.yaml",
        ):
            for f in sorted(d.glob(pat)):
                if f.is_file() and f not in prop_files:
                    prop_files.append(f)
    return prop_files


def _load_spring_properties(module_root: Path) -> dict[str, str]:
    props: dict[str, str] = {}
    prop_files = _iter_spring_property_files(module_root)

    for f in prop_files:
        try:
            content = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if f.suffix == ".properties":
            for raw_line in content.splitlines():
                line = raw_line.strip()
                if not line or line.startswith(("#", "!")):
                    continue
                for sep in ("=", ":"):
                    if sep in line:
                        k, v = line.split(sep, 1)
                        key = k.strip()
                        if key and key not in props:
                            props[key] = v.strip()
                        break
        else:
            for doc_text in content.split("\n---"):
                try:
                    doc = safe_load_yaml(doc_text)
                except Exception:  # noqa: BLE001
                    continue
                if isinstance(doc, dict):
                    _flatten_yaml_props("", doc, props)
    return props


def _resolve_placeholders(value: str, props: dict[str, str]) -> str:
    cur = value.strip()
    # Unwrap simple SpEL `#{'${a,b}'.split(',')}` wrapper if present.
    spel = re.match(r"^#\{\s*'([^']*)'\.split\([^)]*\)\s*\}$", cur)
    if spel:
        cur = spel.group(1)
    for _ in range(4):
        changed = False

        def _repl(match: re.Match[str]) -> str:
            nonlocal changed
            key = match.group(1).strip()
            default = match.group(2)
            if key in props:
                changed = True
                return props[key]
            if default is not None:
                changed = True
                return default
            return match.group(0)

        cur = _PLACEHOLDER_RE.sub(_repl, cur)
        if not changed:
            break
    return cur


def _extract_annotations(clean_text: str) -> list[tuple[str, str, int, int]]:
    """Return `(simple_name, args_str, start_idx, end_idx)` for every `@Annotation(...)` or `@Annotation`."""
    results: list[tuple[str, str, int, int]] = []
    i = 0
    n = len(clean_text)
    while i < n:
        ch = clean_text[i]
        if ch in ('"', "'"):
            quote = ch
            i += 1
            while i < n:
                if clean_text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if clean_text[i] == quote:
                    i += 1
                    break
                i += 1
            continue
        if ch == "@":
            m = re.match(r"@([A-Za-z_][A-Za-z0-9_.]*)", clean_text[i:])
            if m:
                full_name = m.group(1)
                simple = full_name.rsplit(".", 1)[-1]
                pos = i + m.end()
                while pos < n and clean_text[pos].isspace():
                    pos += 1
                if pos < n and clean_text[pos] == "(":
                    depth = 1
                    p = pos + 1
                    while p < n and depth > 0:
                        c = clean_text[p]
                        if c in ('"', "'"):
                            q = c
                            p += 1
                            while p < n:
                                if clean_text[p] == "\\" and p + 1 < n:
                                    p += 2
                                    continue
                                if clean_text[p] == q:
                                    p += 1
                                    break
                                p += 1
                            continue
                        if c == "(":
                            depth += 1
                        elif c == ")":
                            depth -= 1
                        p += 1
                    args_str = clean_text[pos + 1 : p - 1]
                    results.append((simple, args_str, i, p))
                    i = p
                    continue
                results.append((simple, "", i, i + m.end()))
                i += m.end()
                continue
        i += 1
    return results


def _split_top_level_commas(args_str: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth_paren = 0
    depth_brace = 0
    i = 0
    n = len(args_str)
    while i < n:
        ch = args_str[i]
        if ch in ('"', "'"):
            q = ch
            buf.append(ch)
            i += 1
            while i < n:
                buf.append(args_str[i])
                if args_str[i] == "\\" and i + 1 < n:
                    i += 1
                    buf.append(args_str[i])
                elif args_str[i] == q:
                    i += 1
                    break
                i += 1
            continue
        if ch == "(":
            depth_paren += 1
        elif ch == ")":
            depth_paren = max(0, depth_paren - 1)
        elif ch == "{":
            depth_brace += 1
        elif ch == "}":
            depth_brace = max(0, depth_brace - 1)
        elif ch == "," and depth_paren == 0 and depth_brace == 0:
            parts.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_annotation_kwargs(args_str: str) -> dict[str, str]:
    text = args_str.strip()
    if not text:
        return {}
    out: dict[str, str] = {}
    for idx, part in enumerate(_split_top_level_commas(text)):
        eq = -1
        in_str: str | None = None
        brace = 0
        for pos, ch in enumerate(part):
            if in_str:
                if ch == "\\":
                    continue
                if ch == in_str:
                    in_str = None
                continue
            if ch in ('"', "'"):
                in_str = ch
            elif ch in ("{", "("):
                brace += 1
            elif ch in ("}", ")"):
                brace = max(0, brace - 1)
            elif ch == "=" and brace == 0:
                if pos + 1 < len(part) and part[pos + 1] == "=":
                    continue
                eq = pos
                break
        if eq != -1:
            key = part[:eq].strip()
            val = part[eq + 1 :].strip()
            if key:
                out[key] = val
        elif idx == 0:
            out["value"] = part
    return out


def _string_list_from_expr(expr: str | None, props: dict[str, str]) -> list[str]:
    if not expr:
        return []
    vals: list[str] = []
    for m in _STRING_LIT_RE.finditer(expr):
        resolved = _resolve_placeholders(m.group(1), props).strip()
        if resolved:
            vals.append(resolved)
    return vals


def _join_http_paths(*segments: str) -> str:
    cleaned: list[str] = []
    for seg in segments:
        s = seg.strip()
        if not s or s == "/":
            continue
        cleaned.append(s.strip("/"))
    if not cleaned:
        return "/"
    return "/" + "/".join(cleaned)


def _extract_request_methods(kwargs: dict[str, str]) -> tuple[str, ...]:
    raw = kwargs.get("method") or ""
    if not raw:
        return ("GET",)
    found = re.findall(r"\b(GET|POST|PUT|DELETE|PATCH|OPTIONS|HEAD)\b", raw)
    return tuple(dict.fromkeys(found)) if found else ("GET",)


def _scan_java_or_kotlin_file(
    path: Path,
    rel_path: str,
    props: dict[str, str],
    context_path: str,
    *,
    is_test: bool,
    http_routes: set[str],
    kafka_topics: set[str],
    cli_commands: set[str],
    conditionals: list[dict[str, Any]],
    error_paths: list[dict[str, Any]],
    downstream: list[dict[str, Any]],
    integration_tests: list[str],
) -> None:
    try:
        raw_text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    clean = _strip_java_comments(raw_text)
    annotations = _extract_annotations(clean)
    ann_names = {name for name, _, _, _ in annotations}

    if is_test:
        stem = path.stem
        if (
            ann_names & {"SpringBootTest", "EmbeddedKafka", "WebMvcTest", "DataJpaTest", "AutoConfigureMockMvc"}
            or stem.endswith(("IT", "IntegrationTest", "IntegrationTests", "E2ETest"))
        ):
            integration_tests.append(rel_path)
        return

    type_match = _JAVA_TYPE_DECL_RE.search(clean)
    type_pos = type_match.start() if type_match else len(clean)

    # 1. HTTP Controller routes (Spring MVC / WebFlux / JAX-RS)
    is_controller = bool(
        ann_names & {
            "RestController", "Controller", "Path",
            "GetMapping", "PostMapping", "PutMapping", "DeleteMapping", "PatchMapping",
        }
        or ("RequestMapping" in ann_names and (ann_names & {"RestController", "Controller"}))
    )
    if is_controller:
        base_paths: list[str] = []
        for name, args, start, _ in annotations:
            if start >= type_pos:
                break
            if name in ("RequestMapping", "Path"):
                kw = _parse_annotation_kwargs(args)
                paths = _string_list_from_expr(kw.get("path") or kw.get("value"), props)
                base_paths.extend(paths or [""])
        if not base_paths:
            base_paths = [""]

        # Scan method-level annotations after type declaration
        method_anns = [a for a in annotations if a[2] > type_pos]
        idx = 0
        while idx < len(method_anns):
            name, args, start, end = method_anns[idx]
            if name in _SPRING_METHOD_ANNOTATIONS:
                methods = _SPRING_METHOD_ANNOTATIONS[name]
                kw = _parse_annotation_kwargs(args)
                sub_paths = _string_list_from_expr(kw.get("path") or kw.get("value"), props) or [""]
                for m_verb in methods:
                    for bp in base_paths:
                        for sp in sub_paths:
                            full = _join_http_paths(context_path, bp, sp)
                            http_routes.add(f"{m_verb} {full}")
            elif name == "RequestMapping":
                kw = _parse_annotation_kwargs(args)
                methods = _extract_request_methods(kw)
                sub_paths = _string_list_from_expr(kw.get("path") or kw.get("value"), props) or [""]
                for m_verb in methods:
                    for bp in base_paths:
                        for sp in sub_paths:
                            full = _join_http_paths(context_path, bp, sp)
                            http_routes.add(f"{m_verb} {full}")
            elif name in _JAXRS_METHOD_ANNOTATIONS:
                verb = _JAXRS_METHOD_ANNOTATIONS[name]
                sub_paths = [""]
                if idx + 1 < len(method_anns) and method_anns[idx + 1][0] == "Path":
                    between = clean[end : method_anns[idx + 1][2]]
                    if "{" not in between and ";" not in between:
                        p_kw = _parse_annotation_kwargs(method_anns[idx + 1][1])
                        sub_paths = _string_list_from_expr(p_kw.get("value"), props) or [""]
                for bp in base_paths:
                    for sp in sub_paths:
                        full = _join_http_paths(context_path, bp, sp)
                        http_routes.add(f"{verb} {full}")
            idx += 1

    # 2. Kafka listeners & subscriptions
    for name, args, start, _ in annotations:
        lineno = clean.count("\n", 0, start) + 1
        loc = f"{rel_path}:{lineno}"
        if name == "KafkaListener":
            kw = _parse_annotation_kwargs(args)
            raw_topics = _string_list_from_expr(kw.get("topics") or kw.get("value"), props)
            for item in raw_topics:
                for piece in item.split(","):
                    t = piece.strip()
                    if t and not t.startswith("${"):
                        kafka_topics.add(t)
        elif name == "TopicPartition":
            kw = _parse_annotation_kwargs(args)
            for t in _string_list_from_expr(kw.get("topic"), props):
                if t and not t.startswith("${"):
                    kafka_topics.add(t)
        elif name == "Command":
            kw = _parse_annotation_kwargs(args)
            for cmd_name in _string_list_from_expr(kw.get("name"), props):
                if cmd_name:
                    cli_commands.add(cmd_name)
        elif name == "ConditionalOnProperty":
            kw = _parse_annotation_kwargs(args)
            prefixes = _string_list_from_expr(kw.get("prefix"), props)
            prefix = prefixes[0].rstrip(".") if prefixes else ""
            names = _string_list_from_expr(kw.get("name") or kw.get("value"), props)
            having = _string_list_from_expr(kw.get("havingValue"), props)
            match_missing = (kw.get("matchIfMissing") or "false").strip().lower() == "true"
            for nm in names:
                prop_key = f"{prefix}.{nm}" if prefix else nm
                conditionals.append({
                    "property": prop_key,
                    "having_value": having[0] if having else "true",
                    "match_if_missing": match_missing,
                    "location": loc,
                })
        elif name in ("ExceptionHandler", "ResponseStatus"):
            error_paths.append({"kind": name, "detail": args.strip()[:120], "location": loc})
        elif name == "FeignClient":
            kw = _parse_annotation_kwargs(args)
            svc = _string_list_from_expr(kw.get("name") or kw.get("value"), props)
            downstream.append({
                "kind": "http",
                "detail": f"FeignClient({svc[0] if svc else args.strip()[:60]})",
                "location": loc,
            })

    # Raw KafkaConsumer.subscribe(...)
    for m in re.finditer(r"\.subscribe\s*\(([^;)]*)\)", clean):
        for t in _string_list_from_expr(m.group(1), props):
            if t and not t.startswith("${"):
                kafka_topics.add(t)

    # ResponseStatusException(...)
    for m in re.finditer(r"\bnew\s+ResponseStatusException\s*\(([^)]*)\)", clean):
        lineno = clean.count("\n", 0, m.start()) + 1
        error_paths.append({
            "kind": "ResponseStatusException",
            "detail": m.group(1).strip()[:120],
            "location": f"{rel_path}:{lineno}",
        })

    # Downstream clients (RestTemplate / WebClient / KafkaTemplate / TCP Socket / Netty)
    if re.search(r"\b(?:RestTemplate|WebClient)\b", clean):
        downstream.append({"kind": "http", "detail": "RestTemplate/WebClient", "location": rel_path})
    if re.search(r"\bKafkaTemplate\b", clean):
        sent_topics: list[str] = []
        for m in re.finditer(r"\.send\s*\(\s*\"((?:[^\"\\]|\\.)*)\"", clean):
            resolved = _resolve_placeholders(m.group(1), props).strip()
            if resolved and not resolved.startswith("${") and resolved not in sent_topics:
                sent_topics.append(resolved)
        detail = f"KafkaTemplate(topics={sent_topics})" if sent_topics else "KafkaTemplate"
        downstream.append({"kind": "kafka", "detail": detail, "location": rel_path})
    if re.search(r"\b(?:java\.net\.Socket|new\s+Socket\s*\(|io\.netty\.bootstrap\.Bootstrap)\b", clean):
        downstream.append({"kind": "tcp", "detail": "TCP Socket/Netty client", "location": rel_path})


def _scan_python_file(
    path: Path,
    rel_path: str,
    *,
    is_test: bool,
    http_routes: set[str],
    kafka_topics: set[str],
    cli_commands: set[str],
    error_paths: list[dict[str, Any]],
    downstream: list[dict[str, Any]],
    integration_tests: list[str],
) -> set[str]:
    """Scan a Python file and return local module names imported by it."""
    from bpack.reconcile import scan_cli_commands, scan_http_routes, scan_kafka_topics

    if is_test:
        integration_tests.append(rel_path)
        return set()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return set()
    try:
        cli_commands.update(scan_cli_commands(text))
        http_routes.update(scan_http_routes(text))
        kafka_topics.update(scan_kafka_topics(text))
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return set()

    # Detect router prefixes (APIRouter(prefix="/v1") / Blueprint(..., url_prefix="/v1"))
    router_prefixes: dict[str, str] = {}
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module.split(".")[0])
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            fn_name = ""
            if isinstance(node.value.func, ast.Name):
                fn_name = node.value.func.id
            elif isinstance(node.value.func, ast.Attribute):
                fn_name = node.value.func.attr
            if fn_name in ("APIRouter", "Blueprint"):
                for kw in node.value.keywords:
                    if kw.arg in ("prefix", "url_prefix") and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        for t in node.targets:
                            if isinstance(t, ast.Name):
                                router_prefixes[t.id] = kw.value.value
        elif isinstance(node, ast.Constant) and isinstance(node.value, int) and 400 <= node.value <= 599:
            error_paths.append({
                "kind": f"HTTP {node.value}",
                "detail": f"status {node.value}",
                "location": f"{rel_path}:{getattr(node, 'lineno', 1)}",
            })

    if router_prefixes:
        # Rewrite prefixed decorator routes onto http_routes cleanly
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and isinstance(dec.func.value, ast.Name)
                    and dec.func.value.id in router_prefixes
                    and dec.args
                    and isinstance(dec.args[0], ast.Constant)
                    and isinstance(dec.args[0].value, str)
                ):
                    raw_sub = dec.args[0].value
                    pref = router_prefixes[dec.func.value.id]
                    attr = dec.func.attr.lower()
                    methods = [attr.upper()] if attr in {"get", "post", "put", "patch", "delete"} else ["GET"]
                    if attr == "route":
                        for kw in dec.keywords:
                            if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                                m_list = [e.value.upper() for e in kw.value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                                if m_list:
                                    methods = m_list
                    for verb in methods:
                        raw_unprefixed = f"{verb} {raw_sub}"
                        http_routes.discard(raw_unprefixed)
                        http_routes.add(f"{verb} {_join_http_paths(pref, raw_sub)}")

    if "urllib.request" in text or "httpx" in text or "requests." in text:
        downstream.append({"kind": "http", "detail": "Python HTTP client", "location": rel_path})
    if "KafkaProducer" in text:
        downstream.append({"kind": "kafka", "detail": "KafkaProducer", "location": rel_path})
    return imported_modules


def _infer_module_root(workspace_root: Path, target_path: Path, run_root: Path | None = None) -> Path:
    ws = workspace_root.resolve()
    if run_root is not None and run_root.resolve() != ws and run_root.is_dir():
        return run_root.resolve()
    if target_path.is_dir():
        return target_path.resolve()
    cur = target_path.parent.resolve()
    while True:
        if any((cur / marker).exists() for marker in ("pom.xml", "build.gradle", "build.gradle.kts", "pyproject.toml")):
            return cur
        if cur.name in ("target", "build", "dist", "out") and cur.parent != cur:
            return cur.parent
        if cur == ws or cur.parent == cur:
            break
        try:
            cur.relative_to(ws)
        except ValueError:
            break
        cur = cur.parent
    return target_path.parent.resolve()


def _is_test_path(rel_posix: str, filename: str) -> bool:
    parts = rel_posix.split("/")
    if "test" in parts or "tests" in parts:
        return True
    lower = filename.lower()
    return (
        lower.startswith("test_")
        or lower.endswith(("_test.py", "test.java", "tests.java", "it.java", "test.kt"))
    )


def is_runnable_jar_artifact(path: Path) -> bool:
    """Return True if `path` looks like a runnable JAR/WAR (excluding plain/sources/javadoc/original)."""
    return path.suffix.lower() in (".jar", ".war") and not _NON_RUNNABLE_JAR_RE.search(path.name)


def _jar_sort_key(path: Path) -> tuple[int, int, int, str]:
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    return (0 if _FAT_JAR_RE.search(path.name) else 1, -size, len(path.name), path.name)


def detect_gradle_build_dir_name(mod_root: Path) -> str:
    """Detect a static custom Gradle `buildDir` / `buildDirectory` name, defaulting to `'build'`."""
    for script_name in ("build.gradle", "build.gradle.kts"):
        script = mod_root / script_name
        if not script.is_file():
            continue
        try:
            text = script.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = _GRADLE_BUILD_DIR_RE.search(text)
        if not match:
            continue
        raw = match.group(1).strip().replace("\\", "/").rstrip("/")
        if not raw or raw.startswith("/") or "$" in raw or ".." in Path(raw).parts:
            continue
        return raw
    return "build"


def discover_runnable_jars(mod_root: Path, build_dir_name: str = "build") -> list[Path]:
    """Find runnable JAR/WAR artifacts under `<build_dir>/libs` and `target`, ranked deterministically."""
    candidates: list[Path] = []
    seen: set[Path] = set()
    for rel_dir in (Path(build_dir_name) / "libs", Path("target")):
        d = mod_root / rel_dir
        if not d.is_dir():
            continue
        for entry in sorted(d.iterdir()):
            if not entry.is_file():
                continue
            if not is_runnable_jar_artifact(entry):
                continue
            resolved = entry.resolve()
            if resolved not in seen:
                seen.add(resolved)
                candidates.append(resolved)
    candidates.sort(key=_jar_sort_key)
    return candidates


def _rel_posix_safe(path: Path, base: Path) -> str:
    try:
        rel = path.resolve().relative_to(base.resolve()).as_posix()
        return rel or "."
    except ValueError:
        return str(path)


def _walk_up_to_workspace(start: Path, ws: Path) -> list[Path]:
    dirs: list[Path] = []
    cur = start.resolve()
    ws_res = ws.resolve()
    while True:
        dirs.append(cur)
        if cur == ws_res or cur.parent == cur:
            break
        try:
            cur.relative_to(ws_res)
        except ValueError:
            break
        cur = cur.parent
    return dirs


def _find_wrapper_dir(mod_root: Path, ws: Path, names: tuple[str, ...]) -> tuple[Path, str] | None:
    for d in _walk_up_to_workspace(mod_root, ws):
        for name in names:
            cand = d / name
            if cand.is_file():
                return d, name
    return None


def _detect_extra_gradle_test_tasks(build_text: str) -> list[str]:
    found: list[str] = []
    for task_name in _EXTRA_GRADLE_IT_TASKS:
        pat = re.compile(
            rf"""(?:\bregister\s*(?:<[^>]+>)?\s*\(\s*['"]{task_name}['"]|\btask\s+{task_name}\b|\bval\s+{task_name}\b|\b{task_name}\s*\(\s*type\s*:\s*Test\b)"""
        )
        if pat.search(build_text):
            found.append(task_name)
    return found


def discover_build_environment(workspace_root: Path, mod_root: Path) -> dict[str, Any]:
    """Deterministically discover build tool, wrapper, tasks, runnable JARs, and JUnit XML dirs."""
    ws = workspace_root.resolve()
    mod = mod_root.resolve()
    if not mod.is_dir():
        return {}

    rel_mod = _rel_posix_safe(mod, ws)
    build_tool: str | None = None
    if (mod / "build.gradle").is_file() or (mod / "build.gradle.kts").is_file():
        build_tool = "gradle"
    elif (mod / "pom.xml").is_file():
        build_tool = "maven"
    else:
        for d in _walk_up_to_workspace(mod, ws)[1:]:
            if (
                (d / "build.gradle").is_file()
                or (d / "build.gradle.kts").is_file()
                or (d / "settings.gradle").is_file()
                or (d / "settings.gradle.kts").is_file()
            ):
                build_tool = "gradle"
                break
            if (d / "pom.xml").is_file():
                build_tool = "maven"
                break

    if build_tool == "gradle":
        build_dir_name = detect_gradle_build_dir_name(mod)
        mod_script_text = ""
        for fname in ("build.gradle", "build.gradle.kts"):
            fpath = mod / fname
            if fpath.is_file():
                try:
                    mod_script_text += "\n" + fpath.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    pass
        root_script_text = ""
        for fname in ("build.gradle", "build.gradle.kts"):
            fpath = ws / fname
            if fpath.is_file() and fpath != mod / fname:
                try:
                    root_script_text += "\n" + fpath.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    pass
        combined_text = mod_script_text + "\n" + root_script_text
        is_spring_boot = "org.springframework.boot" in combined_text or "bootJar" in combined_text
        base_jar_task = "bootJar" if is_spring_boot else "assemble"
        raw_extra_it = _detect_extra_gradle_test_tasks(mod_script_text)

        found_wrap = _find_wrapper_dir(mod, ws, ("gradlew", "gradlew.bat"))
        if found_wrap is not None:
            wrapper_dir, wrap_name = found_wrap
            build_cwd = _rel_posix_safe(wrapper_dir, ws)
            wrapper = f"./{wrap_name}"
            if mod != wrapper_dir and any(
                (wrapper_dir / f).is_file()
                for f in ("settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts")
            ):
                gradle_project_path = ":" + ":".join(mod.relative_to(wrapper_dir).parts)
            else:
                gradle_project_path = ""
        else:
            build_cwd = rel_mod
            wrapper = "gradle"
            gradle_project_path = ""

        jar_task = f"{gradle_project_path}:{base_jar_task}" if gradle_project_path else base_jar_task
        test_task = f"{gradle_project_path}:test" if gradle_project_path else "test"
        suggested_build_cmd = (
            [wrapper, jar_task, "-x", "test"] if base_jar_task == "assemble" else [wrapper, jar_task]
        )
        suggested_test_cmd = [wrapper, test_task]
        extra_test_tasks = [
            f"{gradle_project_path}:{t}" if gradle_project_path else t
            for t in raw_extra_it
        ]
        jars = [_rel_posix_safe(p, mod) for p in discover_runnable_jars(mod, build_dir_name)]
        suggested_source = jars[0] if jars else f"{build_dir_name}/libs/*.jar"

        results_base = mod / build_dir_name / "test-results"
        junit_report_dirs: list[str] = []
        if results_base.is_dir():
            for sub in sorted(results_base.iterdir()):
                if sub.is_dir() and any(sub.rglob("*.xml")):
                    junit_report_dirs.append(_rel_posix_safe(sub, mod))
        if not junit_report_dirs:
            junit_report_dirs = [f"{build_dir_name}/test-results"]

        info: dict[str, Any] = {
            "build_tool": "gradle",
            "wrapper": wrapper,
            "root": rel_mod,
            "build_cwd": build_cwd,
            "test_cwd": build_cwd,
            "gradle_project_path": gradle_project_path,
            "build_dir": build_dir_name,
            "suggested_build_cmd": suggested_build_cmd,
            "suggested_test_cmd": suggested_test_cmd,
            "artifact_candidates": jars,
            "suggested_source": suggested_source,
            "junit_report_dirs": junit_report_dirs,
        }
        if extra_test_tasks:
            info["extra_test_tasks"] = extra_test_tasks
        return info

    if build_tool == "maven":
        found_wrap = _find_wrapper_dir(mod, ws, ("mvnw", "mvnw.cmd"))
        if found_wrap is not None:
            wrapper_dir, wrap_name = found_wrap
            if wrapper_dir == mod:
                wrapper = f"./{wrap_name}"
                build_cwd = rel_mod
                suggested_build_cmd = [wrapper, "-B", "-DskipTests", "package"]
                suggested_test_cmd = [wrapper, "-B", "test"]
            elif (wrapper_dir / "pom.xml").is_file():
                wrapper = f"./{wrap_name}"
                build_cwd = _rel_posix_safe(wrapper_dir, ws)
                sub_rel = mod.relative_to(wrapper_dir).as_posix()
                suggested_build_cmd = [wrapper, "-B", "-pl", sub_rel, "-am", "-DskipTests", "package"]
                suggested_test_cmd = [wrapper, "-B", "-pl", sub_rel, "test"]
            else:
                wrapper = os.path.relpath(wrapper_dir / wrap_name, mod).replace("\\", "/")
                build_cwd = rel_mod
                suggested_build_cmd = [wrapper, "-B", "-DskipTests", "package"]
                suggested_test_cmd = [wrapper, "-B", "test"]
        else:
            wrapper = "mvn"
            if mod != ws and (ws / "pom.xml").is_file():
                build_cwd = "."
                sub_rel = mod.relative_to(ws).as_posix()
                suggested_build_cmd = ["mvn", "-B", "-pl", sub_rel, "-am", "-DskipTests", "package"]
                suggested_test_cmd = ["mvn", "-B", "-pl", sub_rel, "test"]
            else:
                build_cwd = rel_mod
                suggested_build_cmd = ["mvn", "-B", "-DskipTests", "package"]
                suggested_test_cmd = ["mvn", "-B", "test"]

        jars = [_rel_posix_safe(p, mod) for p in discover_runnable_jars(mod, "build")]
        suggested_source = jars[0] if jars else "target/*.jar"
        junit_report_dirs = [
            d for d in ("target/surefire-reports", "target/failsafe-reports") if (mod / d).is_dir()
        ] or ["target/surefire-reports", "target/failsafe-reports"]
        return {
            "build_tool": "maven",
            "wrapper": wrapper,
            "root": rel_mod,
            "build_cwd": build_cwd,
            "test_cwd": build_cwd,
            "build_dir": "target",
            "suggested_build_cmd": suggested_build_cmd,
            "suggested_test_cmd": suggested_test_cmd,
            "artifact_candidates": jars,
            "suggested_source": suggested_source,
            "junit_report_dirs": junit_report_dirs,
        }

    return {}


def discover_business_surface(
    workspace_root: str | Path,
    source: str | Path | None = None,
    *,
    run_root: str | Path | None = None,
) -> BusinessSurface:
    """Scan the target subproject/source and return a deterministic BusinessSurface."""
    ws = Path(workspace_root).resolve()
    resolved_run_root = (
        (Path(run_root).resolve() if Path(run_root).is_absolute() else (ws / run_root).resolve())
        if run_root is not None
        else None
    )
    if source:
        src_p = Path(source).expanduser()
        target = src_p.resolve() if src_p.is_absolute() else (ws / src_p).resolve()
        if not target.exists() and resolved_run_root is not None:
            alt = (resolved_run_root / src_p).resolve()
            if alt.exists():
                target = alt
    elif resolved_run_root is not None:
        target = resolved_run_root
    else:
        target = ws

    try:
        rel_target = target.relative_to(ws).as_posix() or "."
    except ValueError:
        rel_target = str(source or ".")

    languages: list[str] = []
    http_routes: set[str] = set()
    kafka_topics: set[str] = set()
    cli_commands: set[str] = set()
    conditionals: list[dict[str, Any]] = []
    error_paths: list[dict[str, Any]] = []
    downstream: list[dict[str, Any]] = []
    integration_tests: list[str] = []

    build_info: dict[str, Any] = {}

    # Single Python entry file mode: scan that file + any sibling modules it imports in its directory
    # so unrelated scripts sitting elsewhere in temp workspaces are never mixed in.
    if target.is_file() and target.suffix.lower() == ".py":
        languages.append("python")
        try:
            rel_py = target.relative_to(ws).as_posix()
        except ValueError:
            rel_py = target.name
        imported = _scan_python_file(
            target, rel_py, is_test=False,
            http_routes=http_routes, kafka_topics=kafka_topics, cli_commands=cli_commands,
            error_paths=error_paths, downstream=downstream, integration_tests=integration_tests,
        )
        parent = target.parent
        is_pkg = (parent / "__init__.py").is_file()
        for mod_name in sorted(imported):
            for candidate in (parent / f"{mod_name}.py", parent / mod_name / "__init__.py"):
                if candidate.is_file() and candidate != target:
                    try:
                        c_rel = candidate.relative_to(ws).as_posix()
                    except ValueError:
                        c_rel = candidate.name
                    _scan_python_file(
                        candidate, c_rel, is_test=False,
                        http_routes=http_routes, kafka_topics=kafka_topics, cli_commands=cli_commands,
                        error_paths=error_paths, downstream=downstream, integration_tests=integration_tests,
                    )
            if is_pkg and (parent / mod_name).is_dir():
                for sub_py in sorted((parent / mod_name).rglob("*.py")):
                    if sub_py.is_file():
                        try:
                            s_rel = sub_py.relative_to(ws).as_posix()
                        except ValueError:
                            s_rel = sub_py.name
                        _scan_python_file(
                            sub_py, s_rel, is_test=_is_test_path(s_rel, sub_py.name),
                            http_routes=http_routes, kafka_topics=kafka_topics, cli_commands=cli_commands,
                            error_paths=error_paths, downstream=downstream, integration_tests=integration_tests,
                        )
    else:
        # Directory, compiled JAR/artifact, or Java/Kotlin source file -> scan the enclosing module root!
        if target.is_file() and target.suffix.lower() not in (".jar", ".war", ".java", ".kt", ".xml", ".gradle", ".kts"):
            # Opaque custom tool/binary (e.g. `legacy/mini.tool`): only scan enclosing module if Java/Kotlin sources exist nearby.
            mod_root = _infer_module_root(ws, target, resolved_run_root)
            if not (mod_root / "src" / "main").is_dir():
                return BusinessSurface(target=rel_target)
        else:
            mod_root = _infer_module_root(ws, target, resolved_run_root)
            if not mod_root.is_dir():
                return BusinessSurface(target=rel_target)

        build_info = discover_build_environment(ws, mod_root)
        props = _load_spring_properties(mod_root)
        raw_ctx = props.get("server.servlet.context-path") or props.get("spring.mvc.servlet.path") or ""
        context_path = _resolve_placeholders(raw_ctx, props).strip()
        if context_path == "/":
            context_path = ""

        for dirpath, dirnames, filenames in _walk_module(mod_root, ws):
            cur = Path(dirpath)
            for fname in sorted(filenames):
                fpath = cur / fname
                try:
                    rel_f = fpath.relative_to(ws).as_posix()
                except ValueError:
                    rel_f = fpath.relative_to(mod_root).as_posix()
                try:
                    rel_to_mod = fpath.relative_to(mod_root).as_posix()
                except ValueError:
                    rel_to_mod = rel_f
                is_test = _is_test_path(rel_to_mod, fname)
                suffix = fpath.suffix.lower()
                if suffix in (".java", ".kt"):
                    lang = "java" if suffix == ".java" else "kotlin"
                    if lang not in languages:
                        languages.append(lang)
                    _scan_java_or_kotlin_file(
                        fpath, rel_f, props, context_path, is_test=is_test,
                        http_routes=http_routes, kafka_topics=kafka_topics, cli_commands=cli_commands,
                        conditionals=conditionals, error_paths=error_paths,
                        downstream=downstream, integration_tests=integration_tests,
                    )
                elif suffix == ".py":
                    if "python" not in languages:
                        languages.append("python")
                    _scan_python_file(
                        fpath, rel_f, is_test=is_test,
                        http_routes=http_routes, kafka_topics=kafka_topics, cli_commands=cli_commands,
                        error_paths=error_paths, downstream=downstream, integration_tests=integration_tests,
                    )

    ops_by_proto: dict[str, tuple[str, ...]] = {}
    if cli_commands:
        ops_by_proto["cli"] = tuple(sorted(cli_commands))
    if http_routes:
        ops_by_proto["http"] = tuple(sorted(http_routes))
    if kafka_topics:
        ops_by_proto["kafka"] = tuple(sorted(kafka_topics))

    # Deduplicate error_paths & downstream hints cleanly
    dedup_errors: list[dict[str, Any]] = []
    seen_err: set[tuple[str, str]] = set()
    for item in error_paths:
        key = (str(item.get("kind")), str(item.get("location")))
        if key not in seen_err:
            seen_err.add(key)
            dedup_errors.append(item)

    dedup_down: list[dict[str, Any]] = []
    seen_down: set[tuple[str, str, str]] = set()
    for item in downstream:
        key = (str(item.get("kind")), str(item.get("detail")), str(item.get("location")))
        if key not in seen_down:
            seen_down.add(key)
            dedup_down.append(item)

    return BusinessSurface(
        target=rel_target,
        languages=tuple(languages),
        operations_by_protocol=ops_by_proto,
        conditional_branches=tuple(conditionals),
        error_paths=tuple(dedup_errors),
        downstream_hints=tuple(dedup_down),
        integration_tests=tuple(sorted(set(integration_tests))),
        build_info=build_info,
    )


def _walk_module(mod_root: Path, ws: Path):
    frozen_root = (ws / "tests" / "frozen").resolve()
    for dirpath, dirnames, filenames in os.walk(mod_root, followlinks=False):
        cur = Path(dirpath).resolve()
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _SKIP_DIRS and (cur / d).resolve() != frozen_root
        )
        yield dirpath, dirnames, filenames


def format_discovered_surface_markdown(surface: BusinessSurface) -> str:
    """Render discovered business surface into discovery prompt guidance."""
    if not (
        surface.has_operations()
        or surface.conditional_branches
        or surface.error_paths
        or surface.downstream_hints
        or surface.integration_tests
        or surface.build_info
    ):
        return ""

    lines = [
        "## Discovered Business Surface (Mandatory Coverage Scope)",
        "",
        "The trusted source scanner inspected the target implementation and found the following business surface.",
        "**You MUST cover every discovered business protocol and operation with executable behaviors and traces**",
        "(do NOT shrink `runner.yaml` or drop harder protocols/endpoints so fewer checks run; the Coverage Completeness Gate",
        "independently verifies your contract against this inventory before approval):",
        "",
    ]
    for proto in ("http", "kafka", "cli"):
        ops = surface.operations_by_protocol.get(proto) or ()
        if ops:
            lines.append(f"- **Upstream `{proto}` operations ({len(ops)})**: " + ", ".join(f"`{op}`" for op in ops))
    if surface.conditional_branches:
        conds = [
            f"`{c['property']}={c['having_value']}` (default_if_missing={c['match_if_missing']})"
            for c in surface.conditional_branches[:10]
        ]
        lines.append("- **Conditional feature-flag branches**: " + ", ".join(conds))
    if surface.error_paths:
        errs = [f"`{e['kind']}` ({e['location']})" for e in surface.error_paths[:8]]
        lines.append("- **Error / exception paths (include failure/validation outcomes, not just happy paths)**: " + ", ".join(errs))
    if surface.downstream_hints:
        downs = [f"`{d['kind']}`: {d['detail']} ({d['location']})" for d in surface.downstream_hints[:8]]
        lines.append("- **Downstream / external dependencies (`faces.downstream`)**: " + ", ".join(downs))
    if surface.integration_tests:
        lines.append(
            "- **Existing tests for scenario reference**: "
            + ", ".join(f"`{t}`" for t in surface.integration_tests[:8])
        )
    if surface.build_info:
        bi = surface.build_info
        lines += [
            "",
            "### Auto-Discovered Build, Wrapper & JUnit Report Settings",
            "",
            "Reuse these deterministic settings in `runner.yaml` instead of probing wrappers or `build/`/`target/` directories:",
            f"- `build_tool`: `{bi.get('build_tool', '')}` (wrapper: `{bi.get('wrapper', '')}`)",
            f"- `root`: `{bi.get('root', '.')}`",
            f"- `build_cwd`: `{bi.get('build_cwd', '.')}`",
            f"- `build`: `{bi.get('suggested_build_cmd', [])}`",
            f"- `source`: `{bi.get('suggested_source', '')}`",
            "- `interpreter`: `[\"java\", \"-jar\"]`",
            f"- `test_cwd`: `{bi.get('test_cwd', '.')}`",
            f"- `test_command`: `{bi.get('suggested_test_cmd', [])}`",
            f"- JUnit XML report directories (auto-discovered recursively; `report_path` optional): `{bi.get('junit_report_dirs', [])}`",
        ]
        if bi.get("artifact_candidates"):
            lines.append(f"- Existing runnable JAR candidates: `{bi['artifact_candidates']}`")
        if bi.get("extra_test_tasks"):
            lines.append(f"- Detected integration test task(s): `{bi['extra_test_tasks']}`")
    lines.append("")
    return "\n".join(lines)
