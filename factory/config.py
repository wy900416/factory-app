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
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TMP",
    "TEMP",
    "TERM",
    "SHELL",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "COPILOT_GITHUB_TOKEN",
    "XAI_API_KEY",
    "GROK_API_KEY",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
)

DELIVER_MODES = ("pr", "branch", "local-commit")
PROBE_POLICIES = ("auto", "always", "never")
SPEC_REVIEW_POLICIES = ("auto", "always", "never")
SANDBOX_MODES = ("none", "bwrap")


class ConfigError(ValueError):
    """Raised when factory.yaml is missing, malformed, or invalid."""


def _validate_rel_path(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{field_name}: path must be a non-empty string")
    cleaned = value.strip().replace("\\", "/")
    if cleaned.startswith("/"):
        raise ConfigError(f"{field_name}: path must be relative, got {value!r}")
    # Reject drive letters on Windows-like strings too.
    if len(cleaned) >= 2 and cleaned[1] == ":" and cleaned[0].isalpha():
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
    probe: tuple[str, ...] = ("copilot-headless", "grok-headless")
    reviewer: str | None = None
    options: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract": self.contract,
            "coding": self.coding,
            "probe": list(self.probe),
            "reviewer": self.reviewer,
            "options": self.options,
        }


@dataclass(frozen=True)
class BudgetsConfig:
    contract_attempts: int = 4
    coding_attempts: int = 8
    agent_timeout_s: int = 1800
    probe_attempts: int = 1
    spec_review_attempts: int = 2
    feedback_max_bytes: int = 6144
    stuck_repeat_limit: int = 3

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_attempts": self.contract_attempts,
            "coding_attempts": self.coding_attempts,
            "agent_timeout_s": self.agent_timeout_s,
            "probe_attempts": self.probe_attempts,
            "spec_review_attempts": self.spec_review_attempts,
            "feedback_max_bytes": self.feedback_max_bytes,
            "stuck_repeat_limit": self.stuck_repeat_limit,
        }


@dataclass(frozen=True)
class PolicyConfig:
    auto_approve_additive: bool = False
    probe: str = "auto"
    spec_review: str = "auto"
    sandbox: str = "none"
    protected_extra: tuple[str, ...] = ()
    env_allowlist: tuple[str, ...] = ()
    holdout: bool = True
    require_holdout: bool = True
    auto_mutants: bool = True
    min_mutation_score: float = 0.0
    verify_discriminating: bool = True
    approval_author: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "auto_approve_additive": self.auto_approve_additive,
            "probe": self.probe,
            "spec_review": self.spec_review,
            "sandbox": self.sandbox,
            "protected_extra": list(self.protected_extra),
            "env_allowlist": list(self.env_allowlist),
            "holdout": self.holdout,
            "require_holdout": self.require_holdout,
            "auto_mutants": self.auto_mutants,
            "min_mutation_score": self.min_mutation_score,
            "verify_discriminating": self.verify_discriminating,
            "approval_author": self.approval_author,
        }


