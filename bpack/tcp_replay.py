"""Deterministic per-trace downstream TCP record/replay (`kind: tcp`).

Supports applications that communicate with raw TCP backends without requiring
an external simulator:
  - `TcpReplayContext`: ephemeral localhost TCP server matching inbound bytes
    against per-trace `trace.downstream` stubs (`data`, `data_contains`, `hex`)
    and returning configured bytes (`data`, `hex`), optional `delay_ms`, or
    `fault: close`.
  - `TcpRecordProxy`: transparent localhost TCP proxy forwarding bytes between
    client and real upstream server while recording exchanges as reusable
    `trace.downstream` stub entries.
"""

from __future__ import annotations

import socket
import threading
import time
from typing import Any

from bpack.corpus import Trace

_RECV_CHUNK = 65536
_IDLE_TIMEOUT_S = 0.05


def tcp_downstream_faces(boundary: dict | None) -> list[dict]:
    """Return declared `faces.downstream` entries with `kind == 'tcp'`."""
    if not isinstance(boundary, dict):
        return []
    faces = (boundary.get("faces") or {}).get("downstream") or []
    result: list[dict] = []
    for face in faces:
        if not isinstance(face, dict) or face.get("kind") != "tcp":
            continue
        name = face.get("name")
        addr_env = face.get("addr_env")
        port_env = face.get("port_env")
        if (
            isinstance(name, str)
            and name.strip()
            and (
                (isinstance(addr_env, str) and addr_env.strip())
                or (isinstance(port_env, str) and port_env.strip())
            )
        ):
            result.append(face)
    return result


