"""Execute CLI or HTTP traces in deterministic, allowlisted environments."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path

from bpack.corpus import Trace
from bpack.kafka_broker import KafkaReplayContext, kafka_downstream_faces
from bpack.replay import ReplayContext, http_downstream_faces
from bpack.state import SeedCache, inside_stores, observe_state, prepare_trace_workspace

DEFAULT_TIMEOUT_SECONDS = 60.0

ENV_ALLOWLIST = (
    "PATH", "HOME", "USERPROFILE", "TMPDIR", "TEMP", "TMP",
    "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    "PYTHONIOENCODING", "PYTHONHASHSEED", "PYTHONUTF8",
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
)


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


def _resolve_max_workers(count: int, max_workers: int | None) -> int:
    if count <= 1:
        return 1
    if max_workers is not None:
        return max(1, min(count, int(max_workers)))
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
    max_workers: int | None = None,
) -> dict[str, dict]:
    if timeout is not None and timeout <= 0:
        raise RunnerError("timeout must be positive or None")
    trace_list = list(traces)
    base = Path(root).resolve()
    source = Path(source).resolve()
    prefix = [sys.executable] if command_prefix is None else [str(item) for item in command_prefix]
    if command_prefix is not None and any(not item for item in prefix):
        raise RunnerError("command_prefix entries must be non-empty strings")
    environment = build_env(env)
    has_inside = bool(inside_stores(boundary))
    has_downstream = bool(http_downstream_faces(boundary))
    has_kafka_downstream = bool(kafka_downstream_faces(boundary))
    workers = _resolve_max_workers(len(trace_list), max_workers)
    batch_verify = verify_state and not has_inside and workers > 1

    def _run_one(trace: Trace, seed_cache: SeedCache | None) -> dict:
        argv = trace.inbound.get("argv") if isinstance(trace.inbound, dict) else None
        if not isinstance(argv, list) or not argv:
            raise RunnerError(f"trace {trace.id}: inbound.argv must be a non-empty list")
        replay = ReplayContext(boundary, trace) if has_downstream else None
        kafka_replay = KafkaReplayContext(boundary, trace) if has_kafka_downstream else None
        check_local_state = verify_state and not batch_verify
        with (
            prepare_trace_workspace(trace, base, boundary, seed_cache=seed_cache) as work_dir,
            (replay if replay is not None else nullcontext({})) as replay_env,
            (kafka_replay if kafka_replay is not None else nullcontext({})) as kafka_env,
        ):
            trace_env = dict(environment)
            if replay_env:
                trace_env.update(replay_env)
            if kafka_env:
                trace_env.update(kafka_env)
            try:
                before = state_fingerprint(trace, work_dir) if check_local_state else None
            except OSError as exc:
                raise RunnerError(
                    f"trace {trace.id}: cannot fingerprint read-only state: {exc}"
                ) from exc
            try:
                proc = subprocess.run(
                    [*prefix, str(source), *[str(a) for a in argv]],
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
            if replay is not None or kafka_replay is not None:
                downstream_obs = []
                if replay is not None:
                    downstream_obs.extend(replay.recorded_calls())
                if kafka_replay is not None:
                    downstream_obs.extend(kafka_replay.recorded_messages())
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
) -> dict[str, dict]:
    from bpack.http_runner import is_http_boundary, run_http
    from bpack.kafka_runner import is_kafka_boundary, run_kafka

    if is_kafka_boundary(boundary, runner_config):
        return run_kafka(
            source,
            traces,
            root,
            boundary=boundary,
            command_prefix=command_prefix,
            timeout=timeout,
            env=env,
            verify_state=verify_state,
            runner_config=runner_config,
        )
    if is_http_boundary(boundary, runner_config):
        return run_http(
            source,
            traces,
            root,
            boundary=boundary,
            command_prefix=command_prefix,
            timeout=timeout,
            env=env,
            verify_state=verify_state,
            runner_config=runner_config,
        )
    return run_cli(
        source,
        traces,
        root,
        boundary=boundary,
        command_prefix=command_prefix,
        timeout=timeout,
        env=env,
        verify_state=verify_state,
    )
