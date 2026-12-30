"""Execute CLI or HTTP traces in deterministic, allowlisted environments."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path

from bpack.corpus import Trace
from bpack.kafka_broker import KafkaReplayContext, kafka_downstream_faces
from bpack.replay import ReplayContext, http_downstream_faces
from bpack.state import SeedCache, inside_stores, observe_state, prepare_trace_workspace
from bpack.tcp_replay import TcpReplayContext, tcp_downstream_faces

DEFAULT_TIMEOUT_SECONDS = 60.0

ENV_ALLOWLIST = (
    "PATH", "HOME", "USER", "LOGNAME", "USERPROFILE", "TMPDIR", "TEMP", "TMP",
    "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    "PYTHONIOENCODING", "PYTHONHASHSEED", "PYTHONUTF8",
    "JAVA_HOME", "JDK_HOME", "JRE_HOME",
    "M2_HOME", "MAVEN_HOME", "MAVEN_OPTS",
    "GRADLE_HOME", "GRADLE_USER_HOME", "GRADLE_OPTS",
    "CARGO_HOME", "RUSTUP_HOME", "GOROOT", "GOPATH",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
)

_BUILD_IGNORE_DIRS = frozenset({
    ".git", ".factory", "target", "build", "dist", "out",
    "node_modules", ".gradle", "__pycache__", ".venv", "venv",
})
_GRADLE_EXECUTABLES = frozenset({
    "gradle", "gradlew", "gradle.bat", "gradlew.bat", "gradlew.cmd",
})
_GRADLE_DIST_VERSION_RE = re.compile(r"gradle-(\d+)\.(\d+)(?:\.(\d+))?-")
_GRADLE_CLI_VERSION_RE = re.compile(r"Gradle\s+(\d+)\.(\d+)(?:\.(\d+))?")
_GRADLE_TEST_TASK_RE = re.compile(r"^(?::[A-Za-z0-9._:-]+)*:?([A-Za-z]*[Tt]est[A-Za-z0-9_]*)$")


def detect_gradle_version(root: str | Path | None) -> tuple[int, int] | None:
    """Detect Gradle (major, minor) from gradle-wrapper.properties if present."""
    if root is None:
        return None
    base = Path(root).resolve()
    props_candidates = [
        base / "gradle" / "wrapper" / "gradle-wrapper.properties",
    ]
    for parent in base.parents:
        props_candidates.append(parent / "gradle" / "wrapper" / "gradle-wrapper.properties")
        if (parent / ".git").exists():
            break
    for props in props_candidates:
        if not props.is_file():
            continue
        try:
            text = props.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            if line.strip().startswith("distributionUrl"):
                m = _GRADLE_DIST_VERSION_RE.search(line)
                if m:
                    return (int(m.group(1)), int(m.group(2)))
    return None


def _is_gradle_test_task(token: str) -> bool:
    if token.startswith("-"):
        return False
    m = _GRADLE_TEST_TASK_RE.match(token)
    return bool(m)


def apply_gradle_settings(
    cmd: Sequence[str],
    runner_config: Mapping[str, Any] | None = None,
    *,
    root: str | Path | None = None,
    gradle_version: tuple[int, int] | None = None,
    force_no_build_cache: bool = False,
    force_rerun_test_tasks: bool = False,
) -> list[str]:
    """Append Gradle worker, daemon, cache-bypass, and task-level `--rerun` flags.

    Never injects global `--rerun-tasks` to avoid rebuilding upstream modules.
    For Gradle >= 7.6, appends `--rerun` right after each test task when
    `force_rerun_test_tasks` is enabled (or `runner_config["gradle_rerun"]` is True).
    """
    tokens = [str(x) for x in cmd]
    if not tokens:
        return []
    first_name = Path(tokens[0]).name.lower()
    is_gradle = first_name in _GRADLE_EXECUTABLES or (
        first_name in ("sh", "bash")
        and len(tokens) >= 2
        and Path(tokens[1]).name.lower() in _GRADLE_EXECUTABLES
    )
    if not is_gradle:
        return tokens

    cfg = runner_config if isinstance(runner_config, Mapping) else {}
    raw_workers = cfg.get("gradle_max_workers")
    if raw_workers is None:
        env_workers = os.environ.get("BP_GRADLE_MAX_WORKERS", "").strip()
        if env_workers:
            try:
                raw_workers = int(env_workers)
            except ValueError:
                raw_workers = None
    if not isinstance(raw_workers, bool) and raw_workers is not None:
        try:
            workers = int(raw_workers)
        except (TypeError, ValueError):
            workers = 0
        if workers >= 1 and not any(t == "--max-workers" or t.startswith("--max-workers=") for t in tokens):
            tokens.append(f"--max-workers={workers}")

    raw_no_daemon = cfg.get("gradle_no_daemon")
    if raw_no_daemon is None:
        no_daemon = os.environ.get("BP_GRADLE_NO_DAEMON", "").strip().lower() in ("1", "true", "yes")
    else:
        no_daemon = bool(raw_no_daemon)
    if no_daemon and "--no-daemon" not in tokens and "--daemon" not in tokens:
        tokens.append("--no-daemon")

    no_build_cache = force_no_build_cache or bool(cfg.get("gradle_no_build_cache", False))
    if no_build_cache and "--no-build-cache" not in tokens:
        tokens.append("--no-build-cache")

    want_rerun = force_rerun_test_tasks or bool(cfg.get("gradle_rerun", False))
    if want_rerun:
        gver = gradle_version if gradle_version is not None else detect_gradle_version(root)
        if gver is not None and gver >= (7, 6):
            updated: list[str] = []
            for idx, tok in enumerate(tokens):
                updated.append(tok)
                if idx > 0 and _is_gradle_test_task(tok):
                    next_tok = tokens[idx + 1] if idx + 1 < len(tokens) else ""
                    if next_tok != "--rerun":
                        updated.append("--rerun")
            tokens = updated

    return tokens


class RunnerError(ValueError):
    """The implementation could not be run under the declared conditions."""


def build_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {name: os.environ[name] for name in ENV_ALLOWLIST if name in os.environ}
    env.update({
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "TZ": "UTC",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "PYTHONHASHSEED": "0",
    })
    if extra:
        env.update({str(key): str(value) for key, value in extra.items()})
    return env


def _resolve(value: str | Path, root: Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else root / path


def _hash_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fingerprint(path: Path) -> tuple:
    if path.is_file():
        return ("file", _hash_file(path))
    if path.is_dir():
        entries = tuple(
            (child.relative_to(path).as_posix(), _hash_file(child))
            for child in sorted(path.rglob("*"))
            if child.is_file()
        )
        return ("dir", entries)
    return ("missing",)


def state_fingerprint(trace: Trace, root: str | Path) -> tuple | None:
    paths = trace.state_paths
    if not paths:
        return None
    base = Path(root).resolve()
    return tuple((relative, _fingerprint(_resolve(relative, base))) for relative in paths)


def _changed_state(before: tuple, after: tuple) -> list[str]:
    return [relative for (relative, old), (_, new) in zip(before, after) if old != new]


def is_python_runner(
    source: str | Path | None,
    interpreter: Sequence[str] | None,
) -> bool:
    if source is None or Path(source).suffix.lower() != ".py":
        return False
    if interpreter is None:
        return True
    if not interpreter:
        return False
    name = Path(str(interpreter[0])).name.lower()
    return name == "py" or name.startswith("python")


def _source_tree_newer_than(artifact_mtime: float, watch_dirs: Sequence[Path], workspace_root: Path) -> bool:
    ws = workspace_root.resolve()
    skip_roots = {
        (ws / "specs").resolve(),
        (ws / "tests" / "frozen").resolve(),
        (ws / "changes").resolve(),
        (ws / "ledger").resolve(),
        (ws / "corpus").resolve(),
    }
    seen_dirs: set[Path] = set()
    for base in watch_dirs:
        resolved_base = base.resolve()
        if not resolved_base.is_dir() or resolved_base in seen_dirs:
            continue
        seen_dirs.add(resolved_base)
        for dirpath, dirnames, filenames in os.walk(resolved_base, followlinks=False):
            cur = Path(dirpath).resolve()
            if cur in skip_roots:
                dirnames[:] = []
                continue
            dirnames[:] = [
                d for d in dirnames
                if d not in _BUILD_IGNORE_DIRS and (cur / d).resolve() not in skip_roots
            ]
            for fname in filenames:
                fpath = cur / fname
                try:
                    if fpath.stat().st_mtime > artifact_mtime:
                        return True
                except OSError:
                    continue
    return False


def ensure_contract_built(
    contract,
    workspace_root: str | Path,
    *,
    override_source: str | Path | None = None,
    force: bool = False,
) -> Path:
    """Build `contract.source` via `runner.yaml` `build:` when missing or older than sources."""
    ws = Path(workspace_root).resolve()
    if override_source is not None:
        return contract.resolve_source_path(ws, override_source)

    source_path = contract.resolve_source_path(ws)
    build_cmd = contract.build_command
    if not build_cmd:
        return source_path

    build_cwd = contract.resolve_build_cwd(ws)
    if not build_cwd.is_dir():
        raise RunnerError(f"{contract.feature_id}: build directory does not exist: {build_cwd}")
    run_root = contract.resolve_run_root(ws)

    need_build = force or not source_path.is_file()
    if not need_build:
        try:
            need_build = _source_tree_newer_than(source_path.stat().st_mtime, (run_root, build_cwd), ws)
        except OSError:
            need_build = True

    if need_build:
        effective_build_cmd = apply_gradle_settings(build_cmd, contract.runner)
        try:
            proc = subprocess.run(
                effective_build_cmd,
                cwd=str(build_cwd),
                env=build_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=contract.build_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RunnerError(
                f"{contract.feature_id}: runner.yaml build timed out after {contract.build_timeout:g}s: "
                f"{' '.join(effective_build_cmd)}"
            ) from exc
        except OSError as exc:
            raise RunnerError(
                f"{contract.feature_id}: could not execute runner.yaml build {effective_build_cmd[0]!r}: {exc}"
            ) from exc
        if proc.returncode != 0:
            raw_detail = (proc.stderr or "").strip() or (proc.stdout or "").strip() or f"exit {proc.returncode}"
            tail = raw_detail[-1200:] if len(raw_detail) > 1200 else raw_detail
            raise RunnerError(
                f"{contract.feature_id}: runner.yaml build failed (exit {proc.returncode} in {build_cwd}): {tail}"
            )

    return contract.resolve_source_path(ws)


def _resolve_max_workers(
    count: int,
    max_workers: int | None,
    runner_config: Mapping[str, Any] | None = None,
) -> int:
    if count <= 1:
        return 1
    if max_workers is not None:
        return max(1, min(count, int(max_workers)))
    if isinstance(runner_config, Mapping) and runner_config.get("max_workers") is not None:
        raw_cfg_mw = runner_config.get("max_workers")
        if not isinstance(raw_cfg_mw, bool):
            return max(1, min(count, int(raw_cfg_mw)))
    env_mw = os.environ.get("BP_MAX_WORKERS", "").strip()
    if env_mw:
        try:
            parsed_mw = int(env_mw)
            if parsed_mw >= 1:
                return max(1, min(count, parsed_mw))
        except ValueError:
            pass
    return max(1, min(count, os.cpu_count() or 1))


def _fingerprint_paths(paths: list[str], root: Path) -> dict[str, tuple]:
    return {relative: _fingerprint(_resolve(relative, root)) for relative in paths}


def _check_batch_state_changes(
    trace_list: list[Trace],
    before_map: dict[str, tuple],
    after_map: dict[str, tuple],
) -> None:
    changed_paths = {rel for rel, old in before_map.items() if old != after_map.get(rel)}
    if not changed_paths:
        return
    for trace in trace_list:
        changed = [rel for rel in trace.state_paths if rel in changed_paths]
        if changed:
            raise RunnerError(f"trace {trace.id}: read-only state changed: {', '.join(changed)}")


def run_cli(
    source: str | Path,
    traces,
    root: str | Path = ".",
    *,
    boundary: dict | None = None,
    command_prefix: Sequence[str] | None = None,
    timeout: float | None = DEFAULT_TIMEOUT_SECONDS,
    env: dict[str, str] | None = None,
    verify_state: bool = True,
    runner_config: dict | None = None,
    max_workers: int | None = None,
    services_root: str | Path | None = None,
) -> dict[str, dict]:
    from bpack.services import ExternalServicesContext, resolve_scenario_config

    if timeout is not None and timeout <= 0:
        raise RunnerError("timeout must be positive or None")
    trace_list = list(traces)
    base = Path(root).resolve()
    svc_base = Path(services_root).resolve() if services_root is not None else base
    source = Path(source).resolve()
    prefix = [sys.executable] if command_prefix is None else [str(item) for item in command_prefix]
    if command_prefix is not None and any(not item for item in prefix):
        raise RunnerError("command_prefix entries must be non-empty strings")
    environment = build_env(env)
    cfg = runner_config if isinstance(runner_config, dict) else {}
    services_spec = cfg.get("services") if isinstance(cfg.get("services"), list) else ()
    has_inside = bool(inside_stores(boundary))
    has_downstream = bool(http_downstream_faces(boundary))
    has_kafka_downstream = bool(kafka_downstream_faces(boundary))
    has_tcp_downstream = bool(tcp_downstream_faces(boundary))
    workers = _resolve_max_workers(len(trace_list), max_workers, cfg)
    batch_verify = verify_state and not has_inside and workers > 1

    def _run_one(trace: Trace, seed_cache: SeedCache | None) -> dict:
        argv = trace.inbound.get("argv") if isinstance(trace.inbound, dict) else None
        if not isinstance(argv, list) or not argv:
            raise RunnerError(f"trace {trace.id}: inbound.argv must be a non-empty list")
        scenario_env, scenario_args, svc_overrides = resolve_scenario_config(trace.env, cfg)
        replay = ReplayContext(boundary, trace) if has_downstream else None
        kafka_replay = KafkaReplayContext(boundary, trace) if has_kafka_downstream else None
        tcp_replay = TcpReplayContext(boundary, trace) if has_tcp_downstream else None
        check_local_state = verify_state and not batch_verify
        with (
            prepare_trace_workspace(trace, base, boundary, seed_cache=seed_cache) as work_dir,
            (replay if replay is not None else nullcontext({})) as replay_env,
            (kafka_replay if kafka_replay is not None else nullcontext({})) as kafka_env,
            (tcp_replay if tcp_replay is not None else nullcontext({})) as tcp_env,
        ):
            trace_env = dict(environment)
            if scenario_env:
                trace_env.update(scenario_env)
            if replay_env:
                trace_env.update(replay_env)
            if kafka_env:
                trace_env.update(kafka_env)
            if tcp_env:
                trace_env.update(tcp_env)
            svc_ctx = (
                ExternalServicesContext(
                    services_spec, root=svc_base, base_env=trace_env,
                    service_overrides=svc_overrides, trace_id=trace.id,
                )
                if services_spec
                else nullcontext({})
            )
            with svc_ctx as svc_env:
                if svc_env:
                    trace_env.update(svc_env)
                try:
                    before = state_fingerprint(trace, work_dir) if check_local_state else None
                except OSError as exc:
                    raise RunnerError(
                        f"trace {trace.id}: cannot fingerprint read-only state: {exc}"
                    ) from exc
                try:
                    proc = subprocess.run(
                        [*prefix, str(source), *[str(a) for a in argv], *scenario_args],
                        cwd=work_dir,
                        env=trace_env,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=timeout,
                    )
                except subprocess.TimeoutExpired as exc:
                    raise RunnerError(f"trace {trace.id}: timed out after {timeout:g}s") from exc
                except OSError as exc:
                    executable = prefix[0] if prefix else str(source)
                    raise RunnerError(f"trace {trace.id}: could not start {executable}: {exc}") from exc
            if check_local_state and before is not None:
                try:
                    after = state_fingerprint(trace, work_dir)
                except OSError as exc:
                    raise RunnerError(
                        f"trace {trace.id}: cannot fingerprint read-only state after the run: {exc}"
                    ) from exc
                changed = _changed_state(before, after)
                if changed:
                    raise RunnerError(
                        f"trace {trace.id}: read-only state changed: {', '.join(changed)}"
                    )
            observation: dict = {
                "exit_code": proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
            }
            if has_inside:
                observation["state"] = observe_state(work_dir, boundary)
            if replay is not None or kafka_replay is not None or tcp_replay is not None:
                downstream_obs = []
                if replay is not None:
                    downstream_obs.extend(replay.recorded_calls())
                if kafka_replay is not None:
                    downstream_obs.extend(kafka_replay.recorded_messages())
                if tcp_replay is not None:
                    downstream_obs.extend(tcp_replay.recorded_exchanges())
                observation["downstream"] = downstream_obs
            return observation

    actuals: dict[str, dict] = {}
    with (SeedCache() if has_inside else nullcontext(None)) as seed_cache:
        if workers <= 1:
            for trace in trace_list:
                actuals[trace.id] = _run_one(trace, seed_cache)
            return actuals

        before_map: dict[str, tuple] | None = None
        if batch_verify:
            unique_paths = list(dict.fromkeys(rel for tr in trace_list for rel in tr.state_paths))
            if unique_paths:
                before_map = _fingerprint_paths(unique_paths, base)

        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(_run_one, trace, seed_cache) for trace in trace_list]
            for trace, future in zip(trace_list, futures):
                actuals[trace.id] = future.result()

        if before_map is not None:
            after_map = _fingerprint_paths(list(before_map), base)
            _check_batch_state_changes(trace_list, before_map, after_map)

    return actuals


def upstream_protocols(
    boundary: dict | None,
    runner_config: dict | None = None,
) -> list[str]:
    """Return ordered unique upstream protocols for a boundary/runner_config."""
    if isinstance(runner_config, dict) and runner_config.get("protocol"):
        return [str(runner_config["protocol"]).strip().lower()]
    if not isinstance(boundary, dict):
        return []
    seen: list[str] = []
    for face in (boundary.get("faces") or {}).get("upstream") or []:
        if not isinstance(face, dict):
            continue
        proto = str(face.get("protocol") or "").strip().lower()
        if proto and proto not in seen:
            seen.append(proto)
    return seen


def infer_inbound_protocol(inbound: object) -> str | None:
    """Infer the upstream protocol from a trace's `inbound` payload shape."""
    if not isinstance(inbound, dict):
        return None
    explicit = inbound.get("protocol")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().lower()
    if "topic" in inbound or "messages" in inbound:
        return "kafka"
    if "requests" in inbound or ("method" in inbound and "path" in inbound):
        return "http"
    if "argv" in inbound:
        return "cli"
    return None


