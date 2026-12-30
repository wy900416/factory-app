"""Execute Kafka consumer/worker traces (`faces.upstream[].protocol: kafka`)."""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from bpack.http_runner import _close_pipes, _terminate_process
from bpack.kafka_broker import (
    KafkaReplayContext,
    MockKafkaBroker,
    kafka_downstream_faces,
)
from bpack.replay import ReplayContext, http_downstream_faces
from bpack.state import SeedCache, inside_stores, observe_state, prepare_trace_workspace
from bpack.tcp_replay import TcpReplayContext, tcp_downstream_faces

DEFAULT_BOOTSTRAP_ENV = "KAFKA_BOOTSTRAP_SERVERS"
DEFAULT_DRAIN_TIMEOUT_SECONDS = 5.0
DEFAULT_SETTLE_MS = 150.0
DEFAULT_TIMEOUT_SECONDS = 60.0
EXIT_MODES = frozenset({"auto", "batch", "daemon"})


def is_kafka_boundary(
    boundary: dict | None,
    runner_config: dict | None = None,
) -> bool:
    if isinstance(runner_config, dict) and runner_config.get("protocol"):
        return str(runner_config["protocol"]).strip().lower() == "kafka"
    if not isinstance(boundary, dict):
        return False
    upstream = (boundary.get("faces") or {}).get("upstream") or []
    return any(
        isinstance(face, dict) and str(face.get("protocol") or "").lower() == "kafka"
        for face in upstream
    )


def _extract_inbound_messages(inbound: Any, trace_id: str) -> list[dict[str, Any]]:
    from bpack.runner import RunnerError

    if not isinstance(inbound, dict):
        raise RunnerError(f"trace {trace_id}: inbound must be an object")
    if "messages" in inbound:
        messages = inbound["messages"]
        if not isinstance(messages, list) or not messages:
            raise RunnerError(f"trace {trace_id}: inbound.messages must be a non-empty list")
    elif "topic" in inbound:
        messages = [inbound]
    else:
        raise RunnerError(f"trace {trace_id}: Kafka inbound must provide `messages` or `topic`")

    validated: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            raise RunnerError(f"trace {trace_id}: inbound.messages[{idx}] must be an object")
        topic = msg.get("topic")
        if not isinstance(topic, str) or not topic.strip():
            raise RunnerError(f"trace {trace_id}: inbound.messages[{idx}] missing non-empty `topic`")
        validated.append(msg)
    return validated


