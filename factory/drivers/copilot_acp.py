"""M4 Copilot ACP (Agent Client Protocol) driver over stdio JSON-RPC 2.0.

Note (D3): ACP permission callbacks are treated strictly as defense-in-depth,
never as the security boundary. L2 protected-path diff checks and L3 trusted
`bp gate` remain authoritative.
"""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any, Sequence

from factory.drivers.base import AgentResult, AgentTask, filter_env, wrap_with_bwrap


def _touches_protected(params: dict[str, Any], protected_paths: Sequence[str], workdir: Path) -> bool:
    """Best-effort check whether an ACP permission request targets a protected path."""
    if not protected_paths:
        return False
    candidates: list[str] = []
    for key in ("path", "file", "filePath", "uri"):
        val = params.get(key)
        if isinstance(val, str) and val:
            candidates.append(val)
    tool_call = params.get("toolCall")
    if isinstance(tool_call, dict):
        for loc in tool_call.get("locations") or []:
            if isinstance(loc, dict) and isinstance(loc.get("path"), str):
                candidates.append(loc["path"])
        raw_input = tool_call.get("rawInput")
        if isinstance(raw_input, dict):
            for key in ("path", "file", "filePath", "target"):
                val = raw_input.get(key)
                if isinstance(val, str) and val:
                    candidates.append(val)

    wd = workdir.resolve()
    for raw in candidates:
        cleaned = raw.removeprefix("file://")
        p = Path(cleaned)
        if p.is_absolute():
            try:
                rel = p.resolve().relative_to(wd).as_posix()
            except ValueError:
                rel = cleaned.replace("\\", "/")
        else:
            rel = PurePosixPath(cleaned.replace("\\", "/")).as_posix()
        for prot in protected_paths:
            norm = prot.strip().replace("\\", "/").rstrip("/")
            if rel == norm or rel.startswith(norm + "/"):
                return True
    return False


