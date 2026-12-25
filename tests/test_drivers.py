"""Unit tests for factory.drivers (env filtering, headless, script, fail-closed bwrap)."""

from __future__ import annotations

import sys
import unittest

from factory.drivers.base import AgentTask, SandboxError, ToolPolicy, filter_env, wrap_with_bwrap
from factory.drivers.copilot_headless import CopilotHeadlessDriver
from factory.drivers.grok_headless import GrokHeadlessDriver
from factory.drivers.mock import ScriptDriver
from tests.helpers import TempWorkspace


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
            wrap_with_bwrap(["echo", "hi"], self.wd, bwrap_binary="")

    def test_copilot_grok_and_script_drivers(self) -> None:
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

        gk = GrokHeadlessDriver(executable=sys.executable, model="grok-x")
        gk_cmd = gk.build_command(AgentTask(role="coding", workdir=self.wd, prompt="hi", timeout_s=30))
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


if __name__ == "__main__":
    unittest.main()