@dataclass(frozen=True)
class FactoryConfig:
    owner: str
    bp_home: Path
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
        """Union of immutable defaults and validated policy.protected_extra."""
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
            "bp_home": str(self.bp_home),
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
    probe_raw = raw.get("probe", ["copilot-headless", "grok-headless"])
    if not isinstance(probe_raw, list) or not all(
        isinstance(item, str) and item.strip() for item in probe_raw
    ):
        raise ConfigError("drivers.probe: must be a list of non-empty driver names")
    options_raw = raw.get("options") or {}
    if not isinstance(options_raw, dict):
        raise ConfigError("drivers.options: must be a mapping")
    options: dict[str, dict[str, Any]] = {}
    for name, value in options_raw.items():
        if not isinstance(value, dict):
            raise ConfigError(f"drivers.options.{name}: must be a mapping")
        options[str(name)] = dict(value)
    reviewer_raw = raw.get("reviewer")
    if reviewer_raw is not None:
        if not isinstance(reviewer_raw, str) or not reviewer_raw.strip():
            raise ConfigError("drivers.reviewer: must be a non-empty string or null")
        reviewer = reviewer_raw.strip()
    else:
        reviewer = None
    return DriversConfig(
        contract=contract.strip(),
        coding=coding.strip(),
        probe=tuple(item.strip() for item in probe_raw),
        reviewer=reviewer,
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
        probe_attempts=_positive_int(raw, "probe_attempts", 1, minimum=0),
        spec_review_attempts=_positive_int(raw, "spec_review_attempts", 2, minimum=0),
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
    probe = raw.get("probe", "auto")
    if probe not in PROBE_POLICIES:
        raise ConfigError(f"policy.probe: must be one of {PROBE_POLICIES}, got {probe!r}")
    spec_review = raw.get("spec_review", "auto")
    if spec_review not in SPEC_REVIEW_POLICIES:
        raise ConfigError(
            f"policy.spec_review: must be one of {SPEC_REVIEW_POLICIES}, got {spec_review!r}"
        )
    sandbox = raw.get("sandbox", "none")
    if sandbox not in SANDBOX_MODES:
        raise ConfigError(f"policy.sandbox: must be one of {SANDBOX_MODES}, got {sandbox!r}")
    extra_raw = raw.get("protected_extra") or []
    if not isinstance(extra_raw, list):
        raise ConfigError("policy.protected_extra: must be a list of relative paths")
    protected_extra = tuple(
        _validate_rel_path(item, field_name="policy.protected_extra")
        for item in extra_raw
    )
    env_raw = raw.get("env_allowlist") or []
    if not isinstance(env_raw, list) or not all(
        isinstance(item, str) and item.strip() for item in env_raw
    ):
        raise ConfigError("policy.env_allowlist: must be a list of variable names")
    holdout = raw.get("holdout", True)
    if not isinstance(holdout, bool):
        raise ConfigError("policy.holdout: must be a boolean")
    require_holdout = raw.get("require_holdout", True)
    if not isinstance(require_holdout, bool):
        raise ConfigError("policy.require_holdout: must be a boolean")
    auto_mutants = raw.get("auto_mutants", True)
    if not isinstance(auto_mutants, bool):
        raise ConfigError("policy.auto_mutants: must be a boolean")
    min_mut_raw = raw.get("min_mutation_score", 0.0)
    if isinstance(min_mut_raw, bool) or not isinstance(min_mut_raw, (int, float)):
        raise ConfigError("policy.min_mutation_score: must be a float between 0.0 and 1.0")
    min_mutation_score = float(min_mut_raw)
    if not (0.0 <= min_mutation_score <= 1.0):
        raise ConfigError(
            f"policy.min_mutation_score: must be between 0.0 and 1.0, got {min_mutation_score}"
        )
    verify_disc = raw.get("verify_discriminating", True)
    if not isinstance(verify_disc, bool):
        raise ConfigError("policy.verify_discriminating: must be a boolean")
    approval_author = raw.get("approval_author")
    if approval_author is not None:
        if not isinstance(approval_author, str) or not approval_author.strip():
            raise ConfigError("policy.approval_author: must be a non-empty string or null")
        approval_author = approval_author.strip()
    return PolicyConfig(
        auto_approve_additive=auto_approve,
        probe=probe,
        spec_review=spec_review,
        sandbox=sandbox,
        protected_extra=protected_extra,
        env_allowlist=tuple(item.strip() for item in env_raw),
        holdout=holdout,
        require_holdout=require_holdout,
        auto_mutants=auto_mutants,
        min_mutation_score=min_mutation_score,
        verify_discriminating=verify_disc,
        approval_author=approval_author,
    )


def load_config(repo_root: str | Path, config_path: str | Path | None = None) -> FactoryConfig:
    """Load and validate factory.yaml from a target repository."""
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
    if not isinstance(bp_home_raw, str) or not bp_home_raw.strip():
        raise ConfigError("bp_home: must be a non-empty path string")
    bp_home_path = Path(bp_home_raw).expanduser()
    if not bp_home_path.is_absolute():
        bp_home_path = (path.parent / bp_home_path).resolve()
    else:
        bp_home_path = bp_home_path.resolve()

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
        separator = "" if not content or content.endswith("\n") else "\n"
        gitignore.write_text(f"{content}{separator}{entry}\n", encoding="utf-8", newline="\n")
    else:
        gitignore.write_text(f"{entry}\n", encoding="utf-8", newline="\n")


def init_config_file(
    repo_root: str | Path,
    *,
    owner: str,
    bp_home: str,
    bp_commit: str | None = None,
    deliver: str = "branch",
    integration_branch: str = "factory/integration",
    contract_driver: str = "copilot-headless",
    coding_driver: str = "copilot-headless",
    probe_drivers: tuple[str, ...] = ("copilot-headless", "grok-headless"),
    force: bool = False,
) -> Path:
    """Create factory.yaml in a target repo and add .factory/runs/ to .gitignore."""
    root = Path(repo_root).expanduser().resolve()
    if not root.is_dir():
        raise ConfigError(f"repository root does not exist: {root}")
    if deliver not in DELIVER_MODES:
        raise ConfigError(f"deliver: must be one of {DELIVER_MODES}, got {deliver!r}")
    if not owner.strip():
        raise ConfigError("owner must not be empty")
    if not bp_home.strip():
        raise ConfigError("bp_home must not be empty")

    target = root / "factory.yaml"
    if target.exists() and not force:
        raise ConfigError(f"{target} already exists (use --force to overwrite)")

    doc: dict[str, Any] = {
        "owner": owner.strip(),
        "bp_home": bp_home.strip(),
        "bp_commit": bp_commit.strip() if bp_commit else None,
        "bp_pin_strict": False,
        "integration_branch": integration_branch.strip(),
        "deliver": deliver,
        "drivers": {
            "contract": contract_driver,
            "coding": coding_driver,
            "probe": list(probe_drivers),
            "reviewer": None,
            "options": {},
        },
        "budgets": {
            "contract_attempts": 4,
            "coding_attempts": 8,
            "agent_timeout_s": 1800,
            "probe_attempts": 1,
            "spec_review_attempts": 2,
            "feedback_max_bytes": 6144,
            "stuck_repeat_limit": 3,
        },
        "policy": {
            "auto_approve_additive": False,
            "probe": "auto",
            "spec_review": "auto",
            "sandbox": "none",
            "protected_extra": [],
            "env_allowlist": [],
            "holdout": True,
            "require_holdout": True,
            "auto_mutants": True,
            "min_mutation_score": 0.0,
            "verify_discriminating": True,
            "approval_author": None,
        },
    }
    rendered = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
    target.write_text(rendered, encoding="utf-8", newline="\n")
    _ensure_gitignore_entry(root, ".factory/runs/")
    return target