def run_kafka(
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
    from bpack.runner import (
        RunnerError,
        _changed_state,
        _check_batch_state_changes,
        _fingerprint_paths,
        _resolve_max_workers,
        build_env,
        state_fingerprint,
    )

    if timeout is not None and timeout <= 0:
        raise RunnerError("timeout must be positive or None")
    trace_list = list(traces)
    cfg = runner_config if isinstance(runner_config, dict) else {}
    serve_args = list(cfg.get("serve_args") or ())
    bootstrap_env = str(cfg.get("bootstrap_env") or DEFAULT_BOOTSTRAP_ENV)
    drain_timeout = float(cfg.get("drain_timeout") or DEFAULT_DRAIN_TIMEOUT_SECONDS)
    if drain_timeout <= 0:
        raise RunnerError("drain_timeout must be positive")
    settle_ms = float(cfg.get("settle_ms") if cfg.get("settle_ms") is not None else DEFAULT_SETTLE_MS)
    if settle_ms < 0:
        raise RunnerError("settle_ms must be non-negative")
    settle_s = settle_ms / 1000.0
    exit_mode = str(cfg.get("exit_mode") or "auto").lower()
    if exit_mode not in EXIT_MODES:
        raise RunnerError(f"exit_mode must be one of {sorted(EXIT_MODES)}, got {exit_mode!r}")

    base = Path(root).resolve()
    svc_base = Path(services_root).resolve() if services_root is not None else base
    source_path = Path(source).resolve()
    prefix = [sys.executable] if command_prefix is None else [str(item) for item in command_prefix]
    if command_prefix is not None and any(not item for item in prefix):
        raise RunnerError("command_prefix entries must be non-empty strings")

    from bpack.services import ExternalServicesContext, resolve_scenario_config

    environment = build_env(env)
    services_spec = cfg.get("services") if isinstance(cfg.get("services"), list) else ()
    has_inside = bool(inside_stores(boundary))
    has_http_downstream = bool(http_downstream_faces(boundary))
    has_kafka_downstream = bool(kafka_downstream_faces(boundary))
    has_tcp_downstream = bool(tcp_downstream_faces(boundary))
    workers = _resolve_max_workers(len(trace_list), max_workers, cfg)
    batch_verify = verify_state and not has_inside and workers > 1

    def _run_one(trace, seed_cache: SeedCache | None) -> dict:
        messages = _extract_inbound_messages(trace.inbound, trace.id)
        scenario_env, scenario_args, svc_overrides = resolve_scenario_config(trace.env, cfg)
        http_replay = ReplayContext(boundary, trace) if has_http_downstream else None
        tcp_replay = TcpReplayContext(boundary, trace) if has_tcp_downstream else None
        broker = MockKafkaBroker()
        check_local_state = verify_state and not batch_verify

        with (
            prepare_trace_workspace(trace, base, boundary, seed_cache=seed_cache) as work_dir,
            broker,
            (http_replay if http_replay is not None else nullcontext({})) as http_env,
            (tcp_replay if tcp_replay is not None else nullcontext({})) as tcp_env,
        ):
            broker.seed_messages(messages)
            kafka_replay = (
                KafkaReplayContext(boundary, trace, shared_brokers={bootstrap_env: broker})
                if has_kafka_downstream
                else None
            )
            with (kafka_replay if kafka_replay is not None else nullcontext({})) as kafka_env:
                try:
                    before = state_fingerprint(trace, work_dir) if check_local_state else None
                except OSError as exc:
                    raise RunnerError(
                        f"trace {trace.id}: cannot fingerprint read-only state: {exc}"
                    ) from exc

                bootstrap = broker.bootstrap_servers
                expanded_args = [
                    str(arg)
                    .replace("{bootstrap}", bootstrap)
                    .replace("{host}", broker.host)
                    .replace("{port}", str(broker.port))
                    for arg in [*serve_args, *scenario_args]
                ]
                trace_env = dict(environment)
                if scenario_env:
                    trace_env.update(scenario_env)
                if http_env:
                    trace_env.update(http_env)
                if kafka_env:
                    trace_env.update(kafka_env)
                if tcp_env:
                    trace_env.update(tcp_env)
                trace_env[bootstrap_env] = bootstrap

                svc_ctx = (
                    ExternalServicesContext(
                        services_spec, root=svc_base, base_env=trace_env,
                        service_overrides=svc_overrides, trace_id=trace.id,
                    )
                    if services_spec
                    else nullcontext({})
                )
                stdout_text = ""
                stderr_text = ""
                terminated_cleanly = False
                with svc_ctx as svc_env:
                    if svc_env:
                        trace_env.update(svc_env)
                    cmd = [*prefix, str(source_path), *expanded_args]
                    try:
                        proc = subprocess.Popen(
                            cmd,
                            cwd=work_dir,
                            env=trace_env,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                        )
                    except OSError as exc:
                        executable = prefix[0] if prefix else str(source_path)
                        raise RunnerError(
                            f"trace {trace.id}: could not start {executable}: {exc}"
                        ) from exc

                    try:
                        if exit_mode == "batch":
                            try:
                                stdout_text, stderr_text = proc.communicate(timeout=timeout)
                            except subprocess.TimeoutExpired as exc:
                                _terminate_process(proc)
                                raise RunnerError(
                                    f"trace {trace.id}: Kafka worker timed out after {timeout:g}s"
                                ) from exc
                        else:
                            deadline = time.monotonic() + drain_timeout
                            while True:
                                if proc.poll() is not None:
                                    stdout_text, stderr_text = proc.communicate()
                                    break
                                if broker.all_seeded_consumed() and broker.last_activity_age() >= settle_s:
                                    terminated_cleanly = True
                                    break
                                if time.monotonic() >= deadline:
                                    terminated_cleanly = True
                                    break
                                time.sleep(0.01)
                            if proc.poll() is None:
                                proc.terminate()
                                try:
                                    stdout_text, stderr_text = proc.communicate(timeout=3.0)
                                except subprocess.TimeoutExpired:
                                    proc.kill()
                                    stdout_text, stderr_text = proc.communicate(timeout=3.0)
                    finally:
                        if proc.poll() is None:
                            _terminate_process(proc)
                        else:
                            _close_pipes(proc)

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

                exit_code = 0 if terminated_cleanly else int(proc.returncode or 0)
                observation: dict[str, Any] = {
                    "exit_code": exit_code,
                    "produced": broker.produced_messages(),
                    "committed_offsets": broker.committed_offsets(),
                    "stdout": stdout_text,
                    "stderr": stderr_text,
                }
                if has_inside:
                    observation["state"] = observe_state(work_dir, boundary)
                if http_replay is not None or kafka_replay is not None or tcp_replay is not None:
                    downstream_obs: list[dict[str, Any]] = []
                    if http_replay is not None:
                        downstream_obs.extend(http_replay.recorded_calls())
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
