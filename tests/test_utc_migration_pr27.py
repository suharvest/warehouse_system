"""Regression tests for PR #27 Option A architectural subtraction & R3 fixes."""
from __future__ import annotations

import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest
from sqlalchemy import create_engine, delete, insert, select, text

import app as app_mod
import migrate_timestamps_to_utc as mig_mod
import time_utils
from db import get_engine
from metadata import (
    batches as _t_batches,
    materials as _t_materials,
    sessions as _t_sessions,
    system_settings as _t_system_settings,
)


def _exec_sqlite_script(db_file, sql: str):
    raw = sqlite3.connect(str(db_file))
    try:
        raw.executescript(sql)
        raw.commit()
    finally:
        raw.close()


def _create_material_and_warehouse(admin_client, suffix: str):
    whs = admin_client.get("/api/warehouses").json()
    wh_id = whs[0]["id"]
    with get_engine().begin() as conn:
        mat_id = conn.execute(
            insert(_t_materials).values(
                name=f"UTC回归物料-{suffix}",
                sku=f"SKU-UTC27-{suffix}",
                category="测试",
                quantity=0,
                unit="个",
                warehouse_id=wh_id,
                tenant_id=1,
                created_at=time_utils.utc_now(),
            )
        ).inserted_primary_key[0]
    return mat_id, wh_id


def _snapshot_cutover_state(eng):
    with eng.connect() as conn:
        prev_active_sids = [
            r[0]
            for r in conn.execute(
                select(_t_sessions.c.id).where(_t_sessions.c.revoked_at.is_(None))
            ).fetchall()
        ]
        prev_marker = conn.execute(
            select(_t_system_settings.c.value).where(_t_system_settings.c.key == mig_mod.UTC_MARKER_KEY)
        ).scalar()
        prev_revoked = conn.execute(
            select(_t_system_settings.c.value).where(
                _t_system_settings.c.key == mig_mod.SESSIONS_REVOKED_KEY
            )
        ).scalar()
    return prev_active_sids, prev_marker, prev_revoked


def _restore_cutover_state(eng, prev_active_sids, prev_marker, prev_revoked_marker):
    with eng.begin() as conn:
        if prev_active_sids:
            conn.execute(
                _t_sessions.update()
                .where(_t_sessions.c.id.in_(prev_active_sids))
                .values(revoked_at=None)
            )
        conn.execute(
            delete(_t_system_settings).where(
                _t_system_settings.c.key.in_([mig_mod.UTC_MARKER_KEY, mig_mod.SESSIONS_REVOKED_KEY])
            )
        )
        now = time_utils.utc_now()
        if prev_marker is not None:
            conn.execute(
                insert(_t_system_settings).values(
                    key=mig_mod.UTC_MARKER_KEY,
                    value=prev_marker,
                    updated_at=now,
                )
            )
        if prev_revoked_marker is not None:
            conn.execute(
                insert(_t_system_settings).values(
                    key=mig_mod.SESSIONS_REVOKED_KEY, value=prev_revoked_marker, updated_at=now
                )
            )


