"""Unit tests for factory.drivers (env filtering, headless, ACP, script, bwrap)."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

from factory.drivers.base import AgentTask, SandboxError, ToolPolicy, filter_env, wrap_with_bwrap
from factory.drivers.copilot_acp import CopilotAcpDriver
from factory.drivers.copilot_headless import CopilotHeadlessDriver
from factory.drivers.grok_headless import GrokHeadlessDriver
from factory.drivers.mock import ScriptDriver
from tests.helpers import TempWorkspace

FAKE_ACP_SERVER = r'''
import json, sys

for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}}), flush=True)
    elif method == "session/new":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s1"}}), flush=True)
    elif method == "session/prompt":
        # First ask permission for a protected path (should be denied).
        print(json.dumps({
            "jsonrpc": "2.0", "id": 99, "method": "session/request_permission",
            "params": {
                "path": "specs/001-demo/behaviors.yaml",
                "options": [
                    {"optionId": "allow-1", "kind": "allow_once"},
                    {"optionId": "reject-1", "kind": "reject_once"},
                ]
            }
        }), flush=True)
        resp = json.loads(sys.stdin.readline())
        assert resp["result"]["outcome"]["optionId"] == "reject-1", resp
        print(json.dumps({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {"update": {"content": {"type": "text", "text": "hello acp"}}}
        }), flush=True)
        print(json.dumps({
            "jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn", "usage": {"tokens": 42}}
        }), flush=True)
'''


class DriverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()
        self.wd = self.tw.tmp / "wd"
        self.wd.mkdir()

    def tearDown(self) -> None:
        self.tw.cleanup()

    def test_filter_env_and_bwrap_wrapper(self) -> None:
        env = filter_env(
            {"EXTRA": "1"},
            allowlist=("PATH",),
            base_env={"PATH": "/usr/bin", "SECRET_LEAK": "nope"},
        )
        self.assertEqual(env, {"PATH": "/usr/bin", "EXTRA": "1"})
        (self.wd / "specs").mkdir()
        secret_runs = self.tw.tmp / "secret-runs"
        secret_runs.mkdir()
        wrapped = wrap_with_bwrap(
            ["echo", "hi"],
            self.wd,
            ("specs",),
            masked_paths=(str(secret_runs),),
            bwrap_binary="/usr/bin/bwrap",
        )
        self.assertEqual(wrapped[0], "/usr/bin/bwrap")
        self.assertIn("--ro-bind", wrapped)
        self.assertIn(str((self.wd / "specs").resolve()), wrapped)
        self.assertIn("--tmpfs", wrapped)
        self.assertIn(str(secret_runs.resolve()), wrapped)

        # Fail-closed when bwrap binary is missing.
        with self.assertRaises(SandboxError):
            wrap_with_bwrap(
                ["echo", "hi"],
                self.wd,
                bwrap_binary="",
            )

    def test_copilot_and_grok_headless_drivers(self) -> None:
        cp_script = self.tw.tmp / "fake_copilot.py"
        cp_script.write_text("import sys; print('copilot-ok', len(sys.argv))\n", encoding="utf-8")
        cp = CopilotHeadlessDriver(executable=sys.executable, extra_args=(str(cp_script),))
        cmd = cp.build_command(
            AgentTask(
                role="coding",
                workdir=self.wd,
                prompt="hi",
                timeout_s=30,
                tool_policy=ToolPolicy(available_tools=("read", "edit"), excluded_tools=("git",)),
            )
        )
        self.assertIn("--available-tools", cmd)
        self.assertIn("--excluded-tools", cmd)

        grok_script = self.tw.tmp / "fake_grok.py"
        grok_script.write_text(
            "import json; print(json.dumps({'summary': 'grok-ok', 'usage': {'tokens': 10}}))\n",
            encoding="utf-8",
        )
        gk = GrokHeadlessDriver(executable=sys.executable, model="grok-x")
        gk_cmd = gk.build_command(AgentTask(role="probe", workdir=self.wd, prompt="hi", timeout_s=30))
        self.assertIn("--directory", gk_cmd)
        self.assertIn("--output-format", gk_cmd)
        self.assertIn("grok-x", gk_cmd)

        # Invoke ScriptDriver cleanly.
        scr = self.tw.tmp / "scr.py"
        scr.write_text(
            "import os\nfrom pathlib import Path\n"
            "print(os.environ['FACTORY_ROLE'], Path(os.environ['FACTORY_PROMPT_FILE']).read_text())\n",
            encoding="utf-8",
        )
        sd = ScriptDriver([sys.executable, str(scr)])
        res = sd.run(
            AgentTask(
                role="contract",
                workdir=self.wd,
                prompt="my-prompt",
                timeout_s=30,
                transcript_path=self.tw.tmp / "t.log",
            )
        )
        self.assertEqual(res.exit_code, 0)
        self.assertIn("contract my-prompt", res.summary)

    def test_copilot_acp_driver_round_trip_and_permission_denial(self) -> None:
        server = self.tw.tmp / "acp_server.py"
        server.write_text(FAKE_ACP_SERVER, encoding="utf-8")
        driver = CopilotAcpDriver(executable=sys.executable, extra_args=(str(server),))
        driver.build_command = lambda: [sys.executable, str(server)]  # type: ignore[method-assign]
        res = driver.run(
            AgentTask(
                role="coding",
                workdir=self.wd,
                prompt="implement it",
                timeout_s=30,
                tool_policy=ToolPolicy(read_only_paths=("specs",)),
                transcript_path=self.tw.tmp / "acp.log",
            )
        )
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.summary, "hello acp")
        self.assertEqual(res.usage, {"tokens": 42})
        transcript = (self.tw.tmp / "acp.log").read_text(encoding="utf-8")
        self.assertIn("denied=True", transcript)


if __name__ == "__main__":
    unittest.main()
