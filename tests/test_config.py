"""Unit tests for factory.config."""

from __future__ import annotations

import unittest
from pathlib import Path

from factory.config import (
    ConfigError,
    DEFAULT_PROTECTED_PATHS,
    init_config_file,
    load_config,
)
from tests.helpers import TempWorkspace


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()

    def tearDown(self) -> None:
        self.tw.cleanup()

    def test_init_and_load_round_trip(self) -> None:
        repo = self.tw.tmp / "repo"
        repo.mkdir()
        (repo / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
        path = init_config_file(repo, owner="tony", bp_home="/opt/bp", bp_commit="abc1234", deliver="branch")
        self.assertTrue(path.is_file())
        cfg = load_config(repo)
        self.assertEqual(cfg.owner, "tony")
        self.assertEqual(cfg.bp_home, Path("/opt/bp").resolve())
        self.assertEqual(cfg.bp_commit, "abc1234")
        self.assertEqual(cfg.deliver, "branch")
        self.assertIn(".factory/runs/", (repo / ".gitignore").read_text(encoding="utf-8"))
        # Calling init again without force must fail.
        with self.assertRaises(ConfigError):
            init_config_file(repo, owner="tony", bp_home="/opt/bp")

    def test_protected_extra_unions_with_defaults_and_rejects_escape(self) -> None:
        repo = self.tw.tmp / "repo"
        repo.mkdir()
        (repo / "factory.yaml").write_text(
            "owner: tony\n"
            "bp_home: /opt/bp\n"
            "policy:\n"
            "  protected_extra:\n"
            "    - config/prod.yaml\n"
            "    - tests/frozen\n",
            encoding="utf-8",
        )
        cfg = load_config(repo)
        for p in DEFAULT_PROTECTED_PATHS:
            self.assertIn(p, cfg.protected_paths)
        self.assertIn("config/prod.yaml", cfg.protected_paths)
        self.assertEqual(cfg.protected_paths.count("tests/frozen"), 1)

        (repo / "factory.yaml").write_text(
            "owner: tony\n"
            "bp_home: /opt/bp\n"
            "policy:\n"
            "  protected_extra: ['../escape']\n",
            encoding="utf-8",
        )
        with self.assertRaises(ConfigError):
            load_config(repo)

        (repo / "factory.yaml").write_text(
            "owner: tony\n"
            "bp_home: /opt/bp\n"
            "policy:\n"
            "  protected_extra: ['/etc/passwd']\n",
            encoding="utf-8",
        )
        with self.assertRaises(ConfigError):
            load_config(repo)

    def test_invalid_enums_and_budgets(self) -> None:
        repo = self.tw.tmp / "repo"
        repo.mkdir()
        (repo / "factory.yaml").write_text(
            "owner: tony\nbp_home: /opt/bp\ndeliver: ftp\n", encoding="utf-8"
        )
        with self.assertRaises(ConfigError):
            load_config(repo)

        (repo / "factory.yaml").write_text(
            "owner: tony\nbp_home: /opt/bp\nbudgets:\n  coding_attempts: 0\n",
            encoding="utf-8",
        )
        with self.assertRaises(ConfigError):
            load_config(repo)

        (repo / "factory.yaml").write_text(
            "owner: tony\nbp_home: /opt/bp\npolicy:\n  probe: maybe\n",
            encoding="utf-8",
        )
        with self.assertRaises(ConfigError):
            load_config(repo)


if __name__ == "__main__":
    unittest.main()