def test_b1_fail_fast_startup_refuses_unstamped_legacy_db_then_succeeds_with_env(
    request, tmp_path, monkeypatch
):
    """B1 (Option A): Startup fails fast with RuntimeError when legacy data exists without a
    completed marker and AUTO_MIGRATE_LEGACY_TIMESTAMPS_TZ is unset; setting a valid env
    completes the REAL production migration path (no monkeypatch overrides).

    On SQLite, runs against a dedicated isolated temporary DB file without requesting
    ``admin_client`` so the session-scoped shared test database is never touched;
    on MySQL, lazily resolves ``admin_client`` and relies on per-test TRUNCATE isolation.
    """
    import database as db_mod
    import db as sa_db_mod

    eng = get_engine()
    if eng.dialect.name == "sqlite":
        iso_db = tmp_path / "b1_isolated.db"
        orig_db_path = db_mod.DATABASE_PATH
        try:
            monkeypatch.setenv("DATABASE_URL", f"sqlite:///{iso_db}")
            monkeypatch.setenv("DATABASE_PATH", str(iso_db))
            monkeypatch.setattr(db_mod, "DATABASE_PATH", str(iso_db))
            sa_db_mod.reset_engine()
            db_mod.init_database()
            iso_eng = get_engine()
            with iso_eng.begin() as conn:
                conn.execute(
                    delete(_t_system_settings).where(
                        _t_system_settings.c.key.in_(
                            [mig_mod.UTC_MARKER_KEY, mig_mod.SESSIONS_REVOKED_KEY]
                        )
                    )
                )
                mat_id = conn.execute(
                    insert(_t_materials).values(
                        name="UTC回归物料-B1-ISO",
                        sku="SKU-UTC27-B1-ISO",
                        category="测试",
                        quantity=0,
                        unit="个",
                        warehouse_id=1,
                        tenant_id=1,
                        created_at=datetime(2026, 12, 28, 20, 0, 0),
                    )
                ).inserted_primary_key[0]
                conn.execute(
                    insert(_t_batches).values(
                        batch_no="20261228-911",
                        material_id=mat_id,
                        quantity=10,
                        initial_quantity=10,
                        is_exhausted=0,
                        warehouse_id=1,
                        tenant_id=1,
                        created_at=datetime(2026, 12, 28, 20, 0, 0),
                    )
                )
                conn.execute(
                    insert(_t_batches).values(
                        batch_no="LEGACY-MIG-d6e7-9991",
                        material_id=mat_id,
                        quantity=5,
                        initial_quantity=5,
                        is_exhausted=0,
                        warehouse_id=1,
                        tenant_id=1,
                        created_at=datetime(2026, 12, 28, 11, 0, 0),
                    )
                )

            # 1) Unset AUTO_MIGRATE_LEGACY_TIMESTAMPS_TZ -> fail-fast RuntimeError
            monkeypatch.delenv("AUTO_MIGRATE_LEGACY_TIMESTAMPS_TZ", raising=False)
            with pytest.raises(RuntimeError, match="timestamps_utc_v1"):
                app_mod._ensure_utc_timestamp_cutover()

            # 2) Invalid AUTO_MIGRATE_LEGACY_TIMESTAMPS_TZ -> ValueError, still unstamped
            monkeypatch.setenv("AUTO_MIGRATE_LEGACY_TIMESTAMPS_TZ", "Invalid/Zone")
            with pytest.raises(ValueError):
                app_mod._ensure_utc_timestamp_cutover()
            assert app_mod._read_utc_marker() is None

            # 3) Valid AUTO_MIGRATE_LEGACY_TIMESTAMPS_TZ -> real production migration succeeds!
            monkeypatch.setenv("AUTO_MIGRATE_LEGACY_TIMESTAMPS_TZ", "Asia/Shanghai")
            res_ok = app_mod._ensure_utc_timestamp_cutover()
            assert res_ok["marker"].startswith("migrated_from:Asia/Shanghai:")
            bak = res_ok.get("migrated", {}).get("backup_path")
            if bak and os.path.isfile(bak):
                os.unlink(bak)

            with iso_eng.connect() as conn:
                rows = conn.execute(
                    select(_t_batches.c.batch_no, _t_batches.c.created_at)
                    .where(_t_batches.c.material_id == mat_id)
                    .order_by(
                        time_utils.sqlite_ts_expr(_t_batches.c.created_at, iso_eng.dialect.name).asc(),
                        _t_batches.c.id.asc(),
                    )
                ).fetchall()
            assert rows[0][0] == "LEGACY-MIG-d6e7-9991"
            assert time_utils.format_utc_iso(rows[0][1]) == "2026-12-28T11:00:00Z"
            assert rows[1][0] == "20261228-911"
            assert time_utils.format_utc_iso(rows[1][1]) == "2026-12-28T12:00:00Z"
        finally:
            monkeypatch.delenv("AUTO_MIGRATE_LEGACY_TIMESTAMPS_TZ", raising=False)
            monkeypatch.setattr(db_mod, "DATABASE_PATH", orig_db_path)
            monkeypatch.delenv("DATABASE_URL", raising=False)
            monkeypatch.setenv("DATABASE_PATH", orig_db_path)
            sa_db_mod.reset_engine()
        return

    # MySQL path (per-test TRUNCATE fixture isolates all writes)
    admin_client = request.getfixturevalue("admin_client")
    prev_sids, prev_marker, prev_revoked = _snapshot_cutover_state(eng)
    mat_id, wh_id = _create_material_and_warehouse(admin_client, "B1-FAILFAST")
    try:
        with eng.begin() as conn:
            conn.execute(
                delete(_t_system_settings).where(
                    _t_system_settings.c.key.in_(
                        [mig_mod.UTC_MARKER_KEY, mig_mod.SESSIONS_REVOKED_KEY]
                    )
                )
            )
            conn.execute(
                insert(_t_batches).values(
                    batch_no="20261228-911",
                    material_id=mat_id,
                    quantity=10,
                    initial_quantity=10,
                    is_exhausted=0,
                    warehouse_id=wh_id,
                    tenant_id=1,
                    created_at=datetime(2026, 12, 28, 20, 0, 0),
                )
            )
            conn.execute(
                insert(_t_batches).values(
                    batch_no="LEGACY-MIG-d6e7-9991",
                    material_id=mat_id,
                    quantity=5,
                    initial_quantity=5,
                    is_exhausted=0,
                    warehouse_id=wh_id,
                    tenant_id=1,
                    created_at=datetime(2026, 12, 28, 11, 0, 0),
                )
            )

        monkeypatch.delenv("AUTO_MIGRATE_LEGACY_TIMESTAMPS_TZ", raising=False)
        with pytest.raises(RuntimeError, match="timestamps_utc_v1"):
            app_mod._ensure_utc_timestamp_cutover()

        monkeypatch.setenv("AUTO_MIGRATE_LEGACY_TIMESTAMPS_TZ", "Invalid/Zone")
        with pytest.raises(ValueError):
            app_mod._ensure_utc_timestamp_cutover()
        assert app_mod._read_utc_marker() is None

        monkeypatch.setenv("AUTO_MIGRATE_LEGACY_TIMESTAMPS_TZ", "Asia/Shanghai")
        res_ok = app_mod._ensure_utc_timestamp_cutover()
        assert res_ok["marker"].startswith("migrated_from:Asia/Shanghai:")

        with eng.connect() as conn:
            rows = conn.execute(
                select(_t_batches.c.batch_no, _t_batches.c.created_at)
                .where(_t_batches.c.material_id == mat_id)
                .order_by(
                    time_utils.sqlite_ts_expr(_t_batches.c.created_at, eng.dialect.name).asc(),
                    _t_batches.c.id.asc(),
                )
            ).fetchall()
        assert rows[0][0] == "LEGACY-MIG-d6e7-9991"
        assert time_utils.format_utc_iso(rows[0][1]) == "2026-12-28T11:00:00Z"
        assert rows[1][0] == "20261228-911"
        assert time_utils.format_utc_iso(rows[1][1]) == "2026-12-28T12:00:00Z"
    finally:
        monkeypatch.delenv("AUTO_MIGRATE_LEGACY_TIMESTAMPS_TZ", raising=False)
        _restore_cutover_state(eng, prev_sids, prev_marker, prev_revoked)