def resolve_trace_protocol(
    trace: Trace,
    boundary: dict | None = None,
    runner_config: dict | None = None,
) -> str:
    """Resolve the execution protocol for a single trace (supports multi-protocol boundaries)."""
    if isinstance(runner_config, dict) and runner_config.get("protocol"):
        return str(runner_config["protocol"]).strip().lower()
    protos = upstream_protocols(boundary)
    if len(protos) == 1:
        return protos[0]
    inferred = infer_inbound_protocol(trace.inbound)
    if len(protos) > 1:
        if inferred is None:
            raise RunnerError(
                f"trace {trace.id}: cannot determine protocol for multi-protocol boundary "
                f"({', '.join(protos)}); set inbound shape or runner.yaml `protocol`"
            )
        if inferred not in protos:
            raise RunnerError(
                f"trace {trace.id}: inferred protocol {inferred!r} is not declared in "
                f"boundary.faces.upstream ({', '.join(protos)})"
            )
        return inferred
    return inferred or "cli"


def run_traces(
    source: str | Path,
    traces,
    root: str | Path = ".",
    *,
    boundary: dict | None = None,
    command_prefix: Sequence[str] | None = None,
    timeout: float | None = DEFAULT_TIMEOUT_SECONDS,
    env: dict[str, str] | None = None,
    verify_state: bool = True,
    runner_config: dict | None = None,
    services_root: str | Path | None = None,
) -> dict[str, dict]:
    from bpack.http_runner import run_http
    from bpack.kafka_runner import run_kafka

    trace_list = list(traces)
    if not trace_list:
        return {}

    groups: dict[str, list[Trace]] = {}
    for trace in trace_list:
        proto = resolve_trace_protocol(trace, boundary, runner_config)
        groups.setdefault(proto, []).append(trace)

    actuals: dict[str, dict] = {}
    for proto, group in groups.items():
        if proto == "kafka":
            actuals.update(run_kafka(
                source,
                group,
                root,
                boundary=boundary,
                command_prefix=command_prefix,
                timeout=timeout,
                env=env,
                verify_state=verify_state,
                runner_config=runner_config,
                services_root=services_root,
            ))
        elif proto == "http":
            actuals.update(run_http(
                source,
                group,
                root,
                boundary=boundary,
                command_prefix=command_prefix,
                timeout=timeout,
                env=env,
                verify_state=verify_state,
                runner_config=runner_config,
                services_root=services_root,
            ))
        elif proto == "cli":
            actuals.update(run_cli(
                source,
                group,
                root,
                boundary=boundary,
                command_prefix=command_prefix,
                timeout=timeout,
                env=env,
                verify_state=verify_state,
                runner_config=runner_config,
                services_root=services_root,
            ))
        else:
            raise RunnerError(f"unsupported upstream protocol: {proto!r}")
    return actuals
