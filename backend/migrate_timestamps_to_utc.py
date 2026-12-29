#!/usr/bin/env python3
"""Versioned, idempotent legacy local-timestamp -> UTC migration utility.

Background:
Prior to unified UTC storage, application writes used naive host local time
(``datetime.now()``) while Alembic migration ``d6e7f8a9b0c1`` wrote UTC
timestamps on ``LEGACY-MIG-d6e7-*`` synthetic batches.

Safety properties:
- **Fail-fast & explicit operator choice**: startup refuses to boot an
  existing un-stamped database unless the operator explicitly runs either:
    * ``--mark-already-utc`` (Docker / already-UTC deployments: atomically
      revokes pre-upgrade sessions and stamps UTC without shifting data), or
    * ``--source-tz <IANA_TZ> --apply`` (non-UTC bare-metal deployments:
      converts naive timestamps from ``<IANA_TZ>`` to UTC).
- **Deterministic provenance (no brittle heuristics)**: only timestamps with
  100% deterministic UTC provenance are preserved without shifting:
    1. Aware timestamps carrying ``Z`` or an explicit ``±HH:MM`` offset.
    2. ``batches`` rows with ``batch_no LIKE 'LEGACY-MIG-d6e7-%'`` written by
       Alembic ``d6e7f8a9b0c1`` via ``datetime.utcnow()`` / ``CURRENT_TIMESTAMP``.
  All other naive timestamps are converted uniformly from ``--source-tz``.
- **Serialized idempotency**: requires ``system_settings``, acquires a shared
  migration lock (MySQL ``GET_LOCK`` held across commit/rollback + ``FOR UPDATE``;
  SQLite write lock acquired before reading markers), skips any completed marker
  (``fresh:``, ``migrated_from:``, ``already_utc:``) unless ``--force``, and
  guarantees ``timestamps_utc_sessions_revoked_v1`` is completed on every path.
- **WAL-safe SQLite online backup**: uses ``sqlite3.Connection.backup()`` and
  verifies the snapshot with ``PRAGMA quick_check`` before mutating any row.
- **Fractional-second preservation**: stores uniform 26-char
  ``YYYY-MM-DD HH:MM:SS.ffffff`` on SQLite (and preserves fractional seconds on
  ISO-Z MCP metadata columns) so same-second FIFO order is never lost.

Usage:
    # 1) Read-only preflight report (default: --dry-run)
    python backend/migrate_timestamps_to_utc.py --source-tz Asia/Shanghai --dry-run

    # 2) Apply conversion (SQLite WAL-safe online backup, transactional, idempotent)
    python backend/migrate_timestamps_to_utc.py --source-tz Asia/Shanghai --apply

    # 3) Stamp an already-UTC deployment (e.g. Docker UTC containers; revokes legacy sessions)
    python backend/migrate_timestamps_to_utc.py --mark-already-utc
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

_BACKEND_DIR = Path(__file__).resolve().parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from sqlalchemy import inspect as sa_inspect, text  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402

from db import get_engine  # noqa: E402
from time_utils import (  # noqa: E402
    convert_to_utc_naive,
    parse_iana_timezone,
    utc_naive_to_db_str,
    utc_now,
)

UTC_MARKER_KEY = "timestamps_utc_v1"
SESSIONS_REVOKED_KEY = "timestamps_utc_sessions_revoked_v1"
D6E7_BATCH_PREFIX = "LEGACY-MIG-d6e7-"

# (table_name, pk_col, [(column_name, is_text_iso_z), ...])
TIMESTAMP_TARGETS: Sequence[Tuple[str, str, Sequence[Tuple[str, bool]]]] = (
    ("tenants", "id", (("created_at", False),)),
    ("warehouses", "id", (("created_at", False),)),
    ("users", "id", (("created_at", False), ("last_login_at", False))),
    ("contacts", "id", (("created_at", False),)),
    ("materials", "id", (("created_at", False),)),
    ("batches", "id", (("created_at", False),)),
    ("inventory_records", "id", (("created_at", False),)),
    ("batch_consumptions", "id", (("created_at", False),)),
    ("sessions", "id", (("created_at", False), ("expires_at", False), ("revoked_at", False))),
    ("api_keys", "id", (("created_at", False), ("last_used_at", False))),
    ("system_settings", "key", (("updated_at", False),)),
    ("erp_providers", "id", (("test_passed_at", False), ("created_at", False), ("updated_at", False))),
    ("mcp_connections", "id", (("created_at", True), ("updated_at", True))),
    ("mcp_agent_devices", "id", (("last_seen", True), ("created_at", True), ("updated_at", True))),
    ("face_endpoints", "id", (("created_at", False), ("updated_at", False))),
    ("tenant_face_config", "tenant_id", (("created_at", False), ("updated_at", False))),
    ("face_subjects", "id", (("created_at", False), ("updated_at", False))),
    ("face_enrollments", "id", (("enrolled_at", False),)),
    ("face_auth_logs", "id", (("created_at", False),)),
)


def is_utc_marker_completed(marker: Optional[str]) -> bool:
    """Return True for any finalized UTC cutover state (fresh, migrated, or already_utc)."""
    if not marker:
        return False
    return (
        marker.startswith("fresh:")
        or marker.startswith("migrated_from:")
        or marker.startswith("already_utc:")
    )


def _q_ident(name: str, dialect_name: str) -> str:
    return f"`{name}`" if dialect_name == "mysql" else f'"{name}"'


def _read_setting(conn, key: str, *, for_update: bool = False) -> Optional[str]:
    key_col = _q_ident("key", conn.dialect.name)
    suffix = " FOR UPDATE" if (for_update and conn.dialect.name == "mysql") else ""
    row = conn.execute(
        text(f"SELECT value FROM system_settings WHERE {key_col} = :k{suffix}"),
        {"k": key},
    ).first()
    return row[0] if row else None


def _write_setting(conn, key: str, value: str, now_dt: datetime) -> None:
    dialect_name = conn.dialect.name
    now_val = (
        utc_naive_to_db_str(now_dt, always_microseconds=True)
        if dialect_name == "sqlite"
        else now_dt
    )
    key_col = _q_ident("key", dialect_name)
    res = conn.execute(
        text(f"UPDATE system_settings SET value = :v, updated_at = :now WHERE {key_col} = :k"),
        {"v": value, "now": now_val, "k": key},
    )
    if res.rowcount == 0:
        conn.execute(
            text(
                f"INSERT INTO system_settings ({key_col}, value, updated_at) "
                f"VALUES (:k, :v, :now)"
            ),
            {"k": key, "v": value, "now": now_val},
        )


def _acquire_sqlite_write_lock(conn) -> None:
    """Upgrade a SQLite transaction to a RESERVED write lock before reading markers."""
    if conn.dialect.name == "sqlite":
        key_col = _q_ident("key", "sqlite")
        conn.execute(
            text(f"UPDATE system_settings SET value = value WHERE {key_col} = :k"),
            {"k": UTC_MARKER_KEY},
        )


@contextmanager
def migration_advisory_lock(engine: Engine) -> Iterator[None]:
    """Hold a cross-process MySQL advisory lock strictly outside transaction commit/rollback.

    On SQLite, single-writer serialization is enforced by ``_acquire_sqlite_write_lock``
    inside the transaction itself. On MySQL, acquiring ``GET_LOCK`` on a separate
    outer connection ensures the lock is NEVER released before the inner transaction
    commits or rolls back.
    """
    if engine.dialect.name != "mysql":
        yield
        return
    with engine.connect() as lock_conn:
        got = lock_conn.execute(text("SELECT GET_LOCK('warehouse_utc_migration', 30)")).scalar()
        if got != 1:
            raise RuntimeError("获取 MySQL UTC 迁移分布式锁超时，请稍后重试")
        try:
            yield
        finally:
            try:
                lock_conn.execute(text("SELECT RELEASE_LOCK('warehouse_utc_migration')"))
            except Exception:
                pass


def _format_target_value(
    dt_utc: datetime,
    *,
    is_text_iso_z: bool,
    dialect_name: str,
) -> Any:
    if is_text_iso_z:
        base = (
            f"{dt_utc.year:04d}-{dt_utc.month:02d}-{dt_utc.day:02d}"
            f"T{dt_utc.hour:02d}:{dt_utc.minute:02d}:{dt_utc.second:02d}"
        )
        if dt_utc.microsecond:
            return f"{base}.{dt_utc.microsecond:06d}Z"
        return f"{base}Z"
    if dialect_name == "sqlite":
        return utc_naive_to_db_str(dt_utc, always_microseconds=True)
    return dt_utc


def _classify_raw_value(raw: Any) -> str:
    if raw is None:
        return "null"
    if isinstance(raw, datetime):
        return "aware" if raw.tzinfo is not None else "naive"
    s = str(raw).strip()
    if not s:
        return "null"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return "unparseable"
    if dt.tzinfo is not None:
        return "aware"
    if "T" in s:
        return "naive_iso_t"
    return "naive"


def _is_known_utc_row(table_name: str, col_name: str, batch_no: Optional[str]) -> bool:
    """Return True only for rows with 100% deterministic UTC provenance."""
    return (
        table_name == "batches"
        and col_name == "created_at"
        and isinstance(batch_no, str)
        and batch_no.startswith(D6E7_BATCH_PREFIX)
    )


def _resolve_sqlite_backing_file(conn) -> Optional[str]:
    """Return the active filesystem path of the SQLite ``main`` database via ``PRAGMA database_list``.

    Works uniformly for ordinary ``sqlite:///...`` URLs AND URI-based URLs such as
    ``sqlite:///file:/var/lib/warehouse.db?mode=rw&uri=true``. Returns ``None`` for
    in-memory (``:memory:`` / empty path) databases.
    """
    rows = conn.execute(text("PRAGMA database_list")).fetchall()
    for row in rows:
        # Columns: (seq, name, file); preserve exact filename verbatim (never .strip()).
        if len(row) >= 3 and row[1] == "main":
            path = row[2]
            return path if isinstance(path, str) and path != "" else None
    return None


def _create_sqlite_online_backup(db_file: str, now_dt: datetime) -> str:
    """Create a WAL-consistent SQLite snapshot using sqlite3's online backup API."""
    ts_tag = now_dt.strftime("%Y%m%d_%H%M%S_%f")
    backup_path = f"{db_file}.pre_utc_migration.{ts_tag}.bak"
    try:
        src = sqlite3.connect(db_file)
        try:
            dst = sqlite3.connect(backup_path)
            try:
                src.backup(dst)
                check = dst.execute("PRAGMA quick_check").fetchone()
                if not check or check[0] != "ok":
                    raise RuntimeError(f"SQLite 备份完整性校验失败: {check!r}")
            finally:
                dst.close()
        finally:
            src.close()
    except RuntimeError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise RuntimeError(f"创建 SQLite 迁移前备份失败 ({backup_path!r}): {exc}") from exc
    return backup_path