def _decode_bytes(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def _encode_response(respond: dict) -> bytes:
    if "hex" in respond and respond["hex"] is not None:
        return bytes.fromhex(str(respond["hex"]).strip())
    if "data" in respond and respond["data"] is not None:
        return str(respond["data"]).encode("utf-8")
    return b""


def _matches_tcp_stub(stub: dict, service: str, payload: bytes) -> bool:
    if stub.get("service") != service:
        return False
    match = stub.get("match") or {}
    if not isinstance(match, dict):
        return False
    if "hex" in match:
        expected = bytes.fromhex(str(match["hex"]).strip())
        if payload != expected:
            return False
    text = _decode_bytes(payload)
    if "data" in match and text != str(match["data"]):
        return False
    if "data_contains" in match and str(match["data_contains"]) not in text:
        return False
    return True


def _recv_message(conn: socket.socket, stop_event: threading.Event) -> bytes:
    """Read one logical message from a connected TCP socket (first chunk + short coalesce)."""
    conn.settimeout(0.25)
    while not stop_event.is_set():
        try:
            first = conn.recv(_RECV_CHUNK)
            break
        except socket.timeout:
            continue
        except OSError:
            return b""
    else:
        return b""

    if not first:
        return b""

    chunks = [first]
    conn.settimeout(_IDLE_TIMEOUT_S)
    while not stop_event.is_set():
        try:
            more = conn.recv(_RECV_CHUNK)
            if not more:
                break
            chunks.append(more)
        except socket.timeout:
            break
        except OSError:
            break
    return b"".join(chunks)


class TcpReplayContext:
    """Context manager running ephemeral localhost TCP replay servers for one trace."""

    def __init__(self, boundary: dict | None, trace: Trace):
        self._faces = tcp_downstream_faces(boundary)
        self._stubs = [dict(stub) for stub in (trace.downstream or [])]
        self._consumed = [False] * len(self._stubs)
        self._exchanges: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._sockets: list[socket.socket] = []
        self._threads: list[threading.Thread] = []
        self.env: dict[str, str] = {}

    def recorded_exchanges(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._exchanges)

    def _claim_stub(self, service: str, payload: bytes) -> dict | None:
        with self._lock:
            for idx, stub in enumerate(self._stubs):
                if self._consumed[idx]:
                    continue
                if _matches_tcp_stub(stub, service, payload):
                    self._consumed[idx] = True
                    return stub
        return None

    def _record(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self._exchanges.append(entry)

    def _handle_client(self, service: str, conn: socket.socket) -> None:
        try:
            while not self._stop_event.is_set():
                payload = _recv_message(conn, self._stop_event)
                if not payload:
                    break
                stub = self._claim_stub(service, payload)
                if stub is None:
                    self._record({
                        "service": service,
                        "kind": "tcp",
                        "request": _decode_bytes(payload),
                        "request_hex": payload.hex(),
                        "matched": False,
                        "closed": True,
                    })
                    break
                respond = stub.get("respond") or {}
                delay_ms = float(respond.get("delay_ms") or 0.0)
                if delay_ms > 0:
                    time.sleep(delay_ms / 1000.0)
                if respond.get("fault") == "close":
                    self._record({
                        "service": service,
                        "kind": "tcp",
                        "request": _decode_bytes(payload),
                        "request_hex": payload.hex(),
                        "fault": "close",
                        "matched": True,
                    })
                    break
                reply_bytes = _encode_response(respond)
                if reply_bytes:
                    conn.sendall(reply_bytes)
                self._record({
                    "service": service,
                    "kind": "tcp",
                    "request": _decode_bytes(payload),
                    "request_hex": payload.hex(),
                    "response": _decode_bytes(reply_bytes),
                    "response_hex": reply_bytes.hex(),
                    "matched": True,
                })
                if respond.get("close"):
                    break
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _accept_loop(self, service: str, srv: socket.socket) -> None:
        srv.settimeout(0.1)
        while not self._stop_event.is_set():
            try:
                conn, _addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(
                target=self._handle_client,
                args=(service, conn),
                daemon=True,
            )
            t.start()

    def __enter__(self) -> dict[str, str]:
        if not self._faces:
            return {}
        try:
            for face in self._faces:
                name = str(face["name"]).strip()
                srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                srv.bind(("127.0.0.1", 0))
                srv.listen(32)
                host, port = srv.getsockname()
                self._sockets.append(srv)

                if face.get("addr_env"):
                    self.env[str(face["addr_env"]).strip()] = f"{host}:{port}"
                if face.get("host_env"):
                    self.env[str(face["host_env"]).strip()] = str(host)
                if face.get("port_env"):
                    self.env[str(face["port_env"]).strip()] = str(port)

                thread = threading.Thread(
                    target=self._accept_loop,
                    args=(name, srv),
                    daemon=True,
                )
                thread.start()
                self._threads.append(thread)
            return dict(self.env)
        except Exception:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop_event.set()
        for srv in self._sockets:
            try:
                srv.close()
            except OSError:
                pass
        for thread in self._threads:
            thread.join(timeout=1.0)
        self._sockets.clear()
        self._threads.clear()


class TcpRecordProxy:
    """Transparent localhost TCP proxy recording request/response exchanges as replay stubs."""

    def __init__(
        self,
        service: str,
        upstream_host: str,
        upstream_port: int,
        *,
        listen_host: str = "127.0.0.1",
        listen_port: int = 0,
    ) -> None:
        self.service = service
        self.upstream_host = upstream_host
        self.upstream_port = int(upstream_port)
        self.listen_host = listen_host
        self.listen_port = int(listen_port)
        self.host = listen_host
        self.port = 0
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._stubs: list[dict[str, Any]] = []
        self._srv: socket.socket | None = None
        self._thread: threading.Thread | None = None

    @property
    def addr(self) -> str:
        return f"{self.host}:{self.port}"

    def recorded_stubs(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._stubs)

    def _record_pair(self, req: bytes, resp: bytes) -> None:
        entry: dict[str, Any] = {
            "service": self.service,
            "match": {"data": _decode_bytes(req)},
            "respond": {"data": _decode_bytes(resp)} if resp else {"fault": "close"},
        }
        with self._lock:
            self._stubs.append(entry)

    def _proxy_client(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            upstream = socket.create_connection((self.upstream_host, self.upstream_port), timeout=5.0)
            while not self._stop_event.is_set():
                req = _recv_message(client, self._stop_event)
                if not req:
                    break
                upstream.sendall(req)
                resp = _recv_message(upstream, self._stop_event)
                self._record_pair(req, resp)
                if not resp:
                    break
                client.sendall(resp)
        except OSError:
            pass
        finally:
            for sock in (upstream, client):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

    def _accept_loop(self) -> None:
        assert self._srv is not None
        self._srv.settimeout(0.1)
        while not self._stop_event.is_set():
            try:
                conn, _addr = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._proxy_client, args=(conn,), daemon=True).start()

    def __enter__(self) -> TcpRecordProxy:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.listen_host, self.listen_port))
        srv.listen(32)
        self.host, self.port = srv.getsockname()
        self._srv = srv
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop_event.set()
        if self._srv is not None:
            try:
                self._srv.close()
            except OSError:
                pass
            self._srv = None
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
