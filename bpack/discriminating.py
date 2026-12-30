"""Deterministic anti-triviality check (discriminating trace verification)."""

from __future__ import annotations

import tempfile
from pathlib import Path

from bpack.compare import ComparatorError, behavior_comparators_map, compare, resolve, validate_comparator
from bpack.corpus import load_corpus
from bpack.runner import RunnerError, resolve_trace_protocol, run_traces

_CLI_STUBS: dict[str, str] = {
    "empty_success": "import sys\nsys.exit(0)\n",
    "fixed_error": "import sys\nsys.stderr.write('error\\n')\nsys.exit(1)\n",
    "echo_args": "import sys\nsys.stdout.write(' '.join(sys.argv[1:]) + '\\n')\nsys.exit(0)\n",
}

_HTTP_STUBS: dict[str, str] = {
    "http_empty_200": (
        "import http.server, os\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "    def _handle(self):\n"
        "        self.send_response(200)\n"
        "        self.send_header('Content-Type', 'application/json')\n"
        "        self.end_headers()\n"
        "        self.wfile.write(b'{}')\n"
        "    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle\n"
        "    def log_message(self, *a): pass\n"
        "port = int(os.environ.get('PORT', '8000'))\n"
        "http.server.ThreadingHTTPServer(('127.0.0.1', port), H).serve_forever()\n"
    ),
    "http_fixed_500": (
        "import http.server, os\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "    def _handle(self):\n"
        "        self.send_response(500)\n"
        "        self.send_header('Content-Type', 'application/json')\n"
        "        self.end_headers()\n"
        "        self.wfile.write(b'{\"error\":\"err\"}')\n"
        "    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle\n"
        "    def log_message(self, *a): pass\n"
        "port = int(os.environ.get('PORT', '8000'))\n"
        "http.server.ThreadingHTTPServer(('127.0.0.1', port), H).serve_forever()\n"
    ),
}


_KAFKA_STUBS: dict[str, str] = {
    "kafka_noop": "import sys\nsys.exit(0)\n",
    "kafka_crash": "import sys\nsys.stderr.write('error\\n')\nsys.exit(1)\n",
}


def _trace_kills_stub(expected: dict, actual: dict, comparators: list[dict]) -> bool:
    for spec in comparators:
        validate_comparator(spec)
        resolve(expected, spec["path"])
    try:
        return bool(compare(expected, actual, comparators))
    except ComparatorError:
        # Expected observation and comparator specs are valid; stub actual is missing
        # a required path (e.g. an uncreated SQLite table) or has an invalid type.
        return True


def verify_discriminating(
    boundary: dict,
    pack: dict,
    corpus_path: str | Path,
    *,
    root: str | Path = ".",
    runner_config: dict | None = None,
    contract=None,
    workspace_root: str | Path | None = None,
) -> list[str]:
    """Return errors for any behavior whose verification fails anti-triviality checks."""
    from bpack.test_adapter import audit_mapped_tests, is_test_adapter_behavior, mapped_test_behaviors

    traces = load_corpus(
        corpus_path, boundary=boundary, pack=pack, check_paths=True, root=root, runner_config=runner_config,
    )
    by_behavior: dict[str, list] = {}
    for trace in traces:
        by_behavior.setdefault(trace.behavior, []).append(trace)

    stubs_by_proto: dict[str, dict[str, str]] = {
        "cli": _CLI_STUBS,
        "http": _HTTP_STUBS,
        "kafka": _KAFKA_STUBS,
    }
    comparators = list(boundary.get("comparators") or [])
    beh_comps = behavior_comparators_map(boundary, pack)
    errors: list[str] = []

    # 1. Audit `verifier: test-adapter` behaviors for genuine assertions & operation anchors.
    if mapped_test_behaviors(pack) and contract is not None:
        errors.extend(audit_mapped_tests(contract, workspace_root or root))

    traces_by_proto: dict[str, list] = {}
    for trace in traces:
        proto = resolve_trace_protocol(trace, boundary, runner_config)
        traces_by_proto.setdefault(proto, []).append(trace)

    # 2. Check trace-verified behaviors against trivial stubs.
    trace_behavior_ids = [
        str(behavior.get("id") or "")
        for behavior in pack.get("behaviors") or []
        if isinstance(behavior, dict) and str(behavior.get("id") or "") and not is_test_adapter_behavior(behavior)
    ]
    for bid in trace_behavior_ids:
        if not by_behavior.get(bid):
            errors.append(f"{bid}: no public traces to kill trivial stubs")

    with tempfile.TemporaryDirectory(prefix="bp-disc-") as tmp:
        tmp_dir = Path(tmp)
        for proto, proto_traces in traces_by_proto.items():
            stubs = stubs_by_proto.get(proto)
            if not stubs:
                continue
            proto_cfg = dict(runner_config or {})
            proto_cfg["protocol"] = proto
            proto_by_behavior: dict[str, list] = {}
            for trace in proto_traces:
                proto_by_behavior.setdefault(trace.behavior, []).append(trace)

            for stub_name, code in stubs.items():
                stub_path = tmp_dir / f"{stub_name}.py"
                stub_path.write_text(code, encoding="utf-8", newline="\n")
                try:
                    actuals = run_traces(
                        stub_path,
                        proto_traces,
                        root,
                        boundary=boundary,
                        runner_config=proto_cfg,
                    )
                except RunnerError:
                    continue

                for bid in trace_behavior_ids:
                    beh_traces = proto_by_behavior.get(bid)
                    if not beh_traces:
                        continue
                    active_comps = beh_comps.get(bid, comparators)
                    killed = any(
                        _trace_kills_stub(trace.outbound, actuals[trace.id], active_comps)
                        for trace in beh_traces
                        if trace.id in actuals
                    )
                    if not killed:
                        errors.append(
                            f"{bid}: public trace(s) fail to kill trivial stub {stub_name!r}; "
                            "add a discriminating trace"
                        )
    return errors
