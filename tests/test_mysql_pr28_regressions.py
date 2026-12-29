"""Regression tests for PR #28 MySQL 8.4 stock-out, Excel import, transaction shim,
and face-inference transaction/connection lifecycle fixes.
"""
from __future__ import annotations

import asyncio
import uuid
from io import BytesIO
from unittest.mock import AsyncMock, patch

import pytest
from openpyxl import Workbook
from sqlalchemy import and_, select, update

from database import _SAConnectionShim
from db import get_engine
from metadata import (
    batch_consumptions as _t_batch_consumptions,
    batches as _t_batches,
    inventory_records as _t_inventory_records,
    materials as _t_materials,
)


def _seed_material_with_batches(warehouse_id: int, batch_specs: list[tuple[str, int, str]]):
    """Create a material and batches with explicit (suffix, qty, location)."""
    tag = uuid.uuid4().hex[:8]
    name = f"PR28Mat-{tag}"
    sku = f"PR28-{tag}"
    eng = get_engine()
    batch_rows = []
    with eng.begin() as conn:
        mid = conn.execute(
            _t_materials.insert().values(
                name=name, sku=sku, category="Test", quantity=0,
                unit="pcs", safe_stock=0, location="A-01",
                warehouse_id=warehouse_id, tenant_id=1, is_disabled=0,
            )
        ).inserted_primary_key[0]
        for bn_sfx, qty, loc in batch_specs:
            bn = f"B28-{tag}-{bn_sfx}"
            bid = conn.execute(
                _t_batches.insert().values(
                    batch_no=bn, material_id=mid, quantity=qty,
                    initial_quantity=qty, is_exhausted=0,
                    warehouse_id=warehouse_id, location=loc, tenant_id=1,
                )
            ).inserted_primary_key[0]
            batch_rows.append((bid, bn))
    return mid, name, sku, batch_rows


