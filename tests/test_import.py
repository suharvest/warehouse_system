"""
Import tests: Excel import preview, confirm execution, new SKU creation.
"""
import pytest
import os
from io import BytesIO


def get_test_data_path():
    """Get path to test data file."""
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, 'test', 'data', 'inventory_test_data.xlsx')


class TestImportPreview:
    """Excel import preview tests."""

    def test_preview_with_valid_file(self, admin_client):
        """Preview with a valid Excel file should succeed."""
        test_file = get_test_data_path()
        if not os.path.exists(test_file):
            pytest.skip("Test data file not found")

        with open(test_file, 'rb') as f:
            resp = admin_client.post(
                "/api/materials/import-excel/preview",
                files={"file": ("test.xlsx", f, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data['success'] is True
        assert isinstance(data['preview'], list)
        assert 'total_in' in data
        assert 'total_out' in data

    def test_preview_with_invalid_file(self, admin_client):
        """Preview with invalid content should return error."""
        fake_content = b"This is not an Excel file"
        resp = admin_client.post(
            "/api/materials/import-excel/preview",
            files={"file": ("bad.xlsx", BytesIO(fake_content), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data['success'] is False

    def test_preview_with_generated_excel(self, admin_client, sample_material):
        """Preview with a programmatically generated Excel file."""
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        # Header row matching expected format
        ws.append(['Name', 'SKU', 'Category', 'Quantity', 'Unit', 'Safe Stock', 'Location'])
        # Data rows
        ws.append([sample_material['name'], sample_material['sku'], 'Test Category', 200, 'pcs', 20, 'A-01'])
        ws.append(['New Import Item', 'IMPORT-001', 'New Cat', 50, 'pcs', 10, 'Z-01'])

        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)

        resp = admin_client.post(
            "/api/materials/import-excel/preview",
            files={"file": ("import.xlsx", buffer, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data['success'] is True

    def test_preview_rejects_records_export_template(self, admin_client):
        """Inventory records exports should not be accepted as inventory import templates."""
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.append(['物料名称', '规格', '物料编码', '商品类型', '记录类型', '数量', '批次', '联系方', '操作人', '原因类别', '备注', '时间'])
        ws.append(['测试物料', '', 'SKU-001', '分类', '入库', 10, 'BATCH-001', '', 'admin', '采购入库', '', '2026-04-13 17:17:27'])

        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)

        resp = admin_client.post(
            "/api/materials/import-excel/preview",
            files={"file": ("inventory_records.xlsx", buffer, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
        )

        assert resp.status_code == 200
        data = resp.json()
        assert data['success'] is False
        assert '出入库记录导出文件' in data['message']

    def test_preview_inventory_export_with_empty_batch_column(self, admin_client, sample_material):
        """Old inventory exports with an empty batch column should import as a simple snapshot."""
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.append(['物料名称', '物料编码(SKU)', '分类', '单位', '安全库存', '批次号', '变体', '库存', '存放位置', '联系方'])
        row = [sample_material['name'], sample_material['sku'], 'Test Category', 'pcs', 20, None, None, 120, 'A-01', None]
        ws.append(row)
        ws.append(row)

        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)

        resp = admin_client.post(
            "/api/materials/import-excel/preview",
            files={"file": ("inventory.xlsx", buffer, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
        )

        assert resp.status_code == 200
        data = resp.json()
        assert data['success'] is True
        assert data['is_batch_mode'] is False
        assert len(data['preview']) == 1
        assert '重复行' in data['message']


class TestSafeStockColumnMapping:
    """「安全库存」列必须真的进库 —— 它含 '库存' 二字，极易被通用数量列吃掉。"""

    # 当前导出/下载模板的表头，以及客户手上那份旧模板（'变体' 尚未改名 '规格'）。
    CANONICAL = ['物料名称', '规格', '物料编码(SKU)', '分类', '单位',
                 '安全库存', '批次号', '库存', '存放位置', '联系方']
    LEGACY = ['物料名称', '物料编码(SKU)', '分类', '单位', '安全库存',
              '批次号', '变体', '库存', '存放位置', '联系方']

    def _upload(self, admin_client, headers, row):
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "库存数据"
        ws.append(headers)
        ws.append(row)
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        return admin_client.post(
            "/api/materials/import-excel/preview",
            files={"file": ("t.xlsx", buf,
                            "application/vnd.openxmlformats-officedocument."
                            "spreadsheetml.sheet")},
        )

    @pytest.mark.parametrize("layout", ["canonical", "legacy"])
    def test_safe_stock_reaches_the_database(self, admin_client, layout,
                                             default_warehouse_id):
        import uuid
        sku = f"SS-{uuid.uuid4().hex[:8].upper()}"
        if layout == "canonical":
            headers = self.CANONICAL
            row = ['安全库存物料', '', sku, '测试', '个', 42, '', 5, 'A-01', '']
        else:
            headers = self.LEGACY
            row = ['安全库存物料', sku, '测试', '个', 42, '', '', 5, 'A-01', '']

        resp = self._upload(admin_client, headers, row)
        assert resp.status_code == 200
        data = resp.json()
        assert data['success'] is True, data

        confirm = admin_client.post("/api/materials/import-excel/confirm", json={
            "changes": data['preview'],
            "reason_category": "purchase",
            "confirm_new_skus": True,
        })
        assert confirm.status_code == 200, confirm.text

        from database import get_db_connection
        conn = get_db_connection()
        try:
            row_db = conn.execute(
                "SELECT safe_stock, quantity FROM materials WHERE sku = ?", (sku,)
            ).fetchone()
        finally:
            conn.close()
        assert row_db is not None, "物料未创建"
        # 回归点：安全库存曾被通用「库存」分支吃掉，整列静默丢失。
        assert row_db['safe_stock'] == 42

    @pytest.mark.parametrize("layout", ["canonical", "legacy"])
    def test_quantity_is_not_taken_from_safe_stock_column(self, admin_client,
                                                          layout):
        """调整分支顺序不能反过来让安全库存冒充数量列。"""
        headers = self.CANONICAL if layout == "canonical" else self.LEGACY
        if layout == "canonical":
            row = ['数量归属物料', '', 'SS-QTY-1', '测试', '个', 42, '', 5, 'A-01', '']
        else:
            row = ['数量归属物料', 'SS-QTY-1', '测试', '个', 42, '', '', 5, 'A-01', '']
        data = self._upload(admin_client, headers, row).json()
        assert data['success'] is True, data
        item = data['preview'][0]
        assert item['import_quantity'] == 5
        assert item['safe_stock'] == 42


class TestDuplicateSkuWarning:
    """简化模式下同 SKU 多行会造虚假流水，预览必须在确认前说清楚。"""

    HEADERS = ['物料名称', '规格', '物料编码(SKU)', '分类', '单位',
               '安全库存', '批次号', '库存', '存放位置', '联系方']

    def _preview(self, admin_client, rows):
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "库存数据"
        ws.append(self.HEADERS)
        for r in rows:
            ws.append(r)
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        return admin_client.post(
            "/api/materials/import-excel/preview",
            files={"file": ("t.xlsx", buf,
                            "application/vnd.openxmlformats-officedocument."
                            "spreadsheetml.sheet")},
        ).json()

    def test_duplicate_sku_in_simple_mode_warns(self, admin_client):
        """同一编码两行（用户拿多行表达多库位）→ 必须告警并指出批次模式。"""
        rows = [
            ['多库位物料', '', 'DUP-001', '测试', '个', None, '', 112, 'A1-2-03', ''],
            ['多库位物料', '', 'DUP-001', '测试', '个', None, '', 56, 'A1-2-04', ''],
        ]
        data = self._preview(admin_client, rows)
        assert data['success'] is True
        assert data['is_batch_mode'] is False
        warns = data['duplicate_sku_warnings']
        assert warns, "同 SKU 多行必须告警"
        joined = "".join(warns)
        assert 'DUP-001' in joined
        assert '批次号' in joined, "必须指出正解是走批次模式"

    def test_unique_skus_produce_no_warning(self, admin_client):
        rows = [
            ['物料甲', '', 'UNI-001', '测试', '个', None, '', 10, 'A-01', ''],
            ['物料乙', '', 'UNI-002', '测试', '个', None, '', 20, 'A-02', ''],
        ]
        assert self._preview(admin_client, rows)['duplicate_sku_warnings'] == []

    def test_batch_mode_does_not_warn(self, admin_client):
        """批次模式下每行是独立批次，同 SKU 多行完全正常，不该报警。"""
        rows = [
            ['多批次物料', '', 'BAT-001', '测试', '个', None, 'B-A-1', 112, 'A1-2-03', ''],
            ['多批次物料', '', 'BAT-001', '测试', '个', None, 'B-A-2', 56, 'A1-2-04', ''],
        ]
        data = self._preview(admin_client, rows)
        assert data['is_batch_mode'] is True
        assert data['duplicate_sku_warnings'] == []


class TestImportConfirm:
    """Excel import confirmation tests."""

    def test_confirm_import_creates_records(self, admin_client, sample_material):
        """Confirming import should create inventory records."""
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.append(['Name', 'SKU', 'Category', 'Quantity', 'Unit', 'Safe Stock', 'Location'])
        # Set quantity higher than current (100) to trigger stock-in
        ws.append([sample_material['name'], sample_material['sku'], 'Test Category', 120, 'pcs', 20, 'A-01'])

        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)

        # Preview first
        preview_resp = admin_client.post(
            "/api/materials/import-excel/preview",
            files={"file": ("import.xlsx", buffer, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
        )
        preview_data = preview_resp.json()
        if preview_data.get('success') and preview_data.get('preview'):
            # Confirm import with the changes from preview
            confirm_resp = admin_client.post("/api/materials/import-excel/confirm", json={
                "changes": preview_data['preview'],
                "reason_category": "purchase",
                "confirm_new_skus": False,
                "confirm_disable_missing_skus": False,
                "warehouse_id": sample_material['warehouse_id']
            })
            assert confirm_resp.status_code == 200
            data = confirm_resp.json()
            assert data['success'] is True

    def test_confirm_import_new_sku(self, admin_client, default_warehouse_id):
        """Import with new SKU should create new material."""
        from openpyxl import Workbook
        import uuid

        new_sku = f"NEW-{uuid.uuid4().hex[:6].upper()}"
        new_name = f"New Material {new_sku}"

        wb = Workbook()
        ws = wb.active
        ws.append(['Name', 'SKU', 'Category', 'Quantity', 'Unit', 'Safe Stock', 'Location'])
        ws.append([new_name, new_sku, 'Import Cat', 75, 'pcs', 15, 'X-01'])

        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)

        # Preview
        preview_resp = admin_client.post(
            "/api/materials/import-excel/preview",
            files={"file": ("import.xlsx", buffer, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
        )
        preview_data = preview_resp.json()
        if preview_data.get('success'):
            # Check that new SKU is detected
            assert preview_data['total_new'] >= 1 or len(preview_data.get('new_skus', [])) >= 1

            # Confirm with new SKUs included
            changes = preview_data.get('preview', [])
            confirm_resp = admin_client.post("/api/materials/import-excel/confirm", json={
                "changes": changes,
                "reason_category": "purchase",
                "confirm_new_skus": True,
                "confirm_disable_missing_skus": False,
                "warehouse_id": default_warehouse_id
            })
            assert confirm_resp.status_code == 200


class TestImportUnitSanitization:
    """Imported cells must strip Excel formula residue (e.g. '=+VLOOKUP(...)').

    The whole-DB import path (``_import_tenant_database``) is exercised in
    ``test_import_fuzzy_invalidation.py`` (isolated to a throwaway tenant); here
    we cover the pure sanitizer and the Excel preview wiring.
    """

    def test_sanitize_import_text_drops_formula(self):
        """The shared sanitizer turns formula residue into None, keeps real text."""
        import sys
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'backend'))
        from app import _sanitize_import_text
        assert _sanitize_import_text("=+VLOOKUP(C1,[1]x!$B:$I,8,0)") is None
        assert _sanitize_import_text("=SUM(A1:A2)") is None
        assert _sanitize_import_text(None) is None
        assert _sanitize_import_text("   ") is None
        assert _sanitize_import_text("  Pcs ") == "Pcs"
        assert _sanitize_import_text("个") == "个"

    def test_excel_preview_strips_formula_unit(self, admin_client):
        """An Excel cell that is actually a leftover formula must not become the unit."""
        from openpyxl import Workbook
        import uuid

        sku = f"FX-{uuid.uuid4().hex[:6].upper()}"
        wb = Workbook()
        ws = wb.active
        ws.append(['Name', 'SKU', 'Category', 'Quantity', 'Unit', 'Safe Stock', 'Location'])
        ws.append([f'Formula Unit {sku}', sku, 'Cat', 10,
                   '=+VLOOKUP(C4153,[1]back!$B:$I,8,0)', 5, 'A-01'])

        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)

        resp = admin_client.post(
            "/api/materials/import-excel/preview",
            files={"file": ("f.xlsx", buffer, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data['success'] is True
        item = next(p for p in data['preview'] if p['sku'] == sku)
        assert '=' not in (item['unit'] or ''), f"formula leaked into unit: {item['unit']!r}"
        assert item['unit'] == '个'  # sanitized -> default unit


class TestFormulaWarnings:
    """公式没被求值时，预览必须**明说**，不能静默把该列变成空值。

    背景：openpyxl 取的是公式的缓存结果。文件若没被 Excel/WPS 计算保存过，
    缓存为空 → 读成 None → 库位悄无声息变空。现场已经因为这条链踩过一次
    （当时是反向：没传 data_only，公式串原样写进了 1306 条物料的库位）。
    修完源头之后，剩下的风险就是"静默变空"，所以要在预览里拦一道。
    """

    @staticmethod
    def _book(location_value, formula=True):
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.append(['物料名称', '物料编码(SKU)', '分类', '单位', '库存', '存放位置'])
        ws.append(['螺母A', 'T-F001', '未分类', 'Pcs', 3, location_value])
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        return buf

    def _preview(self, client, buf):
        r = client.post(
            "/api/materials/import-excel/preview",
            files={"file": ("f.xlsx", buf,
                            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
        assert r.status_code == 200, r.text
        return r.json()

    def test_uncalculated_formula_is_reported(self, admin_client):
        """openpyxl 写出的公式没有缓存值——正是"打开就变空"的那种文件。"""
        buf = self._book('=+IFERROR(VLOOKUP(B2,[1]Sheet1!$A:$B,2,FALSE),"临时库位")')
        data = self._preview(admin_client, buf)
        assert data['success'] is True
        warns = data.get('formula_warnings') or []
        assert warns, "公式取不到结果值却没有任何告警——客户只会看到库位莫名消失"
        joined = ' '.join(warns)
        assert '存放位置' in joined
        assert '第 2 行' in joined, f"要指出具体行号才能让客户去改：{joined}"

    def test_plain_value_produces_no_warning(self, admin_client):
        """正常字面量不能误报，否则告警会被当成噪音忽略。"""
        data = self._preview(admin_client, self._book('12-2'))
        assert data['success'] is True
        assert not (data.get('formula_warnings') or [])

    def test_empty_cell_is_not_a_formula_warning(self, admin_client):
        """空格子本来就是空，不该报成公式问题。"""
        data = self._preview(admin_client, self._book(None))
        assert data['success'] is True
        assert not (data.get('formula_warnings') or [])


class TestNewSkuBatchNoAndValidation:
    """新 SKU 透传 Excel 批次号、唯一性/长度预校验、批号防自撞、new_skus 去重与简化模式 variant 回归。"""

    HEADERS = [
        '物料名称', '规格', '物料编码(SKU)', '分类', '单位',
        '安全库存', '批次号', '库存', '存放位置', '联系方',
    ]

    def _make_xlsx(self, rows, headers=None):
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "库存数据"
        ws.append(headers or self.HEADERS)
        for r in rows:
            ws.append(r)
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        return buf

    def _preview(self, admin_client, rows, warehouse_id=None, headers=None):
        params = {"warehouse_id": warehouse_id} if warehouse_id is not None else {}
        resp = admin_client.post(
            "/api/materials/import-excel/preview",
            params=params,
            files={"file": (
                "batch_import.xlsx",
                self._make_xlsx(rows, headers=headers),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )},
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    def test_multi_row_new_sku_preserves_batch_no_and_dedups_new_skus(
        self, admin_client, default_warehouse_id
    ):
        """空仓多行新 SKU：保留每行精确批次号、preview 去重 new_skus/total_new、二次导入幂等。"""
        import uuid
        from db import get_engine
        from sqlalchemy import text

        tag = uuid.uuid4().hex[:8].upper()
        sku_a = f"NEWB-A-{tag}"
        sku_b = f"NEWB-B-{tag}"
        bn_a1 = f"CUST-{tag}-A1"
        bn_a2 = f"CUST-{tag}-A2"
        bn_b1 = f"CUST-{tag}-B1"

        rows = [
            ['特一粉', '25kg', sku_a, '面粉', '份', None, bn_a1, 1, '1-L1-F001', '供应商甲'],
            ['特一粉', '5kg', sku_a, '面粉', '份', None, bn_a2, 2, '1-L1-F002', '供应商甲'],
            ['雪花粉', '散', sku_b, '面粉', '份', None, bn_b1, 3, '1-L1-F003', ''],
        ]
        prev = self._preview(admin_client, rows, warehouse_id=default_warehouse_id)
        assert prev['success'] is True, prev
        assert prev['is_batch_mode'] is True
        assert len(prev['preview']) == 3
        assert [p['batch_no'] for p in prev['preview']] == [bn_a1, bn_a2, bn_b1]
        assert [p['import_quantity'] for p in prev['preview']] == [1, 2, 3]
        # new_skus / total_new 按唯一 SKU 去重，且汇总数量不污染 preview 逐行数量
        assert prev['total_new'] == 2
        assert len(prev['new_skus']) == 2
        summary_by_sku = {item['sku']: item for item in prev['new_skus']}
        assert summary_by_sku[sku_a]['import_quantity'] == 3
        assert summary_by_sku[sku_b]['import_quantity'] == 3

        # confirm_new_skus=False 时同新 SKU 所有行均跳过
        skip_resp = admin_client.post("/api/materials/import-excel/confirm", json={
            "changes": prev['preview'],
            "confirm_new_skus": False,
            "is_batch_mode": True,
            "warehouse_id": default_warehouse_id,
        })
        assert skip_resp.status_code == 200, skip_resp.text
        assert skip_resp.json()['new_count'] == 0
        assert skip_resp.json()['in_count'] == 0

        # confirm_new_skus=True 时精准落库原始批次号
        conf = admin_client.post("/api/materials/import-excel/confirm", json={
            "changes": prev['preview'],
            "confirm_new_skus": True,
            "is_batch_mode": True,
            "warehouse_id": default_warehouse_id,
        })
        assert conf.status_code == 200, conf.text
        body = conf.json()
        assert body['success'] is True
        assert body['new_count'] == 2
        assert body['in_count'] == 3

        with get_engine().connect() as conn:
            db_rows = conn.execute(text(
                "SELECT m.sku, b.batch_no, b.variant, b.quantity, b.location "
                "FROM batches b JOIN materials m ON b.material_id = m.id "
                "WHERE m.sku IN (:a, :b) ORDER BY b.batch_no ASC"
            ), {"a": sku_a, "b": sku_b}).fetchall()
        assert [(r.sku, r.batch_no, r.variant, r.quantity, r.location) for r in db_rows] == [
            (sku_a, bn_a1, '25kg', 1, '1-L1-F001'),
            (sku_a, bn_a2, '5kg', 2, '1-L1-F002'),
            (sku_b, bn_b1, '散', 3, '1-L1-F003'),
        ]

        # 二次导入同一文件：精准匹配已有批次，全部无变动，不翻倍库存
        prev2 = self._preview(admin_client, rows, warehouse_id=default_warehouse_id)
        assert prev2['success'] is True
        assert prev2['total_new'] == 0
        assert prev2['total_in'] == 0
        assert prev2['total_out'] == 0
        assert all(p['operation'] == 'none' for p in prev2['preview'])

    @pytest.mark.parametrize("order", ["blank_first", "custom_first"])
    def test_mixed_custom_today_prefix_and_blank_batch_no_no_collision(
        self, admin_client, default_warehouse_id, order, monkeypatch
    ):
        """同一批导入混用恰好等于下一个自动流水号的自定义批次号与留空批次号，两种顺序均不自撞。"""
        import uuid
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import app as app_module
        from database import generate_batch_no
        from db import get_engine
        from sqlalchemy import text

        fixed_now = datetime(2026, 6, 15, 12, 0, 0)
        monkeypatch.setattr(app_module, "utc_now", lambda: fixed_now)

        tag = uuid.uuid4().hex[:6].upper()
        utc_tz = ZoneInfo("UTC")
        today_prefix = fixed_now.strftime('%Y%m%d')
        # 精确取 allocator 将要生成的下一个候选批次号（从 committed max + 1 推导）
        target_bn = generate_batch_no(
            0, warehouse_id=default_warehouse_id, tz=utc_tz, date_prefix=today_prefix
        )
        seq = int(target_bn.split('-')[-1])
        expected_auto_bn = f"{today_prefix}-{seq + 1:03d}"

        sku_blank = f"MIXB-{tag}"
        sku_custom = f"MIXC-{tag}"
        row_blank = ['混用留空项', '', sku_blank, '测试', '份', None, '', 4, 'M-01', '']
        row_custom = ['混用自定项', '', sku_custom, '测试', '份', None, target_bn, 5, 'M-02', '']
        rows = [row_blank, row_custom] if order == "blank_first" else [row_custom, row_blank]

        prev = self._preview(admin_client, rows, warehouse_id=default_warehouse_id)
        assert prev['success'] is True, prev
        assert prev['is_batch_mode'] is True
        conf = admin_client.post(
            "/api/materials/import-excel/confirm",
            headers={"X-Timezone": "UTC"},
            json={
                "changes": prev['preview'],
                "confirm_new_skus": True,
                "is_batch_mode": True,
                "warehouse_id": default_warehouse_id,
            },
        )
        assert conf.status_code == 200, conf.text
        assert conf.json()['success'] is True

        with get_engine().connect() as conn:
            got = dict(conn.execute(text(
                "SELECT m.sku, b.batch_no FROM batches b JOIN materials m ON b.material_id = m.id "
                "WHERE m.sku IN (:s1, :s2)"
            ), {"s1": sku_blank, "s2": sku_custom}).fetchall())
        assert got[sku_custom] == target_bn
        assert got[sku_blank] == expected_auto_bn

    def test_duplicate_batch_no_in_file_rejected_preview_and_confirm(
        self, admin_client, default_warehouse_id
    ):
        """同文件内重复批次号（含两行完全一致或跨 SKU）在 preview 拦截，直调 confirm 返回 400。"""
        import uuid

        tag = uuid.uuid4().hex[:8].upper()
        dup_bn = f"DUP-FILE-{tag}"
        # 1) 跨 SKU 重复批次号
        rows = [
            ['物料一', '', f"DF1-{tag}", '测试', '份', None, dup_bn, 1, 'A-01', ''],
            ['物料二', '', f"DF2-{tag}", '测试', '份', None, dup_bn, 1, 'A-02', ''],
        ]
        prev = self._preview(admin_client, rows, warehouse_id=default_warehouse_id)
        assert prev['success'] is False
        assert dup_bn in prev['message']
        assert '第 3 行' in prev['message'] and '第 2 行' in prev['message']

        # 2) 两行完全相同但显式填写了批次号：不能被整行去重静默吞掉
        identical_row = ['相同物料', '', f"DF3-{tag}", '测试', '份', None, f"DUP-ID-{tag}", 1, 'A-03', '']
        prev_identical = self._preview(
            admin_client, [identical_row, list(identical_row)], warehouse_id=default_warehouse_id
        )
        assert prev_identical['success'] is False
        assert f"DUP-ID-{tag}" in prev_identical['message']
        assert '第 3 行' in prev_identical['message'] and '第 2 行' in prev_identical['message']

        # 直调 confirm 也返回 400 而非 500
        resp = admin_client.post("/api/materials/import-excel/confirm", json={
            "changes": [
                {
                    "sku": f"DF1-{tag}", "name": "物料一", "category": "测试",
                    "unit": "份", "location": "A-01", "current_quantity": None,
                    "import_quantity": 1, "difference": 1, "operation": "new",
                    "is_new": True, "is_batch_new": True, "batch_no": dup_bn,
                },
                {
                    "sku": f"DF2-{tag}", "name": "物料二", "category": "测试",
                    "unit": "份", "location": "A-02", "current_quantity": None,
                    "import_quantity": 1, "difference": 1, "operation": "new",
                    "is_new": True, "is_batch_new": True, "batch_no": dup_bn,
                },
            ],
            "confirm_new_skus": True,
            "is_batch_mode": True,
            "warehouse_id": default_warehouse_id,
        })
        assert resp.status_code == 400

    def test_cross_sku_db_batch_no_collision_rejected_4xx_not_500(
        self, admin_client, default_warehouse_id
    ):
        """同仓库内已有批次号被另一新/旧 SKU 复用：preview 报错，直调 confirm 返回 409 且回滚。"""
        import uuid
        from db import get_engine
        from sqlalchemy import text

        tag = uuid.uuid4().hex[:8].upper()
        owner_sku = f"OWN-{tag}"
        other_new_sku = f"OTH-{tag}"
        existing_other_sku = f"EXOTH-{tag}"
        shared_bn = f"OWN-BN-{tag}"

        # 先导入归属物料 owner_sku（占用 shared_bn）与另一个已有物料 existing_other_sku
        seed_rows = [
            ['原物料', '', owner_sku, '测试', '份', None, shared_bn, 2, 'O-01', ''],
            ['另一已有物料', '', existing_other_sku, '测试', '份', None, f"EX-BN-{tag}", 2, 'O-02', ''],
        ]
        seed_prev = self._preview(admin_client, seed_rows, warehouse_id=default_warehouse_id)
        assert seed_prev['success'] is True
        seed_conf = admin_client.post("/api/materials/import-excel/confirm", json={
            "changes": seed_prev['preview'],
            "confirm_new_skus": True,
            "is_batch_mode": True,
            "warehouse_id": default_warehouse_id,
        })
        assert seed_conf.status_code == 200 and seed_conf.json()['success'] is True

        # 场景 1：新 SKU 复用 shared_bn -> preview 拦截
        prev_new = self._preview(
            admin_client,
            [['冲突新物料', '', other_new_sku, '测试', '份', None, shared_bn, 1, 'O-03', '']],
            warehouse_id=default_warehouse_id,
        )
        assert prev_new['success'] is False
        assert shared_bn in prev_new['message']
        assert owner_sku in prev_new['message']

        # 场景 2：已有另一 SKU 复用 shared_bn -> preview 拦截
        prev_ex = self._preview(
            admin_client,
            [['另一已有物料', '', existing_other_sku, '测试', '份', None, shared_bn, 1, 'O-04', '']],
            warehouse_id=default_warehouse_id,
        )
        assert prev_ex['success'] is False
        assert shared_bn in prev_ex['message']
        assert owner_sku in prev_ex['message']

        # 场景 3：绕过 preview 直调 confirm -> 返回 409 且整个事务回滚（other_new_sku 未残留）
        resp = admin_client.post("/api/materials/import-excel/confirm", json={
            "changes": [{
                "sku": other_new_sku, "name": "冲突新物料", "category": "测试",
                "unit": "份", "location": "O-03", "current_quantity": None,
                "import_quantity": 1, "difference": 1, "operation": "new",
                "is_new": True, "is_batch_new": True, "batch_no": shared_bn,
            }],
            "confirm_new_skus": True,
            "is_batch_mode": True,
            "warehouse_id": default_warehouse_id,
        })
        assert resp.status_code == 409, resp.text

        with get_engine().connect() as conn:
            leaked = conn.execute(
                text("SELECT id FROM materials WHERE sku = :s"),
                {"s": other_new_sku},
            ).first()
        assert leaked is None, "批次号冲突时 confirm 事务必须完整回滚，不能残留新建物料"

    def test_batch_no_over_64_chars_rejected(self, admin_client, default_warehouse_id):
        """超过 64 字符的批次号在 preview 和 confirm 均被拒绝。"""
        import uuid

        tag = uuid.uuid4().hex[:6].upper()
        too_long_bn = "B" * 65
        prev = self._preview(
            admin_client,
            [['超长批号物料', '', f"LONG-{tag}", '测试', '份', None, too_long_bn, 1, 'L-01', '']],
            warehouse_id=default_warehouse_id,
        )
        assert prev['success'] is False
        assert '64' in prev['message']

        resp = admin_client.post("/api/materials/import-excel/confirm", json={
            "changes": [{
                "sku": f"LONG-{tag}", "name": "超长批号物料", "category": "测试",
                "unit": "份", "location": "L-01", "current_quantity": None,
                "import_quantity": 1, "difference": 1, "operation": "new",
                "is_new": True, "is_batch_new": True, "batch_no": too_long_bn,
            }],
            "confirm_new_skus": True,
            "is_batch_mode": True,
            "warehouse_id": default_warehouse_id,
        })
        assert resp.status_code == 400

    def test_new_sku_zero_qty_with_explicit_batch_no_rejected_blank_allowed(
        self, admin_client, default_warehouse_id
    ):
        """新 SKU 数量为 0：显式填批次号须报错，留空批次号仍兼容通过。"""
        import uuid

        tag = uuid.uuid4().hex[:6].upper()
        # 显式批号 + 数量 0 -> 报错
        bad_bn = f"ZBN-{tag}"
        prev_bad = self._preview(
            admin_client,
            [['零库存带批号', '', f"ZB1-{tag}", '测试', '份', None, bad_bn, 0, 'Z-01', '']],
            warehouse_id=default_warehouse_id,
        )
        assert prev_bad['success'] is False
        assert '数量必须大于 0' in prev_bad['message']

        resp_bad = admin_client.post("/api/materials/import-excel/confirm", json={
            "changes": [{
                "sku": f"ZB1-{tag}", "name": "零库存带批号", "category": "测试",
                "unit": "份", "location": "Z-01", "current_quantity": None,
                "import_quantity": 0, "difference": 0, "operation": "new",
                "is_new": True, "is_batch_new": False, "batch_no": bad_bn,
            }],
            "confirm_new_skus": True,
            "is_batch_mode": True,
            "warehouse_id": default_warehouse_id,
        })
        assert resp_bad.status_code == 400

        # 空批号 + 数量 0（与另一条带批号行同表触发批次模式）-> 仍通过并真正创建零库存物料（无批次/无入库流水）
        from db import get_engine
        from sqlalchemy import text

        sku_ok = f"ZBOK-{tag}"
        prev_ok = self._preview(
            admin_client,
            [
                ['正常带批号', '', f"ZB2-{tag}", '测试', '份', None, f"OK-{tag}", 1, 'Z-02', ''],
                ['零库存空批号', '', sku_ok, '测试', '份', None, '', 0, 'Z-03', ''],
            ],
            warehouse_id=default_warehouse_id,
        )
        assert prev_ok['success'] is True, prev_ok
        conf_ok = admin_client.post("/api/materials/import-excel/confirm", json={
            "changes": prev_ok['preview'],
            "confirm_new_skus": True,
            "is_batch_mode": True,
            "warehouse_id": default_warehouse_id,
        })
        assert conf_ok.status_code == 200
        body_ok = conf_ok.json()
        assert body_ok['success'] is True
        assert body_ok['new_count'] == 2
        assert body_ok['in_count'] == 1

        with get_engine().connect() as conn:
            mat_id = conn.execute(
                text("SELECT id FROM materials WHERE sku = :s"), {"s": sku_ok}
            ).scalar_one()
            b_cnt = conn.execute(
                text("SELECT COUNT(*) FROM batches WHERE material_id = :m"), {"m": mat_id}
            ).scalar_one()
            r_cnt = conn.execute(
                text("SELECT COUNT(*) FROM inventory_records WHERE material_id = :m"), {"m": mat_id}
            ).scalar_one()
        assert b_cnt == 0
        assert r_cnt == 0

    def test_multi_warehouse_preview_does_not_false_reject_other_warehouse_batch_no(
        self, admin_client, default_warehouse_id
    ):
        """两仓隔离：A 仓占用的批次号在 B 仓预览和未选仓预览不得误报冲突，仅在 A 仓预览时拦截。"""
        import uuid
        from db import get_engine
        from sqlalchemy import text

        tag = uuid.uuid4().hex[:8].upper()
        shared_bn = f"WH2-BN-{tag}"
        sku_a = f"WHA-{tag}"
        sku_b = f"WHB-{tag}"

        # 创建第二个仓库 B（必须在 finally 清理，避免污染 session-scoped DB 的单仓推断测试）
        wh_b_resp = admin_client.post("/api/warehouses", json={
            "name": f"测试二仓-{tag}",
            "slug": f"wh2-{tag.lower()}",
        })
        assert wh_b_resp.status_code == 200, wh_b_resp.text
        wh_b_id = wh_b_resp.json()["id"]

        try:
            # 在 A 仓写入 shared_bn
            prev_a = self._preview(
                admin_client,
                [['A仓物料', '', sku_a, '测试', '份', None, shared_bn, 1, 'A-01', '']],
                warehouse_id=default_warehouse_id,
            )
            assert prev_a['success'] is True
            conf_a = admin_client.post("/api/materials/import-excel/confirm", json={
                "changes": prev_a['preview'],
                "confirm_new_skus": True,
                "is_batch_mode": True,
                "warehouse_id": default_warehouse_id,
            })
            assert conf_a.status_code == 200 and conf_a.json()['success'] is True

            # 1) 在 B 仓预览同批次号 -> 合法通过并可确认入库
            prev_b = self._preview(
                admin_client,
                [['B仓物料', '', sku_b, '测试', '份', None, shared_bn, 2, 'B-01', '']],
                warehouse_id=wh_b_id,
            )
            assert prev_b['success'] is True, prev_b
            conf_b = admin_client.post("/api/materials/import-excel/confirm", json={
                "changes": prev_b['preview'],
                "confirm_new_skus": True,
                "is_batch_mode": True,
                "warehouse_id": wh_b_id,
            })
            assert conf_b.status_code == 200 and conf_b.json()['success'] is True

            # 2) 未指定 warehouse_id 预览（两仓均授权，目标仓未决）-> 新 SKU 与同编码跨仓已有 SKU 均不得误报冲突
            prev_none = self._preview(
                admin_client,
                [['未选仓新物料', '', f"WHN-{tag}", '测试', '份', None, shared_bn, 1, 'N-01', '']],
                warehouse_id=None,
            )
            assert prev_none['success'] is True, prev_none

            # 已有 SKU 同时存在于 A 仓和 B 仓：sku_shared 在 A 仓已有另一批号，未选仓预览带 shared_bn 不得误拦截
            sku_shared = f"WHX-{tag}"
            for wid, init_bn in ((default_warehouse_id, f"INIT-A-{tag}"), (wh_b_id, f"INIT-B-{tag}")):
                p_init = self._preview(
                    admin_client,
                    [['跨仓共有物料', '', sku_shared, '测试', '份', None, init_bn, 1, 'X-01', '']],
                    warehouse_id=wid,
                )
                assert p_init['success'] is True
                c_init = admin_client.post("/api/materials/import-excel/confirm", json={
                    "changes": p_init['preview'],
                    "confirm_new_skus": True,
                    "is_batch_mode": True,
                    "warehouse_id": wid,
                })
                assert c_init.status_code == 200 and c_init.json()['success'] is True

            prev_shared_none = self._preview(
                admin_client,
                [['跨仓共有物料', '', sku_shared, '测试', '份', None, shared_bn, 1, 'X-02', '']],
                warehouse_id=None,
            )
            assert prev_shared_none['success'] is True, prev_shared_none

            # 3) 明确指定 A 仓预览另一新 SKU 使用 shared_bn -> 必须拦截
            prev_conflict = self._preview(
                admin_client,
                [['A仓冲突新物料', '', f"WHC-{tag}", '测试', '份', None, shared_bn, 1, 'A-02', '']],
                warehouse_id=default_warehouse_id,
            )
            assert prev_conflict['success'] is False
            assert shared_bn in prev_conflict['message']
        finally:
            with get_engine().begin() as conn:
                conn.execute(text("DELETE FROM inventory_records WHERE warehouse_id = :w"), {"w": wh_b_id})
                conn.execute(text("DELETE FROM batches WHERE warehouse_id = :w"), {"w": wh_b_id})
                conn.execute(text("DELETE FROM materials WHERE warehouse_id = :w"), {"w": wh_b_id})
                conn.execute(text("DELETE FROM user_warehouses WHERE warehouse_id = :w"), {"w": wh_b_id})
                conn.execute(text("DELETE FROM warehouses WHERE id = :w"), {"w": wh_b_id})

    def test_identifier_key_and_unique_integrity_helpers(self):
        """校验 SQLite/MySQL WEIGHT_STRING 标识符归一化与唯一约束 IntegrityError 识别边界。"""
        from sqlalchemy.exc import IntegrityError
        from app import _resolve_import_identifier_keys, _is_unique_integrity_error

        # SQLite BINARY：保持精确区分，无需发 DB 查询
        sqlite_map = _resolve_import_identifier_keys(None, ["LOT-A", "lot-a"], "sqlite")
        assert sqlite_map["LOT-A"] != sqlite_map["lot-a"]

        # MySQL 路径：委托 MySQL WEIGHT_STRING(..., utf8mb4_0900_ai_ci)（模拟 UCA 9.0.0 同权值）
        class _FakeRow:
            def __init__(self, idx, wk):
                self.idx = idx
                self.wk = wk

        class _FakeResult:
            def __init__(self, rows):
                self._rows = rows

            def fetchall(self):
                return self._rows

        class _FakeConn:
            def __init__(self):
                self.last_sql = ""

            def execute(self, stmt, params):
                self.last_sql = str(stmt)
                return _FakeResult([
                    _FakeRow(0, b"\x1c\x2a"),
                    _FakeRow(1, b"\x1c\x2a"),
                    _FakeRow(2, b"\x1c\x2a"),
                ])

        fake_conn = _FakeConn()
        mysql_map = _resolve_import_identifier_keys(
            fake_conn, ["LOT-A", "lot-a", "LOT-\u00adA"], "mysql"
        )
        assert "WEIGHT_STRING" in fake_conn.last_sql
        assert "utf8mb4_0900_ai_ci" in fake_conn.last_sql
        assert mysql_map["LOT-A"] == mysql_map["lot-a"] == mysql_map["LOT-\u00adA"]

        # 唯一性 IntegrityError 识别（放过 FK / NOT NULL）
        sqlite_unique = IntegrityError("stmt", {}, Exception("UNIQUE constraint failed: batches.batch_no, batches.warehouse_id"))
        mysql_unique = IntegrityError("stmt", {}, Exception(1062, "Duplicate entry 'B-1-1' for key 'batches.idx_batches_no_wh'"))
        sqlite_fk = IntegrityError("stmt", {}, Exception("FOREIGN KEY constraint failed"))
        sqlite_notnull = IntegrityError("stmt", {}, Exception("NOT NULL constraint failed: materials.name"))
        assert _is_unique_integrity_error(sqlite_unique) is True
        assert _is_unique_integrity_error(mysql_unique) is True
        assert _is_unique_integrity_error(sqlite_fk) is False
        assert _is_unique_integrity_error(sqlite_notnull) is False

    def test_confirm_rejects_changes_over_max_import_rows_before_weight_query(
        self, admin_client, default_warehouse_id, monkeypatch
    ):
        """直调 confirm 超过 MAX_IMPORT_ROWS 须在发 MySQL 排序键查询前直接返回 400。"""
        import app as app_module

        monkeypatch.setattr(app_module, "MAX_IMPORT_ROWS", 2)
        called = {"weight_query": False}

        def _boom(*args, **kwargs):
            called["weight_query"] = True
            raise AssertionError("should not run weight query before row-limit check")

        monkeypatch.setattr(app_module, "_resolve_import_identifier_keys", _boom)

        changes = [
            {
                "sku": f"OVER-{i}", "name": f"超限物料{i}", "category": "测试",
                "unit": "份", "location": f"O-{i}", "current_quantity": None,
                "import_quantity": 1, "difference": 1, "operation": "new",
                "is_new": True, "is_batch_new": True, "batch_no": f"OB-{i}",
            }
            for i in range(3)
        ]
        resp = admin_client.post("/api/materials/import-excel/confirm", json={
            "changes": changes,
            "confirm_new_skus": True,
            "is_batch_mode": True,
            "warehouse_id": default_warehouse_id,
        })
        assert resp.status_code == 400
        assert "超过限制" in resp.text
        assert called["weight_query"] is False

    def test_simple_mode_new_sku_preserves_variant(self, admin_client, default_warehouse_id):
        """简化模式新建物料时，显式规格（variant）列不得丢失。"""
        import uuid
        from db import get_engine
        from sqlalchemy import text

        tag = uuid.uuid4().hex[:8].upper()
        sku = f"SMPV-{tag}"
        simple_headers = ['物料名称', '规格', '物料编码(SKU)', '分类', '单位', '库存', '存放位置']
        prev = self._preview(
            admin_client,
            [['简化规格物料', '25kg', sku, '面粉', '份', 7, 'S-01']],
            warehouse_id=default_warehouse_id,
            headers=simple_headers,
        )
        assert prev['success'] is True
        assert prev['is_batch_mode'] is False
        assert prev['preview'][0]['variant'] == '25kg'

        conf = admin_client.post("/api/materials/import-excel/confirm", json={
            "changes": prev['preview'],
            "confirm_new_skus": True,
            "is_batch_mode": False,
            "warehouse_id": default_warehouse_id,
        })
        assert conf.status_code == 200 and conf.json()['success'] is True

        with get_engine().connect() as conn:
            variant = conn.execute(text(
                "SELECT b.variant FROM batches b JOIN materials m ON b.material_id = m.id "
                "WHERE m.sku = :s"
            ), {"s": sku}).scalar_one()
        assert variant == '25kg'