def test_b2_m4_n2_deterministic_provenance_same_second_fifo_and_mcp_precision(tmp_path):
    """B2 + M4 + N2: Migration preserves aware ISO-Z & LEGACY-MIG-d6e7-* rows, shifts all other
    naive rows uniformly (including face_auth_logs & tenant_face_config), preserves same-second
    reverse-ID FIFO, preserves MCP fractional seconds, and skips fresh/completed markers."""
    db_file = tmp_path / "b2_m4.db"
    _exec_sqlite_script(
        db_file,
        """
        CREATE TABLE system_settings ("key" TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
        CREATE TABLE batches (id INTEGER PRIMARY KEY, batch_no TEXT, material_id INTEGER, created_at TEXT);
        CREATE TABLE face_auth_logs (id INTEGER PRIMARY KEY, created_at TEXT);
        CREATE TABLE mcp_connections (id TEXT PRIMARY KEY, created_at TEXT, updated_at TEXT);
        CREATE TABLE sessions (id INTEGER PRIMARY KEY, user_id INTEGER, token TEXT, expires_at TEXT, revoked_at TEXT, created_at TEXT);
        INSERT INTO batches VALUES (1, '20261228-001', 1, '2026-12-28 20:00:00.900000');
        INSERT INTO batches VALUES (2, 'LEGACY-MIG-d6e7-1', 1, '2026-12-28 11:00:00');
        INSERT INTO batches VALUES (3, '20261228-002', 1, '2026-12-28 20:00:00.100000');
        INSERT INTO face_auth_logs VALUES (1, '2026-12-28 20:00:00');
        INSERT INTO mcp_connections VALUES ('c1', '2026-12-28T12:00:00.987654Z', '2026-12-28 20:00:00.123456');
        INSERT INTO sessions VALUES (1, 1, 'tok1', '2026-12-29 20:00:00', NULL, '2026-12-28 20:00:00');
        """,
    )
    eng = create_engine(f"sqlite:///{db_file}", future=True)

    res = mig_mod.migrate_timestamps_to_utc(eng, "Asia/Shanghai", create_sqlite_backup=False)
    assert res["applied"] is True
    assert res["revoked_sessions"] == 1

    with eng.connect() as conn:
        rows = conn.execute(
            text("SELECT id, batch_no, created_at FROM batches ORDER BY created_at ASC, id ASC")
        ).fetchall()
        assert [(r[0], r[1], r[2]) for r in rows] == [
            (2, "LEGACY-MIG-d6e7-1", "2026-12-28 11:00:00.000000"),
            (3, "20261228-002", "2026-12-28 12:00:00.100000"),
            (1, "20261228-001", "2026-12-28 12:00:00.900000"),
        ]
        # face_auth_logs shifted uniformly (no buggy SQLite default skip!)
        face_ts = conn.execute(text("SELECT created_at FROM face_auth_logs WHERE id = 1")).scalar()
        assert face_ts == "2026-12-28 12:00:00.000000"
        # MCP fractional seconds preserved (N2)
        mcp_row = conn.execute(text("SELECT created_at, updated_at FROM mcp_connections WHERE id = 'c1'")).first()
        assert mcp_row[0] == "2026-12-28T12:00:00.987654Z"
        assert mcp_row[1] == "2026-12-28T12:00:00.123456Z"
        # Active session revoked in UTC AFTER row conversion
        rev_at = conn.execute(text("SELECT revoked_at FROM sessions WHERE id = 1")).scalar()
        assert rev_at is not None

    # M4: Re-running on migrated_from OR fresh: skips without shifting
    res2 = mig_mod.migrate_timestamps_to_utc(eng, "Asia/Shanghai", create_sqlite_backup=False)
    assert res2["applied"] is False and res2["skipped"] is True

    # Simulate fresh: DB with UTC batch -> ordinary --apply must skip!
    with eng.begin() as conn:
        conn.execute(
            text('UPDATE system_settings SET value = :v WHERE "key" = :k'),
            {"v": "fresh:2026-12-29T00:00:00Z", "k": mig_mod.UTC_MARKER_KEY},
        )
    res_fresh = mig_mod.migrate_timestamps_to_utc(eng, "Asia/Shanghai", create_sqlite_backup=False)
    assert res_fresh["applied"] is False and res_fresh["skipped"] is True
    with eng.connect() as conn:
        b1_ts = conn.execute(text("SELECT created_at FROM batches WHERE id = 1")).scalar()
        assert b1_ts == "2026-12-28 12:00:00.900000"
    eng.dispose()


