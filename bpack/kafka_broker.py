"""Pure-Python offline local Mock Kafka Broker (Kafka TCP binary wire protocol).

Provides deterministic, zero-Docker, per-trace isolated Kafka brokers for both:
- Upstream Kafka consumers/workers (`faces.upstream[].protocol: kafka`)
- Downstream Kafka producers (`faces.downstream[].kind: kafka`)

Implements the standard Kafka binary wire protocol (ApiVersions, Metadata,
Produce v0-v7 [MessageSet v0/v1 + RecordBatch v2], Fetch v0-v7, ListOffsets,
FindCoordinator, JoinGroup, SyncGroup, Heartbeat, LeaveGroup, OffsetCommit,
OffsetFetch, InitProducerId) over `127.0.0.1:<ephemeral_port>`.
"""

from __future__ import annotations

import json
import socket
import socketserver
import struct
import threading
import time
import zlib
from dataclasses import dataclass, field
from typing import Any

from bpack.corpus import Trace

# Kafka API keys
API_PRODUCE = 0
API_FETCH = 1
API_LIST_OFFSETS = 2
API_METADATA = 3
API_OFFSET_COMMIT = 8
API_OFFSET_FETCH = 9
API_FIND_COORDINATOR = 10
API_JOIN_GROUP = 11
API_HEARTBEAT = 12
API_LEAVE_GROUP = 13
API_SYNC_GROUP = 14
API_API_VERSIONS = 18
API_INIT_PRODUCER_ID = 22

# Supported API version ranges (all non-flexible framing for maximum client compatibility)
SUPPORTED_API_VERSIONS: tuple[tuple[int, int, int], ...] = (
    (API_PRODUCE, 0, 7),
    (API_FETCH, 0, 7),
    (API_LIST_OFFSETS, 0, 2),
    (API_METADATA, 0, 5),
    (API_OFFSET_COMMIT, 0, 3),
    (API_OFFSET_FETCH, 0, 3),
    (API_FIND_COORDINATOR, 0, 2),
    (API_JOIN_GROUP, 0, 2),
    (API_HEARTBEAT, 0, 2),
    (API_LEAVE_GROUP, 0, 1),
    (API_SYNC_GROUP, 0, 2),
    (API_API_VERSIONS, 0, 2),
    (API_INIT_PRODUCER_ID, 0, 1),
)

ERR_NONE = 0
ERR_OFFSET_OUT_OF_RANGE = 1
ERR_UNKNOWN_TOPIC_OR_PARTITION = 3
ERR_UNSUPPORTED_VERSION = 35


# ---------------------------------------------------------------------------
# CRC32C (Castagnoli) for Kafka RecordBatch v2
# ---------------------------------------------------------------------------

def _build_crc32c_table() -> tuple[int, ...]:
    poly = 0x82F63B78
    table: list[int] = []
    for i in range(256):
        crc = i
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ poly
            else:
                crc >>= 1
        table.append(crc)
    return tuple(table)


_CRC32C_TABLE = _build_crc32c_table()