def _ensure_sessions_revoked_in_txn(conn, existing_tables: set[str], now_dt: datetime) -> int:
    """Atomically revoke all active sessions once and stamp SESSIONS_REVOKED_KEY."""
    if _read_setting(conn, SESSIONS_REVOKED_KEY, for_update=True):
        return 0
    revoked = 0
    if "sessions" in existing_tables:
        now_val = (
            utc_naive_to_db_str(now_dt, always_microseconds=True)
            if conn.dialect.name == "sqlite"
            else now_dt
        )
        revoked = conn.execute(
            text("UPDATE sessions SET revoked_at = :now WHERE revoked_at IS NULL"),
            {"now": now_val},
        ).rowcount
    _write_setting(conn, SESSIONS_REVOKED_KEY, now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), now_dt)
    return revoked


def _inspect_on_conn(
    conn,
    inspector,
    existing_tables: set[str],
    source_tz_name: str,
    source_tz: ZoneInfo,
) -> Dict[str, Any]:
    dialect_name = conn.dialect.name
    now_utc = utc_now()
    marker = _read_setting(conn, UTC_MARKER_KEY) if "system_settings" in existing_tables else None
    revoked_marker = (
        _read_setting(conn, SESSIONS_REVOKED_KEY) if "system_settings" in existing_tables else None
    )

    report: Dict[str, Any] = {
        "dialect": dialect_name,
        "source_tz": source_tz_name,
        "marker": marker,
        "sessions_revoked_marker": revoked_marker,
        "already_migrated": is_utc_marker_completed(marker),
        "tables": {},
        "warnings": [],
        "errors": [],
        "unparseable_rows": [],
        "total_rows_to_update": 0,
    }

    for table_name, pk_col, col_specs in TIMESTAMP_TARGETS:
        if table_name not in existing_tables:
            continue
        table_cols = {c["name"] for c in inspector.get_columns(table_name)}
        active_specs = [(c, is_z) for c, is_z in col_specs if c in table_cols]
        if not active_specs or pk_col not in table_cols:
            continue

        include_batch_no = table_name == "batches" and "batch_no" in table_cols
        select_cols = [_q_ident(pk_col, dialect_name)]
        if include_batch_no:
            select_cols.append(_q_ident("batch_no", dialect_name))
        select_cols.extend(_q_ident(c, dialect_name) for c, _ in active_specs)
        rows = conn.execute(text(f"SELECT {', '.join(select_cols)} FROM {table_name}")).fetchall()

        col_offset = 2 if include_batch_no else 1
        counts = {
            "rows": len(rows),
            "naive": 0,
            "naive_iso_t": 0,
            "aware": 0,
            "known_utc": 0,
            "null": 0,
            "unparseable": 0,
            "would_update": 0,
            "future_after_shift": 0,
        }
        for row in rows:
            pk_val = row[0]
            batch_no = row[1] if include_batch_no else None
            row_dirty = False
            for idx, (col_name, is_z) in enumerate(active_specs):
                raw = row[col_offset + idx]
                kind = _classify_raw_value(raw)
                counts[kind] = counts.get(kind, 0) + 1
                if kind == "null":
                    continue
                if kind == "unparseable":
                    report["unparseable_rows"].append(
                        {"table": table_name, "pk": pk_val, "column": col_name, "value": str(raw)}
                    )
                    continue
                known_utc = _is_known_utc_row(table_name, col_name, batch_no)
                if known_utc:
                    counts["known_utc"] += 1
                    converted = convert_to_utc_naive(raw, source_tz=None)
                else:
                    converted = convert_to_utc_naive(raw, source_tz=source_tz)
                if converted is None:
                    counts["unparseable"] += 1
                    report["unparseable_rows"].append(
                        {"table": table_name, "pk": pk_val, "column": col_name, "value": str(raw)}
                    )
                    continue
                if col_name != "expires_at" and converted > now_utc:
                    counts["future_after_shift"] += 1
                target_val = _format_target_value(
                    converted, is_text_iso_z=is_z, dialect_name=dialect_name
                )
                if raw != target_val:
                    row_dirty = True
            if row_dirty:
                counts["would_update"] += 1

        report["tables"][table_name] = counts
        report["total_rows_to_update"] += counts["would_update"]

        if counts["unparseable"] > 0:
            report["errors"].append(
                f"{table_name}: 发现 {counts['unparseable']} 条无法解析的非空时间戳，迁移前须修复或显式指定 --ignore-unparseable。"
            )
        if counts["future_after_shift"] > 0:
            report["warnings"].append(
                f"{table_name}: 转换后仍有 {counts['future_after_shift']} 个未来时间戳，请确认源时区是否正确。"
            )

    return report


