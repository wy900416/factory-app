"""Isolated mutable state (`mode: inside`) materialization and observation (fs + sqlite)."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from bpack.corpus import Trace

INSIDE_KINDS = frozenset({"fs", "sqlite"})


def _runner_error(message: str) -> ValueError:
    from bpack.runner import RunnerError

    return RunnerError(message)


def inside_stores(boundary: dict | None) -> dict[str, dict]:
    """Return declared `mode: inside` stores configured with `kind` and `target`."""
    if not isinstance(boundary, dict):
        return {}
    state = boundary.get("state") or {}
    if not isinstance(state, dict):
        return {}
    stores: dict[str, dict] = {}
    for name, decl in state.items():
        if (
            isinstance(decl, dict)
            and decl.get("mode") == "inside"
            and decl.get("kind") in INSIDE_KINDS
            and isinstance(decl.get("target"), str)
            and decl["target"].strip()
        ):
            stores[str(name)] = decl
    return stores


def _safe_relative(base: Path, raw: str, *, label: str) -> Path:
    candidate = Path(raw)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise _runner_error(f"{label} must be a relative path inside the workspace: {raw!r}")
    resolved = (base / candidate).resolve()
    try:
        resolved.relative_to(base.resolve())
    except ValueError as exc:
        raise _runner_error(f"{label} escapes the workspace: {raw!r}") from exc
    return resolved


def _copy_entry(source: Path, target: Path) -> None:
    if source.is_dir():
        shutil.copytree(source, target, dirs_exist_ok=True)
    elif source.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    else:
        raise _runner_error(f"unsupported fixture path: {source}")


class SeedCache:
    """Thread-safe cache of compiled `.sqlite` databases built from `.sql` seeds."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self._entries: dict[Path, Path] = {}

    def __enter__(self) -> SeedCache:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="bp-seeds-")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        tmpdir = self._tmpdir
        self._tmpdir = None
        self._entries.clear()
        if tmpdir is not None:
            tmpdir.cleanup()

    def materialize_sql(
        self,
        source: Path,
        target: Path,
        *,
        trace_id: str,
        store_name: str,
        ref: str,
    ) -> None:
        if self._tmpdir is None:
            _init_sqlite_from_sql(source, target, trace_id=trace_id, store_name=store_name, ref=ref)
            return
        key = source.resolve()
        with self._lock:
            cached = self._entries.get(key)
            if cached is None:
                digest = hashlib.sha256(str(key).encode("utf-8")).hexdigest()[:16]
                cached = Path(self._tmpdir.name) / f"{digest}.sqlite"
                _init_sqlite_from_sql(source, cached, trace_id=trace_id, store_name=store_name, ref=ref)
                self._entries[key] = cached
            shutil.copyfile(cached, target)


def _init_sqlite_from_sql(
    source: Path,
    target: Path,
    *,
    trace_id: str,
    store_name: str,
    ref: str,
) -> None:
    sql = source.read_text(encoding="utf-8")
    conn = sqlite3.connect(target)
    try:
        conn.executescript(sql)
        conn.commit()
    except sqlite3.Error as exc:
        raise _runner_error(
            f"trace {trace_id}: failed to initialize sqlite store {store_name!r} from {ref!r}: {exc}"
        ) from exc
    finally:
        conn.close()


def _materialize_store(
    *,
    trace_id: str,
    store_name: str,
    decl: dict,
    ref: str,
    root: Path,
    work_dir: Path,
    seed_cache: SeedCache | None = None,
) -> None:
    kind = decl["kind"]
    target_rel = decl["target"]
    target = _safe_relative(
        work_dir, target_rel, label=f"trace {trace_id}: state[{store_name!r}] target",
    )
    if target == work_dir.resolve():
        raise _runner_error(
            f"trace {trace_id}: state[{store_name!r}] target must not be the workspace root"
        )
    if kind == "fs":
        if ref == "empty":
            target.mkdir(parents=True, exist_ok=True)
            return
        source = _safe_relative(
            root, ref, label=f"trace {trace_id}: state[{store_name!r}] fixture",
        )
        if not source.exists():
            raise _runner_error(
                f"trace {trace_id}: missing fixture for store {store_name!r}: {ref!r}"
            )
        _copy_entry(source, target)
        return

    target.parent.mkdir(parents=True, exist_ok=True)
    if ref == "empty":
        return
    source = _safe_relative(
        root, ref, label=f"trace {trace_id}: state[{store_name!r}] fixture",
    )
    if not source.is_file():
        raise _runner_error(
            f"trace {trace_id}: missing sqlite fixture for store {store_name!r}: {ref!r}"
        )
    if ref.lower().endswith(".sql"):
        if seed_cache is not None:
            seed_cache.materialize_sql(
                source, target, trace_id=trace_id, store_name=store_name, ref=ref,
            )
        else:
            _init_sqlite_from_sql(
                source, target, trace_id=trace_id, store_name=store_name, ref=ref,
            )
    else:
        shutil.copyfile(source, target)


