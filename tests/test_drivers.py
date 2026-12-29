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

    def test_copilot_custom_wrapper_and_debug_output(self) -> None:
        # 1. Wrapper prefix mode
        wrapper = self.tw.tmp / "wrap.py"
        wrapper.write_text(
            "import sys\nprint('wrap-args:', ' '.join(sys.argv[1:]))\n",
            encoding="utf-8",
        )
        messages: list[str] = []
        cp_prefix = CopilotHeadlessDriver(
            options={"command": [sys.executable, str(wrapper)], "model": "gpt-test", "debug": True}
        )
        t_path = self.tw.tmp / "copilot-prefix.log"
        res = cp_prefix.run(
            AgentTask(
                role="contract",
                workdir=self.wd,
                prompt="secret-prompt-text",
                timeout_s=30,
                transcript_path=t_path,
                on_progress=messages.append,
            )
        )
        self.assertEqual(res.exit_code, 0)
        self.assertIn("-p secret-prompt-text --model gpt-test", res.summary)
        joined = "\n".join(messages)
        cmd_line = next(m for m in messages if m.startswith("[copilot-headless] command:"))
        self.assertIn("<prompt:18 chars>", cmd_line)
        self.assertNotIn("secret-prompt-text", cmd_line)
        self.assertIn("[copilot-headless] prompt (18 chars):\nsecret-prompt-text", joined)
        self.assertIn("env_keys:", joined)
        self.assertIn("[copilot-headless] stdout (tail):", joined)
        transcript = t_path.read_text(encoding="utf-8")
        self.assertIn("# command:", transcript)
        self.assertIn("# sandbox: none", transcript)
        self.assertIn("# env_keys:", transcript)
        self.assertIn("# prompt_chars: 18", transcript)

        # 2. Template mode with {prompt_file} and {workdir}
        tpl_wrapper = self.tw.tmp / "tpl_wrap.py"
        tpl_wrapper.write_text(
            "import sys\nfrom pathlib import Path\n"
            "print(Path(sys.argv[1]).read_text(encoding='utf-8'), sys.argv[2])\n",
            encoding="utf-8",
        )
        cp_tpl = CopilotHeadlessDriver(
            options={"command": [sys.executable, str(tpl_wrapper), "{prompt_file}", "{workdir}"]}
        )
        res_tpl = cp_tpl.run(
            AgentTask(
                role="coding",
                workdir=self.wd,
                prompt="hello-file-prompt",
                timeout_s=30,
                transcript_path=self.tw.tmp / "copilot-tpl.log",
            )
        )
        self.assertEqual(res_tpl.exit_code, 0)
        self.assertIn("hello-file-prompt", res_tpl.summary)
        self.assertIn(str(self.wd), res_tpl.summary)

        # 3. Stdin prompt mode
        stdin_wrapper = self.tw.tmp / "stdin_wrap.py"
        stdin_wrapper.write_text("import sys\nprint('stdin:' + sys.stdin.read())\n", encoding="utf-8")
        cp_stdin = CopilotHeadlessDriver(
            options={"command": [sys.executable, str(stdin_wrapper)], "prompt_mode": "stdin"}
        )
        res_stdin = cp_stdin.run(
            AgentTask(
                role="coding",
                workdir=self.wd,
                prompt="via-stdin",
                timeout_s=30,
                transcript_path=self.tw.tmp / "copilot-stdin.log",
            )
        )
        self.assertEqual(res_stdin.exit_code, 0)
        self.assertIn("stdin:via-stdin", res_stdin.summary)


if __name__ == "__main__":
    unittest.main()
