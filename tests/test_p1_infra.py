"""P1 tests: external dependency lifecycle (`services:`), scenario-specific config, and JUnit XML test adapter."""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import yaml

from bpack.check import evaluate_check
from bpack.cli import main as bp_main
from bpack.contracts import load_contract
from bpack.frozen import generate
from bpack.gate import run_gate
from bpack.runner import RunnerError
from bpack.services import ExternalServicesContext, resolve_scenario_config
from bpack.test_adapter import parse_junit_xml_reports, run_test_adapter


SIM_SCRIPT = """\
import http.server
import json
import os
import sys
from pathlib import Path

pid_file = os.environ.get("SIM_PID_FILE")
if pid_file:
    Path(pid_file).write_text(str(os.getpid()), encoding="utf-8")

mode = os.environ.get("SIM_MODE", "ok")
if mode == "crash":
    sys.stderr.write("simulator crash on startup\\n")
    sys.exit(2)


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
            return
        if mode == "fail":
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"sim_unavailable"}')
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"token":"signed-42"}')

    def log_message(self, *args):
        pass


port = int(os.environ["SIM_PORT"])
http.server.ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
"""

APP_SCRIPT = """\
import http.server
import json
import os
import sys
import urllib.error
import urllib.request

ROUTES = ["POST /sign"]
FLAG_ARG = "--feature.enabled="


def feature_enabled():
    for a in sys.argv[1:]:
        if a.startswith(FLAG_ARG):
            return a.split("=", 1)[1].lower() == "true"
    return os.environ.get("FEATURE_ENABLED", "true").lower() == "true"


class H(http.server.BaseHTTPRequestHandler):
    def _send(self, code, payload):
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/sign":
            self._send(404, {"error": "not_found"})
            return
        if not feature_enabled():
            self._send(403, {"error": "feature_disabled"})
            return
        sim_url = os.environ["SIGN_SIM_URL"]
        try:
            with urllib.request.urlopen(sim_url + "/token", timeout=3.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self._send(200, {"signed": data["token"]})
        except urllib.error.HTTPError as exc:
            self._send(502, {"error": f"upstream_{exc.code}"})

    def log_message(self, *args):
        pass


port = int(os.environ["PORT"])
http.server.ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
"""


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")