def inspect_timestamps(
    engine: Engine,
    source_tz_name: str,
) -> Dict[str, Any]:
    """Run a read-only preflight inspection of timestamp formats and validity."""
    source_tz = parse_iana_timezone(source_tz_name)
    inspector = sa_inspect(engine)
    existing_tables = set(inspector.get_table_names())
    with engine.connect() as conn:
        return _inspect_on_conn(
            conn,
            inspector,
            existing_tables,
            source_tz_name.strip().lstrip(":"),
            source_tz,
        )


def migrate_timestamps_to_utc(
    engine: Engine,
    source_tz_name: str,
    *,
    force: bool = False,
    create_sqlite_backup: bool = True,
    ignore_unparseable: bool = False,
) -> Dict[str, Any]:
    """Convert legacy naive timestamps from ``source_tz_name`` to UTC atomically.

    - Requires ``system_settings`` for durable idempotency.
    - Holds cross-process MySQL advisory lock across commit/rollback (and SQLite
      write lock before reading markers).
    - Skips any completed marker (``fresh:``, ``migrated_from:``, ``already_utc:``)
      unless ``force=True``, while ensuring ``SESSIONS_REVOKED_KEY`` is completed.
    - Creates a WAL-consistent SQLite online backup before mutating SQLite files.
    - Fails loudly on non-empty unparseable timestamps unless ``ignore_unparseable=True``.
    - Preserves aware timestamps and ``LEGACY-MIG-d6e7-*`` synthetic batches as UTC
      without shifting; converts all other naive timestamps uniformly from ``source_tz``.
    - Revokes active pre-upgrade sessions AFTER converting existing rows.
    """
    source_tz = parse_iana_timezone(source_tz_name)
    norm_tz_name = source_tz_name.strip().lstrip(":")
    inspector = sa_inspect(engine)
    existing_tables = set(inspector.get_table_names())
    if "system_settings" not in existing_tables:
        raise RuntimeError(
            "数据库缺少 system_settings 表，无法写入幂等迁移标记；请先运行 alembic upgrade head。"
        )

    dialect_name = engine.dialect.name
    now_dt = utc_now()

    with migration_advisory_lock(engine):
        # Preflight check before taking backup
        with engine.connect() as pre_conn:
            pre_marker = _read_setting(pre_conn, UTC_MARKER_KEY)
            if not is_utc_marker_completed(pre_marker) or force:
                preflight = _inspect_on_conn(
                    pre_conn, inspector, existing_tables, norm_tz_name, source_tz
                )
                if preflight["unparseable_rows"] and not ignore_unparseable:
                    raise ValueError(
                        f"预检发现 {len(preflight['unparseable_rows'])} 条无效时间戳，已终止迁移: "
                        f"{preflight['unparseable_rows'][:3]}"
                    )

        backup_path: Optional[str] = None
        if (
            create_sqlite_backup
            and dialect_name == "sqlite"
            and (not is_utc_marker_completed(pre_marker) or force)
        ):
            with engine.connect() as probe_conn:
                db_file = _resolve_sqlite_backing_file(probe_conn)
            if db_file:
                if not os.path.isfile(db_file):
                    raise RuntimeError(
                        f"无法为文件型 SQLite 数据库创建迁移前备份：未找到文件 {db_file!r}"
                    )
                backup_path = _create_sqlite_online_backup(db_file, now_dt)

        updated_by_table: Dict[str, int] = {}
        with engine.begin() as conn:
            _acquire_sqlite_write_lock(conn)
            marker = _read_setting(conn, UTC_MARKER_KEY, for_update=True)
            if is_utc_marker_completed(marker) and not force:
                revoked_sessions = _ensure_sessions_revoked_in_txn(conn, existing_tables, now_dt)
                return {
                    "applied": False,
                    "skipped": True,
                    "reason": f"already_completed ({marker})",
                    "marker": marker,
                    "backup_path": backup_path,
                    "revoked_sessions": revoked_sessions,
                    "updated_rows": 0,
                }

            for table_name, pk_col, col_specs in TIMESTAMP_TARGETS:
                if table_name not in existing_tables:
                    continue
                table_cols = {c["name"] for c in inspector.get_columns(table_name)}
                active_specs = [(c, is_z) for c, is_z in col_specs if c in table_cols]
                if not active_specs or pk_col not in table_cols:
                    continue

                include_batch_no = table_name == "batches" and "batch_no" in table_cols
                q_pk = _q_ident(pk_col, dialect_name)
                select_cols = [q_pk]
                if include_batch_no:
                    select_cols.append(_q_ident("batch_no", dialect_name))
                select_cols.extend(_q_ident(c, dialect_name) for c, _ in active_specs)
                rows = conn.execute(
                    text(f"SELECT {', '.join(select_cols)} FROM {table_name}")
                ).fetchall()

                col_offset = 2 if include_batch_no else 1
                table_updates = 0
                for row in rows:
                    pk_val = row[0]
                    batch_no = row[1] if include_batch_no else None
                    set_clauses: List[str] = []
                    params: Dict[str, Any] = {"_pk": pk_val}
                    for idx, (col_name, is_z) in enumerate(active_specs):
                        raw = row[col_offset + idx]
                        if raw is None or (isinstance(raw, str) and not raw.strip()):
                            continue
                        known_utc = _is_known_utc_row(table_name, col_name, batch_no)
                        converted = convert_to_utc_naive(
                            raw, source_tz=None if known_utc else source_tz
                        )
                        if converted is None:
                            if ignore_unparseable:
                                continue
                            raise ValueError(
                                f"{table_name}.{col_name} (pk={pk_val}) 包含无效时间戳: {raw!r}"
                            )
                        target_val = _format_target_value(
                            converted, is_text_iso_z=is_z, dialect_name=dialect_name
                        )
                        if raw != target_val:
                            q_col = _q_ident(col_name, dialect_name)
                            param_name = f"p_{idx}"
                            set_clauses.append(f"{q_col} = :{param_name}")
                            params[param_name] = target_val
                    if set_clauses:
                        conn.execute(
                            text(
                                f"UPDATE {table_name} SET {', '.join(set_clauses)} "
                                f"WHERE {q_pk} = :_pk"
                            ),
                            params,
                        )
                        table_updates += 1
                updated_by_table[table_name] = table_updates

            # Revoke pre-upgrade sessions AFTER converting existing rows so
            # newly written UTC revoked_at is never shifted as legacy local time.
            revoked_sessions = _ensure_sessions_revoked_in_txn(conn, existing_tables, now_dt)

            marker_value = f"migrated_from:{norm_tz_name}:{now_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}"
            _write_setting(conn, UTC_MARKER_KEY, marker_value, now_dt)

    return {
        "applied": True,
        "skipped": False,
        "source_tz": norm_tz_name,
        "marker": marker_value,
        "backup_path": backup_path,
        "revoked_sessions": revoked_sessions,
        "updated_by_table": updated_by_table,
        "updated_rows": sum(updated_by_table.values()),
    }