@contextmanager
def prepare_trace_workspace(
    trace: Trace,
    root: str | Path,
    boundary: dict | None,
    *,
    seed_cache: SeedCache | None = None,
):
    stores = inside_stores(boundary)
    base = Path(root).resolve()
    if not stores:
        yield base
        return

    with tempfile.TemporaryDirectory(prefix="bp-trace-") as tmp:
        work_dir = Path(tmp).resolve()
        env = (boundary or {}).get("env") or {}
        if str(env.get("git") or "").casefold() == "present":
            (work_dir / ".git").mkdir(exist_ok=True)
        for raw_path in trace.state_paths:
            candidate = Path(raw_path)
            if candidate.is_absolute():
                continue
            source = _safe_relative(base, raw_path, label=f"trace {trace.id}: state path")
            if not source.exists():
                raise _runner_error(f"trace {trace.id}: missing read-only fixture: {raw_path!r}")
            target = _safe_relative(work_dir, raw_path, label=f"trace {trace.id}: state path")
            _copy_entry(source, target)
        for store_name, decl in sorted(stores.items()):
            ref = trace.state_stores.get(store_name, "empty")
            _materialize_store(
                trace_id=trace.id,
                store_name=store_name,
                decl=decl,
                ref=ref,
                root=base,
                work_dir=work_dir,
                seed_cache=seed_cache,
            )
        yield work_dir


def _read_fs_value(path: Path) -> str:
    raw = path.read_bytes()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return "sha256:" + hashlib.sha256(raw).hexdigest()


def _observe_fs(target: Path) -> dict[str, str]:
    if not target.exists():
        return {}
    if target.is_file():
        return {target.name: _read_fs_value(target)}
    if target.is_dir():
        return {
            child.relative_to(target).as_posix(): _read_fs_value(child)
            for child in sorted(target.rglob("*"))
            if child.is_file()
        }
    return {}


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sql_value(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "sha256:" + hashlib.sha256(bytes(value)).hexdigest()
    return value


def _observe_sqlite(target: Path) -> dict[str, list[dict[str, Any]]]:
    if not target.is_file() or target.stat().st_size == 0:
        return {}
    conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name"
            ).fetchall()
        ]
        result: dict[str, list[dict[str, Any]]] = {}
        for table in tables:
            quoted = _quote_ident(table)
            info = conn.execute(f"PRAGMA table_info({quoted})").fetchall()
            columns = [str(row[1]) for row in info]
            pk_cols = [
                str(row[1])
                for row in sorted((row for row in info if row[5] > 0), key=lambda row: row[5])
            ]
            if pk_cols:
                order_by = ", ".join(_quote_ident(col) for col in pk_cols)
                rows = conn.execute(f"SELECT * FROM {quoted} ORDER BY {order_by}").fetchall()
            else:
                try:
                    rows = conn.execute(f"SELECT * FROM {quoted} ORDER BY rowid").fetchall()
                except sqlite3.OperationalError:
                    order_by = ", ".join(_quote_ident(col) for col in columns)
                    query = f"SELECT * FROM {quoted}" + (f" ORDER BY {order_by}" if order_by else "")
                    rows = conn.execute(query).fetchall()
            result[table] = [{col: _sql_value(row[col]) for col in columns} for row in rows]
        return result
    finally:
        conn.close()


def observe_state(work_dir: str | Path, boundary: dict | None) -> dict[str, dict]:
    """Capture canonical post-run observations for every runnable `inside` store."""
    stores = inside_stores(boundary)
    base = Path(work_dir).resolve()
    observed: dict[str, dict] = {}
    for store_name, decl in sorted(stores.items()):
        target = _safe_relative(base, decl["target"], label=f"state[{store_name!r}] target")
        if decl["kind"] == "fs":
            observed[store_name] = _observe_fs(target)
        else:
            observed[store_name] = _observe_sqlite(target)
    return observed
