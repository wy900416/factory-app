"""Optional real third-party `kafka-python-ng` compatibility tests against MockKafkaBroker (Phase 3)."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

try:
    import kafka
    from kafka import KafkaConsumer, KafkaProducer, OffsetAndMetadata, TopicPartition
    from kafka.errors import KafkaError

    HAS_KAFKA_PYTHON = True
except ImportError:  # pragma: no cover - skipped when [kafka] extra is not installed
    kafka = None  # type: ignore[assignment]
    KafkaConsumer = None  # type: ignore[assignment]
    KafkaProducer = None  # type: ignore[assignment]
    OffsetAndMetadata = None  # type: ignore[assignment]
    TopicPartition = None  # type: ignore[assignment]
    KafkaError = Exception  # type: ignore[assignment]
    HAS_KAFKA_PYTHON = False

from bpack.corpus import Trace
from bpack.kafka_broker import ERR_UNKNOWN_TOPIC_OR_PARTITION, MockKafkaBroker
from bpack.kafka_runner import run_kafka


@unittest.skipUnless(HAS_KAFKA_PYTHON, "kafka-python-ng ([kafka] extra) is not installed")
class RealKafkaClientCompatibilityTests(unittest.TestCase):
    def test_real_producer_uncompressed_gzip_headers_tombstone_and_fault(self) -> None:
        with MockKafkaBroker(produce_faults={"forbidden.topic": ERR_UNKNOWN_TOPIC_OR_PARTITION}) as broker:
            # 1. Uncompressed RecordBatch v2 with key, value, headers, acks="all"
            producer = KafkaProducer(
                bootstrap_servers=broker.bootstrap_servers,
                acks="all",
                retries=0,
            )
            try:
                meta = producer.send(
                    "orders.uncompressed",
                    key=b"ord-101",
                    value=json.dumps({"id": "ord-101", "amount": 88}).encode("utf-8"),
                    headers=[("x-trace-id", b"tr-abc"), ("x-empty", b"")],
                ).get(timeout=5.0)
                self.assertEqual(meta.topic, "orders.uncompressed")
                self.assertEqual(meta.partition, 0)
                self.assertEqual(meta.offset, 0)

                # Tombstone record (value=None)
                meta_tomb = producer.send("orders.uncompressed", key=b"ord-deleted", value=None).get(timeout=5.0)
                self.assertEqual(meta_tomb.offset, 1)

                # Broker fault injection surfaces error to real KafkaProducer
                with self.assertRaises(KafkaError):
                    producer.send("forbidden.topic", value=b"nope").get(timeout=5.0)
            finally:
                producer.close()

            # 2. Gzip-compressed RecordBatch v2 (batched records + headers)
            gzip_producer = KafkaProducer(
                bootstrap_servers=broker.bootstrap_servers,
                compression_type="gzip",
                linger_ms=20,
                acks=1,
            )
            try:
                f1 = gzip_producer.send(
                    "orders.gzip",
                    key=b"gz-1",
                    value=b'{"seq":1}',
                    headers=[("codec", b"gzip")],
                )
                f2 = gzip_producer.send(
                    "orders.gzip",
                    key=b"gz-2",
                    value=b'{"seq":2}',
                    headers=[("codec", b"gzip")],
                )
                gzip_producer.flush(timeout=5.0)
                self.assertEqual(f1.get(timeout=5.0).offset, 0)
                self.assertEqual(f2.get(timeout=5.0).offset, 1)
            finally:
                gzip_producer.close()

            # 3. Legacy MessageSet v1 gzip compatibility
            v1_producer = KafkaProducer(
                bootstrap_servers=broker.bootstrap_servers,
                compression_type="gzip",
                api_version=(0, 10, 2),
                acks=1,
            )
            try:
                m_v1 = v1_producer.send("orders.v1gzip", key=b"v1-k", value=b"v1-payload").get(timeout=5.0)
                self.assertEqual(m_v1.offset, 0)
            finally:
                v1_producer.close()

            captured = broker.produced_messages()
            self.assertEqual(
                captured,
                [
                    {
                        "topic": "orders.uncompressed",
                        "key": "ord-101",
                        "value": '{"id": "ord-101", "amount": 88}',
                        "headers": {"x-trace-id": "tr-abc", "x-empty": ""},
                    },
                    {
                        "topic": "orders.uncompressed",
                        "key": "ord-deleted",
                        "value": None,
                    },
                    {
                        "topic": "orders.gzip",
                        "key": "gz-1",
                        "value": '{"seq":1}',
                        "headers": {"codec": "gzip"},
                    },
                    {
                        "topic": "orders.gzip",
                        "key": "gz-2",
                        "value": '{"seq":2}',
                        "headers": {"codec": "gzip"},
                    },
                    {
                        "topic": "orders.v1gzip",
                        "key": "v1-k",
                        "value": "v1-payload",
                    },
                ],
            )

    def test_real_consumer_group_handshake_fetch_commit_resume_and_offsets_for_times(self) -> None:
        with MockKafkaBroker() as broker:
            broker.seed_messages(
                [
                    {
                        "topic": "events.in",
                        "key": "evt-1",
                        "value": {"seq": 1, "kind": "created"},
                        "headers": {"x-source": "seed"},
                        "timestamp_ms": 1700000001000,
                    },
                    {
                        "topic": "events.in",
                        "key": "evt-2",
                        "value": {"seq": 2, "kind": "paid"},
                        "headers": {"x-source": "seed"},
                        "timestamp_ms": 1700000002000,
                    },
                ]
            )

            # Verify ListOffsets timestamp lookup (`offsets_for_times`)
            probe = KafkaConsumer(bootstrap_servers=broker.bootstrap_servers)
            try:
                tp = TopicPartition("events.in", 0)
                found = probe.offsets_for_times({tp: 1700000001500})
                self.assertIsNotNone(found[tp])
                self.assertEqual(found[tp].offset, 1)
                self.assertEqual(found[tp].timestamp, 1700000002000)

                after_end = probe.offsets_for_times({tp: 1700000099999})
                self.assertIsNone(after_end[tp])
            finally:
                probe.close()

            # Consumer 1 joins group (FindCoordinator -> JoinGroup -> SyncGroup -> Fetch -> OffsetCommit)
            c1 = KafkaConsumer(
                "events.in",
                bootstrap_servers=broker.bootstrap_servers,
                group_id="billing-workers",
                auto_offset_reset="earliest",
                enable_auto_commit=False,
                fetch_max_wait_ms=40,
                consumer_timeout_ms=2000,
            )
            try:
                first = next(iter(c1))
                self.assertEqual(first.offset, 0)
                self.assertEqual(first.key, b"evt-1")
                self.assertEqual(json.loads(first.value.decode("utf-8")), {"kind": "created", "seq": 1})
                self.assertEqual(first.headers, [("x-source", b"seed")])
                c1.commit({TopicPartition("events.in", 0): OffsetAndMetadata(1, "")})
            finally:
                c1.close()

            self.assertEqual(broker.committed_offsets(), {"events.in": {"0": 1}})

            # Consumer 2 in the same group resumes from committed offset 1 via OffsetFetch
            c2 = KafkaConsumer(
                "events.in",
                bootstrap_servers=broker.bootstrap_servers,
                group_id="billing-workers",
                auto_offset_reset="earliest",
                enable_auto_commit=False,
                fetch_max_wait_ms=40,
                consumer_timeout_ms=2000,
            )
            try:
                second = next(iter(c2))
                self.assertEqual(second.offset, 1)
                self.assertEqual(second.key, b"evt-2")
                self.assertEqual(json.loads(second.value.decode("utf-8")), {"kind": "paid", "seq": 2})
                c2.commit()

                # Empty polling must NOT reset broker's last_activity_age so settle_ms works cleanly
                t0 = time.monotonic()
                while time.monotonic() - t0 < 0.25:
                    c2.poll(timeout_ms=30)
                self.assertTrue(broker.all_seeded_consumed())
                self.assertGreaterEqual(broker.last_activity_age(), 0.15)
            finally:
                c2.close()

            self.assertEqual(broker.committed_offsets(), {"events.in": {"0": 2}})

    def test_run_kafka_executes_real_kafka_python_daemon_worker_and_drains_promptly(self) -> None:
        assert kafka is not None
        kafka_site = str(Path(kafka.__file__).resolve().parent.parent)
        worker_src = (
            "import json, os\n"
            "from kafka import KafkaConsumer, KafkaProducer\n"
            "TOPICS = ['payments.in']\n"
            "bs = os.environ['KAFKA_BOOTSTRAP_SERVERS']\n"
            "consumer = KafkaConsumer(\n"
            "    'payments.in',\n"
            "    bootstrap_servers=bs,\n"
            "    group_id='pay-worker',\n"
            "    auto_offset_reset='earliest',\n"
            "    enable_auto_commit=False,\n"
            "    fetch_max_wait_ms=40,\n"
            ")\n"
            "producer = KafkaProducer(bootstrap_servers=bs, compression_type='gzip', acks=1)\n"
            "while True:\n"
            "    records = consumer.poll(timeout_ms=40)\n"
            "    for _tp, msgs in records.items():\n"
            "        for m in msgs:\n"
            "            data = json.loads(m.value.decode('utf-8'))\n"
            "            out = json.dumps({'id': data['id'], 'charged': data['cents']}, sort_keys=True).encode('utf-8')\n"
            "            producer.send('payments.done', key=m.key, value=out, headers=[('x-worker', b'real')]).get(timeout=3)\n"
            "        consumer.commit()\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worker_file = root / "worker.py"
            worker_file.write_text(worker_src, encoding="utf-8")
            trace = Trace(
                id="TR-REAL-1",
                behavior="BEH-PAY-001",
                boundary="pay-worker@1",
                outcome="processed",
                inbound={
                    "messages": [
                        {"topic": "payments.in", "key": "p-1", "value": {"id": "p-1", "cents": 1999}},
                    ]
                },
                state={"none": "empty"},
                env={"clock": "fixed"},
                outbound={},
                source="hand",
            )
            t0 = time.monotonic()
            actuals = run_kafka(
                worker_file,
                [trace],
                root,
                env={"PYTHONPATH": kafka_site},
                runner_config={"drain_timeout": 4.0, "settle_ms": 120, "exit_mode": "auto"},
            )
            elapsed = time.monotonic() - t0
            obs = actuals["TR-REAL-1"]
            self.assertEqual(obs["exit_code"], 0)
            self.assertEqual(obs["committed_offsets"], {"payments.in": {"0": 1}})
            self.assertEqual(
                obs["produced"],
                [
                    {
                        "topic": "payments.done",
                        "key": "p-1",
                        "value": '{"charged": 1999, "id": "p-1"}',
                        "headers": {"x-worker": "real"},
                    }
                ],
            )
            # Drains promptly after settle_ms rather than stalling until drain_timeout (4.0s)
            self.assertLess(elapsed, 2.5)


if __name__ == "__main__":
    unittest.main()
