"""Execute HTTP service traces (`faces.upstream[].protocol: http`)."""

from __future__ import annotations

import http.client
import json
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from bpack.kafka_broker import KafkaReplayContext, kafka_downstream_faces
from bpack.replay import ReplayContext, http_downstream_faces
from bpack.state import SeedCache, inside_stores, observe_state, prepare_trace_workspace
from bpack.tcp_replay import TcpReplayContext, tcp_downstream_faces

DEFAULT_STARTUP_TIMEOUT_SECONDS = 5.0
DEFAULT_REQUEST_TIMEOUT_SECONDS = 60.0
DEFAULT_PORT_ENV = "PORT"
_PORT_LOCK = threading.Lock()


def is_http_boundary(
    boundary: dict | None,
    runner_config: dict | None = None,
) -> bool:
    if isinstance(runner_config, dict) and runner_config.get("protocol"):
        return str(runner_config["protocol"]).strip().lower() == "http"
    if not isinstance(boundary, dict):
        return False
    upstream = (boundary.get("faces") or {}).get("upstream") or []
    return any(
        isinstance(face, dict) and str(face.get("protocol") or "").lower() == "http"
        for face in upstream
    )


def _find_free_port() -> int:
    with _PORT_LOCK:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])


def _read_pipe(stream, limit: int = 500) -> str:
    if stream is None:
        return ""
    try:
        data = stream.read()
    except Exception:  # noqa: BLE001
        return ""
    return (data or "").strip()[:limit]


def _close_pipes(proc: subprocess.Popen) -> None:
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass


def _terminate_process(proc: subprocess.Popen, timeout: float = 3.0) -> None:
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3.0)
    finally:
        _close_pipes(proc)


def _wait_until_ready(
    host: str,
    port: int,
    proc: subprocess.Popen,
    *,
    trace_id: str,
    health_path: str | None,
    startup_timeout: float,
) -> None:
    from bpack.runner import RunnerError

    deadline = time.monotonic() + startup_timeout
    delays = (0.005, 0.01, 0.01, 0.02, 0.02, 0.05, 0.1)
    attempt = 0
    while True:
        code = proc.poll()
        if code is not None:
            stderr = _read_pipe(proc.stderr)
            stdout = _read_pipe(proc.stdout)
            detail = stderr or stdout or "no output"
            raise RunnerError(
                f"trace {trace_id}: HTTP server exited before ready (code {code}): {detail}"
            )
        if health_path:
            conn = None
            try:
                conn = http.client.HTTPConnection(host, port, timeout=1.0)
                conn.request("GET", health_path)
                resp = conn.getresponse()
                resp.read()
                if resp.status < 500:
                    return
            except (OSError, http.client.HTTPException):
                pass
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass
        else:
            try:
                with socket.create_connection((host, port), timeout=0.5):
                    return
            except OSError:
                pass
        if time.monotonic() >= deadline:
            raise RunnerError(
                f"trace {trace_id}: HTTP server did not become ready within {startup_timeout:g}s"
            )
        delay = delays[min(attempt, len(delays) - 1)]
        attempt += 1
        time.sleep(min(delay, max(0.0, deadline - time.monotonic())))


def _execute_request(
    host: str,
    port: int,
    req: dict,
    *,
    trace_id: str,
    timeout: float,
) -> dict[str, Any]:
    from bpack.runner import RunnerError

    if not isinstance(req, dict):
        raise RunnerError(f"trace {trace_id}: HTTP request entry must be an object")
    method = req.get("method")
    path = req.get("path")
    if not isinstance(method, str) or not method.strip():
        raise RunnerError(f"trace {trace_id}: HTTP request missing non-empty `method`")
    if not isinstance(path, str) or not path.startswith("/"):
        raise RunnerError(f"trace {trace_id}: HTTP request `path` must start with '/'")

    headers = {str(k): str(v) for k, v in (req.get("headers") or {}).items()}
    raw_body = req.get("body")
    payload: bytes | None = None
    if raw_body is not None:
        if isinstance(raw_body, (dict, list)):
            payload = json.dumps(raw_body, sort_keys=True, ensure_ascii=False).encode("utf-8")
            if not any(k.lower() == "content-type" for k in headers):
                headers["Content-Type"] = "application/json"
        else:
            payload = str(raw_body).encode("utf-8")

    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(method.upper(), path, body=payload, headers=headers)
        resp = conn.getresponse()
        body_bytes = resp.read()
        resp_headers = {str(k).lower(): str(v) for k, v in resp.getheaders()}
        return {
            "status": resp.status,
            "headers": resp_headers,
            "body": body_bytes.decode("utf-8", errors="replace"),
        }
    except (OSError, http.client.HTTPException) as exc:
        raise RunnerError(
            f"trace {trace_id}: HTTP {method.upper()} {path} failed: {exc}"
        ) from exc
    finally:
        try:
            conn.close()
        except OSError:
            pass