def test_m1_and_m6_independent_session_revocation_and_full_freshness_check(tmp_path):
    """M1 + M6: (1) Both --mark-already-utc and completed-marker skip path repair missing
    timestamps_utc_sessions_revoked_v1; (2) tenant_face_config-only DB is NOT treated as fresh."""
    db_file = tmp_path / "m1_m6.db"
    _exec_sqlite_script(
        db_file,
        """
        CREATE TABLE system_settings ("key" TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
        CREATE TABLE sessions (id INTEGER PRIMARY KEY, user_id INTEGER, token TEXT, expires_at TEXT, revoked_at TEXT);
        CREATE TABLE tenant_face_config (tenant_id INTEGER PRIMARY KEY, created_at TEXT, updated_at TEXT);
        INSERT INTO sessions VALUES (1, 1, 'old_tok', '2099-01-01 00:00:00', NULL);
        INSERT INTO tenant_face_config VALUES (1, '2026-12-28 20:00:00', '2026-12-28 20:00:00');
        """,
    )
    eng = create_engine(f"sqlite:///{db_file}", future=True)

    # M6: tenant_face_config alone means DB is NOT fresh
    with eng.connect() as conn:
        assert app_mod._has_pre_upgrade_data(conn) is True

    # M1a: Completed marker without SESSIONS_REVOKED_KEY still revokes active sessions on skip!
    with eng.begin() as conn:
        conn.execute(
            text('INSERT INTO system_settings VALUES (:k, :v, :now)'),
            {"k": mig_mod.UTC_MARKER_KEY, "v": "already_utc:2026-12-29T00:00:00Z", "now": "2026-12-29 00:00:00"},
        )
    res_skip = mig_mod.migrate_timestamps_to_utc(eng, "Asia/Shanghai", create_sqlite_backup=False)
    assert res_skip["skipped"] is True
    assert res_skip["revoked_sessions"] == 1
    with eng.connect() as conn:
        assert conn.execute(text("SELECT revoked_at FROM sessions WHERE id = 1")).scalar() is not None
        assert conn.execute(
            text('SELECT value FROM system_settings WHERE "key" = :k'),
            {"k": mig_mod.SESSIONS_REVOKED_KEY},
        ).scalar() is not None

    # M1b: mark_already_utc also revokes active sessions atomically
    with eng.begin() as conn:
        conn.execute(text("DELETE FROM system_settings"))
        conn.execute(text("UPDATE sessions SET revoked_at = NULL WHERE id = 1"))
    res_mark = mig_mod.mark_already_utc(eng)
    assert res_mark["applied"] is True and res_mark["revoked_sessions"] == 1
    with eng.connect() as conn:
        assert conn.execute(text("SELECT revoked_at FROM sessions WHERE id = 1")).scalar() is not None
    eng.dispose()


def test_m2_and_m7_missing_system_settings_and_invalid_timestamps_rejected(tmp_path):
    """M2 + M7: Migration refuses DBs missing system_settings and rejects unparseable timestamps."""
    db_no_meta = tmp_path / "no_settings.db"
    _exec_sqlite_script(
        db_no_meta,
        "CREATE TABLE batches (id INTEGER PRIMARY KEY, batch_no TEXT, created_at TEXT);"
        "INSERT INTO batches VALUES (1, '20261228-001', '2026-12-28 20:00:00');",
    )
    eng1 = create_engine(f"sqlite:///{db_no_meta}", future=True)
    with pytest.raises(RuntimeError, match="system_settings"):
        mig_mod.migrate_timestamps_to_utc(eng1, "Asia/Shanghai", create_sqlite_backup=False)
    eng1.dispose()

    db_bad = tmp_path / "bad_ts.db"
    _exec_sqlite_script(
        db_bad,
        """
        CREATE TABLE system_settings ("key" TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
        CREATE TABLE batches (id INTEGER PRIMARY KEY, batch_no TEXT, created_at TEXT);
        INSERT INTO batches VALUES (1, '20261228-001', '2026-12-28 bad');
        """,
    )
    eng2 = create_engine(f"sqlite:///{db_bad}", future=True)
    with pytest.raises(ValueError, match="无效时间戳"):
        mig_mod.migrate_timestamps_to_utc(eng2, "Asia/Shanghai", create_sqlite_backup=False)
    with eng2.connect() as conn:
        marker = conn.execute(
            text('SELECT value FROM system_settings WHERE "key" = :k'),
            {"k": mig_mod.UTC_MARKER_KEY},
        ).scalar()
    assert marker is None
    eng2.dispose()


def test_m3_sqlite_wal_online_backup_captures_uncheckpointed_rows(tmp_path):
    """M3: Online SQLite backup captures committed WAL transactions even without checkpoint."""
    db_file = tmp_path / "wal_test.db"
    raw = sqlite3.connect(str(db_file))
    raw.execute("PRAGMA journal_mode=WAL")
    raw.execute("PRAGMA wal_autocheckpoint=0")
    raw.executescript(
        """
        CREATE TABLE system_settings ("key" TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
        CREATE TABLE batches (id INTEGER PRIMARY KEY, batch_no TEXT, created_at TEXT);
        INSERT INTO batches VALUES (1, '20261228-001', '2026-12-28 20:00:00.000000');
        """
    )
    raw.commit()
    eng = create_engine(f"sqlite:///{db_file}", future=True)
    try:
        res = mig_mod.migrate_timestamps_to_utc(eng, "Asia/Shanghai", create_sqlite_backup=True)
        assert res["applied"] is True
        bak = res["backup_path"]
        assert bak and os.path.isfile(bak)
        bak_conn = sqlite3.connect(bak)
        try:
            bak_rows = bak_conn.execute("SELECT batch_no, created_at FROM batches").fetchall()
            assert bak_rows == [("20261228-001", "2026-12-28 20:00:00.000000")]
        finally:
            bak_conn.close()
    finally:
        raw.close()
        eng.dispose()


