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
SANDBOX_MODES = ("none", "bwrap")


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
    options: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"contract": self.contract, "coding": self.coding, "options": self.options}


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
    auto_approve_additive: bool = False
    sandbox: str = "none"
    protected_extra: tuple[str, ...] = ()
    env_allowlist: tuple[str, ...] = ()
    holdout: bool = False
    require_holdout: bool = False
    verify_discriminating: bool = True
    gradle_max_workers: int | None = None
    gradle_no_daemon: bool = False
    runner_max_workers: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "auto_approve_additive": self.auto_approve_additive,
            "sandbox": self.sandbox,
            "protected_extra": list(self.protected_extra),
            "env_allowlist": list(self.env_allowlist),
            "holdout": self.holdout,
            "require_holdout": self.require_holdout,
            "verify_discriminating": self.verify_discriminating,
            "gradle_max_workers": self.gradle_max_workers,
            "gradle_no_daemon": self.gradle_no_daemon,
            "runner_max_workers": self.runner_max_workers,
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
    if not isinstance(contract, str) or not contract.strip():
        raise ConfigError("drivers.contract: must be a non-empty string")
    if not isinstance(coding, str) or not coding.strip():
        raise ConfigError("drivers.coding: must be a non-empty string")
    options_raw = raw.get("options") or {}
    if not isinstance(options_raw, dict):
        raise ConfigError("drivers.options: must be a mapping")
    options: dict[str, dict[str, Any]] = {}
    for name, value in options_raw.items():
        if not isinstance(value, dict):
            raise ConfigError(f"drivers.options.{name}: must be a mapping")
        options[str(name)] = dict(value)
    return DriversConfig(contract=contract.strip(), coding=coding.strip(), options=options)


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


def _parse_policy(raw: Any) -> PolicyConfig:
    if raw is None:
        return PolicyConfig()
    if not isinstance(raw, dict):
        raise ConfigError("policy: must be a mapping")
    auto_approve = raw.get("auto_approve_additive", False)
    if not isinstance(auto_approve, bool):
        raise ConfigError("policy.auto_approve_additive: must be a boolean")
    sandbox = raw.get("sandbox", "none")
    if sandbox not in SANDBOX_MODES:
        raise ConfigError(f"policy.sandbox: must be one of {SANDBOX_MODES}, got {sandbox!r}")
    extra_raw = raw.get("protected_extra") or []
    if not isinstance(extra_raw, list):
        raise ConfigError("policy.protected_extra: must be a list of relative paths")
    protected_extra = tuple(_validate_rel_path(item, field_name="policy.protected_extra") for item in extra_raw)
    env_raw = raw.get("env_allowlist") or []
    if not isinstance(env_raw, list) or not all(isinstance(i, str) and i.strip() for i in env_raw):
        raise ConfigError("policy.env_allowlist: must be a list of variable names")
    holdout = raw.get("holdout", False)
    if not isinstance(holdout, bool):
        raise ConfigError("policy.holdout: must be a boolean")
    require_holdout = raw.get("require_holdout", False)
    if not isinstance(require_holdout, bool):
        raise ConfigError("policy.require_holdout: must be a boolean")
    verify_disc = raw.get("verify_discriminating", True)
    if not isinstance(verify_disc, bool):
        raise ConfigError("policy.verify_discriminating: must be a boolean")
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
    return PolicyConfig(
        auto_approve_additive=auto_approve,
        sandbox=sandbox,
        protected_extra=protected_extra,
        env_allowlist=tuple(item.strip() for item in env_raw),
        holdout=holdout,
        require_holdout=require_holdout,
        verify_discriminating=verify_disc,
        gradle_max_workers=gradle_max_workers,
        gradle_no_daemon=gradle_no_daemon,
        runner_max_workers=runner_max_workers,
    )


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
            "auto_approve_additive": False,
            "sandbox": "none",
            "protected_extra": [],
            "env_allowlist": [],
            "holdout": False,
            "require_holdout": False,
            "verify_discriminating": True,
            "gradle_max_workers": None,
            "gradle_no_daemon": False,
            "runner_max_workers": None,
        },
    }
    target.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n")
    _ensure_gitignore_entry(root, ".factory/runs/")
    return target