class TestServicesAndScenarios(unittest.TestCase):
    def test_scenario_resolution_precedence(self) -> None:
        runner_cfg = {
            "env": {"A": "base", "B": "base"},
            "scenarios": {
                "disabled": {
                    "env": {"B": "scenario", "C": "scenario"},
                    "args": ["--flag=false"],
                    "services": {"sim": False},
                }
            },
        }
        trace_env = {
            "clock": "fixed",
            "scenario": "disabled",
            "env": {"C": "trace"},
            "args": ["--extra=1"],
            "services": {"sim2": {"env": {"FAIL": "1"}}},
        }
        env, args, svcs = resolve_scenario_config(trace_env, runner_cfg)
        self.assertEqual(env, {"A": "base", "B": "scenario", "C": "trace"})
        self.assertEqual(args, ["--flag=false", "--extra=1"])
        self.assertEqual(svcs, {"sim": False, "sim2": {"env": {"FAIL": "1"}}})

    def test_external_services_startup_teardown_and_crash_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sim.py").write_text(SIM_SCRIPT, encoding="utf-8")
            pid_file = root / "sim.pid"

            services = [{
                "name": "sign-sim",
                "command": [sys.executable, "sim.py"],
                "port_env": "SIM_PORT",
                "url_env": "SIGN_SIM_URL",
                "health_path": "/health",
                "env": {"SIM_PID_FILE": str(pid_file)},
                "startup_timeout": 5,
            }]
            with ExternalServicesContext(services, root=root, base_env=dict(os.environ)) as env:
                self.assertIn("SIGN_SIM_URL", env)
                self.assertTrue(pid_file.is_file())
                pid = int(pid_file.read_text(encoding="utf-8"))
            # After context exit, simulator process must be stopped.
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

            # Premature crash during startup raises RunnerError and tears down prior services.
            pid_first = root / "first.pid"
            bad_services = [
                {
                    "name": "first-ok",
                    "command": [sys.executable, "sim.py"],
                    "port_env": "SIM_PORT",
                    "health_path": "/health",
                    "env": {"SIM_PID_FILE": str(pid_first)},
                    "startup_timeout": 5,
                },
                {
                    "name": "second-crash",
                    "command": [sys.executable, "sim.py"],
                    "port_env": "SIM_PORT",
                    "health_path": "/health",
                    "env": {"SIM_MODE": "crash"},
                    "startup_timeout": 5,
                },
            ]
            with self.assertRaises(RunnerError):
                with ExternalServicesContext(bad_services, root=root, base_env=dict(os.environ)):
                    pass
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pid_first.read_text(encoding="utf-8")), 0)

    def test_enabled_disabled_and_failure_scenarios_with_simulator_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sim.py").write_text(SIM_SCRIPT, encoding="utf-8")
            (root / "app.py").write_text(APP_SCRIPT, encoding="utf-8")

            boundary = {
                "system": "signer",
                "owner": "tony",
                "version": 1,
                "declared_at": "2026-01-01",
                "faces": {
                    "upstream": [{"protocol": "http", "operations": ["POST /sign"]}],
                    "user": [{"surface": "http", "observables": ["response"]}],
                    "downstream": [],
                },
                "outcomes": {"signed": "200", "disabled": "403", "upstream_failed": "502"},
                "state": {"files": {"mode": "read-only", "paths": "per trace"}},
                "env": {"clock": "fixed"},
                "comparators": [
                    {"path": "response.status", "mode": "exact"},
                    {"path": "response.body", "mode": "exact"},
                ],
                "unknowns": [],
            }
            pack = {
                "pack": "signer/http",
                "version": 1,
                "boundary": "signer@1",
                "owner": "tony",
                "updated_at": "2026-01-01",
                "behaviors": [
                    {
                        "id": "BEH-ENABLED", "title": "sign enabled", "requirements": ["FR-1"],
                        "given": "enabled", "when": "POST /sign", "then": "returns 200",
                        "examples": ["TR-EN"], "comparators": ["response.status", "response.body"], "since": 1,
                    },
                    {
                        "id": "BEH-DISABLED", "title": "sign disabled", "requirements": ["FR-2"],
                        "given": "disabled", "when": "POST /sign", "then": "returns 403",
                        "examples": ["TR-DIS"], "comparators": ["response.status", "response.body"], "since": 1,
                    },
                    {
                        "id": "BEH-FAIL", "title": "sim failure", "requirements": ["FR-3"],
                        "given": "sim returns 503", "when": "POST /sign", "then": "returns 502",
                        "examples": ["TR-FAIL"], "comparators": ["response.status", "response.body"], "since": 1,
                    },
                ],
            }
            corpus = root / "corpus.jsonl"
            corpus.write_text(
                "\n".join([
                    json.dumps({
                        "id": "TR-EN", "behavior": "BEH-ENABLED", "boundary": "signer@1", "outcome": "signed",
                        "inbound": {"method": "POST", "path": "/sign"},
                        "state": {"paths": []},
                        "env": {"clock": "fixed", "scenario": "enabled"},
                        "outbound": {"response": {"status": 200, "body": '{"signed": "signed-42"}'}},
                        "source": "hand",
                    }),
                    json.dumps({
                        "id": "TR-DIS", "behavior": "BEH-DISABLED", "boundary": "signer@1", "outcome": "disabled",
                        "inbound": {"method": "POST", "path": "/sign"},
                        "state": {"paths": []},
                        "env": {"clock": "fixed", "scenario": "disabled"},
                        "outbound": {"response": {"status": 403, "body": '{"error": "feature_disabled"}'}},
                        "source": "hand",
                    }),
                    json.dumps({
                        "id": "TR-FAIL", "behavior": "BEH-FAIL", "boundary": "signer@1", "outcome": "upstream_failed",
                        "inbound": {"method": "POST", "path": "/sign"},
                        "state": {"paths": []},
                        "env": {"clock": "fixed", "scenario": "failure"},
                        "outbound": {"response": {"status": 502, "body": '{"error": "upstream_503"}'}},
                        "source": "hand",
                    }),
                ]) + "\n",
                encoding="utf-8",
            )
            runner_cfg = {
                "protocol": "http",
                "services": [{
                    "name": "sign-sim",
                    "command": [sys.executable, "sim.py"],
                    "port_env": "SIM_PORT",
                    "url_env": "SIGN_SIM_URL",
                    "health_path": "/health",
                    "startup_timeout": 5,
                }],
                "scenarios": {
                    "enabled": {"env": {"FEATURE_ENABLED": "true"}},
                    "disabled": {"args": ["--feature.enabled=false"], "services": {"sign-sim": False}},
                    "failure": {"env": {"FEATURE_ENABLED": "true"}, "services": {"sign-sim": {"env": {"SIM_MODE": "fail"}}}},
                },
            }

            outcome = evaluate_check(
                boundary, pack, corpus, source=root / "app.py", root=root, runner_config=runner_cfg,
            )
            self.assertEqual(outcome.report.exit_code, 0, outcome.report.to_markdown())