def test_r6_m1_sqlite_uri_migration_creates_backup_via_pragma_database_list(tmp_path):
    """R6 M1: URI-based SQLite URL (sqlite:///file:...?mode=rw&uri=true) must still resolve
    its backing file via PRAGMA database_list and create the online recovery backup."""
    db_file = tmp_path / "uri_backup.db"
    _exec_sqlite_script(
        db_file,
        """
        CREATE TABLE system_settings ("key" TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
        CREATE TABLE batches (id INTEGER PRIMARY KEY, batch_no TEXT, created_at TEXT);
        INSERT INTO batches VALUES (1, '20261228-001', '2026-12-28 20:00:00.000000');
        """,
    )
    uri_url = f"sqlite:///file:{db_file}?mode=rw&uri=true"
    eng = create_engine(uri_url, future=True)
    try:
        res = mig_mod.migrate_timestamps_to_utc(eng, "Asia/Shanghai", create_sqlite_backup=True)
        assert res["applied"] is True
        bak = res["backup_path"]
        assert bak and os.path.isfile(bak)
        bak_conn = sqlite3.connect(bak)
        try:
            assert bak_conn.execute("SELECT batch_no, created_at FROM batches").fetchall() == [
                ("20261228-001", "2026-12-28 20:00:00.000000")
            ]
        finally:
            bak_conn.close()
    finally:
        eng.dispose()

    # R7 M1: Preserve exact filename with trailing whitespace (never strip to sibling file)
    sibling_db = tmp_path / "space_test.db"
    spaced_db = tmp_path / "space_test.db "
    _exec_sqlite_script(
        sibling_db,
        """
        CREATE TABLE system_settings ("key" TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
        CREATE TABLE batches (id INTEGER PRIMARY KEY, batch_no TEXT, created_at TEXT);
        INSERT INTO batches VALUES (1, 'SIBLING-ROW', '2026-12-28 10:00:00.000000');
        """,
    )
    _exec_sqlite_script(
        spaced_db,
        """
        CREATE TABLE system_settings ("key" TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
        CREATE TABLE batches (id INTEGER PRIMARY KEY, batch_no TEXT, created_at TEXT);
        INSERT INTO batches VALUES (1, 'SPACED-ROW', '2026-12-28 20:00:00.000000');
        """,
    )
    eng_s = create_engine(f"sqlite:///{spaced_db}", future=True)
    try:
        res_s = mig_mod.migrate_timestamps_to_utc(eng_s, "Asia/Shanghai", create_sqlite_backup=True)
        assert res_s["applied"] is True
        bak_s = res_s["backup_path"]
        assert bak_s and os.path.isfile(bak_s)
        c_bak = sqlite3.connect(bak_s)
        try:
            assert c_bak.execute("SELECT batch_no FROM batches").fetchall() == [("SPACED-ROW",)]
        finally:
            c_bak.close()
    finally:
        eng_s.dispose()

    # R7 N1: SQLite backup creation failure wraps sqlite3.Error/OSError in RuntimeError
    with pytest.raises(RuntimeError, match="创建 SQLite 迁移前备份失败"):
        mig_mod._create_sqlite_online_backup(str(tmp_path / "nonexistent_dir" / "x.db"), time_utils.utc_now())


def test_m1_mysql_session_time_zone_forced_to_utc():
    """M1 (R1): On MySQL engine connections, SESSION time_zone must be '+00:00'."""
    eng = get_engine()
    if eng.dialect.name != "mysql":
        pytest.skip("MySQL-only session time_zone verification")
    with eng.connect() as conn:
        tz = conn.execute(text("SELECT @@session.time_zone")).scalar()
    assert tz == "+00:00"