def crc32c(data: bytes) -> int:
    crc = 0xFFFFFFFF
    table = _CRC32C_TABLE
    for byte in data:
        crc = table[(crc ^ byte) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


# ---------------------------------------------------------------------------
# Binary wire protocol reader / writer helpers
# ---------------------------------------------------------------------------

class _Reader:
    __slots__ = ("_buf", "_pos")

    def __init__(self, data: bytes) -> None:
        self._buf = memoryview(data)
        self._pos = 0

    @property
    def remaining(self) -> int:
        return len(self._buf) - self._pos

    def read_raw(self, n: int) -> bytes:
        if n < 0 or self._pos + n > len(self._buf):
            raise ValueError(f"truncated Kafka frame: need {n} bytes, have {self.remaining}")
        out = bytes(self._buf[self._pos : self._pos + n])
        self._pos += n
        return out

    def read_int8(self) -> int:
        return struct.unpack("!b", self.read_raw(1))[0]

    def read_int16(self) -> int:
        return struct.unpack("!h", self.read_raw(2))[0]

    def read_int32(self) -> int:
        return struct.unpack("!i", self.read_raw(4))[0]

    def read_int64(self) -> int:
        return struct.unpack("!q", self.read_raw(8))[0]

    def read_string(self) -> str:
        n = self.read_int16()
        if n < 0:
            return ""
        return self.read_raw(n).decode("utf-8", errors="replace")

    def read_nullable_string(self) -> str | None:
        n = self.read_int16()
        if n < 0:
            return None
        return self.read_raw(n).decode("utf-8", errors="replace")

    def read_bytes(self) -> bytes | None:
        n = self.read_int32()
        if n < 0:
            return None
        return self.read_raw(n)

    def read_varint(self) -> int:
        shift = 0
        result = 0
        while True:
            b = self.read_raw(1)[0]
            result |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        return (result >> 1) ^ -(result & 1)


def _w_int8(val: int) -> bytes:
    return struct.pack("!b", val)


def _w_int16(val: int) -> bytes:
    return struct.pack("!h", val)


def _w_int32(val: int) -> bytes:
    return struct.pack("!i", val)


def _w_uint32(val: int) -> bytes:
    return struct.pack("!I", val & 0xFFFFFFFF)


def _w_int64(val: int) -> bytes:
    return struct.pack("!q", val)


def _w_string(val: str) -> bytes:
    encoded = val.encode("utf-8")
    return _w_int16(len(encoded)) + encoded


def _w_nullable_string(val: str | None) -> bytes:
    if val is None:
        return _w_int16(-1)
    return _w_string(val)


def _w_bytes(val: bytes | None) -> bytes:
    if val is None:
        return _w_int32(-1)
    return _w_int32(len(val)) + val


def _w_varint(val: int) -> bytes:
    n = (val << 1) ^ (val >> 63)
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def _recv_exact(sock: socket.socket, n: int) -> bytes | None:
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


# ---------------------------------------------------------------------------
# Record model + MessageSet / RecordBatch v2 codecs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class KafkaRecord:
    topic: str
    partition: int
    offset: int
    key: bytes | None
    value: bytes | None
    headers: tuple[tuple[str, bytes | None], ...] = ()
    timestamp_ms: int = 0
    seeded: bool = False

    def to_observation(self, *, service: str | None = None) -> dict[str, Any]:
        key_str = self.key.decode("utf-8", errors="replace") if self.key is not None else None
        val_str = self.value.decode("utf-8", errors="replace") if self.value is not None else None
        entry: dict[str, Any] = {}
        if service is not None:
            entry["service"] = service
        entry["topic"] = self.topic
        entry["key"] = key_str
        entry["value"] = val_str
        if self.headers:
            entry["headers"] = {
                k: (v.decode("utf-8", errors="replace") if v is not None else "")
                for k, v in self.headers
            }
        return entry


def _decode_record_batch_v2(raw: bytes) -> list[tuple[bytes | None, bytes | None, tuple[tuple[str, bytes | None], ...], int]]:
    """Decode one or more Kafka RecordBatch v2 frames into (key, value, headers, ts_ms) tuples."""
    records: list[tuple[bytes | None, bytes | None, tuple[tuple[str, bytes | None], ...], int]] = []
    r = _Reader(raw)
    while r.remaining >= 61:
        _base_offset = r.read_int64()
        batch_len = r.read_int32()
        if batch_len < 49 or batch_len > r.remaining:
            break
        batch_body = _Reader(r.read_raw(batch_len))
        _partition_leader_epoch = batch_body.read_int32()
        magic = batch_body.read_int8()
        if magic != 2:
            break
        _crc = batch_body.read_int32()
        attributes = batch_body.read_int16()
        _last_offset_delta = batch_body.read_int32()
        first_timestamp = batch_body.read_int64()
        _max_timestamp = batch_body.read_int64()
        _producer_id = batch_body.read_int64()
        _producer_epoch = batch_body.read_int16()
        _base_sequence = batch_body.read_int32()
        record_count = batch_body.read_int32()
        rec_bytes = batch_body.read_raw(batch_body.remaining)

        compression = attributes & 0x07
        if compression == 1:  # gzip
            rec_bytes = zlib.decompress(rec_bytes, 16 + zlib.MAX_WBITS)
        elif compression != 0:
            raise ValueError(f"unsupported Kafka compression codec {compression} in mock broker")

        rr = _Reader(rec_bytes)
        for _ in range(max(0, record_count)):
            rec_len = rr.read_varint()
            if rec_len <= 0 or rec_len > rr.remaining:
                break
            item = _Reader(rr.read_raw(rec_len))
            _rec_attrs = item.read_int8()
            ts_delta = item.read_varint()
            _offset_delta = item.read_varint()
            key_len = item.read_varint()
            key = None if key_len < 0 else item.read_raw(key_len)
            val_len = item.read_varint()
            val = None if val_len < 0 else item.read_raw(val_len)
            hdr_count = item.read_varint()
            hdrs: list[tuple[str, bytes | None]] = []
            for _ in range(max(0, hdr_count)):
                hk_len = item.read_varint()
                hk = item.read_raw(hk_len).decode("utf-8", errors="replace") if hk_len >= 0 else ""
                hv_len = item.read_varint()
                hv = None if hv_len < 0 else item.read_raw(hv_len)
                hdrs.append((hk, hv))
            records.append((key, val, tuple(hdrs), first_timestamp + ts_delta))
    return records


def _decode_message_set(raw: bytes) -> list[tuple[bytes | None, bytes | None, tuple[tuple[str, bytes | None], ...], int]]:
    """Decode Kafka MessageSet v0/v1 or RecordBatch v2 (auto-detected via magic byte)."""
    if len(raw) >= 17 and raw[16] == 2:
        return _decode_record_batch_v2(raw)
    records: list[tuple[bytes | None, bytes | None, tuple[tuple[str, bytes | None], ...], int]] = []
    r = _Reader(raw)
    while r.remaining >= 12:
        _offset = r.read_int64()
        msg_size = r.read_int32()
        if msg_size <= 0 or msg_size > r.remaining:
            break
        msg = _Reader(r.read_raw(msg_size))
        _crc = msg.read_int32()
        magic = msg.read_int8()
        attributes = msg.read_int8()
        ts = msg.read_int64() if magic >= 1 else 0
        key = msg.read_bytes()
        val = msg.read_bytes()
        compression = attributes & 0x07
        if compression == 1 and val is not None:
            inner = zlib.decompress(val, 16 + zlib.MAX_WBITS)
            records.extend(_decode_message_set(inner))
        else:
            records.append((key, val, (), ts))
    return records


def _encode_record_batch_v2(records: list[KafkaRecord]) -> bytes:
    """Encode KafkaRecord list as a valid Kafka RecordBatch v2."""
    if not records:
        return b""
    base_offset = records[0].offset
    first_ts = records[0].timestamp_ms
    max_ts = max(rec.timestamp_ms for rec in records)
    last_offset_delta = records[-1].offset - base_offset

    rec_buf = bytearray()
    for rec in records:
        item = bytearray()
        item.extend(_w_int8(0))  # attributes
        item.extend(_w_varint(rec.timestamp_ms - first_ts))
        item.extend(_w_varint(rec.offset - base_offset))
        if rec.key is None:
            item.extend(_w_varint(-1))
        else:
            item.extend(_w_varint(len(rec.key)))
            item.extend(rec.key)
        if rec.value is None:
            item.extend(_w_varint(-1))
        else:
            item.extend(_w_varint(len(rec.value)))
            item.extend(rec.value)
        item.extend(_w_varint(len(rec.headers)))
        for hk, hv in rec.headers:
            hk_bytes = hk.encode("utf-8")
            item.extend(_w_varint(len(hk_bytes)))
            item.extend(hk_bytes)
            if hv is None:
                item.extend(_w_varint(-1))
            else:
                item.extend(_w_varint(len(hv)))
                item.extend(hv)
        rec_buf.extend(_w_varint(len(item)))
        rec_buf.extend(item)

    crc_body = bytearray()
    crc_body.extend(_w_int16(0))  # attributes (uncompressed)
    crc_body.extend(_w_int32(last_offset_delta))
    crc_body.extend(_w_int64(first_ts))
    crc_body.extend(_w_int64(max_ts))
    crc_body.extend(_w_int64(-1))  # producer_id
    crc_body.extend(_w_int16(-1))  # producer_epoch
    crc_body.extend(_w_int32(-1))  # base_sequence
    crc_body.extend(_w_int32(len(records)))
    crc_body.extend(rec_buf)

    checksum = crc32c(bytes(crc_body))
    batch_body = _w_int32(0) + _w_int8(2) + _w_uint32(checksum) + bytes(crc_body)
    return _w_int64(base_offset) + _w_int32(len(batch_body)) + batch_body


def _encode_message_set_v1(records: list[KafkaRecord]) -> bytes:
    """Encode KafkaRecord list as a valid Kafka MessageSet v1 (for Fetch v0-v3)."""
    out = bytearray()
    for rec in records:
        msg_body = (
            _w_int8(1)  # magic = 1
            + _w_int8(0)  # attributes
            + _w_int64(rec.timestamp_ms)
            + _w_bytes(rec.key)
            + _w_bytes(rec.value)
        )
        crc = zlib.crc32(msg_body) & 0xFFFFFFFF
        msg = _w_uint32(crc) + msg_body
        out.extend(_w_int64(rec.offset))
        out.extend(_w_int32(len(msg)))
        out.extend(msg)
    return bytes(out)


# ---------------------------------------------------------------------------
# In-memory Mock Kafka Broker
# ---------------------------------------------------------------------------

def _coerce_bytes(val: Any) -> bytes | None:
    if val is None:
        return None
    if isinstance(val, bytes):
        return val
    if isinstance(val, (dict, list)):
        return json.dumps(val, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return str(val).encode("utf-8")


def _coerce_headers(raw: Any) -> tuple[tuple[str, bytes | None], ...]:
    if not raw:
        return ()
    if isinstance(raw, dict):
        return tuple((str(k), _coerce_bytes(v)) for k, v in sorted(raw.items()))
    if isinstance(raw, list):
        out: list[tuple[str, bytes | None]] = []
        for item in raw:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                out.append((str(item[0]), _coerce_bytes(item[1])))
        return tuple(out)
    return ()


class _ThreadingTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class MockKafkaBroker:
    """Ephemeral localhost Kafka wire-protocol broker for deterministic trace execution."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        produce_faults: dict[str, int] | None = None,
    ) -> None:
        self.host = host
        self.port: int = 0
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._topics: dict[str, dict[int, list[KafkaRecord]]] = {}
        self._produced: list[KafkaRecord] = []
        self._seeded_highwater: dict[tuple[str, int], int] = {}
        self._fetched_highwater: dict[tuple[str, int], int] = {}
        self._committed: dict[str, dict[tuple[str, int], int]] = {}
        self._group_assignments: dict[str, dict[str, bytes]] = {}
        self._group_members: dict[str, list[str]] = {}
        self._produce_faults: dict[str, int] = dict(produce_faults or {})
        self._last_activity = time.monotonic()
        self._stopped = False
        self._server: _ThreadingTCPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def bootstrap_servers(self) -> str:
        return f"{self.host}:{self.port}"

    def start(self) -> str:
        broker = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                sock: socket.socket = self.request
                sock.settimeout(0.02)
                while not broker._stopped:
                    try:
                        hdr = _recv_exact(sock, 4)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    if hdr is None:
                        break
                    frame_len = struct.unpack("!i", hdr)[0]
                    if frame_len <= 0 or frame_len > 32 * 1024 * 1024:
                        break
                    try:
                        payload = _recv_exact(sock, frame_len)
                    except OSError:
                        break
                    if payload is None:
                        break
                    resp = broker._dispatch(payload)
                    if resp is not None:
                        try:
                            sock.sendall(_w_int32(len(resp)) + resp)
                        except OSError:
                            break

        self._server = _ThreadingTCPServer((self.host, 0), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self._thread.start()
        return self.bootstrap_servers

    def stop(self) -> None:
        with self._cond:
            self._stopped = True
            self._cond.notify_all()
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except OSError:
                pass
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def __enter__(self) -> MockKafkaBroker:
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    def ensure_topic(self, topic: str, partitions: int = 1) -> None:
        with self._lock:
            parts = self._topics.setdefault(topic, {})
            for p in range(max(1, partitions)):
                parts.setdefault(p, [])

    def seed_messages(self, messages: list[dict[str, Any]]) -> None:
        with self._cond:
            for msg in messages:
                topic = str(msg["topic"])
                partition = int(msg.get("partition", 0))
                key = _coerce_bytes(msg.get("key"))
                value = _coerce_bytes(msg.get("value"))
                headers = _coerce_headers(msg.get("headers"))
                ts = int(msg.get("timestamp_ms", 0))
                parts = self._topics.setdefault(topic, {})
                log = parts.setdefault(partition, [])
                rec = KafkaRecord(
                    topic=topic,
                    partition=partition,
                    offset=len(log),
                    key=key,
                    value=value,
                    headers=headers,
                    timestamp_ms=ts,
                    seeded=True,
                )
                log.append(rec)
                self._seeded_highwater[(topic, partition)] = len(log)
            self._cond.notify_all()

    def produced_messages(self, *, service: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            return [rec.to_observation(service=service) for rec in self._produced]

    def committed_offsets(self) -> dict[str, dict[str, int]]:
        with self._lock:
            merged: dict[str, dict[str, int]] = {}
            for group_map in self._committed.values():
                for (topic, partition), offset in sorted(group_map.items()):
                    merged.setdefault(topic, {})[str(partition)] = offset
            return merged

    def all_seeded_consumed(self) -> bool:
        with self._lock:
            if not self._seeded_highwater:
                return True
            for tp, needed in self._seeded_highwater.items():
                fetched = self._fetched_highwater.get(tp, 0)
                committed = max(
                    (g.get(tp, 0) for g in self._committed.values()),
                    default=0,
                )
                if max(fetched, committed) < needed:
                    return False
            return True

    def last_activity_age(self) -> float:
        with self._lock:
            return time.monotonic() - self._last_activity

    # -----------------------------------------------------------------------
    # Wire protocol dispatcher & handlers
    # -----------------------------------------------------------------------

    def _dispatch(self, payload: bytes) -> bytes | None:
        r = _Reader(payload)
        api_key = r.read_int16()
        api_version = r.read_int16()
        corr_id = r.read_int32()
        _client_id = r.read_nullable_string()

        if api_key not in (API_FETCH, API_HEARTBEAT):
            with self._lock:
                self._last_activity = time.monotonic()

        if api_key == API_API_VERSIONS:
            body = self._handle_api_versions(api_version)
        elif api_key == API_METADATA:
            body = self._handle_metadata(api_version, r)
        elif api_key == API_PRODUCE:
            body = self._handle_produce(api_version, r)
            if body is None:
                return None  # acks == 0
        elif api_key == API_FETCH:
            body = self._handle_fetch(api_version, r)
        elif api_key == API_LIST_OFFSETS:
            body = self._handle_list_offsets(api_version, r)
        elif api_key == API_FIND_COORDINATOR:
            body = self._handle_find_coordinator(api_version, r)
        elif api_key == API_JOIN_GROUP:
            body = self._handle_join_group(api_version, r)
        elif api_key == API_SYNC_GROUP:
            body = self._handle_sync_group(api_version, r)
        elif api_key == API_HEARTBEAT:
            body = self._handle_heartbeat(api_version, r)
        elif api_key == API_LEAVE_GROUP:
            body = self._handle_leave_group(api_version, r)
        elif api_key == API_OFFSET_COMMIT:
            body = self._handle_offset_commit(api_version, r)
        elif api_key == API_OFFSET_FETCH:
            body = self._handle_offset_fetch(api_version, r)
        elif api_key == API_INIT_PRODUCER_ID:
            body = self._handle_init_producer_id(api_version, r)
        else:
            body = _w_int16(ERR_UNSUPPORTED_VERSION)
        return _w_int32(corr_id) + body

    def _handle_api_versions(self, version: int) -> bytes:
        # Per KIP-482, if client requests v3+ (flexible) and broker supports up to v2,
        # respond with v0 format + ERR_UNSUPPORTED_VERSION and the supported range table.
        error_code = ERR_NONE if version <= 2 else ERR_UNSUPPORTED_VERSION
        out = bytearray()
        out.extend(_w_int16(error_code))
        out.extend(_w_int32(len(SUPPORTED_API_VERSIONS)))
        for key, min_v, max_v in SUPPORTED_API_VERSIONS:
            out.extend(_w_int16(key))
            out.extend(_w_int16(min_v))
            out.extend(_w_int16(max_v))
        if error_code == ERR_NONE and version >= 1:
            out.extend(_w_int32(0))  # throttle_time_ms
        return bytes(out)

    def _handle_metadata(self, version: int, r: _Reader) -> bytes:
        topic_count = r.read_int32()
        requested: list[str] | None = None
        if topic_count >= 0:
            requested = [r.read_string() for _ in range(topic_count)]
        allow_auto_create = True
        if version >= 4 and r.remaining >= 1:
            allow_auto_create = bool(r.read_int8())

        with self._lock:
            if requested is None or len(requested) == 0:
                topics = sorted(self._topics.keys())
            else:
                topics = []
                for t in requested:
                    if t not in self._topics and allow_auto_create:
                        self._topics[t] = {0: []}
                    topics.append(t)
            topic_partitions = {
                t: sorted(self._topics[t].keys()) if t in self._topics else None
                for t in topics
            }

        out = bytearray()
        if version >= 3:
            out.extend(_w_int32(0))  # throttle_time_ms
        # brokers array (single broker: node_id=1)
        out.extend(_w_int32(1))
        out.extend(_w_int32(1))  # node_id
        out.extend(_w_string(self.host))
        out.extend(_w_int32(self.port))
        if version >= 1:
            out.extend(_w_nullable_string(None))  # rack
        if version >= 2:
            out.extend(_w_nullable_string("bpack-mock-cluster"))  # cluster_id
        if version >= 1:
            out.extend(_w_int32(1))  # controller_id

        # topics array
        out.extend(_w_int32(len(topics)))
        for topic in topics:
            parts = topic_partitions[topic]
            if parts is None:
                out.extend(_w_int16(ERR_UNKNOWN_TOPIC_OR_PARTITION))
                out.extend(_w_string(topic))
                if version >= 1:
                    out.extend(_w_int8(0))  # is_internal
                out.extend(_w_int32(0))  # partitions
                continue
            out.extend(_w_int16(ERR_NONE))
            out.extend(_w_string(topic))
            if version >= 1:
                out.extend(_w_int8(0))  # is_internal
            out.extend(_w_int32(len(parts)))
            for pid in parts:
                out.extend(_w_int16(ERR_NONE))
                out.extend(_w_int32(pid))
                out.extend(_w_int32(1))  # leader
                out.extend(_w_int32(1))  # replicas len
                out.extend(_w_int32(1))  # replica node 1
                out.extend(_w_int32(1))  # isr len
                out.extend(_w_int32(1))  # isr node 1
                if version >= 5:
                    out.extend(_w_int32(0))  # offline_replicas
        return bytes(out)

    def _handle_produce(self, version: int, r: _Reader) -> bytes | None:
        if version >= 3:
            _transactional_id = r.read_nullable_string()
        acks = r.read_int16()
        _timeout_ms = r.read_int32()
        topic_count = r.read_int32()
        responses: list[tuple[str, list[tuple[int, int, int]]]] = []

        with self._cond:
            for _ in range(topic_count):
                topic = r.read_string()
                part_count = r.read_int32()
                part_results: list[tuple[int, int, int]] = []
                fault_code = self._produce_faults.get(topic, self._produce_faults.get("*", ERR_NONE))
                for _ in range(part_count):
                    pid = r.read_int32()
                    record_bytes = r.read_bytes() or b""
                    if fault_code != ERR_NONE:
                        part_results.append((pid, fault_code, -1))
                        continue
                    decoded = _decode_message_set(record_bytes)
                    parts = self._topics.setdefault(topic, {})
                    log = parts.setdefault(pid, [])
                    base_offset = len(log)
                    for key, val, hdrs, ts in decoded:
                        rec = KafkaRecord(
                            topic=topic,
                            partition=pid,
                            offset=len(log),
                            key=key,
                            value=val,
                            headers=hdrs,
                            timestamp_ms=ts,
                            seeded=False,
                        )
                        log.append(rec)
                        self._produced.append(rec)
                    part_results.append((pid, ERR_NONE, base_offset))
                responses.append((topic, part_results))
            self._last_activity = time.monotonic()
            self._cond.notify_all()

        if acks == 0:
            return None

        out = bytearray()
        out.extend(_w_int32(len(responses)))
        for topic, part_results in responses:
            out.extend(_w_string(topic))
            out.extend(_w_int32(len(part_results)))
            for pid, err, base_offset in part_results:
                out.extend(_w_int32(pid))
                out.extend(_w_int16(err))
                out.extend(_w_int64(base_offset))
                if version >= 2:
                    out.extend(_w_int64(-1))  # log_append_time_ms
                if version >= 5:
                    out.extend(_w_int64(0))  # log_start_offset
        if version >= 1:
            out.extend(_w_int32(0))  # throttle_time_ms
        return bytes(out)

    def _handle_list_offsets(self, version: int, r: _Reader) -> bytes:
        _replica_id = r.read_int32()
        if version >= 2:
            _isolation_level = r.read_int8()
        topic_count = r.read_int32()
        out = bytearray()
        if version >= 2:
            out.extend(_w_int32(0))  # throttle_time_ms
        out.extend(_w_int32(topic_count))
        with self._lock:
            for _ in range(topic_count):
                topic = r.read_string()
                part_count = r.read_int32()
                out.extend(_w_string(topic))
                out.extend(_w_int32(part_count))
                for _ in range(part_count):
                    pid = r.read_int32()
                    ts = r.read_int64()
                    if version == 0:
                        _max_num = r.read_int32()
                    log = self._topics.get(topic, {}).get(pid, [])
                    if ts == -2:
                        res_ts, offset = -1, 0
                    elif ts == -1:
                        res_ts, offset = -1, len(log)
                    else:
                        matched = next((rec for rec in log if rec.timestamp_ms >= ts), None)
                        if matched is not None:
                            res_ts, offset = matched.timestamp_ms, matched.offset
                        else:
                            res_ts, offset = -1, -1
                    out.extend(_w_int32(pid))
                    out.extend(_w_int16(ERR_NONE))
                    if version == 0:
                        if offset < 0:
                            out.extend(_w_int32(0))
                        else:
                            out.extend(_w_int32(1))
                            out.extend(_w_int64(offset))
                    else:
                        out.extend(_w_int64(res_ts))
                        out.extend(_w_int64(offset))
        return bytes(out)

    def _handle_fetch(self, version: int, r: _Reader) -> bytes:
        _replica_id = r.read_int32()
        max_wait_ms = r.read_int32()
        _min_bytes = r.read_int32()
        if version >= 3:
            _max_bytes = r.read_int32()
        if version >= 4:
            _isolation_level = r.read_int8()
        if version >= 7:
            _session_id = r.read_int32()
            _session_epoch = r.read_int32()

        topic_count = r.read_int32()
        req_topics: list[tuple[str, list[tuple[int, int]]]] = []
        for _ in range(topic_count):
            topic = r.read_string()
            part_count = r.read_int32()
            req_parts: list[tuple[int, int]] = []
            for _ in range(part_count):
                pid = r.read_int32()
                fetch_offset = r.read_int64()
                if version >= 5:
                    _log_start_offset = r.read_int64()
                _part_max_bytes = r.read_int32()
                req_parts.append((pid, fetch_offset))
            req_topics.append((topic, req_parts))
        if version >= 7 and r.remaining >= 4:
            forgotten_count = r.read_int32()
            for _ in range(max(0, forgotten_count)):
                _ft = r.read_string()
                fp_count = r.read_int32()
                for _ in range(max(0, fp_count)):
                    _fp = r.read_int32()

        def _collect() -> tuple[bool, list[tuple[str, list[tuple[int, list[KafkaRecord], int]]]]]:
            any_data = False
            collected: list[tuple[str, list[tuple[int, list[KafkaRecord], int]]]] = []
            for topic, req_parts in req_topics:
                part_out: list[tuple[int, list[KafkaRecord], int]] = []
                for pid, fetch_offset in req_parts:
                    log = self._topics.get(topic, {}).get(pid, [])
                    hwm = len(log)
                    recs = log[fetch_offset:] if 0 <= fetch_offset < hwm else []
                    if recs:
                        any_data = True
                        prev = self._fetched_highwater.get((topic, pid), 0)
                        self._fetched_highwater[(topic, pid)] = max(prev, recs[-1].offset + 1)
                    part_out.append((pid, recs, hwm))
                collected.append((topic, part_out))
            return any_data, collected

        with self._cond:
            has_data, collected = _collect()
            if not has_data and max_wait_ms > 0 and not self._stopped:
                wait_s = min(max_wait_ms / 1000.0, 0.2)
                self._cond.wait(timeout=wait_s)
                has_data, collected = _collect()
            if has_data:
                self._last_activity = time.monotonic()

        out = bytearray()
        if version >= 1:
            out.extend(_w_int32(0))  # throttle_time_ms
        if version >= 7:
            out.extend(_w_int16(ERR_NONE))  # error_code
            out.extend(_w_int32(0))  # session_id
        out.extend(_w_int32(len(collected)))
        for topic, part_out in collected:
            out.extend(_w_string(topic))
            out.extend(_w_int32(len(part_out)))
            for pid, recs, hwm in part_out:
                out.extend(_w_int32(pid))
                out.extend(_w_int16(ERR_NONE))
                out.extend(_w_int64(hwm))  # high_watermark
                if version >= 4:
                    out.extend(_w_int64(hwm))  # last_stable_offset
                if version >= 5:
                    out.extend(_w_int64(0))  # log_start_offset
                if version >= 4:
                    out.extend(_w_int32(0))  # aborted_transactions
                encoded = _encode_record_batch_v2(recs) if version >= 4 else _encode_message_set_v1(recs)
                out.extend(_w_bytes(encoded))
        return bytes(out)

    def _handle_find_coordinator(self, version: int, r: _Reader) -> bytes:
        _key = r.read_string()
        if version >= 1 and r.remaining >= 1:
            _key_type = r.read_int8()
        out = bytearray()
        if version >= 1:
            out.extend(_w_int32(0))  # throttle_time_ms
        out.extend(_w_int16(ERR_NONE))
        if version >= 1:
            out.extend(_w_nullable_string(None))  # error_message
        out.extend(_w_int32(1))  # node_id
        out.extend(_w_string(self.host))
        out.extend(_w_int32(self.port))
        return bytes(out)

    def _handle_join_group(self, version: int, r: _Reader) -> bytes:
        group_id = r.read_string()
        _session_timeout = r.read_int32()
        if version >= 1:
            _rebalance_timeout = r.read_int32()
        member_id = r.read_string()
        _protocol_type = r.read_string()
        proto_count = r.read_int32()
        protocols: list[tuple[str, bytes]] = []
        for _ in range(proto_count):
            name = r.read_string()
            meta = r.read_bytes() or b""
            protocols.append((name, meta))

        if not member_id:
            member_id = f"bpack-member-{group_id}-1"
        chosen_proto = protocols[0][0] if protocols else "range"
        chosen_meta = protocols[0][1] if protocols else b""
        with self._lock:
            members = self._group_members.setdefault(group_id, [])
            if member_id not in members:
                members.append(member_id)

        out = bytearray()
        if version >= 2:
            out.extend(_w_int32(0))  # throttle_time_ms
        out.extend(_w_int16(ERR_NONE))
        out.extend(_w_int32(1))  # generation_id
        out.extend(_w_string(chosen_proto))
        out.extend(_w_string(member_id))  # leader_id
        out.extend(_w_string(member_id))  # member_id
        out.extend(_w_int32(1))  # members array
        out.extend(_w_string(member_id))
        out.extend(_w_bytes(chosen_meta))
        return bytes(out)

    def _handle_sync_group(self, version: int, r: _Reader) -> bytes:
        group_id = r.read_string()
        _gen_id = r.read_int32()
        member_id = r.read_string()
        assign_count = r.read_int32()
        assignment = b""
        with self._lock:
            store = self._group_assignments.setdefault(group_id, {})
            for _ in range(assign_count):
                mid = r.read_string()
                data = r.read_bytes() or b""
                store[mid] = data
            assignment = store.get(member_id, b"")

        out = bytearray()
        if version >= 1:
            out.extend(_w_int32(0))  # throttle_time_ms
        out.extend(_w_int16(ERR_NONE))
        out.extend(_w_bytes(assignment))
        return bytes(out)

    def _handle_heartbeat(self, version: int, r: _Reader) -> bytes:
        _group_id = r.read_string()
        _gen_id = r.read_int32()
        _member_id = r.read_string()
        out = bytearray()
        if version >= 1:
            out.extend(_w_int32(0))
        out.extend(_w_int16(ERR_NONE))
        return bytes(out)

    def _handle_leave_group(self, version: int, r: _Reader) -> bytes:
        _group_id = r.read_string()
        _member_id = r.read_string()
        out = bytearray()
        if version >= 1:
            out.extend(_w_int32(0))
        out.extend(_w_int16(ERR_NONE))
        return bytes(out)

    def _handle_offset_commit(self, version: int, r: _Reader) -> bytes:
        group_id = r.read_string()
        if version >= 1:
            _gen_id = r.read_int32()
            _member_id = r.read_string()
        if version >= 2:
            _retention_time = r.read_int64()
        topic_count = r.read_int32()
        results: list[tuple[str, list[int]]] = []
        with self._cond:
            gmap = self._committed.setdefault(group_id, {})
            for _ in range(topic_count):
                topic = r.read_string()
                part_count = r.read_int32()
                pids: list[int] = []
                for _ in range(part_count):
                    pid = r.read_int32()
                    offset = r.read_int64()
                    if version == 1:
                        _ts = r.read_int64()
                    _metadata = r.read_nullable_string()
                    gmap[(topic, pid)] = offset
                    pids.append(pid)
                results.append((topic, pids))
            self._last_activity = time.monotonic()
            self._cond.notify_all()

        out = bytearray()
        if version >= 3:
            out.extend(_w_int32(0))  # throttle_time_ms
        out.extend(_w_int32(len(results)))
        for topic, pids in results:
            out.extend(_w_string(topic))
            out.extend(_w_int32(len(pids)))
            for pid in pids:
                out.extend(_w_int32(pid))
                out.extend(_w_int16(ERR_NONE))
        return bytes(out)

    def _handle_offset_fetch(self, version: int, r: _Reader) -> bytes:
        group_id = r.read_string()
        topic_count = r.read_int32()
        req_topics: list[tuple[str, list[int]]] = []
        if topic_count >= 0:
            for _ in range(topic_count):
                topic = r.read_string()
                part_count = r.read_int32()
                pids = [r.read_int32() for _ in range(part_count)]
                req_topics.append((topic, pids))

        with self._lock:
            gmap = self._committed.get(group_id, {})
            if topic_count < 0:
                by_topic: dict[str, list[int]] = {}
                for topic, pid in gmap:
                    by_topic.setdefault(topic, []).append(pid)
                req_topics = [(t, sorted(ps)) for t, ps in sorted(by_topic.items())]
            resolved = [
                (topic, [(pid, gmap.get((topic, pid), -1)) for pid in pids])
                for topic, pids in req_topics
            ]

        out = bytearray()
        if version >= 3:
            out.extend(_w_int32(0))  # throttle_time_ms
        out.extend(_w_int32(len(resolved)))
        for topic, part_offsets in resolved:
            out.extend(_w_string(topic))
            out.extend(_w_int32(len(part_offsets)))
            for pid, offset in part_offsets:
                out.extend(_w_int32(pid))
                out.extend(_w_int64(offset))
                out.extend(_w_nullable_string(None))  # metadata
                out.extend(_w_int16(ERR_NONE))
        if version >= 2:
            out.extend(_w_int16(ERR_NONE))  # group error_code
        return bytes(out)

    def _handle_init_producer_id(self, version: int, r: _Reader) -> bytes:
        _tx_id = r.read_nullable_string()
        _tx_timeout = r.read_int32()
        out = bytearray()
        out.extend(_w_int32(0))  # throttle_time_ms
        out.extend(_w_int16(ERR_NONE))
        out.extend(_w_int64(1))  # producer_id
        out.extend(_w_int16(0))  # producer_epoch
        return bytes(out)


# ---------------------------------------------------------------------------
# Downstream Kafka Replay Context (`faces.downstream[].kind: kafka`)
# ---------------------------------------------------------------------------

def kafka_downstream_faces(boundary: dict | None) -> list[dict]:
    """Return declared `faces.downstream` entries with `kind == 'kafka'`."""
    if not isinstance(boundary, dict):
        return []
    faces = (boundary.get("faces") or {}).get("downstream") or []
    return [
        face
        for face in faces
        if isinstance(face, dict)
        and face.get("kind") == "kafka"
        and isinstance(face.get("name"), str)
        and face["name"].strip()
        and isinstance(face.get("bootstrap_env"), str)
        and face["bootstrap_env"].strip()
    ]


class KafkaReplayContext:
    """Context manager running ephemeral MockKafkaBrokers for `kind: kafka` downstream faces."""

    def __init__(
        self,
        boundary: dict | None,
        trace: Trace,
        *,
        shared_brokers: dict[str, MockKafkaBroker] | None = None,
    ) -> None:
        self._faces = kafka_downstream_faces(boundary)
        self._trace = trace
        self._shared = dict(shared_brokers or {})
        self._owned: list[MockKafkaBroker] = []
        self._face_brokers: list[tuple[str, MockKafkaBroker]] = []
        self.env: dict[str, str] = {}

    def _faults_for_service(self, service: str) -> dict[str, int]:
        faults: dict[str, int] = {}
        for item in self._trace.downstream or []:
            if not isinstance(item, dict) or item.get("service") != service:
                continue
            code = item.get("error_code")
            if isinstance(code, int) and not isinstance(code, bool):
                topic = str(item.get("topic") or "*")
                faults[topic] = code
        return faults

    def __enter__(self) -> dict[str, str]:
        for face in self._faces:
            service = str(face["name"])
            env_name = str(face["bootstrap_env"])
            if env_name in self._shared:
                broker = self._shared[env_name]
            else:
                broker = MockKafkaBroker(produce_faults=self._faults_for_service(service))
                broker.start()
                self._owned.append(broker)
                self._shared[env_name] = broker
            for topic in face.get("topics") or ():
                if isinstance(topic, str) and topic.strip():
                    broker.ensure_topic(topic.strip())
            self._face_brokers.append((service, broker))
            self.env[env_name] = broker.bootstrap_servers
        return dict(self.env)

    def __exit__(self, exc_type, exc, tb) -> None:
        for broker in self._owned:
            broker.stop()
        self._owned.clear()

    def recorded_messages(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for service, broker in self._face_brokers:
            out.extend(broker.produced_messages(service=service))
        return out


# ---------------------------------------------------------------------------
# Minimal stdlib Kafka Wire Client (for zero-dep Python SUTs & tests)
# ---------------------------------------------------------------------------

class SimpleKafkaClient:
    """Zero-dependency Kafka wire-protocol client for tests and lightweight scripts."""

    def __init__(self, bootstrap_servers: str, *, timeout: float = 5.0) -> None:
        host, port_s = bootstrap_servers.split(",", 1)[0].rsplit(":", 1)
        self.host = host.strip()
        self.port = int(port_s.strip())
        self.timeout = timeout
        self._corr = 0
        self._sock: socket.socket | None = None

    def connect(self) -> SimpleKafkaClient:
        if self._sock is None:
            self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        return self

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def __enter__(self) -> SimpleKafkaClient:
        return self.connect()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _call(self, api_key: int, api_version: int, body: bytes) -> _Reader:
        self.connect()
        assert self._sock is not None
        self._corr += 1
        req = (
            _w_int16(api_key)
            + _w_int16(api_version)
            + _w_int32(self._corr)
            + _w_nullable_string("bpack-simple-client")
            + body
        )
        self._sock.sendall(_w_int32(len(req)) + req)
        hdr = _recv_exact(self._sock, 4)
        if hdr is None:
            raise ConnectionError("Kafka broker closed connection")
        length = struct.unpack("!i", hdr)[0]
        payload = _recv_exact(self._sock, length)
        if payload is None:
            raise ConnectionError("truncated Kafka response")
        r = _Reader(payload)
        _resp_corr = r.read_int32()
        return r

    def api_versions(self) -> dict[int, tuple[int, int]]:
        r = self._call(API_API_VERSIONS, 2, b"")
        err = r.read_int16()
        if err != ERR_NONE:
            raise RuntimeError(f"ApiVersions error {err}")
        count = r.read_int32()
        out: dict[int, tuple[int, int]] = {}
        for _ in range(count):
            k = r.read_int16()
            mn = r.read_int16()
            mx = r.read_int16()
            out[k] = (mn, mx)
        return out

    def produce(
        self,
        topic: str,
        value: Any,
        *,
        key: Any = None,
        headers: dict[str, Any] | None = None,
        partition: int = 0,
        use_v2: bool = True,
    ) -> tuple[int, int]:
        """Produce one record; returns (error_code, base_offset)."""
        rec = KafkaRecord(
            topic=topic,
            partition=partition,
            offset=0,
            key=_coerce_bytes(key),
            value=_coerce_bytes(value),
            headers=_coerce_headers(headers),
            timestamp_ms=0,
        )
        if use_v2:
            batch = _encode_record_batch_v2([rec])
            body = (
                _w_nullable_string(None)  # transactional_id
                + _w_int16(1)  # acks=1
                + _w_int32(5000)  # timeout_ms
                + _w_int32(1)  # topics
                + _w_string(topic)
                + _w_int32(1)  # partitions
                + _w_int32(partition)
                + _w_bytes(batch)
            )
            r = self._call(API_PRODUCE, 3, body)
        else:
            mset = _encode_message_set_v1([rec])
            body = (
                _w_int16(1)
                + _w_int32(5000)
                + _w_int32(1)
                + _w_string(topic)
                + _w_int32(1)
                + _w_int32(partition)
                + _w_bytes(mset)
            )
            r = self._call(API_PRODUCE, 1, body)
        _tc = r.read_int32()
        _t = r.read_string()
        _pc = r.read_int32()
        _pid = r.read_int32()
        err = r.read_int16()
        base_offset = r.read_int64()
        return err, base_offset

    def fetch(
        self,
        topic: str,
        *,
        partition: int = 0,
        offset: int = 0,
        max_wait_ms: int = 50,
        use_v2: bool = True,
    ) -> list[dict[str, Any]]:
        if use_v2:
            body = (
                _w_int32(-1)  # replica_id
                + _w_int32(max_wait_ms)
                + _w_int32(1)  # min_bytes
                + _w_int32(1048576)  # max_bytes
                + _w_int8(0)  # isolation_level
                + _w_int32(1)  # topics
                + _w_string(topic)
                + _w_int32(1)  # partitions
                + _w_int32(partition)
                + _w_int64(offset)
                + _w_int32(1048576)
            )
            r = self._call(API_FETCH, 4, body)
            _throttle = r.read_int32()
        else:
            body = (
                _w_int32(-1)
                + _w_int32(max_wait_ms)
                + _w_int32(1)
                + _w_int32(1)
                + _w_string(topic)
                + _w_int32(1)
                + _w_int32(partition)
                + _w_int64(offset)
                + _w_int32(1048576)
            )
            r = self._call(API_FETCH, 1, body)
            _throttle = r.read_int32()

        tc = r.read_int32()
        results: list[dict[str, Any]] = []
        for _ in range(tc):
            tname = r.read_string()
            pc = r.read_int32()
            for _ in range(pc):
                pid = r.read_int32()
                err = r.read_int16()
                _hwm = r.read_int64()
                if use_v2:
                    _lso = r.read_int64()
                    aborted_cnt = r.read_int32()
                    for _ in range(max(0, aborted_cnt)):
                        _apid = r.read_int64()
                        _aoff = r.read_int64()
                raw = r.read_bytes() or b""
                if err == ERR_NONE and raw:
                    for idx, (k, v, hdrs, _ts) in enumerate(_decode_message_set(raw)):
                        rec = KafkaRecord(
                            topic=tname,
                            partition=pid,
                            offset=offset + idx,
                            key=k,
                            value=v,
                            headers=hdrs,
                        )
                        results.append(rec.to_observation())
        return results

    def commit_offset(
        self,
        group_id: str,
        topic: str,
        offset: int,
        *,
        partition: int = 0,
    ) -> int:
        body = (
            _w_string(group_id)
            + _w_int32(1)  # generation_id
            + _w_string("bpack-simple-client")
            + _w_int64(-1)  # retention_time
            + _w_int32(1)
            + _w_string(topic)
            + _w_int32(1)
            + _w_int32(partition)
            + _w_int64(offset)
            + _w_nullable_string(None)
        )
        r = self._call(API_OFFSET_COMMIT, 2, body)
        _tc = r.read_int32()
        _t = r.read_string()
        _pc = r.read_int32()
        _pid = r.read_int32()
        return r.read_int16()

    def fetch_offset(self, group_id: str, topic: str, *, partition: int = 0) -> int:
        body = (
            _w_string(group_id)
            + _w_int32(1)
            + _w_string(topic)
            + _w_int32(1)
            + _w_int32(partition)
        )
        r = self._call(API_OFFSET_FETCH, 2, body)
        _tc = r.read_int32()
        _t = r.read_string()
        _pc = r.read_int32()
        _pid = r.read_int32()
        return r.read_int64()
