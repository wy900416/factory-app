"""P2 tests: generic downstream TCP record/replay (`kind: tcp`)."""

from __future__ import annotations

import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path

from bpack.check import evaluate_check
from bpack.corpus import CorpusError, load_corpus
from bpack.tcp_replay import TcpRecordProxy
from bpack.validate import validate_boundary


TCP_CLIENT_APP = """\
import os
import socket
import sys

addr = os.environ["CORE_TCP_ADDR"]
host, port_str = addr.rsplit(":", 1)
payload = sys.argv[1].encode("utf-8")

with socket.create_connection((host, int(port_str)), timeout=3.0) as sock:
    sock.sendall(payload)
    try:
        resp = sock.recv(4096)
    except OSError:
        resp = b""

if not resp:
    sys.stderr.write("closed\\n")
    sys.exit(2)
sys.stdout.write(resp.decode("utf-8", errors="replace"))
"""


class _RealTcpEchoServer:
    """Minimal real upstream TCP server used to test TcpRecordProxy."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(8)
        self.host, self.port = self._srv.getsockname()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        self._srv.settimeout(0.1)
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                data = conn.recv(4096)
                if data == b"PING":
                    conn.sendall(b"PONG:live")
                elif data == b"QUOTE":
                    conn.sendall(b"PRICE:99")
            finally:
                conn.close()

    def __enter__(self) -> _RealTcpEchoServer:
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop.set()
        self._srv.close()
        self._thread.join(timeout=1.0)


def _tcp_boundary() -> dict:
    return {
        "system": "tcpapp",
        "owner": "tony",
        "version": 1,
        "declared_at": "2026-01-01",
        "faces": {
            "upstream": [{"protocol": "cli", "operations": ["PING", "QUOTE"]}],
            "user": [{"surface": "cli", "observables": ["exit_code", "stdout", "stderr", "downstream"]}],
            "downstream": [{
                "name": "core-tcp",
                "kind": "tcp",
                "addr_env": "CORE_TCP_ADDR",
            }],
        },
        "outcomes": {"ok": "reply received", "fault": "connection closed"},
        "state": {"files": {"mode": "read-only", "paths": "per trace"}},
        "env": {"clock": "fixed"},
        "comparators": [
            {"path": "exit_code", "mode": "exact"},
            {"path": "stdout", "mode": "exact"},
            {"path": "stderr", "mode": "exact"},
        ],
        "unknowns": [],
    }


class TestTcpRecordReplay(unittest.TestCase):
    def test_validate_tcp_downstream_boundary_and_corpus_stubs(self) -> None:
        good = _tcp_boundary()
        self.assertEqual(validate_boundary(good), [])

        missing_env = _tcp_boundary()
        del missing_env["faces"]["downstream"][0]["addr_env"]
        errs = validate_boundary(missing_env)
        self.assertTrue(any("addr_env" in e for e in errs), errs)

        pack = {
            "pack": "tcpapp/cli", "version": 1, "boundary": "tcpapp@1", "owner": "t", "updated_at": "2026-01-01",
            "behaviors": [{
                "id": "B1", "title": "ping", "given": "g", "when": "w", "then": "t",
                "examples": ["TR-1"], "comparators": ["exit_code"], "since": 1,
            }],
        }
        bad_hex_corpus = json.dumps({
            "id": "TR-1", "behavior": "B1", "boundary": "tcpapp@1", "outcome": "ok",
            "inbound": {"argv": ["PING"]}, "state": {"paths": []}, "env": {"clock": "fixed"},
            "downstream": [{"service": "core-tcp", "match": {"hex": "ZZZ"}, "respond": {"data": "ok"}}],
            "outbound": {"exit_code": 0, "stdout": "", "stderr": ""}, "source": "hand",
        }) + "\n"
        with self.assertRaises(CorpusError) as ctx:
            load_corpus("corpus.jsonl", boundary=good, pack=pack, text=bad_hex_corpus)
        self.assertTrue(any("valid hex" in e for e in ctx.exception.errors), ctx.exception.errors)

    def test_record_proxy_and_offline_replay_with_fault_close(self) -> None:
        with _RealTcpEchoServer() as real_srv:
            with TcpRecordProxy("core-tcp", real_srv.host, real_srv.port) as proxy:
                with socket.create_connection((proxy.host, proxy.port), timeout=2.0) as c1:
                    c1.sendall(b"PING")
                    self.assertEqual(c1.recv(1024), b"PONG:live")
                with socket.create_connection((proxy.host, proxy.port), timeout=2.0) as c2:
                    c2.sendall(b"QUOTE")
                    self.assertEqual(c2.recv(1024), b"PRICE:99")
                recorded_stubs = proxy.recorded_stubs()

        self.assertEqual(len(recorded_stubs), 2)
        self.assertEqual(recorded_stubs[0]["match"], {"data": "PING"})
        self.assertEqual(recorded_stubs[0]["respond"], {"data": "PONG:live"})
        self.assertEqual(recorded_stubs[1]["match"], {"data": "QUOTE"})
        self.assertEqual(recorded_stubs[1]["respond"], {"data": "PRICE:99"})

        # Replay recorded stubs completely offline (real upstream is already closed!)
        boundary = _tcp_boundary()
        pack = {
            "pack": "tcpapp/cli", "version": 1, "boundary": "tcpapp@1", "owner": "tony", "updated_at": "2026-01-01",
            "behaviors": [
                {
                    "id": "BEH-PING", "title": "ping", "requirements": ["FR-1"],
                    "given": "recorded tcp", "when": "PING", "then": "returns PONG:live",
                    "examples": ["TR-PING"], "comparators": ["exit_code", "stdout", "stderr"], "since": 1,
                },
                {
                    "id": "BEH-FAULT", "title": "tcp fault close", "requirements": ["FR-2"],
                    "given": "tcp closes", "when": "QUOTE", "then": "exits 2",
                    "examples": ["TR-FAULT"], "comparators": ["exit_code", "stdout", "stderr"], "since": 1,
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "client.py"
            app.write_text(TCP_CLIENT_APP, encoding="utf-8")
            corpus = root / "corpus.jsonl"
            corpus.write_text(
                "\n".join([
                    json.dumps({
                        "id": "TR-PING", "behavior": "BEH-PING", "boundary": "tcpapp@1", "outcome": "ok",
                        "inbound": {"argv": ["PING"]}, "state": {"paths": []}, "env": {"clock": "fixed"},
                        "downstream": [recorded_stubs[0]],
                        "outbound": {"exit_code": 0, "stdout": "PONG:live", "stderr": ""},
                        "source": "hand",
                    }),
                    json.dumps({
                        "id": "TR-FAULT", "behavior": "BEH-FAULT", "boundary": "tcpapp@1", "outcome": "fault",
                        "inbound": {"argv": ["QUOTE"]}, "state": {"paths": []}, "env": {"clock": "fixed"},
                        "downstream": [{
                            "service": "core-tcp",
                            "match": {"data_contains": "QUO"},
                            "respond": {"fault": "close"},
                        }],
                        "outbound": {"exit_code": 2, "stdout": "", "stderr": "closed\n"},
                        "source": "hand",
                    }),
                ]) + "\n",
                encoding="utf-8",
            )
            outcome = evaluate_check(boundary, pack, corpus, source=app, root=root)
            self.assertEqual(outcome.report.exit_code, 0, outcome.report.to_markdown())
            self.assertTrue(outcome.actuals["TR-PING"]["downstream"][0]["matched"])
            self.assertEqual(outcome.actuals["TR-FAULT"]["downstream"][0]["fault"], "close")


if __name__ == "__main__":
    unittest.main()