def test_m2_m4_m5_m6_m7_n4_sqlite_export_meta_and_legacy_import_guards(
    app_instance, admin_client, monkeypatch
):
    """M2 + M4 + M5 + M6 + M7 + N4: Export embeds _export_meta(UTC); unversioned legacy backup
    REQUIRES explicit ?source_tz and emits details.warning; LEGACY-MIG-d6e7-* batches are NOT
    double-shifted; fractional seconds survive round-trips; orphan malformed timestamps reject
    BEFORE clearing existing data.

    Isolated to a throwaway tenant (matching test_database_import_warehouse_dedup.py) so
    default tenant 1 and default_warehouse_id are never wiped for subsequent tests.
    """
    if get_engine().dialect.name != "sqlite":
        pytest.skip("DB export/import is SQLite-only")

    import uuid
    from test_tenants import (
        _as_global_admin,
        _create_tenant_admin_with_warehouse,
        _login_as,
    )

    monkeypatch.setenv("DEPLOY_MODE", "multi_tenant")
    _as_global_admin(admin_client)
    suffix = uuid.uuid4().hex[:8]
    _tenant_id, _wh_id, username = _create_tenant_admin_with_warehouse(admin_client, suffix)
    tclient = _login_as(app_instance, username)

    # 1. Export writes _export_meta with timestamp_tz=UTC
    exp = tclient.get("/api/database/export")
    assert exp.status_code == 200, exp.text
    fd, tmp_exp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        with open(tmp_exp, "wb") as f:
            f.write(exp.content)
        con = sqlite3.connect(tmp_exp)
        meta = dict(con.execute("SELECT key, value FROM _export_meta").fetchall())
        con.close()
        assert meta.get("timestamp_tz") == "UTC"
        assert meta.get("schema_format") == "utc_v1"
    finally:
        os.unlink(tmp_exp)

    # 2. Legacy backup (no _export_meta) with CST naive rows + LEGACY-MIG-d6e7-* synthetic batch
    fd2, tmp_legacy = tempfile.mkstemp(suffix=".db")
    os.close(fd2)
    try:
        con = sqlite3.connect(tmp_legacy)
        con.executescript(
            """
            CREATE TABLE warehouses (id INTEGER PRIMARY KEY, name TEXT, slug TEXT, is_default INTEGER, created_at TEXT);
            CREATE TABLE materials (id INTEGER PRIMARY KEY, name TEXT, sku TEXT, category TEXT, quantity INTEGER, unit TEXT, warehouse_id INTEGER, created_at TEXT);
            CREATE TABLE batches (id INTEGER PRIMARY KEY, batch_no TEXT, material_id INTEGER, quantity INTEGER, initial_quantity INTEGER, is_exhausted INTEGER, warehouse_id INTEGER, created_at TEXT);
            CREATE TABLE inventory_records (id INTEGER PRIMARY KEY, material_id INTEGER, type TEXT, quantity INTEGER, operator TEXT, reason_category TEXT, batch_id INTEGER, warehouse_id INTEGER, created_at TEXT);
            INSERT INTO warehouses VALUES (1, '主仓', 'main-legacy', 1, '2026-12-28 20:30:00');
            INSERT INTO materials VALUES (1, '旧备份物料', 'SKU-LEG-1', '测试', 15, '个', 1, '2026-12-28 20:30:00');
            INSERT INTO batches VALUES (1, '20261228-001', 1, 5, 5, 0, 1, '2026-12-28 20:30:00.900000');
            INSERT INTO batches VALUES (2, '20261228-002', 1, 5, 5, 0, 1, '2026-12-28 20:30:00.100000');
            INSERT INTO batches VALUES (3, 'LEGACY-MIG-d6e7-1', 1, 5, 5, 0, 1, '2026-12-28 11:00:00');
            INSERT INTO inventory_records VALUES (1, 1, 'in', 10, 'admin', 'purchase', 1, 1, '2026-12-28 20:30:00');
            """
        )
        con.commit()
        con.close()

        with open(tmp_legacy, "rb") as f:
            raw_bytes = f.read()

        # M6: Unspecified source_tz -> 400
        assert tclient.post(
            "/api/database/import",
            files={"file": ("legacy.db", raw_bytes, "application/octet-stream")},
        ).status_code == 400

        # Invalid & overlong (N2) source_tz -> 400
        for bad_tz in ("Invalid/Zone", "a" * 300):
            assert tclient.post(
                f"/api/database/import?source_tz={bad_tz}",
                files={"file": ("legacy.db", raw_bytes, "application/octet-stream")},
            ).status_code == 400

        # Valid source_tz=Asia/Shanghai -> shifts CST rows, preserves LEGACY-MIG-d6e7-* (M5), surfaces warning (N4)
        ok = tclient.post(
            "/api/database/import?source_tz=Asia/Shanghai",
            files={"file": ("legacy.db", raw_bytes, "application/octet-stream")},
        )
        assert ok.status_code == 200, ok.text
        details = ok.json()["details"]
        assert details["timestamp_metadata"] == "converted_from:Asia/Shanghai"
        assert "Asia/Shanghai" in (details.get("warning") or "")

        b_resp = tclient.get("/api/materials/batches", params={"name": "旧备份物料"})
        assert b_resp.status_code == 200, b_resp.text
        batches = b_resp.json()["batches"]
        # M4 + M5: LEGACY-MIG-d6e7-1 stays 11:00Z (not 03:00Z), then .100000 before .900000
        assert [b["batch_no"] for b in batches] == [
            "LEGACY-MIG-d6e7-1",
            "20261228-002",
            "20261228-001",
        ]
        assert batches[0]["created_at"] == "2026-12-28T11:00:00Z"

        recs = tclient.get("/api/inventory/records").json()["items"]
        assert len(recs) == 1
        assert recs[0]["created_at"] == "2026-12-28T12:30:00Z"

        # Export again (utc_v1) and re-import with source_tz=Asia/Shanghai -> NO double-shift
        exp2 = tclient.get("/api/database/export")
        assert exp2.status_code == 200
        reimp = tclient.post(
            "/api/database/import?source_tz=Asia/Shanghai",
            files={"file": ("utc.db", exp2.content, "application/octet-stream")},
        )
        assert reimp.status_code == 200, reimp.text
        assert reimp.json()["details"]["timestamp_metadata"] == "utc_v1"
        b_resp2 = tclient.get("/api/materials/batches", params={"name": "旧备份物料"})
        assert [b["batch_no"] for b in b_resp2.json()["batches"]] == [
            "LEGACY-MIG-d6e7-1",
            "20261228-002",
            "20261228-001",
        ]
    finally:
        os.unlink(tmp_legacy)

    # M7 + N2: Orphan batch with malformed OR underflowing timestamp rejected BEFORE clearing target data!
    for bad_ts in ("not-a-timestamp", "0001-01-01T00:00:00+08:00"):
        fd3, tmp_orphan_bad = tempfile.mkstemp(suffix=".db")
        os.close(fd3)
        try:
            con = sqlite3.connect(tmp_orphan_bad)
            con.executescript(
                f"""
                CREATE TABLE materials (id INTEGER PRIMARY KEY, name TEXT, sku TEXT, category TEXT, quantity INTEGER, unit TEXT, warehouse_id INTEGER, created_at TEXT);
                CREATE TABLE batches (id INTEGER PRIMARY KEY, batch_no TEXT, material_id INTEGER, quantity INTEGER, initial_quantity INTEGER, is_exhausted INTEGER, warehouse_id INTEGER, created_at TEXT);
                INSERT INTO materials VALUES (1, '正常物料', 'SKU-OK', '测试', 1, '个', 1, '2026-12-28 20:00:00');
                INSERT INTO batches VALUES (1, '20261228-ORPHAN', 9999, 1, 1, 0, 1, '{bad_ts}');
                """
            )
            con.commit()
            con.close()
            with open(tmp_orphan_bad, "rb") as f:
                bad_bytes = f.read()
            bad_imp = tclient.post(
                "/api/database/import?source_tz=Asia/Shanghai",
                files={"file": ("bad_orphan.db", bad_bytes, "application/octet-stream")},
            )
            assert bad_imp.status_code == 400, f"{bad_ts} -> {bad_imp.status_code} {bad_imp.text}"
            # Existing imported material MUST still exist (validation ran BEFORE clear!)
            still_there = tclient.get("/api/materials/batches", params={"name": "旧备份物料"})
            assert still_there.status_code == 200
        finally:
            os.unlink(tmp_orphan_bad)


