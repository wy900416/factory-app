"""Configuration loading, validation, and initialization for factory-app."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (
    "specs",
    "tests/frozen",
    "changes",
    "ledger",
    "corpus",
    ".github",
    "AGENTS.md",
    ".factory",
    "factory.yaml",
)

DEFAULT_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE",
    "TMPDIR", "TMP", "TEMP", "TERM", "SHELL",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN",
    "XAI_API_KEY", "GROK_API_KEY",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
)

DELIVER_MODES = ("pr", "branch", "local-commit")


class ConfigError(ValueError):
    """Raised when factory.yaml is missing, malformed, or invalid."""


def _validate_rel_path(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{field_name}: path must be a non-empty string")
    cleaned = value.strip().replace("\\", "/")
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":" and cleaned[0].isalpha()):
        raise ConfigError(f"{field_name}: path must be relative, got {value!r}")
    posix = PurePosixPath(cleaned)
    if ".." in posix.parts:
        raise ConfigError(f"{field_name}: path must not contain '..': {value!r}")
    normalized = posix.as_posix().rstrip("/")
    if not normalized or normalized == ".":
        raise ConfigError(f"{field_name}: invalid path {value!r}")
    return normalized


def _positive_int(data: dict[str, Any], key: str, default: int, *, minimum: int = 1) -> int:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConfigError(f"budgets.{key}: expected integer >= {minimum}, got {value!r}")
    return value


@dataclass(frozen=True)
class DriversConfig:
    contract: str = "copilot-headless"
    coding: str = "copilot-headless"
    recon: str | None = None
    options: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract": self.contract,
            "coding": self.coding,
            "recon": self.recon,
            "options": self.options,
        }


@dataclass(frozen=True)
class BudgetsConfig:
    contract_attempts: int = 4
    coding_attempts: int = 8
    agent_timeout_s: int = 1800
    feedback_max_bytes: int = 6144
    stuck_repeat_limit: int = 3

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_attempts": self.contract_attempts,
            "coding_attempts": self.coding_attempts,
            "agent_timeout_s": self.agent_timeout_s,
            "feedback_max_bytes": self.feedback_max_bytes,
            "stuck_repeat_limit": self.stuck_repeat_limit,
        }


@dataclass(frozen=True)
class PolicyConfig:
    protected_extra: tuple[str, ...] = ()
    tier1_extra: tuple[str, ...] = ()
    tier2_paths: tuple[str, ...] = ("src/test", "test", "tests")
    skeleton_max_lines: int = 200
    skeleton_max_files: int = 10
    sandbox_runner: tuple[str, ...] = ()
    env_allowlist: tuple[str, ...] = ()
    verify_discriminating: bool = True
    pre_analyze: bool = True
    recon_max_workers: int = 3
    gradle_max_workers: int | None = None
    gradle_no_daemon: bool = False
    runner_max_workers: int | None = None
    allow_local_unisolated_dry_run: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "protected_extra": list(self.protected_extra),
            "tier1_extra": list(self.tier1_extra),
            "tier2_paths": list(self.tier2_paths),
            "skeleton_max_lines": self.skeleton_max_lines,
            "skeleton_max_files": self.skeleton_max_files,
            "sandbox_runner": list(self.sandbox_runner),
            "env_allowlist": list(self.env_allowlist),
            "verify_discriminating": self.verify_discriminating,
            "pre_analyze": self.pre_analyze,
            "recon_max_workers": self.recon_max_workers,
            "gradle_max_workers": self.gradle_max_workers,
            "gradle_no_daemon": self.gradle_no_daemon,
            "runner_max_workers": self.runner_max_workers,
            "allow_local_unisolated_dry_run": self.allow_local_unisolated_dry_run,
        }


@dataclass(frozen=True)
class FactoryConfig:
    owner: str
    bp_home: Path | None = None
    bp_commit: str | None = None
    bp_pin_strict: bool = False
    integration_branch: str = "factory/integration"
    deliver: str = "branch"
    drivers: DriversConfig = field(default_factory=DriversConfig)
    budgets: BudgetsConfig = field(default_factory=BudgetsConfig)
    policy: PolicyConfig = field(default_factory=PolicyConfig)
    config_path: Path | None = None

    @property
    def protected_paths(self) -> tuple[str, ...]:
        ordered: list[str] = list(DEFAULT_PROTECTED_PATHS)
        seen = set(ordered)
        for extra in self.policy.protected_extra:
            if extra not in seen:
                ordered.append(extra)
                seen.add(extra)
        return tuple(ordered)

    @property
    def env_allowlist(self) -> tuple[str, ...]:
        ordered: list[str] = list(DEFAULT_ENV_ALLOWLIST)
        seen = set(ordered)
        for key in self.policy.env_allowlist:
            if key not in seen:
                ordered.append(key)
                seen.add(key)
        return tuple(ordered)

    def to_dict(self) -> dict[str, Any]:
        return {
            "owner": self.owner,
            "bp_home": str(self.bp_home) if self.bp_home else None,
            "bp_commit": self.bp_commit,
            "bp_pin_strict": self.bp_pin_strict,
            "integration_branch": self.integration_branch,
            "deliver": self.deliver,
            "drivers": self.drivers.to_dict(),
            "budgets": self.budgets.to_dict(),
            "policy": self.policy.to_dict(),
        }


def _parse_drivers(raw: Any) -> DriversConfig:
    if raw is None:
        return DriversConfig()
    if not isinstance(raw, dict):
        raise ConfigError("drivers: must be a mapping")
    contract = raw.get("contract", "copilot-headless")
    coding = raw.get("coding", "copilot-headless")
    recon = raw.get("recon")
    if not isinstance(contract, str) or not contract.strip():
        raise ConfigError("drivers.contract: must be a non-empty string")
    if not isinstance(coding, str) or not coding.strip():
        raise ConfigError("drivers.coding: must be a non-empty string")
    if recon is not None and (not isinstance(recon, str) or not recon.strip()):
        raise ConfigError("drivers.recon: must be a non-empty string or null")
    options_raw = raw.get("options") or {}
    if not isinstance(options_raw, dict):
        raise ConfigError("drivers.options: must be a mapping")
    options: dict[str, dict[str, Any]] = {}
    for name, value in options_raw.items():
        if not isinstance(value, dict):
            raise ConfigError(f"drivers.options.{name}: must be a mapping")
        options[str(name)] = dict(value)
    return DriversConfig(
        contract=contract.strip(),
        coding=coding.strip(),
        recon=recon.strip() if isinstance(recon, str) else None,
        options=options,
    )


def _parse_budgets(raw: Any) -> BudgetsConfig:
    if raw is None:
        return BudgetsConfig()
    if not isinstance(raw, dict):
        raise ConfigError("budgets: must be a mapping")
    return BudgetsConfig(
        contract_attempts=_positive_int(raw, "contract_attempts", 4),
        coding_attempts=_positive_int(raw, "coding_attempts", 8),
        agent_timeout_s=_positive_int(raw, "agent_timeout_s", 1800),
        feedback_max_bytes=_positive_int(raw, "feedback_max_bytes", 6144, minimum=256),
        stuck_repeat_limit=_positive_int(raw, "stuck_repeat_limit", 3, minimum=2),
    )


_KNOWN_POLICY_KEYS: frozenset[str] = frozenset({
    "protected_extra",
    "tier1_extra",
    "tier2_paths",
    "skeleton_max_lines",
    "skeleton_max_files",
    "sandbox_runner",
    "env_allowlist",
    "verify_discriminating",
    "pre_analyze",
    "recon_max_workers",
    "gradle_max_workers",
    "gradle_no_daemon",
    "runner_max_workers",
    "allow_local_unisolated_dry_run",
})


def _parse_policy(raw: Any) -> PolicyConfig:
    if raw is None:
        return PolicyConfig()
    if not isinstance(raw, dict):
        raise ConfigError("policy: must be a mapping")
    unknown = sorted(set(str(k) for k in raw) - _KNOWN_POLICY_KEYS)
    if unknown:
        raise ConfigError(f"policy: unknown or removed v1 option(s): {', '.join(unknown)}")
    extra_raw = raw.get("protected_extra") or []
    if not isinstance(extra_raw, list):
        raise ConfigError("policy.protected_extra: must be a list of relative paths")
    protected_extra = tuple(_validate_rel_path(item, field_name="policy.protected_extra") for item in extra_raw)
    t1_extra_raw = raw.get("tier1_extra") or []
    if not isinstance(t1_extra_raw, list):
        raise ConfigError("policy.tier1_extra: must be a list of relative paths or globs")
    tier1_extra = tuple(str(item).strip() for item in t1_extra_raw if isinstance(item, str) and str(item).strip())
    t2_raw = raw.get("tier2_paths")
    if t2_raw is None:
        tier2_paths: tuple[str, ...] = ("src/test", "test", "tests")
    elif isinstance(t2_raw, list) and all(isinstance(i, str) and i.strip() for i in t2_raw):
        tier2_paths = tuple(i.strip() for i in t2_raw)
    else:
        raise ConfigError("policy.tier2_paths: must be a list of relative paths")
    skeleton_max_lines = raw.get("skeleton_max_lines", 200)
    if isinstance(skeleton_max_lines, bool) or not isinstance(skeleton_max_lines, int) or skeleton_max_lines < 1:
        raise ConfigError("policy.skeleton_max_lines: expected integer >= 1")
    skeleton_max_files = raw.get("skeleton_max_files", 10)
    if isinstance(skeleton_max_files, bool) or not isinstance(skeleton_max_files, int) or skeleton_max_files < 1:
        raise ConfigError("policy.skeleton_max_files: expected integer >= 1")
    sandbox_raw = raw.get("sandbox_runner") or []
    if isinstance(sandbox_raw, str):
        import shlex
        sandbox_runner = tuple(shlex.split(sandbox_raw))
    elif isinstance(sandbox_raw, list) and all(isinstance(i, str) and i.strip() for i in sandbox_raw):
        sandbox_runner = tuple(i.strip() for i in sandbox_raw)
    else:
        raise ConfigError("policy.sandbox_runner: must be a command string or list of strings")
    env_raw = raw.get("env_allowlist") or []
    if not isinstance(env_raw, list) or not all(isinstance(i, str) and i.strip() for i in env_raw):
        raise ConfigError("policy.env_allowlist: must be a list of variable names")
    verify_disc = raw.get("verify_discriminating", True)
    if not isinstance(verify_disc, bool):
        raise ConfigError("policy.verify_discriminating: must be a boolean")
    pre_analyze = raw.get("pre_analyze", True)
    if not isinstance(pre_analyze, bool):
        raise ConfigError("policy.pre_analyze: must be a boolean")
    recon_max_workers = raw.get("recon_max_workers", 3)
    if isinstance(recon_max_workers, bool) or not isinstance(recon_max_workers, int) or recon_max_workers < 1:
        raise ConfigError(f"policy.recon_max_workers: expected integer >= 1, got {recon_max_workers!r}")
    gradle_max_workers = raw.get("gradle_max_workers")
    if gradle_max_workers is not None:
        if isinstance(gradle_max_workers, bool) or not isinstance(gradle_max_workers, int) or gradle_max_workers < 1:
            raise ConfigError(
                f"policy.gradle_max_workers: expected integer >= 1 or null, got {gradle_max_workers!r}"
            )
    gradle_no_daemon = raw.get("gradle_no_daemon", False)
    if not isinstance(gradle_no_daemon, bool):
        raise ConfigError("policy.gradle_no_daemon: must be a boolean")
    runner_max_workers = raw.get("runner_max_workers")
    if runner_max_workers is not None:
        if isinstance(runner_max_workers, bool) or not isinstance(runner_max_workers, int) or runner_max_workers < 1:
            raise ConfigError(
                f"policy.runner_max_workers: expected integer >= 1 or null, got {runner_max_workers!r}"
            )
    allow_local_dry = raw.get("allow_local_unisolated_dry_run", False)
    if not isinstance(allow_local_dry, bool):
        raise ConfigError("policy.allow_local_unisolated_dry_run: must be a boolean")
    return PolicyConfig(
        protected_extra=protected_extra,
        tier1_extra=tier1_extra,
        tier2_paths=tier2_paths,
        skeleton_max_lines=skeleton_max_lines,
        skeleton_max_files=skeleton_max_files,
        sandbox_runner=sandbox_runner,
        env_allowlist=tuple(item.strip() for item in env_raw),
        verify_discriminating=verify_disc,
        pre_analyze=pre_analyze,
        recon_max_workers=recon_max_workers,
        gradle_max_workers=gradle_max_workers,
        gradle_no_daemon=gradle_no_daemon,
        runner_max_workers=runner_max_workers,
        allow_local_unisolated_dry_run=allow_local_dry,
    )


_KNOWN_TOP_LEVEL_KEYS: frozenset[str] = frozenset({
    "owner",
    "bp_home",
    "bp_commit",
    "bp_pin_strict",
    "integration_branch",
    "deliver",
    "drivers",
    "budgets",
    "policy",
})


def load_config(repo_root: str | Path, config_path: str | Path | None = None) -> FactoryConfig:
    root = Path(repo_root).expanduser().resolve()
    path = Path(config_path).expanduser().resolve() if config_path else root / "factory.yaml"
    if not path.is_file():
        raise ConfigError(f"missing configuration file: {path} (run `factory init`)")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"{path}: failed to load YAML ({exc})") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: document must be a mapping")
    unknown_top = sorted(set(str(k) for k in raw) - _KNOWN_TOP_LEVEL_KEYS)
    if unknown_top:
        raise ConfigError(f"{path}: unknown or removed v1 top-level option(s): {', '.join(unknown_top)}")

    owner = raw.get("owner")
    if not isinstance(owner, str) or not owner.strip():
        raise ConfigError("owner: must be a non-empty string")

    bp_home_raw = raw.get("bp_home")
    bp_home_path: Path | None = None
    if bp_home_raw is not None:
        if not isinstance(bp_home_raw, str) or not bp_home_raw.strip():
            raise ConfigError("bp_home: must be a non-empty path string or null")
        p = Path(bp_home_raw).expanduser()
        bp_home_path = p.resolve() if p.is_absolute() else (path.parent / p).resolve()

    bp_commit_raw = raw.get("bp_commit")
    if bp_commit_raw is not None:
        if not isinstance(bp_commit_raw, str) or not bp_commit_raw.strip():
            raise ConfigError("bp_commit: must be a non-empty commit string or null")
        bp_commit = bp_commit_raw.strip()
    else:
        bp_commit = None

    bp_pin_strict = raw.get("bp_pin_strict", False)
    if not isinstance(bp_pin_strict, bool):
        raise ConfigError("bp_pin_strict: must be a boolean")

    integration_branch = raw.get("integration_branch", "factory/integration")
    if not isinstance(integration_branch, str) or not integration_branch.strip():
        raise ConfigError("integration_branch: must be a non-empty string")

    deliver = raw.get("deliver", "branch")
    if deliver not in DELIVER_MODES:
        raise ConfigError(f"deliver: must be one of {DELIVER_MODES}, got {deliver!r}")

    return FactoryConfig(
        owner=owner.strip(),
        bp_home=bp_home_path,
        bp_commit=bp_commit,
        bp_pin_strict=bp_pin_strict,
        integration_branch=integration_branch.strip(),
        deliver=deliver,
        drivers=_parse_drivers(raw.get("drivers")),
        budgets=_parse_budgets(raw.get("budgets")),
        policy=_parse_policy(raw.get("policy")),
        config_path=path,
    )


def _ensure_gitignore_entry(repo_root: Path, entry: str) -> None:
    gitignore = repo_root / ".gitignore"
    if gitignore.is_file():
        content = gitignore.read_text(encoding="utf-8")
        lines = [line.strip() for line in content.splitlines()]
        if entry in lines or entry.rstrip("/") in lines:
            return
        sep = "" if not content or content.endswith("\n") else "\n"
        gitignore.write_text(f"{content}{sep}{entry}\n", encoding="utf-8", newline="\n")
    else:
        gitignore.write_text(f"{entry}\n", encoding="utf-8", newline="\n")


def init_config_file(
    repo_root: str | Path,
    *,
    owner: str,
    bp_home: str | None = None,
    bp_commit: str | None = None,
    deliver: str = "branch",
    integration_branch: str = "factory/integration",
    contract_driver: str = "copilot-headless",
    coding_driver: str = "copilot-headless",
    recon_driver: str | None = "copilot-headless",
    force: bool = False,
) -> Path:
    root = Path(repo_root).expanduser().resolve()
    if not root.is_dir():
        raise ConfigError(f"repository root does not exist: {root}")
    if deliver not in DELIVER_MODES:
        raise ConfigError(f"deliver: must be one of {DELIVER_MODES}, got {deliver!r}")
    if not owner.strip():
        raise ConfigError("owner must not be empty")

    target = root / "factory.yaml"
    if target.exists() and not force:
        raise ConfigError(f"{target} already exists (use --force to overwrite)")

    doc: dict[str, Any] = {
        "owner": owner.strip(),
        "bp_home": bp_home.strip() if bp_home else None,
        "bp_commit": bp_commit.strip() if bp_commit else None,
        "bp_pin_strict": False,
        "integration_branch": integration_branch.strip(),
        "deliver": deliver,
        "drivers": {
            "contract": contract_driver,
            "coding": coding_driver,
            "recon": recon_driver,
            "options": {},
        },
        "budgets": {
            "contract_attempts": 4,
            "coding_attempts": 8,
            "agent_timeout_s": 1800,
            "feedback_max_bytes": 6144,
            "stuck_repeat_limit": 3,
        },
        "policy": {
            "protected_extra": [],
            "env_allowlist": [],
            "verify_discriminating": True,
            "pre_analyze": True,
            "recon_max_workers": 3,
            "gradle_max_workers": None,
            "gradle_no_daemon": False,
            "runner_max_workers": None,
            "tier1_extra": [],
            "tier2_paths": ["src/test", "test", "tests"],
            "skeleton_max_lines": 200,
            "skeleton_max_files": 10,
            "sandbox_runner": [],
        },
    }
    target.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n")
    _ensure_gitignore_entry(root, ".factory/runs/")
    return target
