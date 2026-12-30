"""External dependency / simulator lifecycle management for `runner.yaml` `services:`.

Starts declared helper processes (e.g. existing HTTP/TCP/Kafka simulators) before
trace or integration-test execution, waits for TCP/HTTP readiness, injects allocated
ports and URLs into the application environment, and tears down every started
process in reverse order even on startup failure or timeout.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path
from typing import Any, Mapping, Sequence

from bpack.http_runner import _find_free_port, _terminate_process, _wait_until_ready

DEFAULT_SERVICE_STARTUP_TIMEOUT = 15.0
DEFAULT_SERVICE_STOP_TIMEOUT = 3.0


def validate_services(raw_services: Any, where: str) -> list[str]:
    """Validate `runner.yaml` `services:` entries."""
    if raw_services is None:
        return []
    if not isinstance(raw_services, list):
        return [f"{where}: `services` must be a list of service mappings"]
    errors: list[str] = []
    seen_names: set[str] = set()
    for idx, entry in enumerate(raw_services):
        item_where = f"{where}: services[{idx}]"
        if not isinstance(entry, dict):
            errors.append(f"{item_where} must be a mapping")
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            errors.append(f"{item_where}: missing non-empty `name`")
        elif name.strip() in seen_names:
            errors.append(f"{item_where}: duplicate service name {name!r}")
        else:
            seen_names.add(name.strip())

        cmd = entry.get("command")
        if isinstance(cmd, str):
            if not cmd.strip() or not shlex.split(cmd):
                errors.append(f"{item_where}: `command` must not be empty")
        elif isinstance(cmd, list):
            if not cmd or not all(isinstance(x, str) and x.strip() for x in cmd):
                errors.append(f"{item_where}: `command` list must contain non-empty strings")
        else:
            errors.append(f"{item_where}: `command` must be a non-empty list or string")

        for env_key in ("port_env", "url_env", "health_path"):
            val = entry.get(env_key)
            if val is not None and (not isinstance(val, str) or not val.strip()):
                errors.append(f"{item_where}: `{env_key}` must be a non-empty string")
        if "cwd" in entry and entry["cwd"] is not None:
            cwd = entry["cwd"]
            if not isinstance(cwd, str) or not cwd.strip():
                errors.append(f"{item_where}: `cwd` must be a non-empty relative path")
            elif Path(cwd).is_absolute() or ".." in Path(cwd).parts:
                errors.append(f"{item_where}: `cwd` must stay inside workspace root: {cwd!r}")
        if "env" in entry and entry["env"] is not None:
            if not isinstance(entry["env"], dict):
                errors.append(f"{item_where}: `env` must be a mapping")
        for timeout_key in ("startup_timeout", "stop_timeout"):
            tval = entry.get(timeout_key)
            if tval is not None and (isinstance(tval, bool) or not isinstance(tval, (int, float)) or tval <= 0):
                errors.append(f"{item_where}: `{timeout_key}` must be a positive number")
    return errors


def resolve_scenario_config(
    trace_env: Mapping[str, Any] | None,
    runner_config: Mapping[str, Any] | None,
) -> tuple[dict[str, str], list[str], dict[str, Any]]:
    """Merge scenario-specific env vars, extra CLI args, and service overrides.

    Precedence (lowest -> highest):
      1. `runner.yaml` `env`
      2. `runner.yaml` `scenarios[trace.env.scenario]`
      3. `trace.env.env` / `trace.env.args` / `trace.env.services`
    """
    cfg = runner_config if isinstance(runner_config, Mapping) else {}
    t_env = trace_env if isinstance(trace_env, Mapping) else {}

    merged_env: dict[str, str] = {}
    extra_args: list[str] = []
    service_overrides: dict[str, Any] = {}

    base_runner_env = cfg.get("env")
    if isinstance(base_runner_env, Mapping):
        for k, v in base_runner_env.items():
            merged_env[str(k)] = str(v)

    scenario_name = t_env.get("scenario")
    scenarios = cfg.get("scenarios")
    if isinstance(scenario_name, str) and scenario_name.strip() and isinstance(scenarios, Mapping):
        profile = scenarios.get(scenario_name.strip())
        if isinstance(profile, Mapping):
            prof_env = profile.get("env")
            if isinstance(prof_env, Mapping):
                for k, v in prof_env.items():
                    merged_env[str(k)] = str(v)
            prof_args = profile.get("args")
            if isinstance(prof_args, list):
                extra_args.extend(str(a) for a in prof_args)
            prof_svcs = profile.get("services")
            if isinstance(prof_svcs, Mapping):
                service_overrides.update(prof_svcs)

    per_trace_env = t_env.get("env")
    if isinstance(per_trace_env, Mapping):
        for k, v in per_trace_env.items():
            merged_env[str(k)] = str(v)

    per_trace_args = t_env.get("args")
    if isinstance(per_trace_args, list):
        extra_args.extend(str(a) for a in per_trace_args)

    per_trace_svcs = t_env.get("services")
    if isinstance(per_trace_svcs, Mapping):
        service_overrides.update(per_trace_svcs)

    return merged_env, extra_args, service_overrides


class ExternalServicesContext:
    """Context manager starting and stopping declared external simulator processes."""

    def __init__(
        self,
        services: Sequence[dict[str, Any]] | None,
        *,
        root: str | Path,
        base_env: Mapping[str, str],
        service_overrides: Mapping[str, Any] | None = None,
        trace_id: str = "service",
    ) -> None:
        self._services = [dict(s) for s in (services or ()) if isinstance(s, dict)]
        self._root = Path(root).resolve()
        self._base_env = dict(base_env)
        self._overrides = dict(service_overrides or {})
        self._trace_id = trace_id
        self._started: list[tuple[str, subprocess.Popen, float]] = []
        self.env: dict[str, str] = {}

    def _expand(self, text: str, mapping: dict[str, str]) -> str:
        out = text
        for key, value in mapping.items():
            out = out.replace("{" + key + "}", value)
        return out

    def _normalize_cmd(self, raw_cmd: Any) -> list[str]:
        if isinstance(raw_cmd, str):
            return shlex.split(raw_cmd)
        return [str(x) for x in raw_cmd]

    def __enter__(self) -> dict[str, str]:
        from bpack.runner import RunnerError

        if not self._services:
            return {}

        host = "127.0.0.1"
        try:
            for spec in self._services:
                name = str(spec["name"]).strip()
                override = self._overrides.get(name)
                if override is False:
                    continue
                if isinstance(override, Mapping) and override.get("enabled") is False:
                    continue

                raw_cmd = spec["command"]
                cmd_tokens = self._normalize_cmd(raw_cmd)
                port_env = str(spec.get("port_env") or "").strip() or None
                url_env = str(spec.get("url_env") or "").strip() or None
                health_path = str(spec.get("health_path") or "").strip() or None
                needs_port = (
                    bool(port_env)
                    or bool(url_env)
                    or bool(health_path)
                    or any("{port}" in tok for tok in cmd_tokens)
                )
                port = _find_free_port() if needs_port else None
                fmt = {"host": host, "port": str(port) if port is not None else ""}

                expanded_cmd = [self._expand(tok, fmt) for tok in cmd_tokens]
                svc_cwd_raw = spec.get("cwd")
                if svc_cwd_raw:
                    svc_cwd = (self._root / str(svc_cwd_raw)).resolve()
                    try:
                        svc_cwd.relative_to(self._root)
                    except ValueError as exc:
                        raise RunnerError(
                            f"service {name!r}: cwd {svc_cwd_raw!r} escapes {self._root}"
                        ) from exc
                else:
                    svc_cwd = self._root

                if not svc_cwd.is_dir():
                    raise RunnerError(f"service {name!r}: cwd does not exist: {svc_cwd}")

                svc_env = dict(self._base_env)
                for src_env in (spec.get("env"), override.get("env") if isinstance(override, Mapping) else None):
                    if isinstance(src_env, Mapping):
                        for k, v in src_env.items():
                            svc_env[str(k)] = self._expand(str(v), fmt)
                if port_env and port is not None:
                    svc_env[port_env] = str(port)
                    self.env[port_env] = str(port)
                if url_env and port is not None:
                    url_val = f"http://{host}:{port}"
                    svc_env[url_env] = url_val
                    self.env[url_env] = url_val

                # Expose URL/port to app env cleanly; service process itself starts now.
                startup_timeout = float(spec.get("startup_timeout") or DEFAULT_SERVICE_STARTUP_TIMEOUT)
                stop_timeout = float(spec.get("stop_timeout") or DEFAULT_SERVICE_STOP_TIMEOUT)
                try:
                    proc = subprocess.Popen(
                        expanded_cmd,
                        cwd=str(svc_cwd),
                        env=svc_env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
                except OSError as exc:
                    raise RunnerError(
                        f"trace {self._trace_id}: could not start service {name!r}: {exc}"
                    ) from exc

                self._started.append((name, proc, stop_timeout))

                ready_tcp = spec.get("ready_tcp")
                should_wait = (
                    (ready_tcp is True)
                    or (health_path is not None)
                    or (port is not None and ready_tcp is not False)
                )
                if should_wait and port is not None:
                    _wait_until_ready(
                        host,
                        port,
                        proc,
                        trace_id=f"{self._trace_id}:{name}",
                        health_path=health_path,
                        startup_timeout=startup_timeout,
                    )
            return dict(self.env)
        except Exception:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, exc_type, exc, tb) -> None:
        while self._started:
            _name, proc, stop_timeout = self._started.pop()
            _terminate_process(proc, timeout=stop_timeout)