class TestIntegrationTestAdapter(unittest.TestCase):
    def test_junit_xml_adapter_with_services_and_gate_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sim.py").write_text(SIM_SCRIPT, encoding="utf-8")
            (root / "app.py").write_text(
                "import sys\nif len(sys.argv) > 1 and sys.argv[1] == 'ping': print('pong')\n",
                encoding="utf-8",
            )
            # Fake Maven/JUnit runner that talks to the managed simulator and emits surefire XML!
            (root / "run_it.py").write_text(
                "import os, sys, urllib.request\n"
                "from pathlib import Path\n"
                "mode = os.environ.get('IT_MODE', 'pass')\n"
                "url = os.environ['SIGN_SIM_URL']\n"
                "body = urllib.request.urlopen(url + '/token', timeout=3).read().decode()\n"
                "assert 'signed-42' in body\n"
                "rep = Path('target/surefire-reports')\n"
                "rep.mkdir(parents=True, exist_ok=True)\n"
                "if mode == 'empty':\n"
                "    (rep / 'TEST-OrderFlowIT.xml').write_text('<testsuite tests=\"0\"/>', encoding='utf-8')\n"
                "    sys.exit(0)\n"
                "fail_tag = '<failure message=\"boom\"/>' if mode == 'fail' else ''\n"
                "xml = f'<testsuite tests=\"1\"><testcase classname=\"com.example.OrderFlowIT\" name=\"shouldSign\">{fail_tag}</testcase></testsuite>'\n"
                "(rep / 'TEST-OrderFlowIT.xml').write_text(xml, encoding='utf-8')\n"
                "sys.exit(1 if mode == 'fail' else 0)\n",
                encoding="utf-8",
            )
            (root / "specs/systems").mkdir(parents=True)
            fdir = root / "specs/001-order"
            fdir.mkdir(parents=True)
            boundary = {
                "system": "order",
                "owner": "tony",
                "version": 1,
                "declared_at": "2026-01-01",
                "faces": {
                    "upstream": [{"protocol": "cli", "operations": ["ping"]}],
                    "user": [{"surface": "cli", "observables": ["exit_code", "stdout"]}],
                    "downstream": [],
                },
                "outcomes": {"ok": "0"},
                "state": {"files": {"mode": "read-only", "paths": "per trace"}},
                "env": {"clock": "fixed"},
                "comparators": [
                    {"path": "exit_code", "mode": "exact"},
                    {"path": "stdout", "mode": "exact"},
                ],
                "unknowns": [],
            }
            pack = {
                "pack": "order/cli", "version": 1, "boundary": "order@1",
                "owner": "tony", "updated_at": "2026-01-01",
                "behaviors": [{
                    "id": "BEH-1", "title": "ping", "requirements": ["FR-1"],
                    "given": "g", "when": "ping", "then": "pong",
                    "examples": ["TR-1"], "comparators": ["exit_code", "stdout"], "since": 1,
                }],
            }
            (root / "specs/systems/order.boundary.yaml").write_text(yaml.safe_dump(boundary), encoding="utf-8")
            (fdir / "behaviors.yaml").write_text(yaml.safe_dump(pack), encoding="utf-8")
            (fdir / "corpus.jsonl").write_text(
                json.dumps({
                    "id": "TR-1", "behavior": "BEH-1", "boundary": "order@1", "outcome": "ok",
                    "inbound": {"argv": ["ping"]}, "state": {"paths": []}, "env": {"clock": "fixed"},
                    "outbound": {"exit_code": 0, "stdout": "pong\n", "stderr": ""}, "source": "hand",
                }) + "\n",
                encoding="utf-8",
            )
            runner_doc = {
                "source": "app.py",
                "root": ".",
                "commands": ["ping"],
                "adapter": "junit-xml",
                "test_command": [sys.executable, "run_it.py"],
                "report_path": "target/surefire-reports",
                "test_behaviors": {"OrderFlowIT": "BEH-1"},
                "services": [{
                    "name": "sign-sim",
                    "command": [sys.executable, "sim.py"],
                    "port_env": "SIM_PORT",
                    "url_env": "SIGN_SIM_URL",
                    "health_path": "/health",
                    "startup_timeout": 5,
                }],
            }
            (fdir / "runner.yaml").write_text(yaml.safe_dump(runner_doc), encoding="utf-8")
            generate(boundary, pack, fdir / "corpus.jsonl", root / "tests/frozen/order.cli@1", root=root)

            contract = load_contract(root, fdir)
            assert contract is not None and not contract.errors

            # Pass case via direct adapter and CLI
            rep = run_test_adapter(contract, root)
            self.assertTrue(rep.ok, rep.detail)
            self.assertEqual(rep.passed, 1)
            self.assertEqual(rep.cases[0].behaviors, ("BEH-1",))

            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = bp_main(["test-adapter", "--root", str(root), "--feature", "001-order", "--format", "json"])
            self.assertEqual(code, 0, err.getvalue())
            self.assertTrue(json.loads(out.getvalue())["ok"])

            # Empty JUnit XML fails closed
            runner_doc["env"] = {"IT_MODE": "empty"}
            (fdir / "runner.yaml").write_text(yaml.safe_dump(runner_doc), encoding="utf-8")
            empty_rep = run_test_adapter(load_contract(root, fdir), root)
            self.assertFalse(empty_rep.ok)
            self.assertIn("no JUnit XML test cases", empty_rep.detail)

            # Failing JUnit XML fails closed
            runner_doc["env"] = {"IT_MODE": "fail"}
            (fdir / "runner.yaml").write_text(yaml.safe_dump(runner_doc), encoding="utf-8")
            fail_rep = run_test_adapter(load_contract(root, fdir), root)
            self.assertFalse(fail_rep.ok)
            self.assertEqual(fail_rep.failed, 1)

            # Passing gate includes `test-adapter:001-order` check
            runner_doc["env"] = {"IT_MODE": "pass"}
            (fdir / "runner.yaml").write_text(yaml.safe_dump(runner_doc), encoding="utf-8")
            _git(root, "init")
            _git(root, "config", "user.email", "t@example.com")
            _git(root, "config", "user.name", "T")
            _git(root, "add", "-A")
            _git(root, "commit", "-m", "init")
            gate_rep = run_gate(root, features=("001-order",))
            self.assertTrue(gate_rep.ok, [(c.name, c.detail, c.errors) for c in gate_rep.checks if not c.ok])
            self.assertIn("test-adapter:001-order", [c.name for c in gate_rep.checks])

    def test_contract_validation_rejects_bad_services_and_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "specs/systems").mkdir(parents=True)
            fdir = root / "specs/001-bad"
            fdir.mkdir(parents=True)
            (root / "specs/systems/s.boundary.yaml").write_text(
                yaml.safe_dump({
                    "system": "s", "owner": "t", "version": 1, "declared_at": "2026-01-01",
                    "faces": {
                        "upstream": [{"protocol": "cli", "operations": ["run"]}],
                        "user": [{"surface": "cli", "observables": ["exit_code"]}],
                        "downstream": [],
                    },
                    "outcomes": {"ok": "0"},
                    "state": {"files": {"mode": "read-only", "paths": "per trace"}},
                    "env": {"clock": "fixed"},
                    "comparators": [{"path": "exit_code", "mode": "exact"}],
                    "unknowns": [],
                }),
                encoding="utf-8",
            )
            (fdir / "behaviors.yaml").write_text(
                yaml.safe_dump({
                    "pack": "s/cli", "version": 1, "boundary": "s@1", "owner": "t", "updated_at": "2026-01-01",
                    "behaviors": [{
                        "id": "B1", "title": "t", "given": "g", "when": "w", "then": "t",
                        "examples": ["T1"], "comparators": ["exit_code"], "since": 1,
                    }],
                }),
                encoding="utf-8",
            )
            (fdir / "corpus.jsonl").write_text("{}\n", encoding="utf-8")
            (fdir / "runner.yaml").write_text(
                yaml.safe_dump({
                    "source": "app.py",
                    "services": [
                        {"name": "dup", "command": ["echo", "1"], "cwd": "../outside"},
                        {"name": "dup", "command": []},
                    ],
                    "adapter": "unknown-adapter",
                    "test_timeout": -1,
                }),
                encoding="utf-8",
            )
            contract = load_contract(root, fdir)
            assert contract is not None
            joined = "\n".join(contract.errors)
            self.assertIn("duplicate service name", joined)
            self.assertIn("stay inside workspace", joined)
            self.assertIn("command", joined)
            self.assertIn("adapter", joined)
            self.assertIn("test_timeout", joined)


if __name__ == "__main__":
    unittest.main()