def mark_already_utc(engine: Engine) -> Dict[str, Any]:
    """Stamp an already-UTC database, canonicalize aware/offset timestamps, and revoke sessions.

    Naive timestamps are treated as already UTC (never shifted). Any explicitly aware
    timestamp carrying a numeric offset or ``T...Z`` (e.g. ``2026-01-02T01:00:00+08:00``)
    is normalized to canonical UTC so SQLite lexical ordering and FIFO remain accurate.
    """
    inspector = sa_inspect(engine)
    existing_tables = set(inspector.get_table_names())
    if "system_settings" not in existing_tables:
        raise RuntimeError(
            "数据库缺少 system_settings 表，无法写入 UTC 标记；请先运行 alembic upgrade head。"
        )
    dialect_name = engine.dialect.name
    now_dt = utc_now()
    marker_value = f"already_utc:{now_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}"
    normalized_rows = 0
    with migration_advisory_lock(engine):
        with engine.begin() as conn:
            _acquire_sqlite_write_lock(conn)
            revoked_sessions = _ensure_sessions_revoked_in_txn(conn, existing_tables, now_dt)
            existing = _read_setting(conn, UTC_MARKER_KEY, for_update=True)
            if is_utc_marker_completed(existing):
                return {
                    "applied": False,
                    "skipped": True,
                    "marker": existing,
                    "revoked_sessions": revoked_sessions,
                    "normalized_rows": 0,
                }

            # Canonicalize aware/offset/non-canonical representations without shifting naive UTC values.
            for table_name, pk_col, col_specs in TIMESTAMP_TARGETS:
                if table_name not in existing_tables:
                    continue
                table_cols = {c["name"] for c in inspector.get_columns(table_name)}
                active_specs = [(c, is_z) for c, is_z in col_specs if c in table_cols]
                if not active_specs or pk_col not in table_cols:
                    continue

                q_pk = _q_ident(pk_col, dialect_name)
                select_cols = [q_pk] + [_q_ident(c, dialect_name) for c, _ in active_specs]
                rows = conn.execute(
                    text(f"SELECT {', '.join(select_cols)} FROM {table_name}")
                ).fetchall()
                for row in rows:
                    pk_val = row[0]
                    set_clauses: List[str] = []
                    params: Dict[str, Any] = {"_pk": pk_val}
                    for idx, (col_name, is_z) in enumerate(active_specs, start=1):
                        raw = row[idx]
                        if raw is None or (isinstance(raw, str) and not raw.strip()):
                            continue
                        converted = convert_to_utc_naive(raw, source_tz=None)
                        if converted is None:
                            raise ValueError(
                                f"{table_name}.{col_name} (pk={pk_val}) 包含无效时间戳: {raw!r}"
                            )
                        target_val = _format_target_value(
                            converted, is_text_iso_z=is_z, dialect_name=dialect_name
                        )
                        if raw != target_val:
                            q_col = _q_ident(col_name, dialect_name)
                            param_name = f"p_{idx}"
                            set_clauses.append(f"{q_col} = :{param_name}")
                            params[param_name] = target_val
                    if set_clauses:
                        conn.execute(
                            text(
                                f"UPDATE {table_name} SET {', '.join(set_clauses)} "
                                f"WHERE {q_pk} = :_pk"
                            ),
                            params,
                        )
                        normalized_rows += 1

            _write_setting(conn, UTC_MARKER_KEY, marker_value, now_dt)
    return {
        "applied": True,
        "skipped": False,
        "marker": marker_value,
        "revoked_sessions": revoked_sessions,
        "normalized_rows": normalized_rows,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="将旧版非 UTC 存量数据库时间戳幂等迁移为 UTC 存储"
    )
    parser.add_argument(
        "--source-tz",
        help="旧版部署使用的 IANA 时区（如 Asia/Shanghai）",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="只读预检并输出报告（默认）",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="执行原子迁移（SQLite WAL 安全在线备份，MySQL 事务 + 分布式锁保护）",
    )
    mode.add_argument(
        "--mark-already-utc",
        action="store_true",
        default=False,
        help="写入已为 UTC 的版本标记并吊销升级前会话，不偏移业务时间戳（适用于 Docker UTC 容器）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="即使已存在完成标记也强制重新执行（谨慎使用）",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        default=False,
        help="跳过 SQLite 迁移前在线备份",
    )
    parser.add_argument(
        "--ignore-unparseable",
        action="store_true",
        default=False,
        help="跳过无法解析的非空时间戳而不是终止迁移（默认拒绝）",
    )
    args = parser.parse_args(argv)
    engine = get_engine()

    if args.mark_already_utc:
        result = mark_already_utc(engine)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if not args.source_tz:
        parser.error("必须提供 --source-tz <IANA_TZ>（或使用 --mark-already-utc）")

    if args.apply:
        result = migrate_timestamps_to_utc(
            engine,
            args.source_tz,
            force=args.force,
            create_sqlite_backup=not args.no_backup,
            ignore_unparseable=args.ignore_unparseable,
        )
    else:
        result = inspect_timestamps(engine, args.source_tz)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
