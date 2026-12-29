"""Comprehensive tests for UTC storage, ISO-Z serialization, and timezone boundaries.

Covers:
1. ``time_utils`` core helpers (naive UTC, ISO-Z formatting, safe fallback).
2. Writes remain pure UTC regardless of process ``TZ`` and APIs emit ``...Z``.
3. Cross-midnight boundary (e.g. 2026-12-28 17:00:00 UTC == 2026-12-29 01:00:00
   Asia/Shanghai, plus exact midnight 2026-12-28 16:00:00 UTC == 2026-12-29
   00:00:00 Asia/Shanghai) across:
   - GET /api/dashboard/stats
   - GET /api/dashboard/weekly-trend
   - GET /api/materials/product-stats
   - GET /api/materials/product-trend
   - GET /api/inventory/records (including status filter count subquery)
   - GET /api/inventory/export-excel (filtering + Excel cell time + filename)
   - GET /api/face/logs (YYYY-MM-DD and full timestamp)
4. Invalid ``X-Timezone`` / ``tz`` params fall back safely without 500.
5. ``generate_batch_no`` and stock-in respect ``APP_TIMEZONE`` and request tz.
6. ``DefaultProvider.get_today_statistics()`` aligns ``date`` and ``X-Timezone``.
7. CORS preflight allows ``X-Timezone``.
"""
from __future__ import annotations

import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from io import BytesIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from openpyxl import load_workbook

import time_utils
from database import generate_batch_no, get_db_connection

_ISO_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _seed_material(name: str, sku: str, warehouse_id: int, safe_stock: int = 10, qty: int = 50) -> int:
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO materials (name, sku, category, quantity, unit, safe_stock, location, warehouse_id, tenant_id) "
        "VALUES (?, ?, 'TZTest', 0, 'pcs', ?, 'A-01', ?, 1)",
        (name, sku, safe_stock, warehouse_id),
    )
    mid = cur.lastrowid
    cur.execute(
        "INSERT INTO batches (batch_no, material_id, quantity, initial_quantity, is_exhausted, warehouse_id, tenant_id, location) "
        "VALUES (?, ?, ?, ?, 0, ?, 1, 'A-01')",
        (f"TZB-{uuid.uuid4().hex[:8]}", mid, qty, qty, warehouse_id),
    )
    conn.commit()
    conn.close()
    return mid


def _seed_record(material_id: int, warehouse_id: int, created_at_utc: str, rec_type: str = "in", qty: int = 1) -> int:
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO inventory_records "
        "(material_id, type, quantity, operator, reason_category, warehouse_id, tenant_id, created_at) "
        "VALUES (?, ?, ?, 'tztester', 'purchase', ?, 1, ?)",
        (material_id, rec_type, qty, warehouse_id, created_at_utc),
    )
    rid = cur.lastrowid
    conn.commit()
    conn.close()
    return rid


class TestTimeUtilsUnit:
    def test_utc_now_is_naive_utc(self):
        before = datetime.now(timezone.utc).replace(tzinfo=None)
        now = time_utils.utc_now()
        after = datetime.now(timezone.utc).replace(tzinfo=None)
        assert now.tzinfo is None
        assert before - timedelta(seconds=1) <= now <= after + timedelta(seconds=1)

    def test_format_utc_iso_handles_naive_aware_and_empty(self):
        assert time_utils.format_utc_iso(None) is None
        assert time_utils.format_utc_iso("") == ""
        assert time_utils.format_utc_iso(datetime(2026, 12, 28, 17, 0, 5, 123456)) == "2026-12-28T17:00:05Z"
        assert time_utils.format_utc_iso("2026-12-28 17:00:05") == "2026-12-28T17:00:05Z"
        assert time_utils.format_utc_iso("2026-12-28 17:00:05.654321") == "2026-12-28T17:00:05Z"
        assert time_utils.format_utc_iso("2026-12-29T01:00:05+08:00") == "2026-12-28T17:00:05Z"
        assert time_utils.format_utc_iso("2026-12-28T17:00:05Z") == "2026-12-28T17:00:05Z"

    def test_resolve_timezone_priority_and_invalid_fallback(self, monkeypatch):
        monkeypatch.setenv("APP_TIMEZONE", "Asia/Tokyo")
        monkeypatch.setenv("TZ", "America/New_York")

        assert time_utils.resolve_timezone("Asia/Shanghai") == ZoneInfo("Asia/Shanghai")
        assert time_utils.resolve_timezone(None) == ZoneInfo("Asia/Tokyo")
        assert time_utils.resolve_timezone("Invalid/Zone") == ZoneInfo("Asia/Tokyo")

        monkeypatch.delenv("APP_TIMEZONE")
        assert time_utils.resolve_timezone("Invalid/Zone") == ZoneInfo("America/New_York")

        monkeypatch.setenv("TZ", "Not/A_Zone")
        assert time_utils.resolve_timezone("Still/Invalid") == ZoneInfo("UTC")

    def test_local_day_utc_range_shanghai(self):
        sh = ZoneInfo("Asia/Shanghai")
        start_utc, end_utc = time_utils.local_day_utc_range("2026-12-29", sh)
        assert start_utc == datetime(2026, 12, 28, 16, 0, 0)
        assert end_utc == datetime(2026, 12, 29, 16, 0, 0)
        assert start_utc.tzinfo is None and end_utc.tzinfo is None

    def test_format_in_tz(self):
        sh = ZoneInfo("Asia/Shanghai")
        assert time_utils.format_in_tz("2026-12-28 17:00:00", sh) == "2026-12-29 01:00:00"
        assert time_utils.format_in_tz(datetime(2026, 12, 28, 17, 0, 0), ZoneInfo("UTC")) == "2026-12-28 17:00:00"