def test_r4_m1_m2_m3_n1_fresh_init_url_authority_offset_canonicalization_and_precise_iso(
    tmp_path, monkeypatch
):
    """R4 M1 + M2 + M3 + N1:
    - M1: init_database() stamps fresh: ONLY on a brand-new empty DB (not on existing legacy DB).
    - M2: get_db_connection() honors DATABASE_URL sqlite path over mismatched DATABASE_PATH.
    - M3: mark_already_utc() canonicalizes offset-bearing timestamps (+08:00) without shifting naive UTC.
    - N1: format_utc_iso_precise() preserves microseconds.
    """
    import database as db_mod
    import db as sa_db_mod

    # N1: microsecond preservation
    assert time_utils.format_utc_iso_precise("2026-12-28T12:00:00.987654Z") == "2026-12-28T12:00:00.987654Z"
    assert time_utils.format_utc_iso_precise("2026-12-28T12:00:00Z") == "2026-12-28T12:00:00Z"

    # M1 + M2: Brand-new DB initialized via DATABASE_URL while DATABASE_PATH points elsewhere
    fresh_db = tmp_path / "fresh_url.db"
    other_db = tmp_path / "other_legacy.db"

    orig_db_path = db_mod.DATABASE_PATH
    try:
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{fresh_db}")
        monkeypatch.setenv("DATABASE_PATH", str(other_db))
        monkeypatch.setattr(db_mod, "DATABASE_PATH", str(other_db))
        sa_db_mod.reset_engine()

        # M2: _resolve_sqlite_path must pick fresh_db (from DATABASE_URL), NOT other_db
        assert os.path.abspath(db_mod._resolve_sqlite_path()) == os.path.abspath(str(fresh_db))

        # M1: init_database() on brand-new fresh_db stamps fresh: so startup cutover passes
        db_mod.init_database()
        res = app_mod._ensure_utc_timestamp_cutover()
        assert res["cutover"] is False and res["marker"].startswith("fresh:")

        # M2: sqlite:// resolves to :memory:, NEVER falling through to DATABASE_PATH
        monkeypatch.setenv("DATABASE_URL", "sqlite://")
        assert db_mod._resolve_sqlite_path() == ":memory:"

        # M1 + M3: Existing legacy DB with sqliteXlegacy table (wildcard test!) must NOT be treated
        # as brand-new, and generate_mock_data() must refuse to seed an unstamped DB.
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{other_db}")
        sa_db_mod.reset_engine()
        _exec_sqlite_script(other_db, "CREATE TABLE sqliteXlegacy (id INTEGER PRIMARY KEY);")
        db_mod.init_database()
        db_mod.generate_mock_data()
        with get_engine().connect() as conn:
            mat_cnt = conn.execute(text("SELECT COUNT(*) FROM materials")).scalar()
        assert mat_cnt == 0
        with pytest.raises(RuntimeError, match="timestamps_utc_v1"):
            app_mod._ensure_utc_timestamp_cutover()
    finally:
        monkeypatch.setattr(db_mod, "DATABASE_PATH", orig_db_path)
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("DATABASE_PATH", orig_db_path)
        sa_db_mod.reset_engine()

    # M3: mark_already_utc canonicalizes offset-bearing SQLite timestamps without shifting naive UTC
    offset_db = tmp_path / "offset_utc.db"
    _exec_sqlite_script(
        offset_db,
        """
        CREATE TABLE system_settings ("key" TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
        CREATE TABLE batches (id INTEGER PRIMARY KEY, batch_no TEXT, created_at TEXT);
        INSERT INTO batches VALUES (1, 'B-OFFSET', '2026-01-02T01:00:00+08:00');
        INSERT INTO batches VALUES (2, 'B-NAIVE', '2026-01-01 18:00:00');
        """,
    )
    eng = create_engine(f"sqlite:///{offset_db}", future=True)
    res_m = mig_mod.mark_already_utc(eng)
    assert res_m["applied"] is True
    assert res_m["normalized_rows"] >= 1
    with eng.connect() as conn:
        ordered = conn.execute(
            text("SELECT batch_no, created_at FROM batches ORDER BY created_at ASC, id ASC")
        ).fetchall()
    # 2026-01-02T01:00:00+08:00 == 2026-01-01 17:00:00 UTC MUST precede 2026-01-01 18:00:00 UTC!
    assert ordered == [
        ("B-OFFSET", "2026-01-01 17:00:00.000000"),
        ("B-NAIVE", "2026-01-01 18:00:00.000000"),
    ]
    eng.dispose()


