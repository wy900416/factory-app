"""Deterministic per-trace downstream HTTP stub replay (`mode: outside`)."""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from bpack.corpus import Trace


def http_downstream_faces(boundary: dict | None) -> list[dict]:
    """Return declared `faces.downstream` entries with `kind == 'http'`."""
    if not isinstance(boundary, dict):
        return []
    faces = (boundary.get("faces") or {}).get("downstream") or []
    return [
        face
        for face in faces
        if isinstance(face, dict)
        and face.get("kind") == "http"
        and isinstance(face.get("name"), str)
        and face["name"].strip()
        and isinstance(face.get("base_url_env"), str)
        and face["base_url_env"].strip()
    ]


def _read_chunked(rfile) -> bytes:
    chunks: list[bytes] = []
    while True:
        line = rfile.readline()
        if not line:
            break
        size_token = line.split(b";", 1)[0].strip()
        if not size_token:
            continue
        size = int(size_token, 16)
        if size == 0:
            while True:
                trailer = rfile.readline()
                if not trailer or trailer in (b"\r\n", b"\n"):
                    break
            break
        chunks.append(rfile.read(size))
        rfile.readline()
    return b"".join(chunks)


def _matches_stub(stub: dict, service: str, method: str, path: str, headers, body: str) -> bool:
    if stub.get("service") != service:
        return False
    match = stub.get("match") or {}
    if "method" in match and str(match["method"]).upper() != method.upper():
        return False
    if "path" in match and str(match["path"]) != path:
        return False
    if "body" in match and str(match["body"]) != body:
        return False
    expected_headers = match.get("headers") or {}
    for key, expected in expected_headers.items():
        actual = headers.get(str(key))
        if actual is None or actual != str(expected):
            return False
    return True


class _ReplayHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class ReplayContext:
    """Context manager running ephemeral localhost HTTP stubs for one trace."""

    def __init__(self, boundary: dict | None, trace: Trace):
        self._faces = http_downstream_faces(boundary)
        self._stubs = [dict(stub) for stub in (trace.downstream or [])]
        self._consumed = [False] * len(self._stubs)
        self._calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._servers: list[_ReplayHTTPServer] = []
        self._threads: list[threading.Thread] = []
        self.env: dict[str, str] = {}

    def recorded_calls(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(call) for call in self._calls]

    def _next_stub(self, service: str, method: str, path: str, headers, body: str) -> dict | None:
        with self._lock:
            for index, stub in enumerate(self._stubs):
                if self._consumed[index] and not stub.get("repeat"):
                    continue
                if _matches_stub(stub, service, method, path, headers, body):
                    if not stub.get("repeat"):
                        self._consumed[index] = True
                    return stub
        return None

    def _record_call(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self._calls.append(entry)

    def _make_handler(self, face: dict):
        service = str(face["name"])
        record_headers = tuple(str(h) for h in (face.get("record_headers") or ()))
        ctx = self

        class StubHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def _read_body(self) -> str:
                transfer = self.headers.get("Transfer-Encoding", "")
                if "chunked" in transfer.lower():
                    raw = _read_chunked(self.rfile)
                else:
                    length_raw = self.headers.get("Content-Length")
                    length = int(length_raw) if length_raw and length_raw.isdigit() else 0
                    raw = self.rfile.read(length) if length > 0 else b""
                return raw.decode("utf-8", errors="replace")

            def _handle(self) -> None:
                method = self.command.upper()
                body_text = self._read_body()
                entry: dict[str, Any] = {
                    "service": service,
                    "method": method,
                    "path": self.path,
                    "body": body_text,
                }
                if record_headers:
                    entry["headers"] = {
                        name.lower(): self.headers.get(name, "")
                        for name in sorted(record_headers, key=str.lower)
                    }
                ctx._record_call(entry)
                stub = ctx._next_stub(service, method, self.path, self.headers, body_text)
                if stub is None:
                    payload = json.dumps(
                        {
                            "error": "stub_miss",
                            "service": service,
                            "method": method,
                            "path": self.path,
                        },
                        sort_keys=True,
                    ).encode("utf-8")
                    self._send_bytes(599, {"Content-Type": "application/json"}, payload)
                    return

                respond = stub.get("respond") or {}
                delay_ms = respond.get("delay_ms", 0)
                if delay_ms:
                    ctx._stop_event.wait(float(delay_ms) / 1000.0)
                if respond.get("fault") == "close":
                    self.close_connection = True
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return
                status = int(respond.get("status", 200))
                headers = {str(k): str(v) for k, v in (respond.get("headers") or {}).items()}
                body = str(respond.get("body", "")).encode("utf-8")
                self._send_bytes(status, headers, body)

            def _send_bytes(self, status: int, headers: dict[str, str], payload: bytes) -> None:
                try:
                    self.send_response(status)
                    has_length = False
                    has_conn = False
                    for key, value in headers.items():
                        lower = key.lower()
                        if lower == "content-length":
                            has_length = True
                        elif lower == "connection":
                            has_conn = True
                        self.send_header(key, value)
                    if not has_length:
                        self.send_header("Content-Length", str(len(payload)))
                    if not has_conn:
                        self.send_header("Connection", "close")
                    self.end_headers()
                    if self.command.upper() != "HEAD" and payload:
                        self.wfile.write(payload)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    self.close_connection = True

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle

        return StubHandler

    def __enter__(self) -> dict[str, str]:
        self._stop_event.clear()
        self.env = {}
        try:
            for face in self._faces:
                server = _ReplayHTTPServer(("127.0.0.1", 0), self._make_handler(face))
                port = server.server_address[1]
                thread = threading.Thread(
                    target=server.serve_forever,
                    kwargs={"poll_interval": 0.005},
                    daemon=True,
                )
                self._servers.append(server)
                self._threads.append(thread)
                thread.start()
                self.env[str(face["base_url_env"])] = f"http://127.0.0.1:{port}"
        except Exception:
            self.__exit__(None, None, None)
            raise
        return dict(self.env)

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop_event.set()
        for server in self._servers:
            try:
                server.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                server.server_close()
            except Exception:  # noqa: BLE001
                pass
        for thread in self._threads:
            thread.join(timeout=2.0)
        self._servers.clear()
        self._threads.clear()
