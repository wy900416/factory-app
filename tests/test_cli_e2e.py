"""Subprocess CLI E2E test for `python3 -m factory` using bundled real bpack."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

from tests.helpers import TempWorkspace, init_git_repo

REPO_ROOT = Path(__file__).resolve().parent.parent


class CliE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()
        self.repo = init_git_repo(self.tw.tmp / "app")

    def tearDown(self) -> None:
        self.tw.cleanup()

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "factory", *args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    def test_version_init_run_status_approve_resume_cleanup(self) -> None:
        ver = self._run_cli("--version")
        self.assertEqual(ver.returncode, 0)
        self.assertIn("factory 0.2.0", ver.stdout)

        # Init WITHOUT --bp-home (auto-discovers bundled bpack in isolated subprocess).
        init_proc = self._run_cli(
            "init",
            "--repo",
            str(self.repo),
            "--owner",
            "tony",
            "--deliver",
            "branch",
            "--json",
        )
        self.assertEqual(init_proc.returncode, 0, init_proc.stderr)

        driver_script = self.tw.tmp / "agent.py"
        driver_script.write_text(
            "import json, os\n"
            "from pathlib import Path\n"
            "import yaml\n"
            "role = os.environ['FACTORY_ROLE']\n"
            "wd = Path(os.environ['FACTORY_WORKDIR'])\n"
            "if role == 'contract':\n"
            "    fid = next(p.name for p in (wd / 'specs').iterdir() if p.is_dir() and p.name.startswith('001-'))\n"
            "    (wd / 'specs' / 'systems').mkdir(parents=True, exist_ok=True)\n"
            "    boundary = {\n"
            "        'system': 's', 'version': 1, 'owner': 'tony', 'declared_at': '2026-12-23',\n"
            "        'faces': {\n"
            "            'upstream': [{'protocol': 'cli', 'operations': ['run'], 'auth': 'none'}],\n"
            "            'user': [{'surface': 'terminal', 'observables': ['stdout', 'stderr', 'exit_code']}],\n"
            "            'downstream': [],\n"
            "        },\n"
            "        'outcomes': {'ok': 'exit 0'},\n"
            "        'state': {'files': {'mode': 'read-only', 'paths': 'per trace', 'reset': 'none'}},\n"
            "        'env': {'clock': {'mode': 'real'}, 'network': 'none'},\n"
            "        'comparators': [{'path': 'exit_code', 'mode': 'exact'}, {'path': 'stdout', 'mode': 'exact'}, {'path': 'stderr', 'mode': 'exact'}],\n"
            "        'exclude': [], 'unknowns': [],\n"
            "    }\n"
            "    (wd / 'specs' / 'systems' / 's.boundary.yaml').write_text(yaml.safe_dump(boundary, sort_keys=False), encoding='utf-8')\n"
            "    fdir = wd / 'specs' / fid\n"
            "    (fdir / 'spec.md').write_text('---\\nfeature: ' + fid + '\\n---\\n# Echo\\n\\n## Open questions\\n- [x] None.\\n', encoding='utf-8')\n"
            "    pack = {\n"
            "        'pack': 's/cli', 'version': 1, 'boundary': 's@1', 'owner': 'tony', 'updated_at': '2026-12-23',\n"
            "        'behaviors': [{'id': 'BEH-1', 'title': 'echo', 'requirements': ['FR-001'], 'examples': ['TR-0001'],\n"
            "                       'given': 'arg', 'when': 'run', 'then': 'echo', 'comparators': ['exit_code', 'stdout', 'stderr'],\n"
            "                       'invariants': [], 'since': 's/cli@1'}],\n"
            "    }\n"
            "    (fdir / 'behaviors.yaml').write_text(yaml.safe_dump(pack, sort_keys=False), encoding='utf-8')\n"
            "    (fdir / 'corpus.jsonl').write_text(json.dumps({'id': 'TR-0001', 'behavior': 'BEH-1', 'boundary': 's@1', 'outcome': 'ok', 'inbound': {'argv': ['hi']}, 'state': {'paths': []}, 'env': {'clock': '2026-01-01T00:00:00Z'}, 'outbound': {'exit_code': 0, 'stdout': 'echo:hi\\n', 'stderr': ''}, 'source': 'hand'}) + '\\n', encoding='utf-8')\n"
            "    (fdir / 'runner.yaml').write_text(yaml.safe_dump({'source': 'src/app.py', 'root': '.', 'commands': ['run']}, sort_keys=False), encoding='utf-8')\n"
            "    (wd / 'changes').mkdir(exist_ok=True)\n"
            "    (wd / 'changes' / 'CHG-1.yaml').write_text(yaml.safe_dump({'change': 'CHG-1', 'pack': 's/cli@1', 'boundary': 's@1', 'behaviors': ['BEH-1'], 'reason': 'init', 'owner': 'tony', 'status': 'proposed', 'declared_at': '2026-12-23'}, sort_keys=False), encoding='utf-8')\n"
            "else:\n"
            "    (wd / 'src' / 'app.py').write_text(\"import sys\\nprint('echo:' + sys.argv[1])\\n\", encoding='utf-8')\n"
            "print('done')\n",
            encoding="utf-8",
        )
        cfg_path = self.repo / "factory.yaml"
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        cfg["drivers"] = {
            "contract": "script",
            "coding": "script",
            "options": {"script": {"command": [sys.executable, str(driver_script)]}},
        }
        cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

        req = self.tw.tmp / "request.md"
        req.write_text("# Echo CLI\n\nReturn echo.\n", encoding="utf-8")

        run_proc = self._run_cli("run", str(req), "--repo", str(self.repo), "--json")
        self.assertEqual(run_proc.returncode, 0, run_proc.stderr)
        run_data = json.loads(run_proc.stdout)
        self.assertEqual(run_data["status"], "waiting_human")
        rid = run_data["run_id"]

        st_proc = self._run_cli("status", "--repo", str(self.repo), "--json")
        self.assertEqual(st_proc.returncode, 0)
        self.assertEqual(len(json.loads(st_proc.stdout)["runs"]), 1)

        app_proc = self._run_cli("approve", rid, "--repo", str(self.repo), "--accept-chg", "--json")
        self.assertEqual(app_proc.returncode, 0, app_proc.stderr)
        self.assertTrue(json.loads(app_proc.stdout)["approved"])

        res_proc = self._run_cli("resume", rid, "--repo", str(self.repo), "--json")
        self.assertEqual(res_proc.returncode, 0, res_proc.stderr)
        done = json.loads(res_proc.stdout)
        self.assertEqual(done["status"], "delivered", done)

        cl_proc = self._run_cli("cleanup", "--repo", str(self.repo), "--json")
        self.assertEqual(cl_proc.returncode, 0, cl_proc.stderr)


if __name__ == "__main__":
    unittest.main()