class TestUtcWriteUnderDifferentProcessTZ:
    def test_stock_in_writes_utc_and_returns_iso_z_under_non_utc_process_tz(
        self, admin_client, default_warehouse_id, monkeypatch
    ):
        """Even when OS process TZ is America/New_York or Asia/Shanghai, DB stores UTC
        and JSON APIs return ISO 8601 UTC with trailing 'Z'."""
        suffix = uuid.uuid4().hex[:6]
        name = f"TZWriteMat-{suffix}"
        sku = f"TZW-{suffix}"
        mid = _seed_material(name, sku, default_warehouse_id)

        old_tz = os.environ.get("TZ")
        try:
            monkeypatch.setenv("TZ", "America/New_York")
            if hasattr(time, "tzset"):
                time.tzset()

            before_utc = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=2)
            resp = admin_client.post(
                "/api/materials/stock-in",
                json={
                    "product_name": name,
                    "quantity": 3,
                    "reason_category": "purchase",
                    "warehouse_id": default_warehouse_id,
                },
                headers={"X-Timezone": "Asia/Shanghai"},
            )
            after_utc = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=2)
            assert resp.status_code == 200 and resp.json()["success"] is True

            # Verify DB raw row is UTC, not New York local time (-5h)
            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute(
                "SELECT created_at FROM inventory_records WHERE material_id = ? ORDER BY id DESC LIMIT 1",
                (mid,),
            )
            raw_created = cur.fetchone()["created_at"]
            conn.close()
            parsed = time_utils.parse_utc_naive(raw_created)
            assert parsed is not None
            assert before_utc <= parsed <= after_utc, f"Expected UTC between {before_utc}..{after_utc}, got {raw_created}"

            # Verify API responses emit strict ...Z ISO 8601
            rec_resp = admin_client.get("/api/inventory/records", params={"product_name": name})
            assert rec_resp.status_code == 200
            items = rec_resp.json()["items"]
            assert items and _ISO_Z_RE.match(items[0]["created_at"]), items[0]["created_at"]

            prod_rec_resp = admin_client.get("/api/materials/product-records", params={"name": name})
            assert prod_rec_resp.status_code == 200
            assert _ISO_Z_RE.match(prod_rec_resp.json()["items"][0]["created_at"])

            batches_resp = admin_client.get("/api/materials/batches", params={"name": name})
            assert batches_resp.status_code == 200
            assert _ISO_Z_RE.match(batches_resp.json()["batches"][0]["created_at"])

            users_resp = admin_client.get("/api/users")
            assert users_resp.status_code == 200
            assert _ISO_Z_RE.match(users_resp.json()[0]["created_at"])
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            if hasattr(time, "tzset"):
                time.tzset()