class CopilotAcpDriver:
    """JSON-RPC 2.0 client for `copilot --acp` over stdio."""

    name = "copilot-acp"
    vendor = "github"

    def __init__(
        self,
        *,
        executable: str = "copilot",
        extra_args: Sequence[str] = (),
        options: dict[str, Any] | None = None,
    ) -> None:
        opts = options or {}
        self.executable = str(opts.get("executable") or executable)
        raw_extra = opts.get("extra_args", extra_args)
        self.extra_args = tuple(str(x) for x in raw_extra) if raw_extra else ()

    def build_command(self) -> list[str]:
        return [self.executable, "--acp", *self.extra_args]

    def _send(self, proc: subprocess.Popen[str], message: dict[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def _handle_server_request(
        self,
        proc: subprocess.Popen[str],
        msg: dict[str, Any],
        task: AgentTask,
        events: list[str],
    ) -> None:
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "session/request_permission":
            denied = _touches_protected(params, task.tool_policy.read_only_paths, task.workdir)
            events.append(f"[permission] method={method} denied={denied}")
            options = params.get("options") or []
            chosen_id = None
            want_kind = "reject_once" if denied else "allow_once"
            for opt in options:
                if isinstance(opt, dict) and opt.get("kind") == want_kind:
                    chosen_id = opt.get("optionId")
                    break
            outcome = (
                {"outcome": "cancelled"}
                if denied and chosen_id is None
                else {"outcome": "selected", "optionId": chosen_id or ("reject" if denied else "allow")}
            )
            self._send(proc, {"jsonrpc": "2.0", "id": req_id, "result": {"outcome": outcome}})
        else:
            self._send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"unsupported client method: {method}"},
                },
            )

    def _start_reader(self, proc: subprocess.Popen[str]) -> tuple[queue.Queue[str | None], threading.Thread]:
        assert proc.stdout is not None
        out_q: queue.Queue[str | None] = queue.Queue()

        def _reader() -> None:
            try:
                assert proc.stdout is not None
                for line in iter(proc.stdout.readline, ""):
                    out_q.put(line)
            except Exception:  # noqa: BLE001
                pass
            finally:
                out_q.put(None)

        thread = threading.Thread(target=_reader, daemon=True)
        thread.start()
        return out_q, thread

    def _rpc_call(
        self,
        proc: subprocess.Popen[str],
        out_q: queue.Queue[str | None],
        req_id: int,
        method: str,
        params: dict[str, Any],
        task: AgentTask,
        events: list[str],
        chunks: list[str],
        deadline: float,
    ) -> dict[str, Any]:
        assert proc.stdout is not None
        self._send(proc, {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"ACP request {method} timed out after {task.timeout_s}s")
            try:
                line = out_q.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError(f"ACP request {method} timed out after {task.timeout_s}s") from exc
            if line is None:
                raise EOFError(f"ACP server closed stdout while waiting for {method}")
            raw = line.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                events.append(f"[non-json] {raw}")
                continue
            if not isinstance(msg, dict):
                continue

            if "method" in msg and "id" in msg:
                self._handle_server_request(proc, msg, task, events)
                continue

            if msg.get("method") == "session/update":
                update = (msg.get("params") or {}).get("update") or {}
                if isinstance(update, dict):
                    content = update.get("content")
                    if isinstance(content, dict) and isinstance(content.get("text"), str):
                        chunks.append(content["text"])
                    elif isinstance(update.get("text"), str):
                        chunks.append(update["text"])
                events.append(f"[update] {raw}")
                continue

            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"ACP {method} error: {msg['error']}")
                result = msg.get("result")
                return result if isinstance(result, dict) else {}

    def run(self, task: AgentTask) -> AgentResult:
        transcript_path = task.transcript_path or (task.workdir / f".factory-transcript-{task.role}.log")
        transcript_path.parent.mkdir(parents=True, exist_ok=True)

        cmd = self.build_command()
        if task.tool_policy.sandbox == "bwrap":
            cmd = wrap_with_bwrap(
                cmd,
                task.workdir,
                task.tool_policy.read_only_paths,
                masked_paths=task.tool_policy.masked_paths,
            )
        env = filter_env(task.env, allowlist=task.env_allowlist)

        started = time.monotonic()
        deadline = started + task.timeout_s
        events: list[str] = []
        chunks: list[str] = []
        exit_code = 1
        summary = ""
        usage: dict[str, Any] | None = None
        proc: subprocess.Popen[str] | None = None

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(task.workdir),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            out_q, _reader_thread = self._start_reader(proc)
            self._rpc_call(
                proc,
                out_q,
                1,
                "initialize",
                {"protocolVersion": 1, "clientCapabilities": {}},
                task,
                events,
                chunks,
                deadline,
            )
            session = self._rpc_call(
                proc,
                out_q,
                2,
                "session/new",
                {"cwd": str(task.workdir), "mcpServers": []},
                task,
                events,
                chunks,
                deadline,
            )
            session_id = str(session.get("sessionId") or "")
            if not session_id:
                raise RuntimeError(f"ACP session/new returned no sessionId: {session}")
            prompt_result = self._rpc_call(
                proc,
                out_q,
                3,
                "session/prompt",
                {"sessionId": session_id, "prompt": [{"type": "text", "text": task.prompt}]},
                task,
                events,
                chunks,
                deadline,
            )
            if isinstance(prompt_result.get("usage"), dict):
                usage = prompt_result["usage"]
            exit_code = 0
            summary = "".join(chunks).strip() or str(prompt_result.get("stopReason") or "completed")
        except FileNotFoundError as exc:
            exit_code = 127
            summary = f"{self.name}: executable not found: {exc}"
            events.append(f"[error] {summary}")
        except TimeoutError as exc:
            exit_code = 124
            summary = str(exc)
            events.append(f"[timeout] {summary}")
        except Exception as exc:  # noqa: BLE001
            exit_code = 1
            summary = f"{self.name}: {exc}"
            events.append(f"[error] {summary}")
        finally:
            stderr_text = ""
            if proc is not None:
                try:
                    proc.terminate()
                    _, stderr_text = proc.communicate(timeout=3)
                except Exception:  # noqa: BLE001
                    proc.kill()
                    try:
                        proc.wait(timeout=2)
                    except Exception:  # noqa: BLE001
                        pass
                    if proc.stderr is not None:
                        try:
                            stderr_text = proc.stderr.read()
                        except Exception:  # noqa: BLE001
                            stderr_text = ""
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
            duration_s = round(time.monotonic() - started, 3)
            transcript = "\n".join(
                [
                    f"# driver: {self.name}",
                    f"# role: {task.role}",
                    f"# workdir: {task.workdir}",
                    f"# exit_code: {exit_code}",
                    f"# duration_s: {duration_s}",
                    "",
                    "## events",
                    *events,
                    "",
                    "## streamed_text",
                    "".join(chunks),
                    "",
                    "## stderr",
                    stderr_text,
                    "",
                ]
            )
            transcript_path.write_text(transcript, encoding="utf-8", newline="\n")

        return AgentResult(
            exit_code=exit_code,
            transcript_path=transcript_path,
            summary=summary[-1000:] if len(summary) > 1000 else summary,
            duration_s=duration_s,
            usage=usage,
        )