def run_http(
    source: str | Path,
    traces,
    root: str | Path = ".",
    *,
    boundary: dict | None = None,
    command_prefix: Sequence[str] | None = None,
    timeout: float | None = DEFAULT_REQUEST_TIMEOUT_SECONDS,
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
    req_timeout = DEFAULT_REQUEST_TIMEOUT_SECONDS if timeout is None else float(timeout)
    cfg = runner_config if isinstance(runner_config, dict) else {}
    serve_args = list(cfg.get("serve_args") or ())
    port_env = str(cfg.get("port_env") or DEFAULT_PORT_ENV)
    health_path = cfg.get("health_path")
    startup_timeout = float(cfg.get("startup_timeout") or DEFAULT_STARTUP_TIMEOUT_SECONDS)
    if startup_timeout <= 0:
        raise RunnerError("startup_timeout must be positive")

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
    has_downstream = bool(http_downstream_faces(boundary))
    has_kafka_downstream = bool(kafka_downstream_faces(boundary))
    has_tcp_downstream = bool(tcp_downstream_faces(boundary))
    host = "127.0.0.1"
    workers = _resolve_max_workers(len(trace_list), max_workers, cfg)
    batch_verify = verify_state and not has_inside and workers > 1

    def _run_one(trace, seed_cache: SeedCache | None) -> dict:
        inbound = trace.inbound if isinstance(trace.inbound, dict) else None
        if inbound is None:
            raise RunnerError(f"trace {trace.id}: inbound must be an object")
        is_multi = "requests" in inbound
        if is_multi:
            requests = inbound["requests"]
            if not isinstance(requests, list) or not requests:
                raise RunnerError(f"trace {trace.id}: inbound.requests must be a non-empty list")
        else:
            requests = [inbound]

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
            try:
                before = state_fingerprint(trace, work_dir) if check_local_state else None
            except OSError as exc:
                raise RunnerError(
                    f"trace {trace.id}: cannot fingerprint read-only state: {exc}"
                ) from exc

            port = _find_free_port()
            expanded_args = [
                str(arg).replace("{port}", str(port)).replace("{host}", host)
                for arg in [*serve_args, *scenario_args]
            ]
            trace_env = dict(environment)
            if scenario_env:
                trace_env.update(scenario_env)
            if replay_env:
                trace_env.update(replay_env)
            if kafka_env:
                trace_env.update(kafka_env)
            if tcp_env:
                trace_env.update(tcp_env)
            trace_env["HOST"] = host
            trace_env[port_env] = str(port)

            svc_ctx = (
                ExternalServicesContext(
                    services_spec, root=svc_base, base_env=trace_env,
                    service_overrides=svc_overrides, trace_id=trace.id,
                )
                if services_spec
                else nullcontext({})
            )
            responses: list[dict[str, Any]] = []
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
                    _wait_until_ready(
                        host,
                        port,
                        proc,
                        trace_id=trace.id,
                        health_path=str(health_path) if health_path else None,
                        startup_timeout=startup_timeout,
                    )
                    for req in requests:
                        responses.append(
                            _execute_request(
                                host, port, req, trace_id=trace.id, timeout=req_timeout,
                            )
                        )
                finally:
                    _terminate_process(proc)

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

            observation: dict[str, Any] = {"response": responses[-1]}
            if is_multi:
                observation["responses"] = responses
            if has_inside:
                observation["state"] = observe_state(work_dir, boundary)
            if replay is not None or kafka_replay is not None or tcp_replay is not None:
                downstream_obs: list[dict[str, Any]] = []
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