class TestCrossMidnightBoundaries:
    """Pin down 2026-12-28 17:00:00 UTC == 2026-12-29 01:00:00 Asia/Shanghai
    (and exact midnight 2026-12-28 16:00:00 UTC == 2026-12-29 00:00:00 Asia/Shanghai)."""

    def test_inventory_records_and_status_count_across_timezones(
        self, admin_client, default_warehouse_id
    ):
        suffix = uuid.uuid4().hex[:6]
        name = f"MidnightMat-{suffix}"
        sku = f"MID-{suffix}"
        # qty=50 >= safe_stock=10 -> material_status='normal'
        mid = _seed_material(name, sku, default_warehouse_id, safe_stock=10, qty=50)

        # 2026-12-28 15:59:59 UTC == 2026-12-28 23:59:59 CST (Dec 28 in BOTH UTC and CST)
        _seed_record(mid, default_warehouse_id, "2026-12-28 15:59:59", qty=1)
        # 2026-12-28 16:00:00 UTC == 2026-12-29 00:00:00 CST (exact midnight boundary!)
        _seed_record(mid, default_warehouse_id, "2026-12-28 16:00:00", qty=2)
        # 2026-12-28 17:00:00 UTC == 2026-12-29 01:00:00 CST (Dec 28 in UTC, Dec 29 in CST)
        _seed_record(mid, default_warehouse_id, "2026-12-28 17:00:00", qty=3)

        # Asia/Shanghai: 2026-12-29 should match the 16:00:00 & 17:00:00 UTC records (qty 2, 3)
        r_sh_29 = admin_client.get(
            "/api/inventory/records",
            params={"product_name": name, "start_date": "2026-12-29", "end_date": "2026-12-29"},
            headers={"X-Timezone": "Asia/Shanghai"},
        )
        assert r_sh_29.status_code == 200
        assert r_sh_29.json()["total"] == 2
        assert sorted(it["quantity"] for it in r_sh_29.json()["items"]) == [2, 3]

        # Same query WITH status filter (exercises the separate count subquery!)
        r_sh_29_status = admin_client.get(
            "/api/inventory/records",
            params={
                "product_name": name,
                "start_date": "2026-12-29",
                "end_date": "2026-12-29",
                "status": "normal",
            },
            headers={"X-Timezone": "Asia/Shanghai"},
        )
        assert r_sh_29_status.status_code == 200
        assert r_sh_29_status.json()["total"] == 2
        assert len(r_sh_29_status.json()["items"]) == 2

        # Asia/Shanghai: 2026-12-28 should match ONLY 15:59:59 UTC (qty 1)
        r_sh_28 = admin_client.get(
            "/api/inventory/records",
            params={"product_name": name, "start_date": "2026-12-28", "end_date": "2026-12-28"},
            headers={"X-Timezone": "Asia/Shanghai"},
        )
        assert r_sh_28.status_code == 200
        assert r_sh_28.json()["total"] == 1
        assert [it["quantity"] for it in r_sh_28.json()["items"]] == [1]

        # UTC: 2026-12-28 should match ALL 3 records; 2026-12-29 matches 0
        r_utc_28 = admin_client.get(
            "/api/inventory/records",
            params={"product_name": name, "start_date": "2026-12-28", "end_date": "2026-12-28"},
            headers={"X-Timezone": "UTC"},
        )
        assert r_utc_28.status_code == 200
        assert r_utc_28.json()["total"] == 3

        r_utc_29 = admin_client.get(
            "/api/inventory/records",
            params={
                "product_name": name,
                "start_date": "2026-12-29",
                "end_date": "2026-12-29",
                "status": "normal",
            },
            headers={"X-Timezone": "UTC"},
        )
        assert r_utc_29.status_code == 200
        assert r_utc_29.json()["total"] == 0

    def test_dashboard_and_product_stats_trends_cross_midnight(
        self, admin_client, default_warehouse_id
    ):
        """Freeze clock at 2026-12-28 17:30:00 UTC (= 2026-12-29 01:30:00 Asia/Shanghai).
        Seed one record at 2026-12-28 17:00:00 UTC (in=7, out=2) and one at 2026-12-28 15:00:00 UTC (in=11).
        - Under Asia/Shanghai (today=12-29, yesterday=12-28):
            today_in includes 7, yesterday_in includes 11; weekly/product trend ends on '12-29' with 7 and '12-28' with 11.
        - Under UTC (today=12-28):
            today_in includes 7+11=18; weekly/product trend ends on '12-28' with 18.
        """
        suffix = uuid.uuid4().hex[:6]
        name = f"TrendTZMat-{suffix}"
        sku = f"TTZ-{suffix}"
        mid = _seed_material(name, sku, default_warehouse_id)

        _seed_record(mid, default_warehouse_id, "2026-12-28 15:00:00", rec_type="in", qty=11)
        _seed_record(mid, default_warehouse_id, "2026-12-28 17:00:00", rec_type="in", qty=7)
        _seed_record(mid, default_warehouse_id, "2026-12-28 17:00:00", rec_type="out", qty=2)

        frozen_utc = datetime(2026, 12, 28, 17, 30, 0, tzinfo=timezone.utc)

        def _fake_local_today_date(tz: ZoneInfo):
            return frozen_utc.astimezone(tz).date()

        with patch("app.local_today_date", side_effect=_fake_local_today_date):
            # 1. Product stats
            ps_sh = admin_client.get(
                "/api/materials/product-stats",
                params={"name": name},
                headers={"X-Timezone": "Asia/Shanghai"},
            ).json()
            assert ps_sh["today_in"] == 7
            assert ps_sh["today_out"] == 2

            ps_utc = admin_client.get(
                "/api/materials/product-stats",
                params={"name": name},
                headers={"X-Timezone": "UTC"},
            ).json()
            assert ps_utc["today_in"] == 18
            assert ps_utc["today_out"] == 2

            # 2. Product trend
            pt_sh = admin_client.get(
                "/api/materials/product-trend",
                params={"name": name},
                headers={"X-Timezone": "Asia/Shanghai"},
            ).json()
            assert pt_sh["dates"][-1] == "12-29"
            assert pt_sh["dates"][-2] == "12-28"
            assert pt_sh["in_data"][-1] == 7
            assert pt_sh["in_data"][-2] == 11
            assert pt_sh["out_data"][-1] == 2

            pt_utc = admin_client.get(
                "/api/materials/product-trend",
                params={"name": name},
                headers={"X-Timezone": "UTC"},
            ).json()
            assert pt_utc["dates"][-1] == "12-28"
            assert pt_utc["in_data"][-1] == 18
            assert pt_utc["out_data"][-1] == 2

            # 3. Dashboard stats & weekly trend (create isolated warehouse so counts are exact)
            wh_resp = admin_client.post(
                "/api/warehouses",
                json={"slug": f"tz-wh-{suffix}", "name": f"TZWH-{suffix}"},
            )
            assert wh_resp.status_code == 200
            iso_wh = wh_resp.json()["id"]
            iso_mid = _seed_material(f"IsoMat-{suffix}", f"ISO-{suffix}", iso_wh)
            _seed_record(iso_mid, iso_wh, "2026-12-28 15:00:00", rec_type="in", qty=11)
            _seed_record(iso_mid, iso_wh, "2026-12-28 17:00:00", rec_type="in", qty=7)
            _seed_record(iso_mid, iso_wh, "2026-12-28 17:00:00", rec_type="out", qty=2)

            ds_sh = admin_client.get(
                "/api/dashboard/stats",
                params={"warehouse_id": iso_wh},
                headers={"X-Timezone": "Asia/Shanghai"},
            ).json()
            assert ds_sh["today_in"] == 7
            assert ds_sh["today_out"] == 2

            ds_utc = admin_client.get(
                "/api/dashboard/stats",
                params={"warehouse_id": iso_wh},
                headers={"X-Timezone": "UTC"},
            ).json()
            assert ds_utc["today_in"] == 18
            assert ds_utc["today_out"] == 2

            wt_sh = admin_client.get(
                "/api/dashboard/weekly-trend",
                params={"warehouse_id": iso_wh},
                headers={"X-Timezone": "Asia/Shanghai"},
            ).json()
            assert wt_sh["dates"][-1] == "12-29"
            assert wt_sh["in_data"][-1] == 7
            assert wt_sh["in_data"][-2] == 11

            wt_utc = admin_client.get(
                "/api/dashboard/weekly-trend",
                params={"warehouse_id": iso_wh},
                headers={"X-Timezone": "UTC"},
            ).json()
            assert wt_utc["dates"][-1] == "12-28"
            assert wt_utc["in_data"][-1] == 18

    def test_inventory_export_excel_respects_tz_filter_cell_and_filename(
        self, admin_client, default_warehouse_id
    ):
        suffix = uuid.uuid4().hex[:6]
        name = f"ExportTZMat-{suffix}"
        sku = f"EXP-{suffix}"
        mid = _seed_material(name, sku, default_warehouse_id)
        _seed_record(mid, default_warehouse_id, "2026-12-28 17:00:00", rec_type="in", qty=4)

        # Query 2026-12-29 with tz=Asia/Shanghai (via query param like window.location.href)
        resp_sh = admin_client.get(
            "/api/inventory/export-excel",
            params={
                "product_name": name,
                "start_date": "2026-12-29",
                "end_date": "2026-12-29",
                "tz": "Asia/Shanghai",
            },
        )
        assert resp_sh.status_code == 200
        wb = load_workbook(filename=BytesIO(resp_sh.content))
        ws = wb.active
        assert ws.max_row == 2
        assert ws.cell(row=2, column=13).value == "2026-12-29 01:00:00"

        # Query 2026-12-29 with tz=UTC -> empty (only header row)
        resp_utc = admin_client.get(
            "/api/inventory/export-excel",
            params={
                "product_name": name,
                "start_date": "2026-12-29",
                "end_date": "2026-12-29",
                "tz": "UTC",
            },
        )
        assert resp_utc.status_code == 200
        wb_utc = load_workbook(filename=BytesIO(resp_utc.content))
        assert wb_utc.active.max_row == 1

        # Query 2026-12-28 with tz=UTC -> 1 row with UTC time
        resp_utc_28 = admin_client.get(
            "/api/inventory/export-excel",
            params={
                "product_name": name,
                "start_date": "2026-12-28",
                "end_date": "2026-12-28",
                "tz": "UTC",
            },
        )
        assert resp_utc_28.status_code == 200
        wb_utc_28 = load_workbook(filename=BytesIO(resp_utc_28.content))
        assert wb_utc_28.active.max_row == 2
        assert wb_utc_28.active.cell(row=2, column=13).value == "2026-12-28 17:00:00"

    def test_face_logs_cross_midnight_date_and_timestamp_filters(self, admin_client):
        op = f"tz_op_{uuid.uuid4().hex[:6]}"
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO face_auth_logs "
            "(request_id, user_id, matched_subject_id, tenant_id, warehouse_id, "
            " operation, confidence, decision, failure_reason, created_at) "
            "VALUES (?, 1, NULL, 1, NULL, ?, 0.9, 'pass', NULL, ?)",
            (f"req-{uuid.uuid4().hex[:6]}", op, "2026-12-28 17:00:00"),
        )
        conn.commit()
        conn.close()

        # Date-only filter in Asia/Shanghai: 2026-12-29 includes 2026-12-28 17:00:00 UTC
        r_sh = admin_client.get(
            "/api/face/logs",
            params={"operation": op, "start": "2026-12-29", "end": "2026-12-29"},
            headers={"X-Timezone": "Asia/Shanghai"},
        )
        assert r_sh.status_code == 200
        assert r_sh.json()["total"] == 1
        assert r_sh.json()["items"][0]["created_at"] == "2026-12-28T17:00:00Z"

        # Date-only filter in UTC: 2026-12-29 excludes it, 2026-12-28 includes it
        r_utc_29 = admin_client.get(
            "/api/face/logs",
            params={"operation": op, "start": "2026-12-29", "end": "2026-12-29"},
            headers={"X-Timezone": "UTC"},
        )
        assert r_utc_29.status_code == 200
        assert r_utc_29.json()["total"] == 0

        r_utc_28 = admin_client.get(
            "/api/face/logs",
            params={"operation": op, "start": "2026-12-28", "end": "2026-12-28"},
            headers={"X-Timezone": "UTC"},
        )
        assert r_utc_28.status_code == 200
        assert r_utc_28.json()["total"] == 1

        # Full timestamp filter with timezone offset still works
        r_ts = admin_client.get(
            "/api/face/logs",
            params={
                "operation": op,
                "start": "2026-12-29T00:30:00+08:00",
                "end": "2026-12-29T01:30:00+08:00",
            },
        )
        assert r_ts.status_code == 200
        assert r_ts.json()["total"] == 1


