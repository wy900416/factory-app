"""Subprocess CLI E2E test for `python3 -m factory`."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

from tests.helpers import TempWorkspace, create_fake_bp, init_git_repo

REPO_ROOT = Path(__file__).resolve().parent.parent


class CliE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()
        self.bp_dir, self.bp_commit = create_fake_bp(self.tw.tmp / "bp")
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

    def test_version_init_run_status_approve_resume_report(self) -> None:
        ver = self._run_cli("--version")
        self.assertEqual(ver.returncode, 0)
        self.assertIn("factory 0.1.0", ver.stdout)

        init_proc = self._run_cli(
            "init",
            "--repo",
            str(self.repo),
            "--owner",
            "tony",
            "--bp-home",
            str(self.bp_dir),
            "--bp-commit",
            self.bp_commit[:7],
            "--deliver",
            "branch",
            "--json",
        )
        self.assertEqual(init_proc.returncode, 0, init_proc.stderr)

        # Configure script driver inside factory.yaml so CLI exercises real driver dispatch.
        driver_script = self.tw.tmp / "agent.py"
        driver_script.write_text(
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "import yaml\n"
            "role = os.environ['FACTORY_ROLE']\n"
            "wd = Path(os.environ['FACTORY_WORKDIR'])\n"
            "if role == 'contract':\n"
            "    fid = next(p.name for p in (wd / 'specs').iterdir() if p.is_dir() and p.name.startswith('001-'))\n"
            "    (wd / 'specs' / 'systems').mkdir(parents=True, exist_ok=True)\n"
            "    (wd / 'specs' / 'systems' / 's.boundary.yaml').write_text(yaml.safe_dump({'system': 's', 'version': 1, 'owner': 'tony', 'comparators': [{'path': 'exit_code', 'kind': 'exact'}, {'path': 'stdout', 'kind': 'exact'}, {'path': 'stderr', 'kind': 'exact'}], 'unknowns': []}), encoding='utf-8')\n"
            "    fdir = wd / 'specs' / fid\n"
            "    (fdir / 'behaviors.yaml').write_text(yaml.safe_dump({'pack': 's/cli', 'version': 1, 'boundary': 's@1', 'owner': 'tony', 'updated_at': '2026-12-23', 'behaviors': [{'id': 'BEH-1', 'title': 'echo', 'requirements': ['FR-001'], 'examples': ['TR-0001', 'TR-0002'], 'since': 's/cli@1'}]}), encoding='utf-8')\n"
            "    (fdir / 'corpus.jsonl').write_text(json.dumps({'id': 'TR-0001', 'behavior': 'BEH-1', 'boundary': 's@1', 'outcome': 'ok', 'inbound': {'argv': ['hi']}, 'state': {'paths': []}, 'env': {'clock': '2026-01-01T00:00:00Z'}, 'outbound': {'exit_code': 0, 'stdout': 'echo:hi\\n', 'stderr': ''}, 'source': 'hand'}) + '\\n' + json.dumps({'id': 'TR-0002', 'behavior': 'BEH-1', 'boundary': 's@1', 'outcome': 'ok', 'inbound': {'argv': ['secret']}, 'state': {'paths': []}, 'env': {'clock': '2026-01-01T00:00:00Z'}, 'outbound': {'exit_code': 0, 'stdout': 'echo:secret\\n', 'stderr': ''}, 'source': 'hand', 'holdout': True}) + '\\n', encoding='utf-8')\n"
            "    (fdir / 'runner.yaml').write_text(yaml.safe_dump({'source': 'src/app.py', 'root': '.'}), encoding='utf-8')\n"
            "    (wd / 'changes').mkdir(exist_ok=True)\n"
            "    (wd / 'changes' / 'CHG-1.yaml').write_text(yaml.safe_dump({'change': 'CHG-1', 'pack': 's/cli@1', 'boundary': 's@1', 'behaviors': ['BEH-1'], 'owner': 'tony', 'status': 'proposed'}), encoding='utf-8')\n"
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
            "probe": [],
            "options": {"script": {"command": [sys.executable, str(driver_script)]}},
        }
        cfg["policy"]["probe"] = "never"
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
        self.assertEqual(done["status"], "delivered")

        rep_proc = self._run_cli("report", "--repo", str(self.repo), "--last", "5", "--json")
        self.assertEqual(rep_proc.returncode, 0, rep_proc.stderr)
        rep = json.loads(rep_proc.stdout)
        self.assertEqual(rep["total_runs"], 1)
        self.assertEqual(rep["by_status"]["delivered"], 1)


if __name__ == "__main__":
    unittest.main()
