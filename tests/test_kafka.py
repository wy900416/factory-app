"""Tests for offline Mock Kafka Broker, Kafka runner, downstream capture, and bp gate E2E."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

from bpack.check import evaluate_check
from bpack.cli import main as bp_main
from bpack.discriminating import verify_discriminating
from bpack.gate import run_gate
from bpack.kafka_broker import (
    API_API_VERSIONS,
    API_FIND_COORDINATOR,
    API_HEARTBEAT,
    API_INIT_PRODUCER_ID,
    API_JOIN_GROUP,
    API_LEAVE_GROUP,
    API_LIST_OFFSETS,
    API_METADATA,
    API_PRODUCE,
    API_SYNC_GROUP,
    ERR_NONE,
    ERR_UNKNOWN_TOPIC_OR_PARTITION,
    ERR_UNSUPPORTED_VERSION,
    MockKafkaBroker,
    SimpleKafkaClient,
    _w_int8,
    _w_int16,
    _w_int32,
    _w_int64,
    _w_nullable_string,
    _w_string,
)
from bpack.reconcile import reconcile, scan_kafka_topics
from bpack.validate import validate_boundary

REPO_ROOT = Path(__file__).resolve().parent.parent


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")


class TestMockKafkaBrokerProtocol(unittest.TestCase):
    def test_produce_fetch_v2_and_v1_roundtrip(self) -> None:
        with MockKafkaBroker() as broker:
            with SimpleKafkaClient(broker.bootstrap_servers) as client:
                versions = client.api_versions()
                self.assertIn(API_PRODUCE, versions)

                # RecordBatch v2 with headers
                err, off = client.produce(
                    "orders.created",
                    {"id": "ord-1", "total": 99},
                    key="ord-1",
                    headers={"x-trace": "t-1"},
                    use_v2=True,
                )
                self.assertEqual(err, ERR_NONE)
                self.assertEqual(off, 0)

                # MessageSet v1
                err2, off2 = client.produce(
                    "orders.created",
                    "raw-v1",
                    key="ord-2",
                    use_v2=False,
                )
                self.assertEqual(err2, ERR_NONE)
                self.assertEqual(off2, 1)

                # Fetch via v2 (RecordBatch v2)
                fetched_v2 = client.fetch("orders.created", offset=0, use_v2=True)
                self.assertEqual(len(fetched_v2), 2)
                self.assertEqual(fetched_v2[0]["key"], "ord-1")
                self.assertEqual(fetched_v2[0]["value"], '{"id": "ord-1", "total": 99}')
                self.assertEqual(fetched_v2[0]["headers"], {"x-trace": "t-1"})
                self.assertEqual(fetched_v2[1]["key"], "ord-2")
                self.assertEqual(fetched_v2[1]["value"], "raw-v1")

                # Fetch via v1 (MessageSet v1)
                fetched_v1 = client.fetch("orders.created", offset=1, use_v2=False)
                self.assertEqual(len(fetched_v1), 1)
                self.assertEqual(fetched_v1[0]["value"], "raw-v1")

                # Offset commit & fetch
                self.assertEqual(client.commit_offset("grp-1", "orders.created", 2), ERR_NONE)
                self.assertEqual(client.fetch_offset("grp-1", "orders.created"), 2)
                self.assertEqual(broker.committed_offsets(), {"orders.created": {"0": 2}})

    def test_control_plane_apis_and_v3_apiversions_fallback(self) -> None:
        with MockKafkaBroker() as broker:
            broker.seed_messages([{"topic": "t1", "key": "k", "value": "v"}])
            with SimpleKafkaClient(broker.bootstrap_servers) as client:
                # ApiVersions v3 returns v0 + ERR_UNSUPPORTED_VERSION per KIP-482
                r = client._call(API_API_VERSIONS, 3, b"")
                self.assertEqual(r.read_int16(), ERR_UNSUPPORTED_VERSION)
                self.assertGreater(r.read_int32(), 0)

                # Metadata v4
                r = client._call(API_METADATA, 4, _w_int32(1) + _w_string("t1") + _w_int8(1))
                _throttle = r.read_int32()
                self.assertEqual(r.read_int32(), 1)  # 1 broker

                # ListOffsets v2 (latest = -1 -> 1)
                r = client._call(
                    API_LIST_OFFSETS,
                    2,
                    _w_int32(-1)
                    + _w_int8(0)
                    + _w_int32(1)
                    + _w_string("t1")
                    + _w_int32(1)
                    + _w_int32(0)
                    + _w_int64(-1),
                )
                _throttle = r.read_int32()
                self.assertEqual(r.read_int32(), 1)
                self.assertEqual(r.read_string(), "t1")
                self.assertEqual(r.read_int32(), 1)
                self.assertEqual(r.read_int32(), 0)
                self.assertEqual(r.read_int16(), ERR_NONE)
                _ts = r.read_int64()
                self.assertEqual(r.read_int64(), 1)

                # FindCoordinator + JoinGroup + SyncGroup + Heartbeat + LeaveGroup + InitProducerId
                r = client._call(API_FIND_COORDINATOR, 1, _w_string("g1") + _w_int8(0))
                _throttle = r.read_int32()
                self.assertEqual(r.read_int16(), ERR_NONE)

                r = client._call(
                    API_JOIN_GROUP,
                    2,
                    _w_string("g1")
                    + _w_int32(10000)
                    + _w_int32(10000)
                    + _w_string("")
                    + _w_string("consumer")
                    + _w_int32(1)
                    + _w_string("range")
                    + _w_int32(0),
                )
                _throttle = r.read_int32()
                self.assertEqual(r.read_int16(), ERR_NONE)
                gen = r.read_int32()
                self.assertEqual(gen, 1)
                _proto = r.read_string()
                _leader = r.read_string()
                member_id = r.read_string()
                self.assertTrue(member_id)

                r = client._call(
                    API_SYNC_GROUP,
                    1,
                    _w_string("g1")
                    + _w_int32(1)
                    + _w_string(member_id)
                    + _w_int32(1)
                    + _w_string(member_id)
                    + _w_int32(4)
                    + b"ABCD",
                )
                _throttle = r.read_int32()
                self.assertEqual(r.read_int16(), ERR_NONE)
                self.assertEqual(r.read_bytes(), b"ABCD")

                r = client._call(
                    API_HEARTBEAT, 1, _w_string("g1") + _w_int32(1) + _w_string(member_id)
                )
                _throttle = r.read_int32()
                self.assertEqual(r.read_int16(), ERR_NONE)

                r = client._call(API_LEAVE_GROUP, 1, _w_string("g1") + _w_string(member_id))
                _throttle = r.read_int32()
                self.assertEqual(r.read_int16(), ERR_NONE)

                r = client._call(API_INIT_PRODUCER_ID, 0, _w_nullable_string(None) + _w_int32(5000))
                _throttle = r.read_int32()
                self.assertEqual(r.read_int16(), ERR_NONE)
                self.assertEqual(r.read_int64(), 1)

    def test_produce_fault_injection(self) -> None:
        with MockKafkaBroker(produce_faults={"bad.topic": ERR_UNKNOWN_TOPIC_OR_PARTITION}) as broker:
            with SimpleKafkaClient(broker.bootstrap_servers) as client:
                err, off = client.produce("bad.topic", "hello")
                self.assertEqual(err, ERR_UNKNOWN_TOPIC_OR_PARTITION)
                self.assertEqual(off, -1)
                self.assertEqual(broker.produced_messages(), [])


class TestKafkaDownstreamAndUpstream(unittest.TestCase):
    def _cli_producer_script(self) -> str:
        return (
            f"import os, sys\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "from bpack.kafka_broker import SimpleKafkaClient\n"
            "cmd = sys.argv[1]\n"
            "if cmd == 'emit':\n"
            "    key, val = sys.argv[2], sys.argv[3]\n"
            "    with SimpleKafkaClient(os.environ['KAFKA_BOOTSTRAP_SERVERS']) as c:\n"
            "        err, _ = c.produce('orders.created', val, key=key, headers={'src': 'cli'})\n"
            "        if err != 0:\n"
            "            sys.stderr.write(f'kafka error {err}\\n')\n"
            "            sys.exit(2)\n"
            "    print('ok')\n"
        )

    def test_cli_downstream_kafka_capture_and_fault(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "app.py"
            app.write_text(self._cli_producer_script(), encoding="utf-8")

            boundary = {
                "system": "order-cli",
                "owner": "tony",
                "version": 1,
                "declared_at": "2026-12-25",
                "faces": {
                    "upstream": [{"protocol": "cli", "operations": ["emit"]}],
                    "user": [{"surface": "stdout", "observables": ["exit_code", "stdout", "downstream"]}],
                    "downstream": [
                        {
                            "name": "events",
                            "kind": "kafka",
                            "bootstrap_env": "KAFKA_BOOTSTRAP_SERVERS",
                            "topics": ["orders.created"],
                        }
                    ],
                },
                "outcomes": {"emitted": "event produced", "broker_err": "broker returned error"},
                "state": {"none": {"mode": "shared", "contract": "stateless"}},
                "env": {"clock": "fixed"},
                "comparators": [
                    {"path": "exit_code", "mode": "exact"},
                    {"path": "stdout", "mode": "exact"},
                    {"path": "downstream", "mode": "exact"},
                ],
                "unknowns": [],
            }
            pack = {
                "pack": "order/cli",
                "version": 1,
                "boundary": "order-cli@1",
                "owner": "tony",
                "updated_at": "2026-12-25",
                "behaviors": [
                    {
                        "id": "BEH-001",
                        "title": "emit publishes order event",
                        "given": "valid order",
                        "when": "emit is invoked",
                        "then": "publishes to orders.created",
                        "examples": ["TR-001"],
                        "since": 1,
                        "comparators": ["exit_code", "stdout", "downstream"],
                    },
                    {
                        "id": "BEH-002",
                        "title": "broker fault surfaces exit 2",
                        "given": "kafka broker rejects topic",
                        "when": "emit is invoked",
                        "then": "exits 2 with no published event",
                        "examples": ["TR-002"],
                        "since": 1,
                        "comparators": ["exit_code", "stdout", "downstream"],
                    },
                ],
            }
            corpus = root / "corpus.jsonl"
            traces = [
                {
                    "id": "TR-001",
                    "behavior": "BEH-001",
                    "boundary": "order-cli@1",
                    "outcome": "emitted",
                    "inbound": {"argv": ["emit", "ord-1", '{"total":42}']},
                    "state": {"none": "empty"},
                    "env": {"clock": "2026-12-25T00:00:00Z"},
                    "outbound": {
                        "exit_code": 0,
                        "stdout": "ok\n",
                        "downstream": [
                            {
                                "service": "events",
                                "topic": "orders.created",
                                "key": "ord-1",
                                "value": '{"total":42}',
                                "headers": {"src": "cli"},
                            }
                        ],
                    },
                    "source": "hand",
                },
                {
                    "id": "TR-002",
                    "behavior": "BEH-002",
                    "boundary": "order-cli@1",
                    "outcome": "broker_err",
                    "inbound": {"argv": ["emit", "ord-2", '{"total":10}']},
                    "state": {"none": "empty"},
                    "env": {"clock": "2026-12-25T00:00:00Z"},
                    "downstream": [{"service": "events", "topic": "orders.created", "error_code": 3}],
                    "outbound": {
                        "exit_code": 2,
                        "stdout": "",
                        "downstream": [],
                    },
                    "source": "hand",
                },
            ]
            corpus.write_text("\n".join(json.dumps(t) for t in traces) + "\n", encoding="utf-8")

            self.assertEqual(validate_boundary(boundary), [])
            outcome = evaluate_check(boundary, pack, corpus, source=app, root=root)
            self.assertEqual(outcome.report.exit_code, 0, outcome.report.to_markdown())

    def test_http_downstream_kafka_capture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "server.py"
            app.write_text(
                f"import http.server, json, os, sys\n"
                f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
                "from bpack.kafka_broker import SimpleKafkaClient\n"
                "ROUTES = ['POST /orders']\n"
                "class H(http.server.BaseHTTPRequestHandler):\n"
                "    def do_POST(self):\n"
                "        length = int(self.headers.get('Content-Length', '0'))\n"
                "        body = self.rfile.read(length).decode('utf-8')\n"
                "        data = json.loads(body)\n"
                "        with SimpleKafkaClient(os.environ['KAFKA_BOOTSTRAP_SERVERS']) as c:\n"
                "            c.produce('orders.created', data, key=data['id'])\n"
                "        self.send_response(201)\n"
                "        self.send_header('Content-Type', 'application/json')\n"
                "        self.end_headers()\n"
                "        self.wfile.write(b'{\"ok\":true}')\n"
                "    def log_message(self, *a): pass\n"
                "port = int(os.environ['PORT'])\n"
                "http.server.ThreadingHTTPServer(('127.0.0.1', port), H).serve_forever()\n",
                encoding="utf-8",
            )
            boundary = {
                "system": "order-api",
                "owner": "tony",
                "version": 1,
                "declared_at": "2026-12-25",
                "faces": {
                    "upstream": [{"protocol": "http", "operations": ["POST /orders"]}],
                    "user": [{"surface": "http", "observables": ["response.status", "downstream"]}],
                    "downstream": [
                        {
                            "name": "events",
                            "kind": "kafka",
                            "bootstrap_env": "KAFKA_BOOTSTRAP_SERVERS",
                            "topics": ["orders.created"],
                        }
                    ],
                },
                "outcomes": {"created": "order created"},
                "state": {"none": {"mode": "shared", "contract": "stateless"}},
                "env": {"clock": "fixed"},
                "comparators": [
                    {"path": "response.status", "mode": "exact"},
                    {"path": "downstream", "mode": "exact"},
                ],
                "unknowns": [],
            }
            pack = {
                "pack": "order/api",
                "version": 1,
                "boundary": "order-api@1",
                "owner": "tony",
                "updated_at": "2026-12-25",
                "behaviors": [
                    {
                        "id": "BEH-001",
                        "title": "POST /orders publishes event",
                        "given": "valid order payload",
                        "when": "POST /orders is sent",
                        "then": "returns 201 and publishes orders.created",
                        "examples": ["TR-001"],
                        "since": 1,
                        "comparators": ["response.status", "downstream"],
                    }
                ],
            }
            corpus = root / "corpus.jsonl"
            corpus.write_text(
                json.dumps(
                    {
                        "id": "TR-001",
                        "behavior": "BEH-001",
                        "boundary": "order-api@1",
                        "outcome": "created",
                        "inbound": {"method": "POST", "path": "/orders", "body": {"id": "o-9", "qty": 3}},
                        "state": {"none": "empty"},
                        "env": {"clock": "2026-12-25T00:00:00Z"},
                        "outbound": {
                            "response": {"status": 201},
                            "downstream": [
                                {
                                    "service": "events",
                                    "topic": "orders.created",
                                    "key": "o-9",
                                    "value": '{"id": "o-9", "qty": 3}',
                                }
                            ],
                        },
                        "source": "hand",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            outcome = evaluate_check(boundary, pack, corpus, source=app, root=root)
            self.assertEqual(outcome.report.exit_code, 0, outcome.report.to_markdown())

    def test_kafka_upstream_daemon_worker_and_full_gate_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init")
            _git(root, "config", "user.email", "test@example.com")
            _git(root, "config", "user.name", "Test")

            worker_code = (
                f"import json, os, sys, time\n"
                f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
                "from bpack.kafka_broker import SimpleKafkaClient\n"
                "TOPICS = ['orders.events']\n"
                "bootstrap = os.environ['KAFKA_BOOTSTRAP_SERVERS']\n"
                "offset = 0\n"
                "with SimpleKafkaClient(bootstrap) as c:\n"
                "    while True:\n"
                "        msgs = c.fetch('orders.events', offset=offset, max_wait_ms=50)\n"
                "        for m in msgs:\n"
                "            offset += 1\n"
                "            payload = json.loads(m['value'])\n"
                "            if payload.get('amount', 0) > 0:\n"
                "                c.produce('orders.confirmed', {'id': payload['id'], 'status': 'ok'}, key=m['key'])\n"
                "            else:\n"
                "                c.produce('orders.rejected', {'id': payload['id'], 'status': 'invalid'}, key=m['key'])\n"
                "            c.commit_offset('order-worker', 'orders.events', offset)\n"
                "        time.sleep(0.01)\n"
            )
            (root / "src").mkdir()
            (root / "src" / "worker.py").write_text(worker_code, encoding="utf-8")

            # Verify AST topic scanner finds orders.events
            self.assertEqual(scan_kafka_topics(worker_code), {"orders.events"})

            # Initialize bpack workspace
            self.assertEqual(bp_main(["init", "--root", str(root), "--owner", "tony"]), 0)
            self.assertEqual(
                bp_main(["new", "Order Worker", "--root", str(root), "--owner", "tony"]), 0
            )

            boundary = {
                "system": "order-worker",
                "owner": "tony",
                "version": 1,
                "declared_at": "2026-12-25",
                "faces": {
                    "upstream": [{"protocol": "kafka", "operations": ["consume orders.events"]}],
                    "user": [{"surface": "kafka", "observables": ["exit_code", "produced", "committed_offsets"]}],
                    "downstream": [],
                },
                "outcomes": {"confirmed": "order confirmed", "rejected": "order rejected"},
                "state": {"none": {"mode": "shared", "contract": "stateless"}},
                "env": {"clock": "fixed"},
                "comparators": [
                    {"path": "exit_code", "mode": "exact"},
                    {"path": "produced", "mode": "exact"},
                    {"path": "committed_offsets", "mode": "exact"},
                ],
                "unknowns": [],
            }
            (root / "specs" / "systems" / "order-worker.boundary.yaml").write_text(
                yaml.safe_dump(boundary, sort_keys=False), encoding="utf-8"
            )

            fdir = root / "specs" / "001-order-worker"
            pack = {
                "pack": "order/worker",
                "version": 1,
                "boundary": "order-worker@1",
                "owner": "tony",
                "updated_at": "2026-12-25",
                "behaviors": [
                    {
                        "id": "BEH-001",
                        "title": "positive order is confirmed",
                        "requirements": ["FR-001"],
                        "given": "an order event with amount > 0",
                        "when": "consumed from orders.events",
                        "then": "publishes to orders.confirmed and commits offset",
                        "examples": ["TR-001"],
                        "since": 1,
                        "comparators": ["exit_code", "produced", "committed_offsets"],
                    },
                    {
                        "id": "BEH-002",
                        "title": "non-positive order is rejected",
                        "requirements": ["FR-002"],
                        "given": "an order event with amount <= 0",
                        "when": "consumed from orders.events",
                        "then": "publishes to orders.rejected and commits offset",
                        "examples": ["TR-002"],
                        "since": 1,
                        "comparators": ["exit_code", "produced", "committed_offsets"],
                    },
                ],
            }
            (fdir / "behaviors.yaml").write_text(yaml.safe_dump(pack, sort_keys=False), encoding="utf-8")
            (fdir / "spec.md").write_text("# Order Worker\n\n## Open questions\n\n(none)\n", encoding="utf-8")
            (fdir / "runner.yaml").write_text(
                yaml.safe_dump(
                    {
                        "source": "src/worker.py",
                        "protocol": "kafka",
                        "drain_timeout": 3.0,
                        "settle_ms": 100,
                        "exit_mode": "auto",
                    },
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
            traces = [
                {
                    "id": "TR-001",
                    "behavior": "BEH-001",
                    "boundary": "order-worker@1",
                    "outcome": "confirmed",
                    "inbound": {
                        "messages": [
                            {"topic": "orders.events", "key": "ord-1", "value": {"id": "ord-1", "amount": 50}}
                        ]
                    },
                    "state": {"none": "empty"},
                    "env": {"clock": "2026-12-25T00:00:00Z"},
                    "outbound": {
                        "exit_code": 0,
                        "produced": [
                            {
                                "topic": "orders.confirmed",
                                "key": "ord-1",
                                "value": '{"id": "ord-1", "status": "ok"}',
                            }
                        ],
                        "committed_offsets": {"orders.events": {"0": 1}},
                    },
                    "source": "hand",
                },
                {
                    "id": "TR-002",
                    "behavior": "BEH-002",
                    "boundary": "order-worker@1",
                    "outcome": "rejected",
                    "inbound": {
                        "messages": [
                            {"topic": "orders.events", "key": "ord-2", "value": {"id": "ord-2", "amount": 0}}
                        ]
                    },
                    "state": {"none": "empty"},
                    "env": {"clock": "2026-12-25T00:00:00Z"},
                    "outbound": {
                        "exit_code": 0,
                        "produced": [
                            {
                                "topic": "orders.rejected",
                                "key": "ord-2",
                                "value": '{"id": "ord-2", "status": "invalid"}',
                            }
                        ],
                        "committed_offsets": {"orders.events": {"0": 1}},
                    },
                    "source": "hand",
                },
            ]
            (fdir / "corpus.jsonl").write_text("\n".join(json.dumps(t) for t in traces) + "\n", encoding="utf-8")

            # Verify discriminating traces kill kafka_noop / kafka_crash
            disc_errors = verify_discriminating(
                boundary, pack, fdir / "corpus.jsonl", root=root, runner_config={"protocol": "kafka"}
            )
            self.assertEqual(disc_errors, [])

            # Freeze suite with discriminating check
            self.assertEqual(
                bp_main(["freeze", "--root", str(root), "--feature", "001-order-worker", "--verify-discriminating"]),
                0,
            )

            _git(root, "add", ".")
            _git(root, "commit", "-m", "initial kafka worker with frozen suite")

            # Run full fail-closed bp gate with --checkout-head
            report = run_gate(root, head="HEAD", checkout_head=True)
            self.assertTrue(report.ok, json.dumps(report.to_dict(), indent=2))
            check_names = {c.name for c in report.checks}
            self.assertIn("check:001-order-worker", check_names)
            self.assertIn("reconcile:001-order-worker", check_names)
            self.assertIn("frozen:order.worker@1", check_names)

    def test_validation_and_reconcile_errors_for_kafka(self) -> None:
        bad_boundary = {
            "system": "bad-k",
            "owner": "tony",
            "version": 1,
            "declared_at": "2026-12-25",
            "faces": {
                "upstream": [{"protocol": "kafka", "operations": ["consume t1", "consume t2"]}],
                "user": [{"surface": "kafka", "observables": ["produced"]}],
                "downstream": [
                    {"name": "k1", "kind": "kafka"},  # missing bootstrap_env
                    {"name": "k2", "kind": "kafka", "bootstrap_env": "K_ENV", "topics": [""]},
                ],
            },
            "outcomes": {"ok": "ok"},
            "state": {"none": {"mode": "shared", "contract": "stateless"}},
            "env": {"clock": "fixed"},
            "comparators": [{"path": "produced", "mode": "exact"}],
            "unknowns": [],
        }
        errs = validate_boundary(bad_boundary)
        self.assertTrue(any("bootstrap_env" in e for e in errs))
        self.assertTrue(any("topics" in e for e in errs))

        # Reconcile catches missing topic in implementation & missing trace for t2
        pack = {"behaviors": [{"id": "BEH-1"}]}
        rec = reconcile(bad_boundary, pack, [], actual_commands={"t1"})
        self.assertFalse(rec.ok())
        self.assertTrue(any("'t2' is absent" in e for e in rec.errors))
        self.assertTrue(any("declared Kafka topic 't1' has no corpus trace" in e for e in rec.errors))


if __name__ == "__main__":
    unittest.main()
