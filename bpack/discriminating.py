"""Deterministic anti-triviality check (discriminating trace verification)."""

from __future__ import annotations

import tempfile
from pathlib import Path

from bpack.compare import ComparatorError, compare, resolve, validate_comparator
from bpack.corpus import load_corpus
from bpack.http_runner import is_http_boundary
from bpack.kafka_runner import is_kafka_boundary
from bpack.runner import RunnerError, run_traces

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
) -> list[str]:
    """Return errors for any behavior whose public traces fail to kill a trivial stub."""
    traces = load_corpus(corpus_path, boundary=boundary, pack=pack, check_paths=True, root=root)
    by_behavior: dict[str, list] = {}
    for trace in traces:
        by_behavior.setdefault(trace.behavior, []).append(trace)

    if is_kafka_boundary(boundary, runner_config):
        stubs = _KAFKA_STUBS
    elif is_http_boundary(boundary, runner_config):
        stubs = _HTTP_STUBS
    else:
        stubs = _CLI_STUBS
    comparators = list(boundary.get("comparators") or [])
    errors: list[str] = []

    with tempfile.TemporaryDirectory(prefix="bp-disc-") as tmp:
        tmp_dir = Path(tmp)
        for stub_name, code in stubs.items():
            stub_path = tmp_dir / f"{stub_name}.py"
            stub_path.write_text(code, encoding="utf-8", newline="\n")
            try:
                actuals = run_traces(
                    stub_path,
                    traces,
                    root,
                    boundary=boundary,
                    runner_config=runner_config,
                )
            except RunnerError:
                continue

            for behavior in pack.get("behaviors") or []:
                bid = str(behavior.get("id") or "")
                if not bid:
                    continue
                beh_traces = by_behavior.get(bid, [])
                if not beh_traces:
                    errors.append(f"{bid}: no public traces to kill trivial stub {stub_name!r}")
                    continue
                killed = any(
                    _trace_kills_stub(trace.outbound, actuals[trace.id], comparators)
                    for trace in beh_traces
                    if trace.id in actuals
                )
                if not killed:
                    errors.append(
                        f"{bid}: public trace(s) fail to kill trivial stub {stub_name!r}; "
                        "add a discriminating trace"
                    )
    return errors