def _make_xlsx(headers: list[str], rows: list[list]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.append(headers)
    for r in rows:
        ws.append(r)
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


class TestStockOutExhaustionCASAndRollback:
    def test_partial_and_exact_deduction_across_all_three_paths(
        self, admin_client, default_warehouse_id
    ):
        """Partial deduction of 6 from 10 must leave qty=4, is_exhausted=0 on all
        three stock-out paths (direct specified, specified fallback FIFO, ordinary FIFO);
        exact deduction must leave qty=0, is_exhausted=1.
        """
        eng = get_engine()

        # 1) Direct specified batch: 10 - 6 = 4 (active), then 4 - 4 = 0 (exhausted)
        mid1, name1, _, b1 = _seed_material_with_batches(
            default_warehouse_id, [("DIR", 10, "A-01")]
        )
        r1 = admin_client.post("/api/materials/stock-out", json={
            "product_name": name1, "quantity": 6, "reason_category": "consume",
            "warehouse_id": default_warehouse_id, "batch_no": b1[0][1],
        })
        assert r1.status_code == 200 and r1.json()["success"] is True
        with eng.connect() as conn:
            row = conn.execute(
                select(_t_batches.c.quantity, _t_batches.c.is_exhausted)
                .where(_t_batches.c.id == b1[0][0])
            ).one()
            assert (row.quantity, int(bool(row.is_exhausted))) == (4, 0)

        r1b = admin_client.post("/api/materials/stock-out", json={
            "product_name": name1, "quantity": 4, "reason_category": "consume",
            "warehouse_id": default_warehouse_id, "batch_no": b1[0][1],
        })
        assert r1b.status_code == 200 and r1b.json()["success"] is True
        with eng.connect() as conn:
            row = conn.execute(
                select(_t_batches.c.quantity, _t_batches.c.is_exhausted)
                .where(_t_batches.c.id == b1[0][0])
            ).one()
            assert (row.quantity, int(bool(row.is_exhausted))) == (0, 1)

        # Reject exhausted specified batch instead of advertising impossible fallback
        r1c = admin_client.post("/api/materials/stock-out", json={
            "product_name": name1, "quantity": 1, "reason_category": "consume",
            "warehouse_id": default_warehouse_id, "batch_no": b1[0][1],
        })
        assert r1c.status_code == 200
        assert r1c.json()["success"] is False
        assert r1c.json()["can_fallback"] is False

        # 2) Specified fallback FIFO: B1=3 (exhausted) + B2=10 takes 6 -> B2=4, is_exhausted=0
        mid2, name2, _, b2 = _seed_material_with_batches(
            default_warehouse_id, [("FB1", 3, "A-01"), ("FB2", 10, "A-01")]
        )
        r2 = admin_client.post("/api/materials/stock-out", json={
            "product_name": name2, "quantity": 9, "reason_category": "consume",
            "warehouse_id": default_warehouse_id, "batch_no": b2[0][1],
            "allow_partial_fallback": True,
        })
        assert r2.status_code == 200 and r2.json()["success"] is True
        with eng.connect() as conn:
            row1 = conn.execute(
                select(_t_batches.c.quantity, _t_batches.c.is_exhausted)
                .where(_t_batches.c.id == b2[0][0])
            ).one()
            row2 = conn.execute(
                select(_t_batches.c.quantity, _t_batches.c.is_exhausted)
                .where(_t_batches.c.id == b2[1][0])
            ).one()
            assert (row1.quantity, int(bool(row1.is_exhausted))) == (0, 1)
            assert (row2.quantity, int(bool(row2.is_exhausted))) == (4, 0)

        # 3) Ordinary FIFO: 10 - 6 = 4, is_exhausted=0
        mid3, name3, _, b3 = _seed_material_with_batches(
            default_warehouse_id, [("FIFO", 10, "A-01")]
        )
        r3 = admin_client.post("/api/materials/stock-out", json={
            "product_name": name3, "quantity": 6, "reason_category": "consume",
            "warehouse_id": default_warehouse_id,
        })
        assert r3.status_code == 200 and r3.json()["success"] is True
        with eng.connect() as conn:
            row = conn.execute(
                select(_t_batches.c.quantity, _t_batches.c.is_exhausted)
                .where(_t_batches.c.id == b3[0][0])
            ).one()
            assert (row.quantity, int(bool(row.is_exhausted))) == (4, 0)

    def test_production_fallback_cas_rejects_concurrent_increase_and_rolls_back(
        self, admin_client, default_warehouse_id
    ):
        """B1 & M7 regression: exercise the real POST /api/materials/stock-out
        specified-fallback endpoint while mutating the specified batch from 5 -> 12
        right before the production UPDATE runs. Must return 409, leave batch 1 at 12
        and batch 2 untouched, and persist zero orphan records/consumptions.
        """
        from sqlalchemy.engine import Connection

        eng = get_engine()
        mid, name, _, batches = _seed_material_with_batches(
            default_warehouse_id, [("SP1", 5, "A-01"), ("SP2", 10, "A-01")]
        )
        b1_id, b1_no = batches[0]
        b2_id, _ = batches[1]

        orig_execute = Connection.execute
        injected = {"done": False}

        def _intercept_execute(self, statement, *args, **kwargs):
            # Trigger right when production executes the specified-batch UPDATE
            # inside stock_out fallback (quantity=0, is_exhausted=1).
            # Execute the simulated quantity bump (5 -> 12) on the active connection
            # so it is 100% portable across both SQLite (file write lock) and
            # MySQL (InnoDB row lock): if production still used `>= 5` it would
            # silently wipe 12 -> 0 and commit 200; exact `== 5` CAS must return
            # rowcount=0, raise 409, and roll back the whole transaction.
            if (
                not injected["done"]
                and getattr(statement, "is_update", False)
                and getattr(statement, "table", None) is _t_batches
            ):
                injected["done"] = True
                orig_execute(
                    self,
                    update(_t_batches)
                    .where(_t_batches.c.id == b1_id)
                    .values(quantity=12),
                )
            return orig_execute(self, statement, *args, **kwargs)

        with patch.object(Connection, "execute", _intercept_execute):
            resp = admin_client.post("/api/materials/stock-out", json={
                "product_name": name, "quantity": 8, "reason_category": "consume",
                "warehouse_id": default_warehouse_id, "batch_no": b1_no,
                "allow_partial_fallback": True,
            })

        assert injected["done"] is True
        assert resp.status_code == 409, resp.text
        with eng.connect() as conn:
            q1, ex1 = conn.execute(
                select(_t_batches.c.quantity, _t_batches.c.is_exhausted)
                .where(_t_batches.c.id == b1_id)
            ).one()
            q2, ex2 = conn.execute(
                select(_t_batches.c.quantity, _t_batches.c.is_exhausted)
                .where(_t_batches.c.id == b2_id)
            ).one()
            rec_cnt = conn.execute(
                select(_t_inventory_records.c.id)
                .where(_t_inventory_records.c.material_id == mid)
            ).fetchall()
            bc_cnt = conn.execute(
                select(_t_batch_consumptions.c.id)
                .where(_t_batch_consumptions.c.batch_id.in_([b1_id, b2_id]))
            ).fetchall()
            assert (q1, int(bool(ex1))) == (5, 0)
            assert (q2, int(bool(ex2))) == (10, 0)
            assert rec_cnt == []
            assert bc_cnt == []

    def test_production_multi_batch_failure_rolls_back_all_deductions(
        self, admin_client, default_warehouse_id
    ):
        """M7/M8 regression: if the 2nd batch deduction fails mid-transaction in
        multi-batch FIFO stock-out, the 1st batch deduction and inventory record
        must roll back completely.
        """
        from sqlalchemy.engine import Connection

        eng = get_engine()
        mid, name, _, batches = _seed_material_with_batches(
            default_warehouse_id, [("RB1", 4, "A-01"), ("RB2", 6, "A-01")]
        )
        b1_id, _ = batches[0]
        b2_id, _ = batches[1]

        orig_execute = Connection.execute
        batch_updates = {"count": 0}

        def _fail_second_batch_update(self, statement, *args, **kwargs):
            if (
                getattr(statement, "is_update", False)
                and getattr(statement, "table", None) is _t_batches
            ):
                batch_updates["count"] += 1
                if batch_updates["count"] == 2:
                    # Simulate stale quantity on batch 2 so production CAS returns rowcount=0
                    orig_execute(
                        self,
                        update(_t_batches)
                        .where(_t_batches.c.id == b2_id)
                        .values(quantity=1),
                    )
            return orig_execute(self, statement, *args, **kwargs)

        with patch.object(Connection, "execute", _fail_second_batch_update):
            resp = admin_client.post("/api/materials/stock-out", json={
                "product_name": name, "quantity": 7, "reason_category": "consume",
                "warehouse_id": default_warehouse_id,
            })

        assert batch_updates["count"] == 2
        assert resp.status_code == 409, resp.text
        with eng.connect() as conn:
            q1, ex1 = conn.execute(
                select(_t_batches.c.quantity, _t_batches.c.is_exhausted)
                .where(_t_batches.c.id == b1_id)
            ).one()
            q2, ex2 = conn.execute(
                select(_t_batches.c.quantity, _t_batches.c.is_exhausted)
                .where(_t_batches.c.id == b2_id)
            ).one()
            recs = conn.execute(
                select(_t_inventory_records.c.id)
                .where(_t_inventory_records.c.material_id == mid)
            ).fetchall()
            cons = conn.execute(
                select(_t_batch_consumptions.c.id)
                .where(_t_batch_consumptions.c.batch_id.in_([b1_id, b2_id]))
            ).fetchall()
            assert (q1, int(bool(ex1))) == (4, 0), "1st batch deduction must roll back"
            assert (q2, int(bool(ex2))) == (6, 0), "2nd batch must roll back cleanly"
            assert recs == []
            assert cons == []


class TestExcelImportIntegrity:
    def test_excel_confirm_recomputes_delta_and_reason_on_direction_flip(
        self, admin_client, default_warehouse_id
    ):
        """M2 & M5 regression: stale preview difference (10->8, diff=-2, out/sell)
        confirmed after stock-out dropped batch to 6 must record IN +2 with a valid
        IN reason_category (not 'sell'). Also covers stale operation='none' (M1).
        """
        eng = get_engine()
        mid, name, sku, batches = _seed_material_with_batches(
            default_warehouse_id, [("EX1", 6, "A-01")]
        )
        bid, bn = batches[0]

        resp = admin_client.post("/api/materials/import-excel/confirm", json={
            "changes": [{
                "sku": sku, "name": name, "category": "Test", "unit": "pcs",
                "safe_stock": 0, "location": "A-01",
                "current_quantity": 10,
                "import_quantity": 8,
                "difference": -2,
                "operation": "out",
                "reason_category": "sell",  # stale OUT reason
                "batch_no": bn,
            }],
            "is_batch_mode": True,
            "warehouse_id": default_warehouse_id,
        })
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["success"] is True
        assert data["in_count"] == 1
        assert data["out_count"] == 0

        with eng.connect() as conn:
            qty = conn.execute(
                select(_t_batches.c.quantity).where(_t_batches.c.id == bid)
            ).scalar_one()
            assert qty == 8
            rec = conn.execute(
                select(
                    _t_inventory_records.c.type,
                    _t_inventory_records.c.quantity,
                    _t_inventory_records.c.reason_category,
                ).where(_t_inventory_records.c.material_id == mid)
            ).one()
            assert rec.type == "in"
            assert rec.quantity == 2
            assert rec.reason_category == "other_in"

        # M1: stale operation='none' with target 10 when DB is 8 must reconcile +2
        resp2 = admin_client.post("/api/materials/import-excel/confirm", json={
            "changes": [{
                "sku": sku, "name": name, "category": "Test", "unit": "pcs",
                "safe_stock": 0, "location": "B-02",
                "current_quantity": 10,
                "import_quantity": 10,
                "difference": 0,
                "operation": "none",
                "batch_no": bn,
            }],
            "is_batch_mode": True,
            "warehouse_id": default_warehouse_id,
        })
        assert resp2.status_code == 200 and resp2.json()["success"] is True
        with eng.connect() as conn:
            row = conn.execute(
                select(_t_batches.c.quantity, _t_batches.c.location)
                .where(_t_batches.c.id == bid)
            ).one()
            assert (row.quantity, row.location) == (10, "B-02")

    def test_simplified_import_repeated_sku_adds_batches_instead_of_deducting(
        self, admin_client, default_warehouse_id
    ):
        """R2 B1 regression: simplified mode importing two rows for the same SKU
        at different locations (10 and 3) must result in total stock 13, not 3.
        """
        eng = get_engine()
        tag = uuid.uuid4().hex[:8]
        sku = f"SIMP-{tag}"
        name = f"SimpleMat-{tag}"
        xlsx = _make_xlsx(
            ["SKU", "名称", "分类", "库存数量", "单位", "存放位置"],
            [
                [sku, name, "Test", 10, "pcs", "Loc-A"],
                [sku, name, "Test", 3, "pcs", "Loc-B"],
            ],
        )
        prev = admin_client.post(
            "/api/materials/import-excel/preview",
            params={"warehouse_id": default_warehouse_id},
            files={"file": ("dup.xlsx", BytesIO(xlsx), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        assert prev.status_code == 200, prev.text
        pbody = prev.json()
        assert pbody["success"] is True
        assert pbody["is_batch_mode"] is False
        assert pbody["preview"][1]["is_batch_new"] is True

        conf = admin_client.post("/api/materials/import-excel/confirm", json={
            "changes": pbody["preview"],
            "confirm_new_skus": True,
            "is_batch_mode": False,
            "warehouse_id": default_warehouse_id,
        })
        assert conf.status_code == 200, conf.text
        assert conf.json()["success"] is True

        with eng.connect() as conn:
            mid = conn.execute(
                select(_t_materials.c.id).where(_t_materials.c.sku == sku)
            ).scalar_one()
            rows = conn.execute(
                select(_t_batches.c.quantity, _t_batches.c.location)
                .where(and_(_t_batches.c.material_id == mid, _t_batches.c.is_exhausted == 0))
            ).fetchall()
            assert sum(r.quantity for r in rows) == 13
            assert {r.location for r in rows} == {"Loc-A", "Loc-B"}

    def test_mixed_stock_export_preview_confirm_roundtrip(
        self, admin_client, default_warehouse_id
    ):
        """M2 regression: exporting a warehouse with both an active batch and a
        zero-stock SKU, then previewing and confirming it must succeed cleanly.
        """
        eng = get_engine()
        tag = uuid.uuid4().hex[:8]
        _seed_material_with_batches(default_warehouse_id, [("ACT", 7, "A-01")])
        with eng.begin() as conn:
            conn.execute(
                _t_materials.insert().values(
                    name=f"ZeroMat-{tag}", sku=f"ZERO-{tag}", category="Test",
                    quantity=0, unit="pcs", safe_stock=0, location="",
                    warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
                )
            )
        exp = admin_client.get(
            "/api/materials/export-excel",
            params={"warehouse_id": default_warehouse_id},
        )
        assert exp.status_code == 200
        prev = admin_client.post(
            "/api/materials/import-excel/preview",
            params={"warehouse_id": default_warehouse_id},
            files={"file": ("export.xlsx", BytesIO(exp.content), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        assert prev.status_code == 200, prev.text
        pbody = prev.json()
        assert pbody["success"] is True, pbody
        conf = admin_client.post("/api/materials/import-excel/confirm", json={
            "changes": pbody["preview"],
            "confirm_new_skus": True,
            "is_batch_mode": pbody["is_batch_mode"],
            "warehouse_id": default_warehouse_id,
        })
        assert conf.status_code == 200, conf.text
        assert conf.json()["success"] is True, conf.json()

    def test_unchanged_batch_preserves_omitted_metadata_and_zero_qty_new_sku_confirms(
        self, admin_client, default_warehouse_id
    ):
        """R3 M1 & M2 regressions:
        - Importing an unchanged existing batch without location/variant columns must
          preserve its existing location and variant.
        - Importing a zero-quantity new SKU in batch mode must pass preview & confirm.
        """
        eng = get_engine()
        tag = uuid.uuid4().hex[:8]
        mid, name, sku, batches = _seed_material_with_batches(
            default_warehouse_id, [("META", 9, "Shelf-Z9")]
        )
        bid, bn = batches[0]
        with eng.begin() as conn:
            conn.execute(
                update(_t_batches).where(_t_batches.c.id == bid).values(variant="Red")
            )

        new_sku = f"NEW0-{tag}"
        xlsx = _make_xlsx(
            ["SKU", "名称", "批次号", "库存数量"],
            [
                [sku, name, bn, 9],
                [new_sku, f"ZeroNew-{tag}", "", 0],
            ],
        )
        prev = admin_client.post(
            "/api/materials/import-excel/preview",
            params={"warehouse_id": default_warehouse_id},
            files={"file": ("meta.xlsx", BytesIO(xlsx), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        assert prev.status_code == 200 and prev.json()["success"] is True, prev.text
        pbody = prev.json()
        assert pbody["is_batch_mode"] is True

        conf = admin_client.post("/api/materials/import-excel/confirm", json={
            "changes": pbody["preview"],
            "confirm_new_skus": True,
            "is_batch_mode": True,
            "warehouse_id": default_warehouse_id,
        })
        assert conf.status_code == 200 and conf.json()["success"] is True, conf.text
        with eng.connect() as conn:
            row = conn.execute(
                select(_t_batches.c.quantity, _t_batches.c.location, _t_batches.c.variant)
                .where(_t_batches.c.id == bid)
            ).one()
            assert (row.quantity, row.location, row.variant) == (9, "Shelf-Z9", "Red")
            created_new = conn.execute(
                select(_t_materials.c.id).where(_t_materials.c.sku == new_sku)
            ).first()
            assert created_new is not None

    def test_excel_preview_and_confirm_reject_negative_and_fractional_quantities(
        self, admin_client, default_warehouse_id
    ):
        """M3 regression: negative and fractional cells (-0.5, 3.7, -5) must be rejected."""
        tag = uuid.uuid4().hex[:8]
        for bad_qty in (-0.5, 3.7, -5):
            xlsx = _make_xlsx(
                ["SKU", "名称", "库存数量"],
                [[f"BAD-{tag}", "BadMat", bad_qty]],
            )
            prev = admin_client.post(
                "/api/materials/import-excel/preview",
                params={"warehouse_id": default_warehouse_id},
                files={"file": ("bad.xlsx", BytesIO(xlsx), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )
            assert prev.status_code == 200
            assert prev.json()["success"] is False, f"Expected reject for {bad_qty!r}"

        _, name, sku, _ = _seed_material_with_batches(
            default_warehouse_id, [("EX2", 5, "A-01")]
        )
        resp = admin_client.post("/api/materials/import-excel/confirm", json={
            "changes": [{
                "sku": sku, "name": name, "category": "Test", "unit": "pcs",
                "safe_stock": 0, "location": "A-01",
                "current_quantity": 0, "import_quantity": -5,
                "difference": -5, "operation": "in", "is_batch_new": True,
            }],
            "reason_category": "purchase",
            "is_batch_mode": True,
            "warehouse_id": default_warehouse_id,
        })
        assert resp.status_code == 400


class TestShimFaceAndRouteInventory:
    def test_cursor_shim_lazy_iteration_and_transaction_cycle(self, test_db):
        """m5 regression: _CursorShim.__iter__ must iterate lazily (not eagerly exhaust
        on break), support next(), and preserve commit/rollback boundaries.
        """
        eng = get_engine()
        shim = _SAConnectionShim(eng)
        try:
            cur = shim.cursor()
            cur.execute("SELECT 1 AS v UNION ALL SELECT 2 AS v UNION ALL SELECT 3 AS v")
            seen = []
            for row in cur:
                seen.append(row["v"])
                break
            assert seen == [1]
            assert next(cur)["v"] == 2
            assert cur.fetchone()["v"] == 3
            assert cur.fetchone() is None
            shim.commit()
            assert shim._sa_tx is None
            cur.execute("SELECT 42 AS v")
            assert shim._sa_tx is not None
            assert cur.fetchone()["v"] == 42
            shim.rollback()
            assert shim._sa_tx is None
            shim.release_connection()
            assert shim._sa_conn is None
        finally:
            shim.close()

    def test_face_enroll_releases_tx_and_pool_connection_during_infer(self, test_db):
        """B2 & M6 regression: runs strictly against isolated test_db and a dedicated
        disposable tenant; asserts BOTH _sa_tx AND _sa_conn are released back to the
        pool while endpoint_client.infer() is awaited.
        """
        from face.orchestrator import enroll_face

        eng = get_engine()
        shim = _SAConnectionShim(eng)
        states_during_infer = []
        iso_tid = None
        subject_id = None
        try:
            cur = shim.cursor()
            cur.execute(
                "INSERT INTO tenants (slug, name, is_active) VALUES (?, ?, 1)",
                (f"face-tx-{uuid.uuid4().hex[:8]}", "FaceTxTenant"),
            )
            iso_tid = cur.lastrowid
            cur.execute(
                "INSERT INTO face_subjects (tenant_id, name, is_active) VALUES (?, ?, 1)",
                (iso_tid, f"TxFace-{uuid.uuid4().hex[:6]}"),
            )
            subject_id = cur.lastrowid
            cur.execute(
                "INSERT INTO tenant_face_config (tenant_id, enabled, mode, endpoint) "
                "VALUES (?, 1, 'lan', 'http://127.0.0.1:19999')",
                (iso_tid,),
            )
            shim.commit()

            async def _fake_infer(cfg, img):
                states_during_infer.append((shim._sa_tx, shim._sa_conn))
                return {"model_tag": "test-tag", "embedding": b"\x00" * 16}

            with patch("face.orchestrator.endpoint_client.infer", new=AsyncMock(side_effect=_fake_infer)):
                res = asyncio.run(
                    enroll_face(shim, subject_id=subject_id, tenant_id=iso_tid, images_b64=["img1", "img2"])
                )
            assert res["count"] == 2
            assert states_during_infer == [(None, None), (None, None)], (
                f"Both tx and pooled connection must be released during infer(): {states_during_infer}"
            )
            assert shim._sa_tx is None
        finally:
            if iso_tid is not None:
                cur = shim.cursor()
                if subject_id is not None:
                    cur.execute("DELETE FROM face_enrollments WHERE subject_id = ?", (subject_id,))
                    cur.execute("DELETE FROM face_subjects WHERE id = ?", (subject_id,))
                cur.execute("DELETE FROM tenant_face_config WHERE tenant_id = ?", (iso_tid,))
                cur.execute("DELETE FROM tenants WHERE id = ?", (iso_tid,))
                shim.commit()
            shim.close()

    def test_route_inventory_excludes_only_get_serve_spa(self):
        """M8 regression: _collect_routes must not crash on list subtraction when
        serve_spa is mounted, must exclude GET /{path:path}, and must keep non-GET.
        """
        from fastapi import FastAPI
        from test_route_inventory import _collect_routes

        dummy = FastAPI()

        @dummy.api_route("/{path:path}", methods=["GET", "POST"], name="serve_spa")
        def serve_spa(path: str):
            return {"path": path}

        routes = _collect_routes(dummy)
        spa_methods = [r["method"] for r in routes if r["name"] == "serve_spa"]
        assert spa_methods == ["POST"]