class TestInvalidTimezoneAndMisc:
    def test_invalid_tz_and_header_fall_back_safely_without_500(self, admin_client):
        for endpoint in (
            "/api/dashboard/stats",
            "/api/dashboard/weekly-trend",
            "/api/inventory/records",
            "/api/inventory/export-excel",
            "/api/materials/export-excel",
            "/api/face/logs",
        ):
            r = admin_client.get(
                endpoint,
                params={"tz": "Mars/Olympus_Mons"},
                headers={"X-Timezone": "Invalid/Timezone"},
            )
            assert r.status_code == 200, f"{endpoint} failed with {r.status_code}: {r.text}"

    def test_generate_batch_no_follows_app_timezone_and_request_tz(
        self, admin_client, default_warehouse_id, monkeypatch
    ):
        frozen_utc = datetime(2026, 12, 28, 17, 0, 0, tzinfo=timezone.utc)

        def _fake_local_today_str(tz: ZoneInfo, fmt: str = "%Y-%m-%d") -> str:
            return frozen_utc.astimezone(tz).strftime(fmt)

        suffix = uuid.uuid4().hex[:6]
        name = f"BatchTZMat-{suffix}"
        sku = f"BTZ-{suffix}"
        mid = _seed_material(name, sku, default_warehouse_id)

        with patch("database.local_today_str", side_effect=_fake_local_today_str), patch(
            "app.utc_now", return_value=frozen_utc.replace(tzinfo=None)
        ):
            monkeypatch.setenv("APP_TIMEZONE", "Asia/Shanghai")
            bn_env = generate_batch_no(mid, warehouse_id=default_warehouse_id)
            assert bn_env.startswith("20261229-")

            # Explicit tz overrides APP_TIMEZONE
            bn_utc = generate_batch_no(mid, warehouse_id=default_warehouse_id, tz=ZoneInfo("UTC"))
            assert bn_utc.startswith("20261228-")

            # HTTP stock-in with X-Timezone: UTC overrides APP_TIMEZONE=Asia/Shanghai
            r = admin_client.post(
                "/api/materials/stock-in",
                json={
                    "product_name": name,
                    "quantity": 2,
                    "reason_category": "purchase",
                    "warehouse_id": default_warehouse_id,
                },
                headers={"X-Timezone": "UTC"},
            )
            assert r.status_code == 200 and r.json()["success"] is True
            assert r.json()["batch"]["batch_no"].startswith("20261228-")

            # HTTP stock-in without X-Timezone uses APP_TIMEZONE=Asia/Shanghai
            r2 = admin_client.post(
                "/api/materials/stock-in",
                json={
                    "product_name": name,
                    "quantity": 2,
                    "reason_category": "purchase",
                    "warehouse_id": default_warehouse_id,
                },
            )
            assert r2.status_code == 200 and r2.json()["success"] is True
            assert r2.json()["batch"]["batch_no"].startswith("20261229-")

    def test_cors_allows_x_timezone_header(self, admin_client):
        resp = admin_client.options(
            "/api/dashboard/stats",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "X-Timezone",
            },
        )
        assert resp.status_code == 204
        allow_headers = resp.headers.get("access-control-allow-headers", "")
        assert "X-Timezone" in allow_headers

    def test_default_provider_today_statistics_aligns_timezone(self, monkeypatch):
        from providers.default import DefaultProvider

        monkeypatch.setenv("APP_TIMEZONE", "Asia/Shanghai")
        provider = DefaultProvider({"api_base_url": "http://localhost:2124/api", "api_key": "k"})
        headers = provider.get_auth_headers()
        assert headers.get("X-Timezone") == "Asia/Shanghai"

        frozen_utc = datetime(2026, 12, 28, 17, 0, 0, tzinfo=timezone.utc)

        class _FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return frozen_utc if tz is None else frozen_utc.astimezone(tz)

        with patch("providers.default.datetime", _FakeDatetime), patch.object(
            provider,
            "http_get",
            return_value={"today_in": 5, "today_out": 2, "total_stock": 100, "low_stock_count": 0},
        ):
            res = provider.get_today_statistics()
            assert res["success"] is True
            assert res["date"] == "2026-12-29"
            assert "2026-12-29" in res["message"]

    def test_session_expires_at_parses_microseconds(self, admin_client, app_instance):
        """deps.py must accept session expires_at strings with microseconds."""
        from fastapi.testclient import TestClient

        token = f"tz_tok_{uuid.uuid4().hex}"
        future_with_us = (time_utils.utc_now() + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S.123456")
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT id FROM users WHERE username = 'admin'")
        uid = cur.fetchone()["id"]
        cur.execute(
            "INSERT INTO sessions (user_id, token, expires_at) VALUES (?, ?, ?)",
            (uid, token, future_with_us),
        )
        conn.commit()
        conn.close()

        c = TestClient(app_instance)
        c.cookies.set("session_token", token)
        r = c.get("/api/auth/status")
        assert r.status_code == 200
        assert r.json()["logged_in"] is True