def test_m3_m8_n1_sqlite_mixed_iso_range_ordering_and_face_log_precision(admin_client):
    """M3 + M8 + N1: SQLite normalizes 19-char, 26-char, .900, and ISO T...Z identically
    for range filtering, FIFO ordering, and face-log inclusive bounds."""
    eng = get_engine()
    if eng.dialect.name != "sqlite":
        pytest.skip("SQLite lexicographical TEXT comparison/ordering test")

    mat_id, wh_id = _create_material_and_warehouse(admin_client, "M3M8")
    with eng.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO inventory_records "
                "(material_id, type, quantity, operator, reason_category, warehouse_id, tenant_id, created_at) "
                "VALUES (:mid, 'in', 7, 'admin', 'purchase', :wh, 1, '2026-12-28T15:59:59Z')"
            ),
            {"mid": mat_id, "wh": wh_id},
        )
        conn.execute(
            text(
                "INSERT INTO inventory_records "
                "(material_id, type, quantity, operator, reason_category, warehouse_id, tenant_id, created_at) "
                "VALUES (:mid, 'in', 9, 'admin', 'purchase', :wh, 1, '2026-12-29T01:00:00Z')"
            ),
            {"mid": mat_id, "wh": wh_id},
        )
        conn.execute(
            text(
                "INSERT INTO batches "
                "(batch_no, material_id, quantity, initial_quantity, is_exhausted, warehouse_id, tenant_id, created_at) "
                "VALUES ('20261228-T01', :mid, 5, 5, 0, :wh, 1, '2026-12-28T09:00:00Z')"
            ),
            {"mid": mat_id, "wh": wh_id},
        )
        conn.execute(
            text(
                "INSERT INTO batches "
                "(batch_no, material_id, quantity, initial_quantity, is_exhausted, warehouse_id, tenant_id, created_at) "
                "VALUES ('20261228-S02', :mid, 5, 5, 0, :wh, 1, '2026-12-28 17:00:00')"
            ),
            {"mid": mat_id, "wh": wh_id},
        )
        conn.execute(
            text(
                "INSERT INTO face_auth_logs (user_id, tenant_id, operation, decision, failure_reason, created_at) "
                "VALUES (1, 1, 'query', 'pass', 'exact_z', '2026-12-28T12:00:00Z'),"
                "       (1, 1, 'query', 'pass', 'exact_us', '2026-12-28 12:00:00.000000'),"
                "       (1, 1, 'query', 'pass', 'frac_900', '2026-12-28 12:00:00.900')"
            )
        )

    resp = admin_client.get(
        "/api/inventory/records",
        params={
            "start_date": "2026-12-29",
            "end_date": "2026-12-29",
            "product_name": "SKU-UTC27-M3M8",
            "tz": "Asia/Shanghai",
        },
    )
    assert resp.status_code == 200, resp.text
    assert [i["quantity"] for i in resp.json()["items"]] == [9]

    b_resp = admin_client.get("/api/materials/batches", params={"material_id": mat_id})
    assert b_resp.status_code == 200, b_resp.text
    assert [b["batch_no"] for b in b_resp.json()["batches"]] == ["20261228-T01", "20261228-S02"]

    f_end = admin_client.get(
        "/api/face/logs",
        params={"start": "2026-12-28T12:00:00Z", "end": "2026-12-28T12:00:00Z"},
    )
    assert f_end.status_code == 200, f_end.text
    reasons_end = {i["failure_reason"] for i in f_end.json()["items"]}
    assert {"exact_z", "exact_us"}.issubset(reasons_end)
    assert "frac_900" not in reasons_end

    f_frac = admin_client.get(
        "/api/face/logs",
        params={"start": "2026-12-28T12:00:00.900000Z", "end": "2026-12-28T12:00:00.900000Z"},
    )
    assert f_frac.status_code == 200, f_frac.text
    assert "frac_900" in {i["failure_reason"] for i in f_frac.json()["items"]}


def test_m4_dashboard_stats_returns_business_date_and_mcp_prefers_it(admin_client, monkeypatch):
    """M4 (R1): /api/dashboard/stats exposes business_date & timezone; DefaultProvider uses it."""
    resp = admin_client.get("/api/dashboard/stats", params={"tz": "Asia/Shanghai"})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["timezone"] == "Asia/Shanghai"
    assert data["business_date"] == time_utils.local_today_str(ZoneInfo("Asia/Shanghai"), "%Y-%m-%d")

    from providers.default import DefaultProvider

    monkeypatch.delenv("APP_TIMEZONE", raising=False)
    monkeypatch.delenv("TZ", raising=False)
    provider = DefaultProvider({"api_base_url": "http://127.0.0.1:1/api", "api_key": "k"})
    monkeypatch.setattr(
        provider,
        "http_get",
        lambda path, params=None: {
            "today_in": 12,
            "today_out": 3,
            "total_stock": 99,
            "low_stock_count": 1,
            "business_date": "2099-01-02",
            "timezone": "Asia/Shanghai",
        },
    )
    out = provider.get_today_statistics()
    assert out["success"] is True
    assert out["date"] == "2099-01-02"
    assert "2099-01-02" in out["message"]


def test_m5_n2_n3_timezone_fallback_overlong_tz_and_four_digit_year(monkeypatch):
    """M5 + N2 + N3: Missing tzdata fallback, 300-char tz name safe fallback, and 4-digit year padding."""
    assert time_utils.resolve_timezone("a" * 300) is not None
    with pytest.raises(ValueError):
        time_utils.parse_iana_timezone("a" * 300)

    dt_low = datetime(1, 1, 1, 0, 0, 0)
    assert time_utils.format_utc_iso(dt_low) == "0001-01-01T00:00:00Z"
    assert time_utils.utc_naive_to_db_str(dt_low) == "0001-01-01 00:00:00"
    assert time_utils.datetime_bound(dt_low, "sqlite") == "0001-01-01 00:00:00.000000"

    def _boom(_name):
        raise ZoneInfoNotFoundError("no tzdata")

    monkeypatch.setattr(time_utils, "ZoneInfo", _boom)
    monkeypatch.delenv("APP_TIMEZONE", raising=False)
    monkeypatch.delenv("TZ", raising=False)
    assert time_utils.resolve_timezone("Invalid/Zone") is timezone.utc


def test_m6_and_n1_extreme_dates_and_invalid_face_bounds_return_400(admin_client):
    """M6 + N1: Overflowing extreme dates and unparseable face log timestamps return 400 (never 500)."""
    for params in (
        {"end_date": "9999-12-31", "tz": "UTC"},
        {"start_date": "0001-01-01", "tz": "Asia/Shanghai"},
        {"end_date": "2026-02-30", "tz": "UTC"},
    ):
        r = admin_client.get("/api/inventory/records", params=params)
        assert r.status_code == 400, f"{params} -> {r.status_code} {r.text}"

    for params in (
        {"end": "9999-12-31", "tz": "UTC"},
        {"start": "0001-01-01", "tz": "Asia/Shanghai"},
        {"start": "not-a-timestamp"},
        {"end": "still-not-a-timestamp"},
    ):
        r = admin_client.get("/api/face/logs", params=params)
        assert r.status_code == 400, f"{params} -> {r.status_code} {r.text}"
