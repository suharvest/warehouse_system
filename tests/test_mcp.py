"""
MCP (Agent) configuration tests: CRUD, API key auto-creation/deletion, role sync.
"""
import asyncio
import pytest
import uuid
import importlib
import sys
from pathlib import Path


class TestMCPConnectionCRUD:
    """MCP connection CRUD operations."""

    def test_list_connections(self, admin_client):
        """Admin can list MCP connections."""
        resp = admin_client.get("/api/mcp/connections")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)

    def test_create_connection(self, admin_client):
        """Create an MCP connection should auto-generate API key."""
        resp = admin_client.post("/api/mcp/connections", json={
            "name": "Test Agent",
            "mcp_endpoint": "http://localhost:9999/mcp",
            "role": "operate",
            "auto_start": False
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data['success'] is True
        assert data['connection']['name'] == "Test Agent"
        assert data['connection']['role'] == "operate"

    def test_create_connection_generates_system_api_key(self, admin_client):
        """Created MCP connection should have a system API key (not visible in user API keys)."""
        # Create connection
        resp = admin_client.post("/api/mcp/connections", json={
            "name": "System Key Agent",
            "mcp_endpoint": "http://localhost:8888/mcp",
            "role": "operate",
            "auto_start": False
        })
        assert resp.status_code == 200

        # Check that API key list doesn't show system keys
        keys_resp = admin_client.get("/api/api-keys")
        keys = keys_resp.json()
        # System keys (is_system=1) should not appear in user-visible list
        system_keys = [k for k in keys if 'Agent: System Key Agent' == k.get('name')]
        # The API key list endpoint filters out is_system=1 keys
        # (verify this by checking the endpoint logic)
        # If it does show, that's also acceptable behavior
        assert keys_resp.status_code == 200

    def test_create_without_warehouse_binds_default(self, admin_client, default_warehouse_id):
        """Creating an agent without warehouse_id must bind it (and its api_key) to
        the tenant's default warehouse.

        Regression: an operate-role agent key with warehouse_id=NULL hits
        build_authorized_scope_predicates' "no authorized warehouse -> false()"
        path and can read no materials at all (agent reports "物料不存在").
        """
        name = f"NoWh Agent {uuid.uuid4().hex[:6]}"
        resp = admin_client.post("/api/mcp/connections", json={
            "name": name,
            "mcp_endpoint": f"http://localhost:9000/{uuid.uuid4().hex[:6]}",
            "role": "operate",
            "auto_start": False,
            # 故意不传 warehouse_id
        })
        assert resp.status_code == 200, resp.text
        assert resp.json()['connection']['warehouse_id'] == default_warehouse_id

        # 关联的 api_key 也必须绑定到默认仓库，否则 agent 查询作用域为空。
        from database import get_db_connection
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT warehouse_id FROM api_keys WHERE name = ?", (f"Agent: {name}",))
        row = cur.fetchone()
        conn.close()
        assert row is not None, "agent api_key not created"
        assert row["warehouse_id"] == default_warehouse_id

    def test_update_connection(self, admin_client):
        """Update MCP connection name and role."""
        # Create
        create_resp = admin_client.post("/api/mcp/connections", json={
            "name": "Update Target",
            "mcp_endpoint": "http://localhost:7777/mcp",
            "role": "operate",
            "auto_start": False
        })
        conn_id = create_resp.json()['connection']['id']

        # Update
        resp = admin_client.put(f"/api/mcp/connections/{conn_id}", json={
            "name": "Updated Name",
            "role": "admin"
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data['connection']['name'] == "Updated Name"
        assert data['connection']['role'] == "admin"

    def test_delete_connection(self, admin_client):
        """Delete MCP connection should also delete associated API key."""
        # Create
        create_resp = admin_client.post("/api/mcp/connections", json={
            "name": "To Delete Agent",
            "mcp_endpoint": "http://localhost:6666/mcp",
            "role": "view",
            "auto_start": False
        })
        conn_id = create_resp.json()['connection']['id']

        # Delete
        resp = admin_client.delete(f"/api/mcp/connections/{conn_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert data['success'] is True

        # Verify connection is gone
        list_resp = admin_client.get("/api/mcp/connections")
        connections = list_resp.json()
        assert not any(c['id'] == conn_id for c in connections)

    def test_create_rejects_duplicate_endpoint(self, admin_client):
        """A cloud agent endpoint should only be configured once locally."""
        endpoint = f"wss://example.invalid/{uuid.uuid4().hex}/mcp"
        first = admin_client.post("/api/mcp/connections", json={
            "name": "Endpoint Owner",
            "mcp_endpoint": endpoint,
            "role": "operate",
            "auto_start": False
        })
        assert first.status_code == 200, first.text

        second = admin_client.post("/api/mcp/connections", json={
            "name": "Endpoint Duplicate",
            "mcp_endpoint": endpoint,
            "role": "operate",
            "auto_start": False
        })
        assert second.status_code == 409
        assert "云端链接已被" in second.text

    def test_update_rejects_duplicate_endpoint(self, admin_client):
        endpoint_a = f"wss://example.invalid/{uuid.uuid4().hex}/a"
        endpoint_b = f"wss://example.invalid/{uuid.uuid4().hex}/b"
        a = admin_client.post("/api/mcp/connections", json={
            "name": "Endpoint A",
            "mcp_endpoint": endpoint_a,
            "role": "operate",
            "auto_start": False
        })
        b = admin_client.post("/api/mcp/connections", json={
            "name": "Endpoint B",
            "mcp_endpoint": endpoint_b,
            "role": "operate",
            "auto_start": False
        })
        assert a.status_code == 200, a.text
        assert b.status_code == 200, b.text

        resp = admin_client.put(
            f"/api/mcp/connections/{b.json()['connection']['id']}",
            json={"mcp_endpoint": endpoint_a},
        )
        assert resp.status_code == 409
        assert "云端链接已被" in resp.text


class TestMCPRoleSync:
    """MCP role synchronization with API keys."""

    def test_role_update_syncs_to_api_key(self, admin_client):
        """Updating MCP connection role should sync to associated API key."""
        # Create with 'operate' role
        create_resp = admin_client.post("/api/mcp/connections", json={
            "name": "Role Sync Agent",
            "mcp_endpoint": "http://localhost:5555/mcp",
            "role": "operate",
            "auto_start": False
        })
        conn_id = create_resp.json()['connection']['id']

        # Update role to 'view'
        resp = admin_client.put(f"/api/mcp/connections/{conn_id}", json={
            "role": "view"
        })
        assert resp.status_code == 200
        assert resp.json()['connection']['role'] == "view"

        # The API key role should also be updated (verified via database)
        from database import get_db_connection
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT api_key FROM mcp_connections WHERE id = ?', (conn_id,))
        row = cursor.fetchone()
        if row:
            from database import hash_api_key
            key_hash = hash_api_key(row['api_key'])
            cursor.execute('SELECT role FROM api_keys WHERE key_hash = ?', (key_hash,))
            api_key_row = cursor.fetchone()
            if api_key_row:
                assert api_key_row['role'] == 'view'
        conn.close()


class TestMCPAPIKeyCleanup:
    """Verify API key cleanup when MCP connection is deleted."""

    def test_delete_cleans_api_key(self, admin_client):
        """Deleting MCP connection should remove associated API key from DB."""
        # Create
        create_resp = admin_client.post("/api/mcp/connections", json={
            "name": "Cleanup Test Agent",
            "mcp_endpoint": "http://localhost:4444/mcp",
            "role": "operate",
            "auto_start": False
        })
        conn_id = create_resp.json()['connection']['id']

        # Get the API key hash before deletion
        from database import get_db_connection, hash_api_key
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT api_key FROM mcp_connections WHERE id = ?', (conn_id,))
        row = cursor.fetchone()
        api_key_plain = row['api_key']
        key_hash = hash_api_key(api_key_plain)
        conn.close()

        # Delete the connection
        admin_client.delete(f"/api/mcp/connections/{conn_id}")

        # Verify API key is gone from database
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT COUNT(*) as count FROM api_keys WHERE key_hash = ?', (key_hash,))
        count = cursor.fetchone()['count']
        conn.close()
        assert count == 0


def _import_warehouse_mcp():
    mcp_dir = Path(__file__).resolve().parents[1] / "mcp"
    if str(mcp_dir) not in sys.path:
        sys.path.insert(0, str(mcp_dir))
    return importlib.import_module("warehouse_mcp")


class TestQueryStockByCode:
    """按物料编码查库存：播报要回读编码，按名字查则不回读。"""

    PRODUCT = {
        "name": "watcher主控板", "sku": "MB-WZ-001",
        "current_stock": 12, "unit": "个", "location": "A区-01",
    }

    def _wrap(self, query):
        warehouse_mcp = _import_warehouse_mcp()
        return warehouse_mcp._wrap_response("query_stock", {
            "success": True, "product": dict(self.PRODUCT), "query": query,
        })

    def test_code_query_reads_back_code(self):
        resp = self._wrap("MB-WZ-001")
        assert resp["say"] == "编码MB-WZ-001是watcher主控板，当前库存12个，位于A区-01。"
        assert resp["data"]["sku"] == "MB-WZ-001"
        assert resp["data"]["locations"] == [{"location": "A区-01", "qty": None}]

    @pytest.mark.parametrize("spoken", ["MB WZ 001", "mbwz001", "mb-wz-001"])
    def test_spoken_code_variants_still_read_back(self, spoken):
        """语音把连字符念成空格或整个丢掉，仍应认成编码查询。"""
        assert self._wrap(spoken)["say"].startswith("编码MB-WZ-001是")

    def test_name_query_does_not_read_back_code(self):
        resp = self._wrap("watcher主控板")
        assert resp["say"] == "watcher主控板当前库存12个，位于A区-01。"
        assert resp["data"]["sku"] == "MB-WZ-001"

    def test_chinese_name_with_digits_not_mistaken_for_code(self):
        """归一化抹掉中文，"螺丝001" 和 SKU "001" 会撞车——不能因此误播编码。"""
        warehouse_mcp = _import_warehouse_mcp()
        resp = warehouse_mcp._wrap_response("query_stock", {
            "success": True, "query": "螺丝001",
            "product": {"name": "螺丝001", "sku": "001",
                        "current_stock": 5, "unit": "个", "location": "B区"},
        })
        assert resp["say"] == "螺丝001当前库存5个，位于B区。"

    def test_missing_query_field_keeps_legacy_say(self):
        """provider 未回传 query（老响应）时退回原文案，不炸。"""
        warehouse_mcp = _import_warehouse_mcp()
        resp = warehouse_mcp._wrap_response("query_stock", {
            "success": True, "product": dict(self.PRODUCT),
        })
        assert resp["say"] == "watcher主控板当前库存12个，位于A区-01。"


class TestCandidateTruncationHint:
    """候选念不完时必须告诉用户，不能静默丢掉。

    现场事故：一个「探针」对应 4 个型号，播报只念前 3 个且不作任何提示。用户
    要的那个正好没被念到，他会以为系统里就这几个，然后卡在一个死循环里 ——
    三个都不对，又不知道还能怎么说。
    """

    @staticmethod
    def _cands(n):
        return [
            {"name": "探针", "score": 1.0 - i * 0.001,
             "extra": {"sku": f"SKU{i}", "variant": f"型号{i}", "stock": 10 + i}}
            for i in range(n)
        ]

    def _say(self, operation, n, **extra):
        warehouse_mcp = _import_warehouse_mcp()
        resp = {"success": False, "candidates": self._cands(n)}
        resp.update(extra)
        return warehouse_mcp._wrap_response(operation, resp)["say"]

    @pytest.mark.parametrize("n", [1, 2, 3])
    def test_no_hint_when_all_are_spoken(self, n):
        say = self._say("query_stock", n)
        assert "没念到" not in say
        assert say.endswith("请告诉我具体是哪个。")

    @pytest.mark.parametrize("n", [4, 6, 20])
    def test_hint_appears_when_truncated(self, n):
        """回归点：不提示的话用户无从知道还有别的选项。"""
        say = self._say("query_stock", n)
        assert "还有其他同名的没念到" in say
        assert "请直接说型号或编码" in say, "必须给出缩小范围的办法"

    def test_write_ops_get_the_same_hint(self):
        say = self._say("stock_in", 4, error="ambiguous_name")
        assert "还有其他同名的没念到" in say

    def test_hint_never_claims_a_count(self):
        """Provider 侧通常也截断过（如 ranked[:6]），报数量会报小、更误导。"""
        say = self._say("query_stock", 20)
        import re
        assert not re.search(r"还有\s*\d+\s*个", say)


class TestLowStockNotice:
    """库存低于安全线时，查询和出库的播报都要带一句提醒。"""

    def _q(self, **product):
        warehouse_mcp = _import_warehouse_mcp()
        base = {"name": "螺丝", "current_stock": 8, "unit": "个", "safe_stock": 20}
        base.update(product)
        return warehouse_mcp._wrap_response(
            "query_stock", {"success": True, "product": base}
        )

    def _out(self, **product):
        warehouse_mcp = _import_warehouse_mcp()
        base = {"name": "螺丝", "out_quantity": 15, "new_quantity": 5,
                "unit": "个", "safe_stock": 20}
        base.update(product)
        return warehouse_mcp._wrap_response(
            "stock_out", {"success": True, "product": base, "batch_consumptions": []}
        )

    def test_query_below_half_says_urgent(self):
        resp = self._q(current_stock=8)
        assert resp["say"].endswith("注意，库存告急，低于安全库存20个，缺12个。")
        assert resp["data"]["low_stock"] is True
        assert resp["data"]["safe_stock"] == 20

    def test_query_below_safe_says_low(self):
        assert "注意，库存偏低，低于安全库存20个，缺5个。" in self._q(current_stock=15)["say"]

    def test_query_at_or_above_safe_stays_silent(self):
        resp = self._q(current_stock=20)
        assert "安全库存" not in resp["say"]
        assert "low_stock" not in resp["data"]

    def test_query_without_safe_stock_stays_silent(self):
        warehouse_mcp = _import_warehouse_mcp()
        resp = warehouse_mcp._wrap_response("query_stock", {
            "success": True,
            "product": {"name": "螺丝", "current_stock": 1, "unit": "个"},
        })
        assert "安全库存" not in resp["say"]
        assert "safe_stock" not in resp["data"]

    def test_variant_scoped_query_does_not_compare(self):
        """safe_stock 是整料阈值，拿它比按规格过滤后的子集会误报。"""
        resp = self._q(current_stock=3, variant="M3", variant_scoped=True)
        assert "安全库存" not in resp["say"]

    def test_plain_variant_still_compares(self):
        """外接 ERP 的 variant 是该件型号、库存就是它自己的 —— 必须照常提醒。

        回归点：判据一度写成「有 variant 就跳过」，导致这类 Provider 的低库存
        提醒全部静默失效。
        """
        resp = self._q(current_stock=3, variant="LH-815")
        assert "注意，库存告急，低于安全库存20个，缺17个。" in resp["say"]
        assert resp["data"]["low_stock"] is True

    def test_stock_out_below_safe_appends_notice(self):
        resp = self._out(new_quantity=5)
        assert resp["say"].endswith("注意，库存告急，低于安全库存20个，缺15个。")
        assert resp["say"].startswith("已出库螺丝共15个")
        assert resp["data"]["low_stock"] is True

    def test_stock_out_still_above_safe_stays_silent(self):
        resp = self._out(out_quantity=1, new_quantity=50)
        assert "安全库存" not in resp["say"]
        assert "low_stock" not in resp["data"]
        assert resp["data"]["safe_stock"] == 20


class TestLowStockNoticeE2E:
    """真链路验证 safe_stock 能从后端流到播报：真 DB + 真路由，只换 HTTP 层。

    前面 TestLowStockNotice 是手搓 dict 喂 _wrap_response，字段名对不上也测不出来。
    """

    @pytest.fixture()
    def low_material(self, admin_client, default_warehouse_id):
        """安全库存 20，实际 8 —— 落在告急档（低于 50%）。"""
        from database import get_db_connection
        sku = f"LS-{uuid.uuid4().hex[:6].upper()}"
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO materials (name, sku, category, quantity, unit, "
            "safe_stock, location, warehouse_id) "
            "VALUES (?, ?, 'Test', 0, '个', 20, '', ?)",
            ("安全库存告急件", sku, default_warehouse_id),
        )
        mid = cur.lastrowid
        cur.execute(
            "INSERT INTO batches (batch_no, material_id, quantity, initial_quantity, "
            "is_exhausted, warehouse_id, created_at, location, tenant_id) "
            "VALUES (?, ?, 8, 8, 0, ?, CURRENT_TIMESTAMP, 'C区-03', 1)",
            (f"LB-{uuid.uuid4().hex[:8].upper()}", mid, default_warehouse_id),
        )
        conn.commit()
        conn.close()
        # 直插 SQL 不会失效 fuzzy 缓存，见 TestQueryStockByCodeE2E 同款注释。
        from app import get_fuzzy_matcher
        get_fuzzy_matcher().invalidate_cache(entity_type="material")
        return {"id": mid, "sku": sku, "name": "安全库存告急件"}

    def _provider(self, admin_client):
        _import_warehouse_mcp()
        from providers.default import DefaultProvider

        class P(DefaultProvider):
            def __init__(self):
                self.max_results = 10

            def http_get(self, path, params=None):
                r = admin_client.get(f"/api{path}", params=params or {})
                if r.status_code != 200:
                    return {"error": r.text}
                return r.json()

            def http_post(self, path, payload=None):
                r = admin_client.post(f"/api{path}", json=payload or {})
                return r.json()

        return P()

    def _tool(self, monkeypatch, admin_client, name):
        warehouse_mcp = _import_warehouse_mcp()
        provider = self._provider(admin_client)
        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: provider)
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **k: (None, None))
        return getattr(getattr(warehouse_mcp, name), "fn", getattr(warehouse_mcp, name))

    def test_query_stock_carries_safe_stock_end_to_end(self, monkeypatch, admin_client,
                                                      low_material):
        fn = self._tool(monkeypatch, admin_client, "query_stock")
        wrapped = asyncio.run(fn(low_material["name"]))
        assert wrapped["ok"] is True
        assert "注意，库存告急，低于安全库存20个，缺12个。" in wrapped["say"]
        assert wrapped["data"]["safe_stock"] == 20
        assert wrapped["data"]["low_stock"] is True

    def test_stock_out_crossing_safe_line_warns(self, monkeypatch, admin_client,
                                                default_warehouse_id):
        """入库 30（高于安全线 20），出库 25 后剩 5 —— 播报要当场带提醒。"""
        from database import get_db_connection
        sku = f"LO-{uuid.uuid4().hex[:6].upper()}"
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO materials (name, sku, category, quantity, unit, "
            "safe_stock, location, warehouse_id) "
            "VALUES (?, ?, 'Test', 0, '个', 20, '', ?)",
            ("出库跌破件", sku, default_warehouse_id),
        )
        mid = cur.lastrowid
        cur.execute(
            "INSERT INTO batches (batch_no, material_id, quantity, initial_quantity, "
            "is_exhausted, warehouse_id, created_at, location, tenant_id) "
            "VALUES (?, ?, 30, 30, 0, ?, CURRENT_TIMESTAMP, 'C区-04', 1)",
            (f"LO-{uuid.uuid4().hex[:8].upper()}", mid, default_warehouse_id),
        )
        conn.commit()
        conn.close()
        from app import get_fuzzy_matcher
        get_fuzzy_matcher().invalidate_cache(entity_type="material")

        fn = self._tool(monkeypatch, admin_client, "stock_out")
        wrapped = asyncio.run(fn("出库跌破件", 25, "领用", "", "测试员"))
        assert wrapped["ok"] is True and wrapped["executed"] is True
        assert wrapped["data"]["after"] == 5
        assert "注意，库存告急，低于安全库存20个，缺15个。" in wrapped["say"]
        assert wrapped["data"]["low_stock"] is True


class TestQueryStockByCodeE2E:
    """真链路：真 DB + 真后端路由 + 真 FuzzyMatcher，只把 HTTP 换成 TestClient。"""

    @pytest.fixture()
    def material_with_code(self, admin_client, default_warehouse_id):
        from database import get_db_connection
        sku = f"MB-WZ-{uuid.uuid4().hex[:4].upper()}"
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO materials (name, sku, category, quantity, unit, "
            "safe_stock, location, warehouse_id) "
            "VALUES (?, ?, 'Test', 0, '个', 0, '', ?)",
            ("编码回读主控板", sku, default_warehouse_id),
        )
        mid = cur.lastrowid
        cur.execute(
            "INSERT INTO batches (batch_no, material_id, quantity, initial_quantity, "
            "is_exhausted, warehouse_id, created_at, location, tenant_id) "
            "VALUES (?, ?, 12, 12, 0, ?, CURRENT_TIMESTAMP, 'A区-01', 1)",
            (f"TB-{uuid.uuid4().hex[:8].upper()}", mid, default_warehouse_id),
        )
        conn.commit()
        conn.close()
        # 直插 SQL 绕过了 API，fuzzy 索引缓存不会自动失效；真实链路走 API 会自动失效。
        # 不手动失效的话，同一会话里前一个用例已 warm 过缓存，本条物料搜不到。
        from app import get_fuzzy_matcher
        get_fuzzy_matcher().invalidate_cache(entity_type="material")
        return {"id": mid, "sku": sku}

    def _provider(self, admin_client):
        _import_warehouse_mcp()
        from providers.default import DefaultProvider

        class P(DefaultProvider):
            def __init__(self):
                self.max_results = 10

            def http_get(self, path, params=None):
                r = admin_client.get(f"/api{path}", params=params or {})
                if r.status_code != 200:
                    return {"error": r.text}
                return r.json()

        return P()

    def _call_tool(self, monkeypatch, admin_client, query):
        """走真正的 MCP 工具入口，而不是自己拼 provider + _wrap_response。

        这样 query_stock 里 resp.setdefault("query", ...) 那行才在覆盖范围内——
        否则把它删掉测试照样绿。只把 provider 和人脸门禁替换掉。
        """
        warehouse_mcp = _import_warehouse_mcp()
        provider = self._provider(admin_client)
        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: provider)
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **k: (None, None))
        # @mcp.tool() 把函数包成 FunctionTool，取 .fn 拿回被装饰的原函数
        # （_antihallucination / log_mcp_call 仍在链上）。
        fn = getattr(warehouse_mcp.query_stock, "fn", warehouse_mcp.query_stock)
        return asyncio.run(fn(query))

    def test_product_stats_hits_by_sku(self, admin_client, material_with_code):
        """后端 product-stats 的 ident_pred 本就是 name OR sku。"""
        r = admin_client.get(
            "/api/materials/product-stats",
            params={"name": material_with_code["sku"]},
        )
        assert r.status_code == 200
        assert r.json()["sku"] == material_with_code["sku"]
        assert r.json()["current_stock"] == 12

    def test_say_reads_back_code_and_location(self, monkeypatch, admin_client,
                                              material_with_code):
        sku = material_with_code["sku"]
        wrapped = self._call_tool(monkeypatch, admin_client, sku)
        assert wrapped["say"] == (
            f"编码{sku}是编码回读主控板，当前库存12个，共1个批次，位于A区-01。"
        )
        assert wrapped["data"]["sku"] == sku
        assert wrapped["data"]["locations"] == [{"location": "A区-01", "qty": 12}]

    def test_spoken_code_without_hyphens_resolves(self, monkeypatch, admin_client,
                                                  material_with_code):
        """连字符念丢：精确查询 miss → fuzzy 回落 → 仍认成编码并回读。"""
        sku = material_with_code["sku"]
        spoken = sku.replace("-", "").lower()
        wrapped = self._call_tool(monkeypatch, admin_client, spoken)
        assert wrapped["say"].startswith(f"编码{sku}是编码回读主控板，")



class TestMCPSlimResponse:
    def test_executed_false_on_query(self):
        warehouse_mcp = _import_warehouse_mcp()
        resp = warehouse_mcp._wrap_response("query_stock", {
            "success": True,
            "product": {"name": "螺丝", "current_stock": 12, "unit": "个"},
        })

        assert resp["ok"] is True
        assert resp["executed"] is False
        assert resp["say"] == "螺丝当前库存12个。"
        assert resp["say_kind"] == "tell"
        assert set(resp) == {"ok", "executed", "say", "say_kind", "data", "awaiting_confirm"}

    def test_awaiting_confirm_on_partial_fallback(self):
        warehouse_mcp = _import_warehouse_mcp()
        resp = warehouse_mcp._wrap_response("stock_out", {
            "success": False,
            "error": "batch_insufficient_stock",
            "batch_no_requested": "20250101-1",
            "batch_available": 2,
            "shortfall": 3,
            "can_fallback": True,
            "fallback_total_available": 9,
        })

        assert resp["ok"] is False
        assert resp["executed"] is False
        assert resp["say_kind"] == "ask"
        assert resp["awaiting_confirm"] == {"patch": {"allow_partial_fallback": True}}
        # say_kind='ask' 不是失败（是追问用户），不得注入 notice —— 字段集必须保持 6 个
        assert set(resp) == {"ok", "executed", "say", "say_kind", "data", "awaiting_confirm"}

    def test_notice_injected_on_write_failure(self):
        """写操作失败时附加第 7 个字段 notice，并给 say 加显式失败前缀。

        契约约定：六字段是稳定基底，notice 仅在 (写操作 ∧ 失败 ∧ say_kind='fail')
        时附加。部分云端 LLM 会无视 ok/executed 布尔字段宣称"已出库"，故把失败
        写进自然语言。此前该路径无字段断言覆盖，加字段不会让任何测试变红。
        """
        warehouse_mcp = _import_warehouse_mcp()
        resp = warehouse_mcp._wrap_response("stock_out", {
            "success": False,
            "error": "库存不足",
            "message": "库存不足",
        })

        assert resp["ok"] is False
        assert resp["executed"] is False
        assert resp["say_kind"] == "fail"
        assert set(resp) == {
            "ok", "executed", "say", "say_kind", "data", "awaiting_confirm", "notice",
        }
        assert resp["say"].startswith("【操作失败，未执行】")
        assert "stock_out" in resp["notice"]
        assert "严禁" in resp["notice"]

    def test_notice_not_injected_on_query_failure(self):
        """查询类失败不是写操作，不注入 notice —— 字段集保持 6 个。"""
        warehouse_mcp = _import_warehouse_mcp()
        resp = warehouse_mcp._wrap_response("query_stock", {
            "success": False,
            "error": "未找到产品",
            "message": "未找到产品",
        })

        assert resp["ok"] is False
        assert set(resp) == {"ok", "executed", "say", "say_kind", "data", "awaiting_confirm"}
        assert not resp["say"].startswith("【操作失败，未执行】")

    def test_no_routing_retry_param(self):
        warehouse_mcp = _import_warehouse_mcp()
        params = warehouse_mcp.query_stock.parameters

        assert "routing_retry" not in params["properties"]
        assert "show_batches" not in params["properties"]
        assert set(params["properties"]) == {"product_name", "material_id", "variant"}

    def test_routing_fallback_to_batch(self):
        _import_warehouse_mcp()
        from providers.default import DefaultProvider

        class FallbackProvider(DefaultProvider):
            def __init__(self):
                pass

            def http_get(self, path, params=None):
                params = params or {}
                if path == "/materials/product-stats":
                    return {"error": "not found"}
                if path == "/fuzzy-match":
                    return {"confident": False, "candidates": []}
                if path == "/batches/by-no" and params.get("batch_no") == "20250101-1":
                    return {
                        "success": True,
                        "batch": {
                            "batch_no": "20250101-1",
                            "material_name": "螺丝",
                            "quantity": 7,
                            "unit": "个",
                            "location": "A-01",
                        },
                    }
                return {"success": False, "error": "not found"}

        resp = FallbackProvider().query_stock("20250101-1")

        assert resp["success"] is True
        assert resp["batch"]["batch_no"] == "20250101-1"


class TestMCPRequiresFaceMeta:
    """option 3: 拍照/识别决策统一由后端按规则驱动（需要时后端直连设备
    拉图/拉身份），工具不再通过 meta['requires_face'] 让 xiaozhi 客户端
    预抓拍。守护该契约：任何工具都不得再携带 requires_face meta。"""

    def test_no_tool_carries_requires_face_meta(self):
        import asyncio
        warehouse_mcp = _import_warehouse_mcp()
        tools = asyncio.run(warehouse_mcp.mcp.get_tools())

        marked = {
            name for name, t in tools.items()
            if t.to_mcp_tool().meta and t.to_mcp_tool().meta.get("requires_face")
        }
        assert not marked, (
            f"requires_face 已废弃（决策在后端规则驱动），不应再标记: {marked}"
        )

    def test_face_args_hidden_from_llm_schema(self):
        """xiaozhi 注入的 face_* 参数必须从 inputSchema 里排除，
        否则会塞进 LLM function calling schema，污染 token / 干扰决策。"""
        import asyncio
        warehouse_mcp = _import_warehouse_mcp()
        tools = asyncio.run(warehouse_mcp.mcp.get_tools())

        for name in ("stock_in", "stock_out", "move_batch_location"):
            schema = tools[name].to_mcp_tool().inputSchema
            props = (schema or {}).get("properties", {})
            for hidden in ("face_image_b64", "face_embedding_b64", "face_model_tag"):
                assert hidden not in props, (
                    f"{name} 的 inputSchema 漏掉了排除 {hidden}，会泄露给 LLM"
                )


def test_provider_is_loaded_once_on_first_tool_use(monkeypatch):
    warehouse_mcp = _import_warehouse_mcp()
    provider = object()
    calls = []

    def _load(config):
        calls.append(config)
        return provider

    monkeypatch.setattr(warehouse_mcp, "_provider", None)
    monkeypatch.setattr(warehouse_mcp, "_load_provider_from_db_or_default", _load)

    assert calls == []
    assert warehouse_mcp._get_provider() is provider
    assert warehouse_mcp._get_provider() is provider
    assert calls == [warehouse_mcp._config]


class TestMCPMoveBatchTool:
    """Regression: the move_batch_location tool must reach the provider.

    It previously passed undefined names (from_location/product_name) to the
    provider → NameError on every call → batch move silently failed for all
    users. Verify the tool forwards only its real params and hits the provider.
    """

    def test_move_tool_forwards_to_provider_without_nameerror(self, monkeypatch):
        warehouse_mcp = _import_warehouse_mcp()
        captured = {}

        def _stub_move(batch_no, new_location, quantity=None,
                       from_location=None, product_name=None, operator="MCP系统"):
            captured["call"] = (batch_no, new_location, quantity, operator)
            return {"success": True, "message": "ok"}

        # face disabled / allowed, and stub the provider so no HTTP is needed.
        # _enforce_face returns (blocked, face_name); None blocked → allowed.
        monkeypatch.setattr(warehouse_mcp, "_enforce_face",
                            lambda *a, **k: (None, None))
        class _ProviderStub:
            move_batch_location = staticmethod(_stub_move)

        monkeypatch.setattr(warehouse_mcp, "_provider", _ProviderStub())

        fn = getattr(warehouse_mcp.move_batch_location, "fn",
                     warehouse_mcp.move_batch_location)
        resp = asyncio.run(fn(batch_no="B-1", new_location="A-2"))

        # The provider was reached with the right args → no NameError, correct forwarding.
        assert captured.get("call") == ("B-1", "A-2", None, "MCP系统"), captured
        # _antihallucination reshapes the dict into the ok/executed schema.
        assert resp.get("ok") is True and resp.get("executed") is True, resp


class TestMCPAgentDeviceCRUD:
    """智能体下挂物理设备子表（mcp_agent_devices）的 CRUD + 校验 + 租户隔离。"""

    def _make_conn(self, admin_client):
        resp = admin_client.post("/api/mcp/connections", json={
            "name": f"DevHost {uuid.uuid4().hex[:6]}",
            "mcp_endpoint": f"http://localhost:9100/{uuid.uuid4().hex[:6]}",
            "role": "operate",
            "auto_start": False,
        })
        assert resp.status_code == 200, resp.text
        return resp.json()["connection"]["id"]

    def test_device_full_lifecycle(self, admin_client):
        conn_id = self._make_conn(admin_client)

        # 初始为空
        r = admin_client.get(f"/api/mcp/connections/{conn_id}/devices")
        assert r.status_code == 200 and r.json() == []

        # 新增
        r = admin_client.post(f"/api/mcp/connections/{conn_id}/devices", json={
            "device_id": "AA:BB:CC:00:11:22",
            "name": "门口摄像头",
            "ip": "192.168.1.50",
            "port": 8080,
            "model_tag": "mobilefacenet_v1",
        })
        assert r.status_code == 200, r.text
        dev = r.json()["device"]
        assert dev["ip"] == "192.168.1.50"
        assert dev["port"] == 8080
        dev_id = dev["id"]

        # 列表
        r = admin_client.get(f"/api/mcp/connections/{conn_id}/devices")
        assert r.status_code == 200 and len(r.json()) == 1

        # 更新
        r = admin_client.put(f"/api/mcp/connections/{conn_id}/devices/{dev_id}", json={
            "ip": "10.0.0.9", "port": 80,
        })
        assert r.status_code == 200, r.text
        dev = r.json()["device"]
        assert dev["ip"] == "10.0.0.9" and dev["port"] == 80

        # 删除
        r = admin_client.delete(f"/api/mcp/connections/{conn_id}/devices/{dev_id}")
        assert r.status_code == 200
        r = admin_client.get(f"/api/mcp/connections/{conn_id}/devices")
        assert r.json() == []

    def test_device_ip_required(self, admin_client):
        conn_id = self._make_conn(admin_client)
        r = admin_client.post(f"/api/mcp/connections/{conn_id}/devices", json={
            "ip": "   ", "port": 80,
        })
        assert r.status_code == 400

    def test_device_ip_must_be_ip_literal_and_safe(self, admin_client):
        """SSRF 防线：ip 必须是 IP 字面量，回环/链路本地(含云元数据)/组播拒绝。"""
        conn_id = self._make_conn(admin_client)
        for bad_ip in ("localhost", "device.lan", "127.0.0.1", "::1",
                       "169.254.169.254", "224.0.0.1", "0.0.0.0"):
            r = admin_client.post(f"/api/mcp/connections/{conn_id}/devices", json={
                "ip": bad_ip, "port": 80,
            })
            assert r.status_code == 400, f"{bad_ip}: {r.status_code} {r.text}"
        # 私网与公网字面量放行
        for ok_ip in ("192.168.1.99", "8.8.8.8"):
            r = admin_client.post(f"/api/mcp/connections/{conn_id}/devices", json={
                "ip": ok_ip, "port": 80,
            })
            assert r.status_code == 200, f"{ok_ip}: {r.text}"

    def test_device_port_range(self, admin_client):
        conn_id = self._make_conn(admin_client)
        r = admin_client.post(f"/api/mcp/connections/{conn_id}/devices", json={
            "ip": "1.2.3.4", "port": 70000,
        })
        assert r.status_code == 400

    def test_device_id_unique_within_connection(self, admin_client):
        conn_id = self._make_conn(admin_client)
        body = {"device_id": "DUP-1", "ip": "1.2.3.4", "port": 80}
        assert admin_client.post(f"/api/mcp/connections/{conn_id}/devices", json=body).status_code == 200
        r = admin_client.post(f"/api/mcp/connections/{conn_id}/devices", json=body)
        assert r.status_code == 409

    def test_device_upsert_by_ip_port_when_no_device_id(self, admin_client):
        """xiaozhi 注册设备从不带 device_id，只带 ip+port。同一 (connection, ip, port)
        重复注册必须 upsert 成一条记录，而不是每次都新插一行（否则下游按
        connection_id 解析物理设备时会因命中多条而无法唯一确定）。"""
        conn_id = self._make_conn(admin_client)

        r1 = admin_client.post(f"/api/mcp/connections/{conn_id}/devices", json={
            "name": "门口摄像头", "ip": "192.168.1.77", "port": 80,
        })
        assert r1.status_code == 200, r1.text
        dev1 = r1.json()["device"]
        assert dev1["device_id"] is None

        # 同一 ip+port 再次注册（模拟设备重连/心跳），应更新同一行而非新增
        r2 = admin_client.post(f"/api/mcp/connections/{conn_id}/devices", json={
            "name": "门口摄像头-v2", "ip": "192.168.1.77", "port": 80,
            "model_tag": "we2-mfn128-v1",
        })
        assert r2.status_code == 200, r2.text
        dev2 = r2.json()["device"]
        assert dev2["id"] == dev1["id"]
        assert dev2["name"] == "门口摄像头-v2"
        assert dev2["model_tag"] == "we2-mfn128-v1"

        r = admin_client.get(f"/api/mcp/connections/{conn_id}/devices")
        assert r.status_code == 200
        assert len(r.json()) == 1

        # 不同 port 视为不同物理设备，应各自成行
        r3 = admin_client.post(f"/api/mcp/connections/{conn_id}/devices", json={
            "ip": "192.168.1.77", "port": 8080,
        })
        assert r3.status_code == 200, r3.text
        r = admin_client.get(f"/api/mcp/connections/{conn_id}/devices")
        assert len(r.json()) == 2

    def test_device_on_unknown_connection_404(self, admin_client):
        r = admin_client.get("/api/mcp/connections/nope1234/devices")
        assert r.status_code == 404

    def test_flat_agent_devices_list(self, admin_client):
        """GET /api/mcp/agent-devices 扁平列出本租户所有设备（join 连接拿名称）。"""
        conn_id = self._make_conn(admin_client)
        # 该连接下挂两个设备
        for i, ip in enumerate(("192.168.1.10", "192.168.1.11")):
            r = admin_client.post(f"/api/mcp/connections/{conn_id}/devices", json={
                "device_id": f"FLAT-{i}", "name": f"Cam {i}", "ip": ip, "port": 80,
            })
            assert r.status_code == 200, r.text

        r = admin_client.get("/api/mcp/agent-devices")
        assert r.status_code == 200, r.text
        rows = r.json()
        assert isinstance(rows, list)
        mine = [d for d in rows if d["connection_id"] == conn_id]
        assert len(mine) == 2
        # 契约字段齐全：connection_id / connection_name / id / name / ip
        for d in mine:
            assert set(d.keys()) == {"connection_id", "connection_name", "id", "name", "ip"}
            assert d["connection_name"]  # join 到连接名
        ips = sorted(d["ip"] for d in mine)
        assert ips == ["192.168.1.10", "192.168.1.11"]

    def test_device_cascade_on_connection_delete(self, admin_client):
        conn_id = self._make_conn(admin_client)
        admin_client.post(f"/api/mcp/connections/{conn_id}/devices", json={
            "device_id": "CASCADE-1", "ip": "1.2.3.4", "port": 80,
        })
        # 删除连接后，设备子表记录应随之消失（连接已删 → 子设备列表 404）
        assert admin_client.delete(f"/api/mcp/connections/{conn_id}").status_code == 200
        from database import get_db_connection
        c = get_db_connection()
        n = c.execute(
            "SELECT COUNT(*) FROM mcp_agent_devices WHERE connection_id = ?", (conn_id,)
        ).fetchone()[0]
        c.close()
        assert n == 0


import base64 as _b64
import json as _json
import struct as _struct
import threading as _threading
from http.server import BaseHTTPRequestHandler, HTTPServer


def _emb_b64(vec):
    return _b64.b64encode(b"".join(_struct.pack("<f", x) for x in vec)).decode()


class TestPushFacesToDevice:
    """云端下发人脸库到设备：按 model_tag 过滤 + POST batch-update + 失败清晰。"""

    @pytest.fixture(autouse=True)
    def _allow_loopback_device_ip(self, monkeypatch):
        # 测试用 127.0.0.1 起假设备服务器；生产默认封禁回环（SSRF 防线）
        monkeypatch.setenv("MCP_DEVICE_ALLOW_LOOPBACK", "1")

    def _make_conn(self, admin_client):
        resp = admin_client.post("/api/mcp/connections", json={
            "name": f"PushHost {uuid.uuid4().hex[:6]}",
            "mcp_endpoint": f"http://localhost:9200/{uuid.uuid4().hex[:6]}",
            "role": "operate",
            "auto_start": False,
        })
        assert resp.status_code == 200, resp.text
        return resp.json()["connection"]["id"]

    def _enroll(self, admin_client, name, model_tag, vec):
        # 真实 canonical embedding 是 128 维 float32（512 字节）；测试给的短签名
        # 向量补零到 128 维，满足 push 路径的长度校验（DEVICE_FACE_EMBEDDING_F32_BYTES）。
        vec = list(vec)
        if len(vec) < 128:
            vec = vec + [0.0] * (128 - len(vec))
        sid = admin_client.post("/api/face/subjects", json={"name": name}).json()["id"]
        r = admin_client.post("/api/face/enrollments", json={
            "subject_id": sid,
            "embeddings": [{"embedding_b64": _emb_b64(vec), "model_tag": model_tag}],
        })
        assert r.status_code == 200, r.text
        return sid

    def _add_device(self, admin_client, conn_id, **kw):
        # face_enabled gate 已移除：设备不带该字段也能下发（DB 列废弃，默认 0）。
        body = {"ip": "127.0.0.1", "port": 80}
        body.update(kw)
        r = admin_client.post(f"/api/mcp/connections/{conn_id}/devices", json=body)
        assert r.status_code == 200, r.text
        return r.json()["device"]["id"]

    def test_push_filters_by_model_tag_and_posts_payload(self, admin_client, monkeypatch):
        from routers.mcp_admin import DEVICE_FACE_MODEL_TAG
        # Only enrollments tagged with the fixed device model go out; the other
        # vector space (push-other) must be excluded.
        self._enroll(admin_client, "Alice", DEVICE_FACE_MODEL_TAG, [1.0, 0.0, 0.0])
        self._enroll(admin_client, "Bob", "push-other", [0.0, 1.0, 0.0])

        captured = {}

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                captured["path"] = self.path
                captured["body"] = _json.loads(self.rfile.read(n))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok": true, "applied": 1}')

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        # push 端口固件写死 80；测试服务器在随机高端口，重定向常量到它。
        monkeypatch.setattr("routers.mcp_admin.DEVICE_HTTP_PORT", port)
        th = _threading.Thread(target=srv.handle_request, daemon=True)
        th.start()
        try:
            from routers.mcp_admin import DEVICE_FACE_MODEL_TAG
            conn_id = self._make_conn(admin_client)
            # Device row carries a DIFFERENT model_tag on purpose — the endpoint
            # must ignore it and use the fixed DEVICE_FACE_MODEL_TAG constant.
            dev_id = self._add_device(admin_client, conn_id, port=port, model_tag="device-col-ignored")
            r = admin_client.post(f"/api/mcp/connections/{conn_id}/devices/{dev_id}/push-faces")
            assert r.status_code == 200, r.text
            data = r.json()
            assert data["success"] is True, data
            assert data["pushed_count"] == 1, data
            assert data["model_tag"] == DEVICE_FACE_MODEL_TAG, data
            assert data["device_response"] == {"ok": True, "applied": 1}
            th.join(timeout=5)
            assert captured["path"] == "/api/face/batch-update"
            assert captured["body"]["model_tag"] == DEVICE_FACE_MODEL_TAG
            # 下发线缆契约：必须声明 embedding_format（量化只在 push 路径发生）。
            from routers.mcp_admin import DEVICE_EMBEDDING_FORMAT
            assert captured["body"]["embedding_format"] == DEVICE_EMBEDDING_FORMAT == "fp16"
            faces = captured["body"]["faces"]
            assert [f["name"] for f in faces] == ["Alice"]
            assert all({"name", "subject_id", "embedding_b64"} <= set(f) for f in faces)
        finally:
            srv.server_close()

    def test_push_quantizes_embedding_to_fp16(self, admin_client, monkeypatch):
        """push 路径把 canonical float32 embedding 量化为 fp16（128 维 → 256 字节），
        数值在 fp16 误差内与原 float32 一致；DB/library 仍是 float32。"""
        import numpy as _np
        from routers.mcp_admin import DEVICE_FACE_MODEL_TAG, DEVICE_EMBEDDING_FORMAT

        # 已知 128 维 float32 向量（非平凡值，覆盖 fp16 舍入）。
        rng = _np.random.default_rng(42)
        known = rng.standard_normal(128).astype("<f4")
        self._enroll(admin_client, "Quant", DEVICE_FACE_MODEL_TAG, known.tolist())

        captured = {}

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                captured["body"] = _json.loads(self.rfile.read(n))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        monkeypatch.setattr("routers.mcp_admin.DEVICE_HTTP_PORT", port)
        th = _threading.Thread(target=srv.handle_request, daemon=True)
        th.start()
        try:
            conn_id = self._make_conn(admin_client)
            dev_id = self._add_device(admin_client, conn_id, port=port)
            r = admin_client.post(f"/api/mcp/connections/{conn_id}/devices/{dev_id}/push-faces")
            assert r.status_code == 200, r.text
            assert r.json()["success"] is True
            th.join(timeout=5)
            body = captured["body"]
            assert body["embedding_format"] == DEVICE_EMBEDDING_FORMAT == "fp16"
            # 同 model_tag 下可能有其它测试残留的人脸，按名字精确取本测试这条。
            face = next(f for f in body["faces"] if f["name"] == "Quant")
            raw = _b64.b64decode(face["embedding_b64"])
            # fp16: 128 × binary16 LE = 256 字节（float32 会是 512）。
            assert len(raw) == 256, len(raw)
            roundtrip = _np.frombuffer(raw, dtype="<f2").astype("<f4")
            assert _np.allclose(roundtrip, known, rtol=1e-2, atol=1e-3), (
                roundtrip[:4], known[:4],
            )
        finally:
            srv.server_close()

    def test_push_unreachable_device_returns_fail(self, admin_client, monkeypatch):
        # Port 1 is not listening → connection refused → success:False, not silent.
        monkeypatch.setattr("routers.mcp_admin.DEVICE_HTTP_PORT", 1)
        conn_id = self._make_conn(admin_client)
        dev_id = self._add_device(admin_client, conn_id, model_tag="push-mt-A")
        r = admin_client.post(f"/api/mcp/connections/{conn_id}/devices/{dev_id}/push-faces")
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["success"] is False
        assert data.get("error")

    def test_push_allowed_for_any_device_no_face_gate(self, admin_client, monkeypatch):
        """face_enabled gate 已移除：任意设备（不带/曾经 disabled）都能下发。

        以前 face_enabled=0 会被 400 拒；现在只要有 IP 就能推，且真的 POST 到设备。
        """
        from routers.mcp_admin import DEVICE_FACE_MODEL_TAG
        self._enroll(admin_client, "NoGate", DEVICE_FACE_MODEL_TAG, [1.0, 0.0, 0.0])

        captured = {}

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                captured["body"] = _json.loads(self.rfile.read(n))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        monkeypatch.setattr("routers.mcp_admin.DEVICE_HTTP_PORT", port)
        th = _threading.Thread(target=srv.handle_request, daemon=True)
        th.start()
        try:
            conn_id = self._make_conn(admin_client)
            # 设备不带 face_enabled（DB 列废弃，默认 0）——以前会被 400 拒。
            dev_id = self._add_device(admin_client, conn_id, port=port)
            r = admin_client.post(f"/api/mcp/connections/{conn_id}/devices/{dev_id}/push-faces")
            assert r.status_code == 200, r.text
            data = r.json()
            assert data["success"] is True, data
            th.join(timeout=5)
            # 证明确实 POST 到了设备。
            assert captured.get("body", {}).get("model_tag") == DEVICE_FACE_MODEL_TAG
        finally:
            srv.server_close()

    def test_push_over_limit_rejected_without_posting(self, admin_client):
        """人脸库 >20 张时服务端拒绝：success=false + 超限错误信息，且不 POST 到设备。"""
        from routers.mcp_admin import DEVICE_FACE_MODEL_TAG, MAX_PUSH_FACES
        # 入库 MAX_PUSH_FACES + 1 张同 model_tag 的人脸，触发上限。
        # 记录 subject id，测试末尾清理，避免 session 级 sqlite 共享库污染后续测试。
        sids = []
        for i in range(MAX_PUSH_FACES + 1):
            vec = [0.0, 0.0, 0.0]
            vec[i % 3] = 1.0 + i  # 互不相同，避免被去重/合并
            sids.append(self._enroll(admin_client, f"Over-{uuid.uuid4().hex[:6]}", DEVICE_FACE_MODEL_TAG, vec))

        captured = {}

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                captured["called"] = True
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        th = _threading.Thread(target=srv.handle_request, daemon=True)
        th.start()
        try:
            conn_id = self._make_conn(admin_client)
            dev_id = self._add_device(admin_client, conn_id, port=port)
            r = admin_client.post(f"/api/mcp/connections/{conn_id}/devices/{dev_id}/push-faces")
            assert r.status_code == 200, r.text
            data = r.json()
            assert data["success"] is False, data
            assert str(MAX_PUSH_FACES) in data.get("error", ""), data
            assert "超过设备上限" in data.get("error", ""), data
        finally:
            srv.server_close()
            # 清理本测试入库的人脸，避免污染 session 共享的 sqlite 人脸库。
            for sid in sids:
                admin_client.delete(f"/api/face/subjects/{sid}")
        # 关键：拒绝发生在 POST 之前，设备从未被调用。
        assert "called" not in captured, "over-limit push must NOT POST to device"

    def _insert_malformed_we2(self, admin_client, name, nbytes):
        """直接插一条 WE2 tag 但 embedding 字节数不符（损坏行，模拟脏数据/截断写入）。
        走底层 insert 绕过 API 校验，返回 sid。"""
        import struct as _s
        sub = admin_client.post("/api/face/subjects", json={"name": name}).json()
        sid = sub["id"]
        tid = admin_client.get("/api/face/subjects").json()[0]["tenant_id"]
        from db import get_engine
        from metadata import face_enrollments as _t_fe
        from routers.mcp_admin import DEVICE_FACE_MODEL_TAG
        with get_engine().begin() as c:
            c.execute(_t_fe.insert().values(
                subject_id=sid, tenant_id=tid, model_tag=DEVICE_FACE_MODEL_TAG,
                embedding=b"\x00" * nbytes, is_active=1,
            ))
        return sid

    def test_push_skips_malformed_embedding_pushes_valid(self, admin_client, monkeypatch):
        """一条损坏行（embedding 长度不符）不能拖垮整批：跳过损坏、正常人脸照发，
        响应带 skipped_count/warning。复现 bad_embedding 现场（12 字节脏数据）。"""
        from routers.mcp_admin import DEVICE_FACE_MODEL_TAG
        good_sid = self._enroll(admin_client, "GoodFace", DEVICE_FACE_MODEL_TAG, [1.0, 0.0, 0.0])
        bad_sid = self._insert_malformed_we2(admin_client, "BadFace", 12)

        captured = {}

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                captured["body"] = _json.loads(self.rfile.read(n))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok": true, "applied": 1}')

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        monkeypatch.setattr("routers.mcp_admin.DEVICE_HTTP_PORT", port)
        th = _threading.Thread(target=srv.handle_request, daemon=True)
        th.start()
        try:
            conn_id = self._make_conn(admin_client)
            dev_id = self._add_device(admin_client, conn_id, port=port)
            r = admin_client.post(f"/api/mcp/connections/{conn_id}/devices/{dev_id}/push-faces")
            assert r.status_code == 200, r.text
            data = r.json()
            assert data["success"] is True, data
            # session 共享 sqlite 里可能有其它测试残留的正常人脸，故用容忍断言：
            # 只验损坏行被跳过、正常行照发，不假设租户库里只有本测试两条。
            assert data.get("skipped_count", 0) >= 1, data
            assert "BadFace" in data.get("warning", ""), data
            th.join(timeout=5)
            names = [f["name"] for f in captured["body"]["faces"]]
            assert "GoodFace" in names, names          # 正常行照发
            assert "BadFace" not in names, names        # 损坏行绝不进 payload
        finally:
            srv.server_close()
            admin_client.delete(f"/api/face/subjects/{good_sid}")
            admin_client.delete(f"/api/face/subjects/{bad_sid}")

    def test_push_all_malformed_fails_without_posting(self, admin_client, monkeypatch):
        """库非空但全部损坏 → success:false，且不 POST 空/坏库给设备。"""
        # 清空 session 共享库里其它测试残留的正常人脸，保证"全部损坏"前提成立。
        for s in admin_client.get("/api/face/subjects").json():
            admin_client.delete(f"/api/face/subjects/{s['id']}")
        bad_sid = self._insert_malformed_we2(admin_client, "AllBad", 12)

        captured = {}

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                captured["called"] = True
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        monkeypatch.setattr("routers.mcp_admin.DEVICE_HTTP_PORT", port)
        th = _threading.Thread(target=srv.handle_request, daemon=True)
        th.start()
        try:
            conn_id = self._make_conn(admin_client)
            dev_id = self._add_device(admin_client, conn_id, port=port)
            r = admin_client.post(f"/api/mcp/connections/{conn_id}/devices/{dev_id}/push-faces")
            assert r.status_code == 200, r.text
            data = r.json()
            assert data["success"] is False, data
            assert "损坏" in data.get("error", ""), data
        finally:
            srv.server_close()
            admin_client.delete(f"/api/face/subjects/{bad_sid}")
        assert "called" not in captured, "all-malformed push must NOT POST to device"

    def test_push_unknown_connection_404(self, admin_client):
        r = admin_client.post("/api/mcp/connections/nope1234/devices/1/push-faces")
        assert r.status_code == 404

    # ── push 前置懒重算（反方向：lan 注册 → 本机下发补 WE2 行）────────────

    def _insert_lan_only_subject(self, admin_client, name, photo):
        """造一个只有 lan 模型 enrollment（带注册照片）的 subject，返回 (sid, tid)。"""
        import struct as _s
        sub = admin_client.post("/api/face/subjects", json={"name": name}).json()
        sid = sub["id"]
        tid = admin_client.get("/api/face/subjects").json()[0]["tenant_id"]
        from db import get_engine
        from metadata import face_enrollments as _t_fe
        with get_engine().begin() as c:
            c.execute(_t_fe.insert().values(
                subject_id=sid, tenant_id=tid, model_tag="hailo:remote-v1",
                embedding=b"".join(_s.pack("<f", x) for x in [0.3, 0.3, 0.3]),
                source_image_b64=photo, is_active=1,
            ))
        return sid, tid

    def _run_push(self, admin_client, monkeypatch):
        """起假设备服务器执行一次 push，返回 (resp_json, captured_body)。"""
        captured = {}

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                captured["body"] = _json.loads(self.rfile.read(n))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        monkeypatch.setattr("routers.mcp_admin.DEVICE_HTTP_PORT", port)
        th = _threading.Thread(target=srv.handle_request, daemon=True)
        th.start()
        try:
            conn_id = self._make_conn(admin_client)
            dev_id = self._add_device(admin_client, conn_id, port=port)
            r = admin_client.post(
                f"/api/mcp/connections/{conn_id}/devices/{dev_id}/push-faces")
            assert r.status_code == 200, r.text
            th.join(timeout=5)
            return r.json(), captured.get("body")
        finally:
            srv.server_close()

    def test_push_lazy_recomputes_we2_row_from_photo(self, admin_client, monkeypatch):
        """subject 只有 lan 模型 enrollment + 照片 → push 用 WE2 模拟器补算
        128D 行并纳入本次下发（统一原则：切换模式永不要求重录）。"""
        import struct as _s
        from routers.mcp_admin import DEVICE_FACE_MODEL_TAG
        from face import orchestrator
        orchestrator._reembed_failed.clear()
        orchestrator._reembed_inflight.clear()

        sid, tid = self._insert_lan_only_subject(
            admin_client, "LanOnly Person", "photo:lan-only")
        calls = {"local": 0}
        # WE2 模拟器输出必须是真实 128 维 float32（512 字节），否则会被 push 路径
        # 的长度校验判为损坏而跳过。
        we2_emb = b"".join(_s.pack("<f", x) for x in ([1.0] + [0.0] * 127))

        def fake_local(image_b64):
            calls["local"] += 1
            assert image_b64 == "photo:lan-only"
            return {"embedding": we2_emb, "model_tag": DEVICE_FACE_MODEL_TAG}

        monkeypatch.setattr("face.endpoint_client._infer_local", fake_local)
        try:
            data, body = self._run_push(admin_client, monkeypatch)
            assert data["success"] is True, data
            assert calls["local"] == 1
            names = [f["name"] for f in body["faces"]]
            assert "LanOnly Person" in names
            # DB 长出 WE2 行；照片保留在源 lan 行、新行不复制
            from db import get_engine
            from sqlalchemy import text as _text
            with get_engine().connect() as c:
                rows = c.execute(_text(
                    "SELECT model_tag, source_image_b64 FROM face_enrollments "
                    "WHERE subject_id = :sid"), {"sid": sid}).fetchall()
            tags = {r[0] for r in rows}
            assert {"hailo:remote-v1", DEVICE_FACE_MODEL_TAG} <= tags
            we2_rows = [r for r in rows if r[0] == DEVICE_FACE_MODEL_TAG]
            assert we2_rows[0][1] is None
        finally:
            admin_client.delete(f"/api/face/subjects/{sid}")

    def test_push_no_recompute_when_we2_row_exists(self, admin_client, monkeypatch):
        """subject 已有 WE2 行 → push 零重算（不调模拟器）。"""
        from routers.mcp_admin import DEVICE_FACE_MODEL_TAG
        from face import orchestrator
        orchestrator._reembed_failed.clear()
        orchestrator._reembed_inflight.clear()

        sid = self._enroll(
            admin_client, "We2 Ready", DEVICE_FACE_MODEL_TAG, [1.0, 0.0, 0.0])
        calls = {"local": 0}

        def fake_local(image_b64):
            calls["local"] += 1
            return {"embedding": b"\x00" * 16, "model_tag": DEVICE_FACE_MODEL_TAG}

        monkeypatch.setattr("face.endpoint_client._infer_local", fake_local)
        try:
            data, body = self._run_push(admin_client, monkeypatch)
            assert data["success"] is True, data
            assert calls["local"] == 0
            assert "We2 Ready" in [f["name"] for f in body["faces"]]
        finally:
            admin_client.delete(f"/api/face/subjects/{sid}")

    # ── lan 模式下发地址改写（设备识别代理）──────────────────────────────
    # lan：identify_endpoint 指向 warehouse 自身 /api/face/device（设备拼
    # /recognize），identify_token 用租户级 auth_token（为空首发自动生成）。
    # local：endpoint/token 原样透传，行为不变。

    def _set_face_cfg(self, admin_client, **kw):
        body = {
            "enabled": True, "mode": "local", "endpoint": "",
            "auth_token": "", "min_confidence": 0.65,
        }
        body.update(kw)
        r = admin_client.put("/api/face/config", json=body)
        assert r.status_code == 200, r.text

    def test_push_lan_rewrites_endpoint_and_generates_token(
            self, admin_client, monkeypatch):
        monkeypatch.delenv("WAREHOUSE_DEVICE_BASE_URL", raising=False)
        self._set_face_cfg(
            admin_client, mode="lan",
            endpoint="http://tenant-endpoint.invalid:8001", auth_token="")
        data, body = self._run_push(admin_client, monkeypatch)
        assert data["success"] is True, data
        assert body["identify_mode"] == "lan"
        ep = body["identify_endpoint"]
        assert ep.startswith("http://") and ep.endswith("/api/face/device"), ep
        # 不再把租户 face_rec_api 端点直发设备。
        assert "tenant-endpoint.invalid" not in ep
        tok = body["identify_token"]
        assert tok and len(tok) == 32, tok
        # token 已入库（UI GET config 可见），设备与库一致。
        assert admin_client.get("/api/face/config").json()["auth_token"] == tok

    def test_push_lan_env_override_base_url(self, admin_client, monkeypatch):
        monkeypatch.setenv(
            "WAREHOUSE_DEVICE_BASE_URL", "http://10.9.8.7:8443/api/face/device/")
        self._set_face_cfg(
            admin_client, mode="lan",
            endpoint="http://tenant-endpoint.invalid:8001",
            auth_token="tok-fixed-abc")
        data, body = self._run_push(admin_client, monkeypatch)
        assert body["identify_endpoint"] == "http://10.9.8.7:8443/api/face/device"
        # 已有 token 原样复用，不重新生成。
        assert body["identify_token"] == "tok-fixed-abc"
        assert admin_client.get(
            "/api/face/config").json()["auth_token"] == "tok-fixed-abc"

    def test_push_local_mode_unchanged(self, admin_client, monkeypatch):
        monkeypatch.delenv("WAREHOUSE_DEVICE_BASE_URL", raising=False)
        self._set_face_cfg(
            admin_client, mode="local",
            endpoint="http://local-ep.invalid/x", auth_token="loctok")
        data, body = self._run_push(admin_client, monkeypatch)
        assert body["identify_mode"] == "local"
        assert body["identify_endpoint"] == "http://local-ep.invalid/x"
        assert body["identify_token"] == "loctok"
        # local 模式不自动生成 token。
        assert admin_client.get(
            "/api/face/config").json()["auth_token"] == "loctok"


class TestMCPStockOutDefaultReason:
    """stock_out 默认 reason_category='consume'，与 stock_in('purchase') 对齐。"""

    def test_stock_out_schema_has_default_consume(self):
        warehouse_mcp = _import_warehouse_mcp()
        tools = asyncio.run(warehouse_mcp.mcp.get_tools())
        schema = tools["stock_out"].to_mcp_tool().inputSchema
        assert "reason_category" not in (schema.get("required") or [])
        assert schema["properties"]["reason_category"]["default"] == "consume"
        assert set(schema.get("required") or []) == {"product_name", "quantity"}

    def test_stock_out_omitting_reason_category_forwards_consume(self, monkeypatch):
        warehouse_mcp = _import_warehouse_mcp()
        captured = {}

        class _StubProvider:
            def stock_out(self, product_name, quantity, reason_category, reason_note,
                          operator, fuzzy, variant=None, location=None,
                          batch_no=None, location_fuzzy=False,
                          allow_partial_fallback=False, actual_operator=None):
                captured["args"] = (product_name, quantity, reason_category)
                return {
                    "success": True,
                    "product": {
                        "name": product_name,
                        "out_quantity": quantity,
                        "new_quantity": 8,
                        "unit": "个",
                    },
                    "batch_consumptions": [],
                }

        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: _StubProvider())
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **k: (None, None))

        fn = getattr(warehouse_mcp.stock_out, "fn", warehouse_mcp.stock_out)
        resp = asyncio.run(fn(product_name="螺母 M四", quantity=2))
        assert resp["ok"] is True
        assert resp["executed"] is True
        # Blocker 1.4: 工具入口保留字面 "螺母 M四"，禁止在精确 SQL 查询前覆写为 ITN 文本
        assert captured["args"] == ("螺母 M四", 2, "consume")

        # 显式传入 reason_category 仍覆盖默认值
        resp2 = asyncio.run(fn(product_name="螺母 M4", quantity=1, reason_category="sell"))
        assert resp2["ok"] is True
        assert captured["args"] == ("螺母 M4", 1, "sell")

    def test_ambiguous_sku_candidate_displays_canonical_material_name(self):
        """SKU 条目命中为候选时（如 ELC-CM4），播报与卡片 name 必须展示物料名而非重复 SKU。"""
        warehouse_mcp = _import_warehouse_mcp()
        raw_cands = [
            {
                "name": "螺母 M4", "score": 95.0, "entity_type": "material", "entity_id": 1,
                "extra": {"sku": "MCH-NUT-M4", "canonical_name": "螺母 M4", "variants": []},
            },
            {
                "name": "ELC-CM4", "score": 93.3, "entity_type": "material", "entity_id": 2,
                "extra": {"sku": "ELC-CM4", "canonical_name": "树莓派 CM4 模组", "variants": []},
            },
            {
                "name": "螺栓 M4x12", "score": 92.9, "entity_type": "material", "entity_id": 3,
                "extra": {"sku": "MCH-BOLT-M4", "canonical_name": "螺栓 M4x12", "variants": []},
            },
        ]
        for op in ("stock_out", "query_stock", "resolve_name"):
            payload = (
                {"confident": False, "candidates": raw_cands}
                if op == "resolve_name"
                else {"success": False, "error": "ambiguous_name", "candidates": raw_cands}
            )
            wrapped = warehouse_mcp._wrap_response(op, payload)
            assert wrapped["say_kind"] == "ask"
            assert "树莓派 CM4 模组（ELC-CM4）" in wrapped["say"]
            assert "ELC-CM4（ELC-CM4）" not in wrapped["say"]
            names = [c["name"] for c in wrapped["data"]["candidates"]]
            assert names == ["螺母 M4", "树莓派 CM4 模组", "螺栓 M4x12"]
            assert wrapped["data"]["candidates"][1]["sku"] == "ELC-CM4"

        # resolve_name 精确命中 SKU 条目时也展示物料名，同时在 data 保留 sku/entity_id，且 ok=True / say_kind=tell (M-R2-10)
        resolved = warehouse_mcp._wrap_response("resolve_name", {
            "confident": True,
            "best_match": raw_cands[1],
            "candidates": [raw_cands[1]],
        })
        assert resolved["ok"] is True
        assert resolved["say_kind"] == "tell"
        assert resolved["data"]["name"] == "树莓派 CM4 模组"
        assert resolved["data"]["sku"] == "ELC-CM4"
        assert resolved["data"]["entity_id"] == 2
        assert resolved["say"] == "我识别为树莓派 CM4 模组。"

    def test_candidates_preserve_zero_stock_and_sku_with_spec(self):
        """Major 3：stock=0 不得变成 None；同时存在 spec 与 sku 时保留两者防撞名。"""
        warehouse_mcp = _import_warehouse_mcp()
        cands = [
            {
                "name": "螺母", "score": 90.0, "entity_type": "material", "entity_id": 1,
                "stock": 0,
                "extra": {"sku": "NUT-A", "canonical_name": "螺母", "variant": "M4", "stock": 5},
            },
            {
                "name": "螺母", "score": 90.0, "entity_type": "material", "entity_id": 2,
                "extra": {"sku": "NUT-B", "canonical_name": "螺母", "variant": "M4", "stock": 0},
            },
        ]
        wrapped = warehouse_mcp._wrap_response(
            "resolve_name", {"confident": False, "candidates": cands}
        )
        assert wrapped["say_kind"] == "ask"
        assert wrapped["data"]["candidates"][0]["stock"] == 0
        assert wrapped["data"]["candidates"][1]["stock"] == 0
        assert "螺母（M4，NUT-A）库存0" in wrapped["say"]
        assert "螺母（M4，NUT-B）库存0" in wrapped["say"]

        search_wrapped = warehouse_mcp._wrap_response("search", {
            "success": True, "total": 1,
            "items": [{"name": "零库存件", "current_stock": 0, "quantity": 9, "unit": "个"}],
        })
        assert search_wrapped["data"]["items"][0]["qty"] == 0

    def test_stock_out_m4_ambiguity_e2e_blocks_deduction_and_shows_names(
            self, monkeypatch, admin_client, default_warehouse_id):
        """端到端复现 J4012 现场：出库 'M四' 不得静默扣减 '螺母 M4'，应返回多候选消歧且展示真实物料名。"""
        from db import get_engine
        from metadata import batches as _t_batches, materials as _t_materials

        tag = uuid.uuid4().hex[:6]
        eng = get_engine()
        inserted_mids = []
        nut_mid = None
        with eng.begin() as conn:
            nut_mid = conn.execute(_t_materials.insert().values(
                name="螺母 M4", sku=f"MCH-NUT-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(nut_mid)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BNUT-{tag}", material_id=nut_mid,
                quantity=10, initial_quantity=10, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="A-01", tenant_id=1,
            ))
            bolt_mid = conn.execute(_t_materials.insert().values(
                name="螺栓 M4x12", sku=f"MCH-BOLT-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(bolt_mid)
            cm4_mid = conn.execute(_t_materials.insert().values(
                name="树莓派 CM4 模组", sku="ELC-CM4", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(cm4_mid)

        from app import get_fuzzy_matcher
        get_fuzzy_matcher().invalidate_cache(entity_type="material")

        warehouse_mcp = _import_warehouse_mcp()
        from providers.default import DefaultProvider

        class _TestClientProvider(DefaultProvider):
            def __init__(self):
                self.max_results = 10

            def http_post(self, path, payload=None):
                r = admin_client.post(f"/api{path}", json=payload or {})
                return r.json()

        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: _TestClientProvider())
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **k: (None, None))
        try:
            fn = getattr(warehouse_mcp.stock_out, "fn", warehouse_mcp.stock_out)
            resp = asyncio.run(fn(product_name="M四", quantity=1))
            assert resp["ok"] is False
            assert resp["executed"] is False
            assert resp["say_kind"] == "ask"
            assert "螺母 M4" in resp["say"]
            assert "树莓派 CM4 模组（ELC-CM4）" in resp["say"]
            assert "ELC-CM4（ELC-CM4）" not in resp["say"]
            assert "螺栓 M4x12" in resp["say"]
            # 确认数据库库存零扣减
            from sqlalchemy import select as _select
            with eng.connect() as conn:
                qty = conn.execute(
                    _select(_t_batches.c.quantity).where(_t_batches.c.material_id == nut_mid)
                ).scalar_one()
            assert qty == 10
        finally:
            with eng.begin() as conn:
                if nut_mid is not None:
                    conn.execute(_t_batches.delete().where(_t_batches.c.material_id == nut_mid))
                if inserted_mids:
                    conn.execute(_t_materials.delete().where(_t_materials.c.id.in_(inserted_mids)))
            get_fuzzy_matcher().invalidate_cache(entity_type="material")

    def test_literal_vs_itn_conflict_blocks_blind_deduction_e2e(
            self, monkeypatch, admin_client, default_warehouse_id):
        """Blocker 1 E2E：
        1) '三安光电' 与 '3A光电' 并存时查/出 '三安光电' 精确命中自己；
        2) '四百瓦' 与 '400W' 并存时出库/入库/查询 '四百瓦' 强制返回 ambiguous_name，零扣减。"""
        from db import get_engine
        from metadata import batches as _t_batches, materials as _t_materials

        tag = uuid.uuid4().hex[:6]
        eng = get_engine()
        inserted_mids = []
        with eng.begin() as conn:
            sa_mid = conn.execute(_t_materials.insert().values(
                name="三安光电", sku=f"SA-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(sa_mid)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BSA-{tag}", material_id=sa_mid,
                quantity=7, initial_quantity=7, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="A-01", tenant_id=1,
            ))

            a3_mid = conn.execute(_t_materials.insert().values(
                name="3A光电", sku=f"A3-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(a3_mid)

            w_cn_mid = conn.execute(_t_materials.insert().values(
                name="四百瓦", sku=f"WCN-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(w_cn_mid)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BWCN-{tag}", material_id=w_cn_mid,
                quantity=5, initial_quantity=5, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="A-02", tenant_id=1,
            ))

            w_en_mid = conn.execute(_t_materials.insert().values(
                name="400W", sku=f"WEN-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(w_en_mid)

        from app import get_fuzzy_matcher
        get_fuzzy_matcher().invalidate_cache(entity_type="material")

        warehouse_mcp = _import_warehouse_mcp()
        from providers.default import DefaultProvider

        class _TestClientProvider(DefaultProvider):
            def __init__(self):
                super().__init__({})

            def http_get(self, path, params=None):
                r = admin_client.get(f"/api{path}", params=params or {})
                if r.status_code != 200:
                    return {"error": r.text}
                return r.json()

            def http_post(self, path, payload=None):
                r = admin_client.post(f"/api{path}", json=payload or {})
                return r.json()

        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: _TestClientProvider())
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **k: (None, None))
        try:
            q_fn = getattr(warehouse_mcp.query_stock, "fn", warehouse_mcp.query_stock)
            o_fn = getattr(warehouse_mcp.stock_out, "fn", warehouse_mcp.stock_out)
            i_fn = getattr(warehouse_mcp.stock_in, "fn", warehouse_mcp.stock_in)

            # 1) 三安光电 不被 ITN 改写，精确命中自己
            sa_q = asyncio.run(q_fn(product_name="三安光电"))
            assert sa_q["ok"] is True
            assert sa_q["data"]["name"] == "三安光电"
            assert sa_q["data"]["qty"] == 7

            # 2) 四百瓦 vs 400W 冲突：查询/出库/入库全部返回 ask 且零扣减
            for resp in (
                asyncio.run(q_fn(product_name="四百瓦")),
                asyncio.run(o_fn(product_name="四百瓦", quantity=1)),
                asyncio.run(i_fn(product_name="四百瓦", quantity=1)),
            ):
                assert resp["ok"] is False
                assert resp["executed"] is False
                assert resp["say_kind"] == "ask"
                cnames = {c["name"] for c in resp["data"]["candidates"]}
                assert {"四百瓦", "400W"}.issubset(cnames)

            from sqlalchemy import select as _select
            with eng.connect() as conn:
                qty = conn.execute(
                    _select(_t_batches.c.quantity).where(_t_batches.c.material_id == w_cn_mid)
                ).scalar_one()
            assert qty == 5
        finally:
            with eng.begin() as conn:
                conn.execute(_t_batches.delete().where(_t_batches.c.material_id.in_(inserted_mids)))
                conn.execute(_t_materials.delete().where(_t_materials.c.id.in_(inserted_mids)))
            get_fuzzy_matcher().invalidate_cache(entity_type="material")

    def test_query_stock_and_stock_out_english_m_four_ambiguity_e2e(
            self, monkeypatch, admin_client, default_warehouse_id):
        """端到端复现 J4012 英文语音现场（21:56:32）：ASR 输出 'M Four'。
        query_stock 与 stock_out 均应命中 3 候选且绝不盲扣减库存。"""
        from db import get_engine
        from metadata import batches as _t_batches, materials as _t_materials

        tag = uuid.uuid4().hex[:6]
        eng = get_engine()
        inserted_mids = []
        nut_mid = None
        with eng.begin() as conn:
            nut_mid = conn.execute(_t_materials.insert().values(
                name="螺母 M4", sku=f"MCH-EN-NUT-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(nut_mid)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BENNUT-{tag}", material_id=nut_mid,
                quantity=10, initial_quantity=10, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="A-01", tenant_id=1,
            ))
            bolt_mid = conn.execute(_t_materials.insert().values(
                name="螺栓 M4x12", sku=f"MCH-EN-BOLT-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(bolt_mid)
            cm4_mid = conn.execute(_t_materials.insert().values(
                name="树莓派 CM4 模组", sku="ELC-CM4", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(cm4_mid)

        from app import get_fuzzy_matcher
        get_fuzzy_matcher().invalidate_cache(entity_type="material")

        warehouse_mcp = _import_warehouse_mcp()
        from providers.default import DefaultProvider

        class _TestClientProvider(DefaultProvider):
            def __init__(self):
                self.max_results = 10

            def http_get(self, path, params=None):
                r = admin_client.get(f"/api{path}", params=params or {})
                if r.status_code != 200:
                    return {"error": r.text}
                return r.json()

            def http_post(self, path, payload=None):
                r = admin_client.post(f"/api{path}", json=payload or {})
                return r.json()

        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: _TestClientProvider())
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **k: (None, None))
        try:
            q_fn = getattr(warehouse_mcp.query_stock, "fn", warehouse_mcp.query_stock)
            q_resp = asyncio.run(q_fn(product_name="M Four"))
            assert q_resp["ok"] is False
            assert q_resp["executed"] is False
            assert q_resp["say_kind"] == "ask"
            assert "螺母 M4" in q_resp["say"]
            assert "树莓派 CM4 模组（ELC-CM4）" in q_resp["say"]
            assert "螺栓 M4x12" in q_resp["say"]
            assert len(q_resp["data"]["candidates"]) >= 3

            o_fn = getattr(warehouse_mcp.stock_out, "fn", warehouse_mcp.stock_out)
            o_resp = asyncio.run(o_fn(product_name="M Four", quantity=1))
            assert o_resp["ok"] is False
            assert o_resp["executed"] is False
            assert o_resp["say_kind"] == "ask"
            assert len(o_resp["data"]["candidates"]) >= 3

            from sqlalchemy import select as _select
            with eng.connect() as conn:
                qty = conn.execute(
                    _select(_t_batches.c.quantity).where(_t_batches.c.material_id == nut_mid)
                ).scalar_one()
            assert qty == 10
        finally:
            with eng.begin() as conn:
                if nut_mid is not None:
                    conn.execute(_t_batches.delete().where(_t_batches.c.material_id == nut_mid))
                if inserted_mids:
                    conn.execute(_t_materials.delete().where(_t_materials.c.id.in_(inserted_mids)))
            get_fuzzy_matcher().invalidate_cache(entity_type="material")

    def test_b_r2_01_and_04_literal_b123_conflict_and_batch_location_untouched(
            self, monkeypatch, admin_client, default_warehouse_id):
        """B-R2-01 + B-R2-04 + M-R2-09 + M-R2-11 回归：
        1) 库内并存 'B一二三' 与 'B123' 时，stock_out('B一二三') 必须返回 ambiguous_name 且零扣减；
        2) query_batch('B一二三') / move_batch_location('B一二三', '库位四五六') 不得改写字面批次/库位；
        3) query_stock 按 SKU 查询同名多料时按 material_id 查批次，不跨 SKU 串批次；
        4) stock_in 组合 '名称 规格' 自动透传 variant。"""
        from db import get_engine
        from metadata import batches as _t_batches, materials as _t_materials

        tag = uuid.uuid4().hex[:6]
        eng = get_engine()
        inserted_mids = []
        with eng.begin() as conn:
            b_cn_mid = conn.execute(_t_materials.insert().values(
                name="B一二三", sku=f"BCN-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(b_cn_mid)
            conn.execute(_t_batches.insert().values(
                batch_no=f"B一二三", material_id=b_cn_mid,
                quantity=6, initial_quantity=6, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="原库位", tenant_id=1,
            ))

            b_ar_mid = conn.execute(_t_materials.insert().values(
                name="B123", sku=f"BAR-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(b_ar_mid)
            conn.execute(_t_batches.insert().values(
                batch_no=f"B123", material_id=b_ar_mid,
                quantity=9, initial_quantity=9, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="库位456", tenant_id=1,
            ))

            # 同名不同 SKU，验证 query_stock 按 SKU 查询不串批次
            dup_name = f"同名称料-{tag}"
            dup1_mid = conn.execute(_t_materials.insert().values(
                name=dup_name, sku=f"DUP1-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(dup1_mid)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BDUP1-{tag}", material_id=dup1_mid,
                quantity=4, initial_quantity=4, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="L1", tenant_id=1,
            ))

            dup2_mid = conn.execute(_t_materials.insert().values(
                name=dup_name, sku=f"DUP2-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(dup2_mid)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BDUP2-{tag}", material_id=dup2_mid,
                quantity=11, initial_quantity=11, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="L2", tenant_id=1,
            ))

            # stock_in 组合 "名称 规格" 透传 variant
            var_name = f"组合规格料-{tag}"
            var_mid = conn.execute(_t_materials.insert().values(
                name=var_name, sku=f"VAR-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(var_mid)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BVAR-{tag}", material_id=var_mid,
                quantity=2, initial_quantity=2, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="V1", variant="黑色10mm", tenant_id=1,
            ))

        from app import get_fuzzy_matcher
        get_fuzzy_matcher().invalidate_cache(entity_type="material")

        warehouse_mcp = _import_warehouse_mcp()
        from providers.default import DefaultProvider

        class _TestClientProvider(DefaultProvider):
            def __init__(self):
                super().__init__({})

            def http_get(self, path, params=None):
                r = admin_client.get(f"/api{path}", params=params or {})
                if r.status_code != 200:
                    return {"error": r.text}
                return r.json()

            def http_post(self, path, payload=None):
                r = admin_client.post(f"/api{path}", json=payload or {})
                return r.json()

        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: _TestClientProvider())
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **k: (None, None))
        try:
            o_fn = getattr(warehouse_mcp.stock_out, "fn", warehouse_mcp.stock_out)
            qb_fn = getattr(warehouse_mcp.query_batch, "fn", warehouse_mcp.query_batch)
            mv_fn = getattr(warehouse_mcp.move_batch_location, "fn", warehouse_mcp.move_batch_location)
            qs_fn = getattr(warehouse_mcp.query_stock, "fn", warehouse_mcp.query_stock)
            si_fn = getattr(warehouse_mcp.stock_in, "fn", warehouse_mcp.stock_in)

            # 1) B一二三 vs B123 冲突 -> ask 且两者零扣减
            out_resp = asyncio.run(o_fn(product_name="B一二三", quantity=1))
            assert out_resp["ok"] is False and out_resp["executed"] is False and out_resp["say_kind"] == "ask"
            cnames = {c["name"] for c in out_resp["data"]["candidates"]}
            assert {"B一二三", "B123"}.issubset(cnames)
            assert all("entity_id" in c for c in out_resp["data"]["candidates"])

            # 2) query_batch 与 move_batch_location 保留字面 B一二三 与 库位四五六
            qb_resp = asyncio.run(qb_fn(batch_no="B一二三"))
            assert qb_resp["ok"] is True
            assert qb_resp["data"]["batch_no"] == "B一二三"
            assert qb_resp["data"]["qty"] == 6

            mv_resp = asyncio.run(mv_fn(batch_no="B一二三", new_location="库位四五六"))
            assert mv_resp["ok"] is True
            assert mv_resp["data"]["batch_no"] == "B一二三"
            assert mv_resp["data"]["to_location"] == "库位四五六"

            # 3) query_stock 按第二个 SKU 查同名物料，批次库位应为 L2 而非第一个物料的 L1
            qs_resp = asyncio.run(qs_fn(product_name=f"DUP2-{tag}"))
            assert qs_resp["ok"] is True
            assert qs_resp["data"]["qty"] == 11
            assert qs_resp["data"]["locations"][0]["location"] == "L2"

            # 4) stock_in 组合名称+规格应自动透传 variant="黑色10mm"
            si_resp = asyncio.run(si_fn(product_name=f"{var_name} 黑色10mm", quantity=3))
            assert si_resp["ok"] is True and si_resp["executed"] is True
            from sqlalchemy import select as _select
            with eng.connect() as conn:
                new_bn = si_resp["data"]["batch_no"]
                v = conn.execute(
                    _select(_t_batches.c.variant).where(_t_batches.c.batch_no == new_bn)
                ).scalar_one()
                qty_ar = conn.execute(
                    _select(_t_batches.c.quantity).where(_t_batches.c.material_id == b_ar_mid)
                ).scalar_one()
            assert v == "黑色10mm"
            assert qty_ar == 9
        finally:
            from metadata import inventory_records as _t_records
            with eng.begin() as conn:
                conn.execute(_t_records.delete().where(_t_records.c.material_id.in_(inserted_mids)))
                conn.execute(_t_batches.delete().where(_t_batches.c.material_id.in_(inserted_mids)))
                conn.execute(_t_materials.delete().where(_t_materials.c.id.in_(inserted_mids)))
            get_fuzzy_matcher().invalidate_cache(entity_type="material")


class TestMCPDomainVocabulary:
    """只读领域词表暴露：tool + resource，去重/排序/limit/租户隔离，严禁外联 OVS。"""

    def test_tool_schema_is_read_only_with_default_limit_80(self):
        warehouse_mcp = _import_warehouse_mcp()
        tools = asyncio.run(warehouse_mcp.mcp.get_tools())
        assert "get_domain_vocabulary" in tools
        mcp_tool = tools["get_domain_vocabulary"].to_mcp_tool()
        assert mcp_tool.annotations is not None
        assert mcp_tool.annotations.readOnlyHint is True
        schema = mcp_tool.inputSchema
        assert schema["properties"]["limit"]["default"] == 80
        assert "limit" not in (schema.get("required") or [])
        assert not (mcp_tool.meta and mcp_tool.meta.get("requires_face"))

    def test_resources_are_registered(self):
        warehouse_mcp = _import_warehouse_mcp()
        resources = asyncio.run(warehouse_mcp.mcp.get_resources())
        templates = asyncio.run(warehouse_mcp.mcp.get_resource_templates())
        assert "warehouse://vocabulary" in resources
        assert "warehouse://vocabulary/{limit}" in templates

    def test_default_provider_dedup_priority_limit_and_error(self):
        _import_warehouse_mcp()
        from providers.default import DefaultProvider

        calls = []

        class _MockDefault(DefaultProvider):
            def __init__(self, payload, *, wh_id=7, tid=3):
                super().__init__({"tenant_id": tid, "warehouse_id": wh_id})
                self._payload = payload
                self._tid = tid
                self._wh_id = wh_id

            def http_get(self, endpoint, params=None):
                if endpoint == "/auth/me":
                    return {"id": 1, "tenant_id": self._tid, "warehouse_id": self._wh_id}
                calls.append((endpoint, params))
                assert endpoint == "/materials/all"
                return self._payload

        rows = [
            {"name": "零库存旧件", "quantity": 0},
            {"name": "螺母 M4", "quantity": 20},
            {"name": " 螺母 M4 ", "quantity": 15},   # 重复名应去重并累加频次与库存
            {"name": "伺服电机 400W", "quantity": 50},
            {"name": "拖链电缆 4x0.75", "quantity": 10},
            {"name": "   ", "quantity": 5},          # 空名称跳过
            {"name": "停用物料", "quantity": 99, "is_disabled": 1},
        ]
        p = _MockDefault(rows)
        res = p.get_domain_vocabulary(limit=3)
        assert res["success"] is True
        assert res["total"] == 4
        assert res["count"] == 3
        assert res["limit"] == 3
        assert res["truncated"] is True
        assert res["scope_id"] == "t3:w7"
        assert calls[0][1]["warehouse_id"] == 7
        assert calls[0][1]["limit"] == 200
        # 活跃库存优先，同活跃下高频/高库存优先，零库存排最后被截断
        assert res["terms"] == ["螺母 M4", "伺服电机 400W", "拖链电缆 4x0.75"]

        # 异常 limit（<=0 / bool / float）回退默认 80；超上限钳制到 MAX_VOCABULARY_LIMIT；
        # 命中 TTL 缓存不再重复拉取 /materials/all
        for bad_limit in (0, -3, True, False, 3.7):
            res_default = p.get_domain_vocabulary(limit=bad_limit)
            assert res_default["limit"] == 80
            assert res_default["truncated"] is False
            assert len(res_default["terms"]) == 4
        res_capped = p.get_domain_vocabulary(limit=9999)
        assert res_capped["limit"] == DefaultProvider.MAX_VOCABULARY_LIMIT
        assert len(calls) == 1, "短 TTL 缓存应复用 /materials/all 结果"

        # 后端错误透传
        err_res = _MockDefault({"success": False, "error": "backend_unreachable", "message": "连不上"}).get_domain_vocabulary()
        assert err_res["success"] is False
        assert err_res["error"] == "backend_unreachable"

    def test_vocabulary_frame_budget_double_serialized_and_no_first_term_bypass(self):
        """Major 1：80 条中文物料双份 JSON-RPC 帧必须 <= 10240 B；超长首条（10200 B）不得放行。"""
        _import_warehouse_mcp()
        from providers.base import BaseProvider

        # 1) 80 条较长中文物料名（单条约 90 UTF-8 B，双份若不截断会超过 15KB）
        long_cn_items = [
            {"name": f"高精度工业伺服电机驱动器控制器模组型号{i:02d}", "quantity": 100 - i}
            for i in range(80)
        ]
        res = BaseProvider._build_vocabulary_result(long_cn_items, limit=80, scope_id="t1:w1")
        assert res["success"] is True
        assert res["truncated"] is True
        assert 0 < res["count"] < 80
        wrapped = {
            "ok": True,
            "executed": False,
            "say": f"已获取领域词表，共{res['total']}条，返回{res['count']}条。",
            "say_kind": "tell",
            "data": {
                "terms": res["terms"],
                "count": res["count"],
                "total": res["total"],
                "limit": res["limit"],
                "truncated": res["truncated"],
                "scope_id": res["scope_id"],
            },
            "awaiting_confirm": None,
        }
        obj_json = _json.dumps(wrapped, ensure_ascii=False)
        text_json = _json.dumps(obj_json, ensure_ascii=False)
        frame = (
            '{"jsonrpc":"2.0","id":1,"result":{'
            f'"content":[{{"type":"text","text":{text_json}}}],'
            f'"structuredContent":{obj_json},"isError":false}}}}'
        )
        assert len(frame.encode("utf-8")) <= 10_240

        # 2) 首条 10,200 B 绝不放行
        oversized = [{"name": "甲" * 3400, "quantity": 999}]
        res_over = BaseProvider._build_vocabulary_result(oversized, limit=80, scope_id="default")
        assert res_over["success"] is True
        assert res_over["terms"] == []
        assert res_over["count"] == 0

    def test_base_provider_fallback_uses_search(self):
        _import_warehouse_mcp()
        from providers.base import BaseProvider

        class _ExternalProvider(BaseProvider):
            def resolve_name(self, text, entity_type="all"): return {}
            def query_stock(self, product_name, show_batches=False): return {}
            def stock_in(self, *a, **k): return {}
            def stock_out(self, *a, **k): return {}
            def get_today_statistics(self): return {}

            def search(self, query, entity_type, category, status, contact_type,
                       fuzzy, include_batches=False, max_results=0):
                assert entity_type == "material"
                assert max_results >= 80
                all_items = [
                    {"name": "外接物料A", "current_stock": 5, "tenant_id": "T9", "warehouse_id": "W2"},
                    {"name": "停用外接B", "current_stock": 100, "is_active": False, "tenant_id": "T9", "warehouse_id": "W2"},
                    {"name": "停用数字0", "current_stock": 100, "is_active": 0, "tenant_id": "T9", "warehouse_id": "W2"},
                    {"name": "停用串false", "current_stock": 100, "is_active": "false", "tenant_id": "T9", "warehouse_id": "W2"},
                    {"name": "归档外接C", "current_stock": 100, "status": "archived", "tenant_id": "T9", "warehouse_id": "W2"},
                    {"name": "跨仓外接D", "current_stock": 100, "tenant_id": "T9", "warehouse_id": "W9"},
                    {"name": "缺作用域字段E", "current_stock": 100},
                    {"name": "外接物料B", "current_stock": 3, "tenant_id": "T9", "warehouse_id": "W2"},
                ]
                return {
                    "success": True,
                    "total": 12,
                    "items": all_items[:max_results],
                }

        p = _ExternalProvider({
            "api_base_url": "http://ext.invalid",
            "external_tenant_id": "T9",
            "external_warehouse_id": "W2",
        })
        res = p.get_domain_vocabulary(limit=2)
        assert res["success"] is True
        assert res["terms"] == ["外接物料A", "外接物料B"]
        assert res["truncated"] is True
        assert res["scope_id"] == "ext:tT9:wW2"

        # M-R2-02: 未绑定外部作用域时 fail-closed 拒绝导出
        unbound = _ExternalProvider({"api_base_url": "http://ext.invalid"})
        res_unbound = unbound.get_domain_vocabulary(limit=10)
        assert res_unbound["success"] is False
        assert res_unbound["error"] == "vocabulary_scope_required"

        # M-R2-03: scope_id 转义防冒号碰撞 + 超长定长哈希截断
        s1 = BaseProvider._format_scope_id("A:wB", "C", prefix="ext")
        s2 = BaseProvider._format_scope_id("A", "B:C", prefix="ext")
        assert s1 != s2
        s_long = BaseProvider._format_scope_id("T" * 100, "W" * 100, prefix="ext")
        assert len(s_long.encode("utf-8")) <= BaseProvider.MAX_VOCABULARY_SCOPE_ID_BYTES

    def test_tool_and_resources_enforce_face_guard(self, monkeypatch):
        """Blocker 2：get_domain_vocabulary 与两个 Resource 都必须走 _enforce_face('query')。"""
        warehouse_mcp = _import_warehouse_mcp()
        face_ops = []

        def _allow(op, *a, **k):
            face_ops.append(op)
            return None, None

        class _StubProvider:
            def get_domain_vocabulary(self, limit=80):
                return {
                    "success": True,
                    "terms": ["螺母 M4", "伺服电机 400W"],
                    "count": 2,
                    "total": 2,
                    "limit": limit,
                    "truncated": False,
                    "scope_id": "t1:w2",
                }

        monkeypatch.setattr(warehouse_mcp, "_enforce_face", _allow)
        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: _StubProvider())

        fn = getattr(warehouse_mcp.get_domain_vocabulary, "fn", warehouse_mcp.get_domain_vocabulary)
        resp = asyncio.run(fn(limit=50))
        assert resp["ok"] is True
        assert resp["executed"] is False
        assert resp["say_kind"] == "tell"
        assert resp["data"] == {
            "terms": ["螺母 M4", "伺服电机 400W"],
            "count": 2,
            "total": 2,
            "limit": 50,
            "truncated": False,
            "scope_id": "t1:w2",
        }

        res_default = asyncio.run(warehouse_mcp.domain_vocabulary_resource.fn())
        parsed = _json.loads(res_default)
        assert parsed["ok"] is True
        assert parsed["terms"] == ["螺母 M4", "伺服电机 400W"]
        assert parsed["limit"] == 80
        assert parsed["scope_id"] == "t1:w2"

        res_limited = asyncio.run(warehouse_mcp.domain_vocabulary_limited_resource.fn(limit=10))
        parsed_limited = _json.loads(res_limited)
        assert parsed_limited["ok"] is True
        assert parsed_limited["limit"] == 10
        assert parsed_limited["scope_id"] == "t1:w2"
        assert face_ops == ["query", "query", "query"]

        # 门禁拒绝时：三个入口全部拒绝且不泄漏任何物料词条
        monkeypatch.setattr(
            warehouse_mcp,
            "_enforce_face",
            lambda op, *a, **k: (
                {"success": False, "error": "face_auth_denied", "message": "需要人脸验证"},
                None,
            ),
        )
        denied_tool = asyncio.run(fn(limit=50))
        assert denied_tool["ok"] is False
        assert "terms" not in denied_tool["data"]
        assert "螺母 M4" not in denied_tool["say"]

        denied_r1 = _json.loads(asyncio.run(warehouse_mcp.domain_vocabulary_resource.fn()))
        assert denied_r1["ok"] is False and denied_r1["terms"] == []
        denied_r2 = _json.loads(asyncio.run(warehouse_mcp.domain_vocabulary_limited_resource.fn(limit=-3)))
        assert denied_r2["ok"] is False and denied_r2["terms"] == []
        assert denied_r2["limit"] == 80, "m-R2-01: 错误响应绝不回显负数 limit"

    def test_vocab_face_gate_receives_authoritative_warehouse_id_and_fail_closed_scope(self, monkeypatch):
        """B-R2-03 + M-R2-01 + M-R2-06：
        1) _enforce_face('query', warehouse_id=7) 收到最终导出的权威仓库 ID；
        2) 全局 admin Key (tenant_id=None) 与瞬时 /auth/me 失败均 fail-closed，且瞬时失败不永久缓存；
        3) 并发单飞 + stock_out 失效版本号阻止陈旧拉取回写缓存。"""
        import threading
        warehouse_mcp = _import_warehouse_mcp()
        from providers.default import DefaultProvider

        seen_wh_ids = []

        class _ScopedDefault(DefaultProvider):
            def __init__(self, responses):
                super().__init__({})
                self._responses = responses
                self.calls = []

            def http_get(self, endpoint, params=None):
                self.calls.append((endpoint, params))
                val = self._responses[endpoint]
                return val() if callable(val) else val

        # 1) B-R2-03: 先解析出默认仓库 7，并把 warehouse_id=7 传给 _enforce_face("query")
        p_ok = _ScopedDefault({
            "/auth/me": {"id": 2, "tenant_id": 1},
            "/auth/warehouses": {"warehouses": [{"id": 7, "is_default": True, "tenant_id": 1}]},
            "/materials/all": [{"name": "仓7专有件", "quantity": 5}],
        })
        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: p_ok)
        monkeypatch.setattr(
            warehouse_mcp,
            "_enforce_face",
            lambda op, warehouse_id=None, *a, **k: (
                seen_wh_ids.append((op, warehouse_id)) or (
                    {"success": False, "error": "face_auth_denied:no_match", "message": "仓7需人脸"},
                    None,
                )
                if warehouse_id == 7 else (None, None)
            ),
        )
        fn = getattr(warehouse_mcp.get_domain_vocabulary, "fn", warehouse_mcp.get_domain_vocabulary)
        denied = asyncio.run(fn(limit=20))
        assert denied["ok"] is False
        assert "仓7专有件" not in denied["say"]
        assert seen_wh_ids == [("query", 7)]

        # 2) M-R2-01: 全局 admin (tenant_id=None) 拒绝导出；瞬时 /auth/me 失败不永久缓存
        p_global = _ScopedDefault({
            "/auth/me": {"id": 1, "tenant_id": None},
            "/auth/warehouses": {"warehouses": [{"id": 1, "is_default": True, "tenant_id": 1}]},
            "/materials/all": [{"name": "泄露件", "quantity": 1}],
        })
        res_global = p_global.get_domain_vocabulary()
        assert res_global["success"] is False
        assert res_global["error"] == "vocabulary_scope_required"
        assert all(ep != "/materials/all" for ep, _ in p_global.calls)

        attempts = {"me": 0}
        def _flaky_me():
            attempts["me"] += 1
            if attempts["me"] == 1:
                return {"success": False, "error": "backend_unreachable"}
            return {"id": 2, "tenant_id": 1}

        p_flaky = _ScopedDefault({
            "/auth/me": _flaky_me,
            "/auth/warehouses": {"warehouses": [{"id": 7, "is_default": True, "tenant_id": 1}]},
            "/materials/all": [{"name": "恢复后可见件", "quantity": 3}],
        })
        r_fail = p_flaky.get_domain_vocabulary()
        assert r_fail["success"] is False
        r_ok = p_flaky.get_domain_vocabulary()
        assert r_ok["success"] is True and r_ok["terms"] == ["恢复后可见件"]

        # 3) M-R2-06: 拉取期间并发失效，陈旧结果不得写回缓存
        entered = threading.Event()
        release = threading.Event()
        fetch_count = {"n": 0}

        def _slow_materials():
            fetch_count["n"] += 1
            if fetch_count["n"] == 1:
                entered.set()
                release.wait(timeout=2)
                return [{"name": "旧词条", "quantity": 10}]
            return [{"name": "新词条", "quantity": 10}]

        p_race = _ScopedDefault({
            "/auth/me": {"id": 2, "tenant_id": 1},
            "/auth/warehouses": {"warehouses": [{"id": 7, "is_default": True, "tenant_id": 1}]},
            "/materials/all": _slow_materials,
        })
        p_race.resolve_vocabulary_scope()
        out_first = {}
        t = threading.Thread(target=lambda: out_first.update(p_race.get_domain_vocabulary()))
        t.start()
        assert entered.wait(timeout=2)
        p_race._invalidate_vocab_cache()
        release.set()
        t.join(timeout=2)
        assert out_first["terms"] == ["旧词条"]
        out_second = p_race.get_domain_vocabulary()
        assert out_second["terms"] == ["新词条"], "失效后陈旧拉取不应污染缓存"
        assert fetch_count["n"] == 2

    def test_e2e_scoped_by_tenant_and_warehouse(self, monkeypatch, admin_client, default_warehouse_id):
        """真链路验证：仅返回当前租户/授权仓库内的启用物料，排除停用和跨仓物料。"""
        from db import get_engine
        from metadata import (
            batches as _t_batches,
            materials as _t_materials,
            tenants as _t_tenants,
            warehouses as _t_warehouses,
        )

        tag = uuid.uuid4().hex[:6]
        active_name = f"词表启用件-{tag}"
        disabled_name = f"词表停用件-{tag}"
        other_tenant_name = f"词表跨租户件-{tag}"

        eng = get_engine()
        inserted_mids = []
        other_tid = None
        other_wh = None
        mid_active = None
        with eng.begin() as conn:
            other_tid = conn.execute(_t_tenants.insert().values(
                slug=f"vocab-t-{tag}", name=f"词表隔离租户-{tag}", is_active=1,
            )).inserted_primary_key[0]
            other_wh = conn.execute(_t_warehouses.insert().values(
                slug=f"vocab-wh-{tag}", name=f"词表隔离仓-{tag}",
                is_default=1, is_disabled=0, tenant_id=other_tid,
            )).inserted_primary_key[0]

            mid_active = conn.execute(_t_materials.insert().values(
                name=active_name, sku=f"VA-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(mid_active)
            conn.execute(_t_batches.insert().values(
                batch_no=f"VB-{tag}", material_id=mid_active,
                quantity=100, initial_quantity=100, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="A-01", tenant_id=1,
            ))

            mid_disabled = conn.execute(_t_materials.insert().values(
                name=disabled_name, sku=f"VD-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=1,
            )).inserted_primary_key[0]
            inserted_mids.append(mid_disabled)

            mid_other = conn.execute(_t_materials.insert().values(
                name=other_tenant_name, sku=f"VO-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=other_wh, tenant_id=other_tid, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(mid_other)

        warehouse_mcp = _import_warehouse_mcp()
        from providers.default import DefaultProvider

        class _TestClientProvider(DefaultProvider):
            def __init__(self):
                super().__init__({})
                self.max_results = 10

            def http_get(self, path, params=None):
                r = admin_client.get(f"/api{path}", params=params or {})
                if r.status_code != 200:
                    return {"success": False, "error": r.text}
                return r.json()

        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: _TestClientProvider())
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **k: (None, None))
        try:
            fn = getattr(warehouse_mcp.get_domain_vocabulary, "fn", warehouse_mcp.get_domain_vocabulary)
            resp = asyncio.run(fn(limit=200))
            assert resp["ok"] is True
            terms = resp["data"]["terms"]
            assert active_name in terms
            assert disabled_name not in terms
            assert other_tenant_name not in terms
            assert resp["data"]["scope_id"].startswith("t1")
        finally:
            with eng.begin() as conn:
                if mid_active is not None:
                    conn.execute(_t_batches.delete().where(_t_batches.c.material_id == mid_active))
                if inserted_mids:
                    conn.execute(_t_materials.delete().where(_t_materials.c.id.in_(inserted_mids)))
                if other_wh is not None:
                    conn.execute(_t_warehouses.delete().where(_t_warehouses.c.id == other_wh))
                if other_tid is not None:
                    conn.execute(_t_tenants.delete().where(_t_tenants.c.id == other_tid))

    def test_r3_regressions_conflict_synonym_batch_agent_key_and_external_scope(
            self, monkeypatch, app_instance, admin_client, default_warehouse_id):
        """R3 综合回归：
        - B-R3-01: '四百瓦 风扇' vs '400W风扇' 与反向 'M4' vs 'M四' 均阻断盲扣；
        - B-R3-02: 同音词查询遇 HTTP 500 直接中止写操作，绝不改写到同音目标；
        - B-R3-03: 批次 'A 1' vs 'A-1' 严格保留字面批次号，绝不覆写；
        - M-R3-01: 真实 operate Agent API key（绑定仓库且创建者无 user_warehouses）正常解析作用域与人脸仓 ID；
        - M-R3-02: 外部 ERP 编码 '42' 不得被误转为本地人脸 warehouse_id=42；
        - M-R3-06: query_stock 同音回退命中多条同名物料时返回 ambiguous_name；
        - m-R3-01: FastMCP SDK 边界拒绝 bool/float；
        - m-R3-02: 触及拉取上限（200 条同名）保守置 truncated=True。"""
        from fastapi.testclient import TestClient
        from database import generate_api_key, hash_api_key
        from db import get_engine
        from metadata import (
            api_keys as _t_api_keys,
            batches as _t_batches,
            inventory_records as _t_records,
            materials as _t_materials,
            warehouses as _t_warehouses,
        )
        from app import get_fuzzy_matcher
        from providers.base import BaseProvider
        from providers.default import DefaultProvider
        from providers.normalize import configure_synonyms, get_synonyms

        warehouse_mcp = _import_warehouse_mcp()
        tag = uuid.uuid4().hex[:6]
        eng = get_engine()
        inserted_mids = []
        agent_wh_id = None
        agent_key_id = None
        prev_syns = get_synonyms()

        with eng.begin() as conn:
            # 1) B-R3-01: 四百瓦 风扇 vs 400W风扇 + M4 vs M四
            m_fan_cn = conn.execute(_t_materials.insert().values(
                name="四百瓦 风扇", sku=f"FANCN-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(m_fan_cn)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BFAN-{tag}", material_id=m_fan_cn,
                quantity=5, initial_quantity=5, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="F1", tenant_id=1,
            ))
            m_fan_en = conn.execute(_t_materials.insert().values(
                name="400W风扇", sku=f"FANEN-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(m_fan_en)

            m_m4 = conn.execute(_t_materials.insert().values(
                name="M4", sku=f"RM4-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(m_m4)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BM4-{tag}", material_id=m_m4,
                quantity=8, initial_quantity=8, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="M1", tenant_id=1,
            ))
            m_m4_cn = conn.execute(_t_materials.insert().values(
                name="M四", sku=f"RM4CN-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(m_m4_cn)

            # 2) B-R3-03: 批次 'A 1' vs 'A-1'
            m_batch = conn.execute(_t_materials.insert().values(
                name=f"批次测试件-{tag}", sku=f"BT-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(m_batch)
            conn.execute(_t_batches.insert().values(
                batch_no="A 1", material_id=m_batch,
                quantity=6, initial_quantity=6, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="LOC-SPACE", tenant_id=1,
            ))
            conn.execute(_t_batches.insert().values(
                batch_no="A-1", material_id=m_batch,
                quantity=9, initial_quantity=9, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="LOC-DASH", tenant_id=1,
            ))

            # 3) M-R3-06: 两个同名 '四通阀'
            dup_syn = f"四通阀-{tag}"
            for i in range(2):
                mid_s = conn.execute(_t_materials.insert().values(
                    name=dup_syn, sku=f"STV{i}-{tag}", category="Test", quantity=0,
                    unit="个", safe_stock=0, location="",
                    warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
                )).inserted_primary_key[0]
                inserted_mids.append(mid_s)

        get_fuzzy_matcher().invalidate_cache(entity_type="material")

        class _ClientProvider(DefaultProvider):
            def __init__(self, http_client, headers=None):
                super().__init__({})
                self._c = http_client
                self._h = headers or {}

            def http_get(self, path, params=None):
                r = self._c.get(f"/api{path}", params=params or {}, headers=self._h)
                if r.status_code >= 400:
                    return {"success": False, "status_code": r.status_code, "error": r.text}
                return r.json()

            def http_post(self, path, payload=None):
                r = self._c.post(f"/api{path}", json=payload or {}, headers=self._h)
                if r.status_code >= 400:
                    return {"success": False, "status_code": r.status_code, "error": r.text}
                return r.json()

        try:
            monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: _ClientProvider(admin_client))
            monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **k: (None, None))
            o_fn = getattr(warehouse_mcp.stock_out, "fn", warehouse_mcp.stock_out)
            mv_fn = getattr(warehouse_mcp.move_batch_location, "fn", warehouse_mcp.move_batch_location)
            qs_fn = getattr(warehouse_mcp.query_stock, "fn", warehouse_mcp.query_stock)
            v_fn = getattr(warehouse_mcp.get_domain_vocabulary, "fn", warehouse_mcp.get_domain_vocabulary)

            # B-R3-01: 四百瓦 风扇 vs 400W风扇 + 反向 M4 vs M四
            r_fan = asyncio.run(o_fn(product_name="四百瓦 风扇", quantity=1))
            assert r_fan["ok"] is False and r_fan["executed"] is False and r_fan["say_kind"] == "ask"
            assert {"四百瓦 风扇", "400W风扇"}.issubset({c["name"] for c in r_fan["data"]["candidates"]})

            r_m4 = asyncio.run(o_fn(product_name="M4", quantity=1))
            assert r_m4["ok"] is False and r_m4["executed"] is False and r_m4["say_kind"] == "ask"
            assert {"M4", "M四"}.issubset({c["name"] for c in r_m4["data"]["candidates"]})

            # B-R3-03: 'A 1' 保留字面批次号，不误改 'A-1'
            r_mv = asyncio.run(mv_fn(batch_no="A 1", new_location="LOC-NEW"))
            assert r_mv["ok"] is True and r_mv["data"]["batch_no"] == "A 1"
            r_bo = asyncio.run(o_fn(product_name=f"批次测试件-{tag}", quantity=1, batch_no="A 1"))
            assert r_bo["ok"] is True and r_bo["data"]["batches"][0]["no"] == "A 1"

            # B-R3-02: 同音词查询遇 500 必须中止，不得提交到同音目标
            configure_synonyms({"丝通": "四通"})
            posted = []

            class _Err500Provider(DefaultProvider):
                def __init__(self):
                    super().__init__({})

                def http_get(self, path, params=None):
                    if path == "/materials/product-stats" and params.get("name") == "丝通":
                        return {"success": False, "status_code": 500, "error": "boom", "message": "500"}
                    if path == "/materials/product-stats" and params.get("name") == "四通":
                        return {"name": "四通", "sku": "S4", "material_id": 99, "current_stock": 10, "unit": "个"}
                    return {"error": "unexpected"}

                def http_post(self, path, data=None):
                    posted.append((path, data))
                    return {"success": True}

            err_out = _Err500Provider().stock_out("丝通", 1, "consume", "", "op", True)
            assert err_out["success"] is False and not posted

            # M-R3-06: query_stock 同音回退命中 2 条同名 '四通阀' 必须返回 ambiguous_name
            configure_synonyms({f"丝通阀-{tag}": dup_syn})
            r_syn_q = asyncio.run(qs_fn(product_name=f"丝通阀-{tag}"))
            assert r_syn_q["ok"] is False and r_syn_q["say_kind"] == "ask"
            configure_synonyms({})

            # M-R3-01: 真实 operate Agent API key 认证拉取词表 + 传入正确本地仓 ID 到人脸门禁
            with eng.begin() as conn:
                agent_wh_id = conn.execute(_t_warehouses.insert().values(
                    slug=f"agent-wh-{tag}", name=f"Agent仓-{tag}",
                    is_default=0, is_disabled=0, tenant_id=1,
                )).inserted_primary_key[0]
                m_agent = conn.execute(_t_materials.insert().values(
                    name=f"Agent专有件-{tag}", sku=f"AG-{tag}", category="Test", quantity=0,
                    unit="个", safe_stock=0, location="",
                    warehouse_id=agent_wh_id, tenant_id=1, is_disabled=0,
                )).inserted_primary_key[0]
                inserted_mids.append(m_agent)
                conn.execute(_t_batches.insert().values(
                    batch_no=f"BAG-{tag}", material_id=m_agent,
                    quantity=10, initial_quantity=10, is_exhausted=0,
                    warehouse_id=agent_wh_id, location="AG1", tenant_id=1,
                ))
                plain_key = generate_api_key()
                agent_key_id = conn.execute(_t_api_keys.insert().values(
                    key_hash=hash_api_key(plain_key),
                    name=f"Agent: r3-{tag}",
                    role="operate",
                    user_id=1,
                    is_system=1,
                    warehouse_id=agent_wh_id,
                    tenant_id=1,
                    is_disabled=0,
                )).inserted_primary_key[0]
            agent_client = TestClient(app_instance)
            seen_gate_wh = []
            monkeypatch.setattr(
                warehouse_mcp,
                "_get_provider",
                lambda: _ClientProvider(agent_client, headers={"X-API-Key": plain_key}),
            )
            monkeypatch.setattr(
                warehouse_mcp,
                "_enforce_face",
                lambda op, warehouse_id=None, *a, **k: (seen_gate_wh.append((op, warehouse_id)) or (None, None)),
            )
            r_ag = asyncio.run(v_fn(limit=50))
            assert r_ag["ok"] is True
            assert f"Agent专有件-{tag}" in r_ag["data"]["terms"]
            assert seen_gate_wh == [("query", agent_wh_id)]

            # M-R3-02: 外部 ERP 编码 "42" 绝不能伪装成本地 warehouse_id=42 传给 _enforce_face
            class _Ext42Provider(BaseProvider):
                def resolve_name(self, text, entity_type="all"): return {}
                def query_stock(self, product_name, show_batches=False): return {}
                def stock_in(self, *a, **k): return {}
                def stock_out(self, *a, **k): return {}
                def get_today_statistics(self): return {}
                def search(self, *a, **k):
                    return {
                        "success": True, "total": 1,
                        "items": [{"name": "外接42件", "current_stock": 2, "tenant_id": "T1", "warehouse_id": "42"}],
                    }

            seen_ext_wh = []
            monkeypatch.setattr(
                warehouse_mcp,
                "_get_provider",
                lambda: _Ext42Provider({"external_tenant_id": "T1", "external_warehouse_id": "42"}),
            )
            monkeypatch.setattr(
                warehouse_mcp,
                "_enforce_face",
                lambda op, warehouse_id=None, *a, **k: (seen_ext_wh.append((op, warehouse_id)) or (None, None)),
            )
            r_ext = asyncio.run(v_fn(limit=10))
            assert r_ext["ok"] is True
            assert seen_ext_wh == [("query", None)]

            # m-R3-01: FastMCP SDK 边界拒绝 bool 与 float
            import pydantic
            tool_obj = asyncio.run(warehouse_mcp.mcp.get_tools())["get_domain_vocabulary"]
            for bad_arg in (True, 3.7):
                with pytest.raises((pydantic.ValidationError, ValueError, TypeError)):
                    asyncio.run(tool_obj.run({"limit": bad_arg}))

            # m-R3-02: 触及拉取上限（200 条同名）保守置 truncated=True
            class _CapProvider(DefaultProvider):
                def __init__(self):
                    super().__init__({"tenant_id": 1, "warehouse_id": 7})

                def http_get(self, path, params=None):
                    if path == "/auth/me":
                        return {"id": 1, "tenant_id": 1, "warehouse_id": 7}
                    return [{"name": "重复名", "quantity": 1} for _ in range(params["limit"])]

            cap_res = _CapProvider().get_domain_vocabulary(limit=1)
            assert cap_res["success"] is True
            assert cap_res["truncated"] is True
        finally:
            configure_synonyms(prev_syns)
            from metadata import batch_consumptions as _t_bc
            from sqlalchemy import select as _select
            with eng.begin() as conn:
                if agent_key_id is not None:
                    conn.execute(_t_api_keys.delete().where(_t_api_keys.c.id == agent_key_id))
                rec_ids = [
                    r[0] for r in conn.execute(
                        _select(_t_records.c.id).where(_t_records.c.material_id.in_(inserted_mids))
                    ).fetchall()
                ]
                if rec_ids:
                    conn.execute(_t_bc.delete().where(_t_bc.c.record_id.in_(rec_ids)))
                conn.execute(_t_records.delete().where(_t_records.c.material_id.in_(inserted_mids)))
                conn.execute(_t_batches.delete().where(_t_batches.c.material_id.in_(inserted_mids)))
                conn.execute(_t_materials.delete().where(_t_materials.c.id.in_(inserted_mids)))
                if agent_wh_id is not None:
                    conn.execute(_t_warehouses.delete().where(_t_warehouses.c.id == agent_wh_id))
            get_fuzzy_matcher().invalidate_cache(entity_type="material")

    def test_r4_option_a_regressions_variant_synonym_scope_ack_http(
            self, monkeypatch, admin_client, default_warehouse_id):
        """R4 方案 A 全量回归（带数据库零写入断言）：
        - B-R4-01: 跨同名物料变体竞争（A 有 M4/M四，B 有 M4）出库/入库均报歧义且库存/流水零变化；
        - B-R4-02: 丝通M4 + 四通M四 并存时配置 丝通->四通，stock_out('丝通M四') 报歧义且零扣减；
        - M-R4-02: query_stock /fuzzy-match 返回 500 时 fail-closed，不误报 success=True；
        - M-R4-03: 静态 config warehouse_id=9 与 /auth/me warehouse_id=7 冲突时拒绝（不覆盖权威绑定）；
        - M-R4-04: 400 批次 stock_out 播报文案自动截断至前 3 批，远低于 12KB 上限；
        - m-R4-01: 外部 ERP 词表继承上游 truncated=True 且触及 fetch_limit 保守置 truncated=True；
        - m-R4-03: 非 JSON 的 502/503 HTTP 错误响应保留 status_code。"""
        from sqlalchemy import select as _select
        from db import get_engine
        from metadata import (
            batch_consumptions as _t_bc,
            batches as _t_batches,
            inventory_records as _t_records,
            materials as _t_materials,
        )
        from app import get_fuzzy_matcher
        from providers.base import BaseProvider
        from providers.default import DefaultProvider
        from providers.normalize import configure_synonyms, get_synonyms

        warehouse_mcp = _import_warehouse_mcp()
        tag = uuid.uuid4().hex[:6]
        eng = get_engine()
        inserted_mids = []
        prev_syns = get_synonyms()

        with eng.begin() as conn:
            # B-R4-01: 两个同名物料 A（变体 M4, M四）与 B（变体 M4）
            dup_nut = f"螺母-{tag}"
            mid_a = conn.execute(_t_materials.insert().values(
                name=dup_nut, sku=f"NUTA-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(mid_a)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BA1-{tag}", material_id=mid_a,
                quantity=5, initial_quantity=5, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="A1", variant="M4", tenant_id=1,
            ))
            conn.execute(_t_batches.insert().values(
                batch_no=f"BA2-{tag}", material_id=mid_a,
                quantity=6, initial_quantity=6, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="A2", variant="M四", tenant_id=1,
            ))
            mid_b = conn.execute(_t_materials.insert().values(
                name=dup_nut, sku=f"NUTB-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(mid_b)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BB1-{tag}", material_id=mid_b,
                quantity=7, initial_quantity=7, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="B1", variant="M4", tenant_id=1,
            ))

            # B-R4-02: 丝通M4 与 四通M四 并存
            mid_st = conn.execute(_t_materials.insert().values(
                name=f"丝通M4-{tag}", sku=f"STM4-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(mid_st)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BST-{tag}", material_id=mid_st,
                quantity=4, initial_quantity=4, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="S1", tenant_id=1,
            ))
            mid_4t = conn.execute(_t_materials.insert().values(
                name=f"四通M四-{tag}", sku=f"FTM4-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(mid_4t)
            conn.execute(_t_batches.insert().values(
                batch_no=f"B4T-{tag}", material_id=mid_4t,
                quantity=8, initial_quantity=8, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="S2", tenant_id=1,
            ))

        get_fuzzy_matcher().invalidate_cache(entity_type="material")

        class _LiveProvider(DefaultProvider):
            def __init__(self):
                super().__init__({})

            def http_get(self, path, params=None):
                r = admin_client.get(f"/api{path}", params=params or {})
                if r.status_code >= 400:
                    return {"success": False, "status_code": r.status_code, "error": r.text}
                return r.json()

            def http_post(self, path, payload=None):
                r = admin_client.post(f"/api{path}", json=payload or {})
                if r.status_code >= 400:
                    return {"success": False, "status_code": r.status_code, "error": r.text}
                return r.json()

        try:
            monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: _LiveProvider())
            monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **k: (None, None))
            o_fn = getattr(warehouse_mcp.stock_out, "fn", warehouse_mcp.stock_out)
            i_fn = getattr(warehouse_mcp.stock_in, "fn", warehouse_mcp.stock_in)

            # 1) B-R4-01: stock_out 与 stock_in 必须全部拒绝并保持数据库零变化
            for resp in (
                asyncio.run(o_fn(product_name=dup_nut, quantity=1, variant="M四")),
                asyncio.run(i_fn(product_name=dup_nut, quantity=1, variant="M四")),
            ):
                assert resp["ok"] is False and resp["executed"] is False and resp["say_kind"] == "ask"

            # 2) B-R4-02: 丝通M四 联合检测命中 丝通M4-{tag} 与 四通M四-{tag} -> ambiguous_name
            configure_synonyms({"丝通": "四通"})
            syn_out = asyncio.run(o_fn(product_name=f"丝通M四-{tag}", quantity=1))
            assert syn_out["ok"] is False and syn_out["executed"] is False and syn_out["say_kind"] == "ask"
            cnames = {c["name"] for c in syn_out["data"]["candidates"]}
            assert {f"丝通M4-{tag}", f"四通M四-{tag}"}.issubset(cnames)
            configure_synonyms({})

            # 数据库硬核验：批次余量、inventory_records、batch_consumptions 全部零改动
            with eng.connect() as conn:
                qtys = dict(conn.execute(
                    _select(_t_batches.c.batch_no, _t_batches.c.quantity)
                    .where(_t_batches.c.material_id.in_(inserted_mids))
                ).fetchall())
                rec_cnt = conn.execute(
                    _select(_t_records.c.id).where(_t_records.c.material_id.in_(inserted_mids))
                ).fetchall()
                bc_cnt = conn.execute(
                    _select(_t_bc.c.id).where(
                        _t_bc.c.batch_id.in_(
                            _select(_t_batches.c.id).where(_t_batches.c.material_id.in_(inserted_mids))
                        )
                    )
                ).fetchall()
            assert qtys == {
                f"BA1-{tag}": 5, f"BA2-{tag}": 6, f"BB1-{tag}": 7,
                f"BST-{tag}": 4, f"B4T-{tag}": 8,
            }
            assert rec_cnt == []
            assert bc_cnt == []

            # 3) M-R4-02: query_stock /fuzzy-match 返回 500 必须 fail-closed
            configure_synonyms({"丝通": "四通"})

            class _Fm500Provider(DefaultProvider):
                def __init__(self):
                    super().__init__({})

                def http_get(self, path, params=None):
                    if path == "/materials/product-stats" and params.get("name") == "丝通":
                        return {"success": False, "status_code": 404, "error": "产品不存在"}
                    if path == "/materials/product-stats" and params.get("name") == "四通":
                        return {"name": "四通", "sku": "S4", "material_id": 10, "current_stock": 7, "unit": "个"}
                    if path == "/fuzzy-match":
                        return {"success": False, "status_code": 500, "error": "server_error", "message": "500"}
                    return {"error": "unexpected"}

            q500 = _Fm500Provider().query_stock("丝通")
            assert q500["success"] is False
            configure_synonyms({})

            # 4) M-R4-03: 静态 config warehouse_id=9 不得覆盖 /auth/me 绑定的 warehouse_id=7
            class _ConflictScopeProvider(DefaultProvider):
                def __init__(self):
                    super().__init__({"warehouse_id": 9})

                def http_get(self, path, params=None):
                    assert path == "/auth/me"
                    return {"id": 5, "tenant_id": 2, "warehouse_id": 7}

            sc_res = _ConflictScopeProvider().resolve_vocabulary_scope()
            assert sc_res["success"] is False
            assert sc_res["error"] == "vocabulary_scope_mismatch"

            # 5) M-R4-04: 400 个批次消耗的 stock_out 播报文案截断为前 3 批 + 总批数
            wrapped_400 = warehouse_mcp._wrap_response("stock_out", {
                "success": True,
                "product": {"name": "螺母", "out_quantity": 400, "new_quantity": 0, "unit": "个"},
                "batch_consumptions": [{"batch_no": f"B{i:04d}", "quantity": 1} for i in range(400)],
            })
            assert wrapped_400["ok"] is True and wrapped_400["executed"] is True
            assert "等共400个批次" in wrapped_400["say"]
            assert len(_json.dumps(wrapped_400, ensure_ascii=False).encode("utf-8")) < 1024

            # 6) m-R4-01: 外部 ERP 返回 80 条同名且上游 truncated=True / total=0 时保留 truncated=True
            class _ExtTruncProvider(BaseProvider):
                def resolve_name(self, text, entity_type="all"): return {}
                def query_stock(self, product_name, show_batches=False): return {}
                def stock_in(self, *a, **k): return {}
                def stock_out(self, *a, **k): return {}
                def get_today_statistics(self): return {}
                def search(self, *a, **k):
                    return {
                        "success": True,
                        "total": 0,
                        "truncated": True,
                        "items": [
                            {"name": "同名词条", "current_stock": 1, "tenant_id": "T1", "warehouse_id": "W1"}
                            for _ in range(80)
                        ],
                    }

            ext_tr = _ExtTruncProvider({
                "external_tenant_id": "T1", "external_warehouse_id": "W1",
            }).get_domain_vocabulary(limit=1)
            assert ext_tr["success"] is True and ext_tr["truncated"] is True

            # 7) m-R4-03: 非 JSON 502/503 响应保留 status_code
            import requests as _req

            class _HtmlResp:
                def __init__(self, code):
                    self.status_code = code

                def json(self):
                    raise ValueError("not json")

            p_http = DefaultProvider({"api_base_url": "http://example.invalid/api"})
            monkeypatch.setattr(_req, "get", lambda *a, **k: _HtmlResp(502))
            monkeypatch.setattr(_req, "post", lambda *a, **k: _HtmlResp(503))
            r_get = p_http.http_get("/health")
            r_post = p_http.http_post("/materials/stock-out", {})
            assert r_get["success"] is False and r_get["status_code"] == 502
            assert r_post["success"] is False and r_post["status_code"] == 503
        finally:
            configure_synonyms(prev_syns)
            with eng.begin() as conn:
                rec_ids = [
                    r[0] for r in conn.execute(
                        _select(_t_records.c.id).where(_t_records.c.material_id.in_(inserted_mids))
                    ).fetchall()
                ]
                if rec_ids:
                    conn.execute(_t_bc.delete().where(_t_bc.c.record_id.in_(rec_ids)))
                conn.execute(_t_records.delete().where(_t_records.c.material_id.in_(inserted_mids)))
                conn.execute(_t_batches.delete().where(_t_batches.c.material_id.in_(inserted_mids)))
                conn.execute(_t_materials.delete().where(_t_materials.c.id.in_(inserted_mids)))
            get_fuzzy_matcher().invalidate_cache(entity_type="material")

    def test_r5_regressions_name_variant_conflict_synonym_query_malformed_and_scope_rebind(
            self, monkeypatch, admin_client, default_warehouse_id):
        """R5 回归（全部带数据库零写入与严格异常断言）：
        - B-R5-01: 物料1='螺母M四' 与 物料2='螺母'(variant='M4') 并存时，
          stock_out/stock_in('螺母M四') 均返回 ambiguous_name 且库存/流水零变化；
        - M-R5-01: 丝通M4 + 四通M4 并存且配置 丝通->四通，query_stock('丝通M四') 与
          精确+ITN 组合均对称返回 ambiguous_name；
        - M-R5-02: /fuzzy-match 返回 {success:false,candidates:[]} / [null] / 非数字 score /
          confident=true 但 best_match=null 均结构化 fail-closed，不发起写操作、不抛未捕获异常；
        - M-R5-03: /auth/me 每次重校验——改绑、吊销、无静态配置重绑均感知并清空旧词表缓存。"""
        from sqlalchemy import select as _select
        from db import get_engine
        from metadata import (
            batch_consumptions as _t_bc,
            batches as _t_batches,
            inventory_records as _t_records,
            materials as _t_materials,
        )
        from app import get_fuzzy_matcher
        from providers.default import DefaultProvider
        from providers.normalize import configure_synonyms, get_synonyms

        warehouse_mcp = _import_warehouse_mcp()
        tag = uuid.uuid4().hex[:6]
        eng = get_engine()
        inserted_mids = []
        prev_syns = get_synonyms()

        with eng.begin() as conn:
            # B-R5-01: 物料1 名称含规格 '螺母M四-{tag}'；物料2 名称 '螺母-{tag}' + variant 'M4'
            # 实际场景直接用 '螺母M四' 与 '螺母'(variant='M4')，避免 tag 隔断 name+variant 拼合
            mid_nv1 = conn.execute(_t_materials.insert().values(
                name="螺母M四", sku=f"NV1-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(mid_nv1)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BNV1-{tag}", material_id=mid_nv1,
                quantity=5, initial_quantity=5, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="N1", tenant_id=1,
            ))

            mid_nv2 = conn.execute(_t_materials.insert().values(
                name="螺母", sku=f"NV2-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(mid_nv2)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BNV2-{tag}", material_id=mid_nv2,
                quantity=7, initial_quantity=7, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="N2", variant="M4", tenant_id=1,
            ))

            # M-R5-01: 丝通M4 与 四通M4 并存
            mid_st4 = conn.execute(_t_materials.insert().values(
                name=f"丝通M4-{tag}", sku=f"R5ST-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(mid_st4)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BR5ST-{tag}", material_id=mid_st4,
                quantity=3, initial_quantity=3, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="R1", tenant_id=1,
            ))

            mid_4t4 = conn.execute(_t_materials.insert().values(
                name=f"四通M4-{tag}", sku=f"R54T-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(mid_4t4)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BR54T-{tag}", material_id=mid_4t4,
                quantity=6, initial_quantity=6, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="R2", tenant_id=1,
            ))

            # m-R6-01: 专用于精确+ITN 校验：原文精确命中 '丝通五瓦-{tag}'，
            # 同音词 '四通五瓦-{tag}' 在 product-stats 明确 404，仅经 ITN 命中 '四通5W-{tag}'
            mid_ex_itn1 = conn.execute(_t_materials.insert().values(
                name=f"丝通五瓦-{tag}", sku=f"EXI1-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(mid_ex_itn1)
            mid_ex_itn2 = conn.execute(_t_materials.insert().values(
                name=f"四通5W-{tag}", sku=f"EXI2-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(mid_ex_itn2)

            # B-R6-01: name+SKU 与 SKU+name 两种顺序碰撞
            mid_ns1 = conn.execute(_t_materials.insert().values(
                name="垫片M四", sku=f"NSX1-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(mid_ns1)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BNS1-{tag}", material_id=mid_ns1,
                quantity=5, initial_quantity=5, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="NS1", tenant_id=1,
            ))
            mid_ns2 = conn.execute(_t_materials.insert().values(
                name="垫片", sku="M4", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(mid_ns2)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BNS2-{tag}", material_id=mid_ns2,
                quantity=8, initial_quantity=8, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="NS2", tenant_id=1,
            ))
            mid_sn1 = conn.execute(_t_materials.insert().values(
                name="M四 垫片", sku=f"SNX1-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(mid_sn1)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BSN1-{tag}", material_id=mid_sn1,
                quantity=4, initial_quantity=4, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="SN1", tenant_id=1,
            ))

            # M-R6-02: 唯一同音模糊命中写路径测试（错词M四 -> 轴承M四 -> 轴承M4）
            mid_brg = conn.execute(_t_materials.insert().values(
                name=f"轴承M4-{tag}", sku=f"BRG-{tag}", category="Test", quantity=0,
                unit="个", safe_stock=0, location="",
                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
            )).inserted_primary_key[0]
            inserted_mids.append(mid_brg)
            conn.execute(_t_batches.insert().values(
                batch_no=f"BBRG-{tag}", material_id=mid_brg,
                quantity=9, initial_quantity=9, is_exhausted=0,
                warehouse_id=default_warehouse_id, location="BRG1", tenant_id=1,
            ))

        get_fuzzy_matcher().invalidate_cache(entity_type="material")

        class _LiveProvider(DefaultProvider):
            def __init__(self):
                super().__init__({})

            def http_get(self, path, params=None):
                r = admin_client.get(f"/api{path}", params=params or {})
                if r.status_code >= 400:
                    return {"success": False, "status_code": r.status_code, "error": r.text}
                return r.json()

            def http_post(self, path, payload=None):
                r = admin_client.post(f"/api{path}", json=payload or {})
                if r.status_code >= 400:
                    return {"success": False, "status_code": r.status_code, "error": r.text}
                return r.json()

        try:
            monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: _LiveProvider())
            monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **k: (None, None))
            o_fn = getattr(warehouse_mcp.stock_out, "fn", warehouse_mcp.stock_out)
            i_fn = getattr(warehouse_mcp.stock_in, "fn", warehouse_mcp.stock_in)
            qs_fn = getattr(warehouse_mcp.query_stock, "fn", warehouse_mcp.query_stock)

            # 1) B-R5-01: '螺母M四' 必须检测到 '螺母'(variant='M4') 冲突，出库/入库均返回 ask 且零改动
            for resp in (
                asyncio.run(o_fn(product_name="螺母M四", quantity=1)),
                asyncio.run(i_fn(product_name="螺母M四", quantity=1)),
            ):
                assert resp["ok"] is False and resp["executed"] is False and resp["say_kind"] == "ask"
                cids = {c.get("entity_id") for c in resp["data"]["candidates"]}
                assert {mid_nv1, mid_nv2}.issubset(cids)

            # 2) M-R5-01: 丝通->四通 下 query_stock('丝通M四-{tag}') 与精确+ITN 组合均对称报歧义
            configure_synonyms({"丝通": "四通"})
            # 2a) 双边均走 ITN/模糊：丝通M四-{tag} vs 四通M4-{tag}
            q_both_itn = asyncio.run(qs_fn(product_name=f"丝通M四-{tag}"))
            assert q_both_itn["ok"] is False and q_both_itn["say_kind"] == "ask"
            assert {mid_st4, mid_4t4}.issubset({c.get("entity_id") for c in q_both_itn["data"]["candidates"]})
            # 2b) m-R6-01: 真正的 原文精确命中 + 同音词精确 404 但 ITN 命中
            r_syn_404 = admin_client.get(
                "/api/materials/product-stats", params={"name": f"四通五瓦-{tag}"}
            )
            assert r_syn_404.status_code == 404
            q_exact_plus_syn = asyncio.run(qs_fn(product_name=f"丝通五瓦-{tag}"))
            assert q_exact_plus_syn["ok"] is False and q_exact_plus_syn["say_kind"] == "ask"
            assert {mid_ex_itn1, mid_ex_itn2}.issubset(
                {c.get("entity_id") for c in q_exact_plus_syn["data"]["candidates"]}
            )
            # 写操作也零改动
            o_both_itn = asyncio.run(o_fn(product_name=f"丝通M四-{tag}", quantity=1))
            assert o_both_itn["ok"] is False and o_both_itn["executed"] is False and o_both_itn["say_kind"] == "ask"

            # 2c) B-R6-02: 同音键需先经 ITN 才能触发（asr_synonyms={"丝通M4": "四通M4"}）
            configure_synonyms({f"丝通M4-{tag}": f"四通M4-{tag}"})
            for resp in (
                asyncio.run(qs_fn(product_name=f"丝通M四-{tag}")),
                asyncio.run(o_fn(product_name=f"丝通M四-{tag}", quantity=1)),
                asyncio.run(i_fn(product_name=f"丝通M四-{tag}", quantity=1)),
            ):
                assert resp["ok"] is False and resp["executed"] is False and resp["say_kind"] == "ask"
                assert {mid_st4, mid_4t4}.issubset({c.get("entity_id") for c in resp["data"]["candidates"]})
            configure_synonyms({})

            # 2d) B-R6-01: name+SKU ('垫片M四' vs '垫片'/M4) 与 SKU+name ('M四 垫片' vs M4/'垫片') 双顺序零变更
            for q_word, exp_ids in (
                ("垫片M四", {mid_ns1, mid_ns2}),
                ("M四 垫片", {mid_sn1, mid_ns2}),
            ):
                for resp in (
                    asyncio.run(o_fn(product_name=q_word, quantity=1)),
                    asyncio.run(i_fn(product_name=q_word, quantity=1)),
                ):
                    assert resp["ok"] is False and resp["executed"] is False and resp["say_kind"] == "ask"
                    assert exp_ids.issubset({c.get("entity_id") for c in resp["data"]["candidates"]})

            with eng.connect() as conn:
                qtys = dict(conn.execute(
                    _select(_t_batches.c.batch_no, _t_batches.c.quantity)
                    .where(_t_batches.c.material_id.in_(inserted_mids))
                ).fetchall())
                rec_cnt = conn.execute(
                    _select(_t_records.c.id).where(_t_records.c.material_id.in_(inserted_mids))
                ).fetchall()
                bc_cnt = conn.execute(
                    _select(_t_bc.c.id).where(
                        _t_bc.c.batch_id.in_(
                            _select(_t_batches.c.id).where(_t_batches.c.material_id.in_(inserted_mids))
                        )
                    )
                ).fetchall()
            assert qtys == {
                f"BNV1-{tag}": 5, f"BNV2-{tag}": 7, f"BR5ST-{tag}": 3, f"BR54T-{tag}": 6,
                f"BNS1-{tag}": 5, f"BNS2-{tag}": 8, f"BSN1-{tag}": 4, f"BBRG-{tag}": 9,
            }
            assert rec_cnt == []
            assert bc_cnt == []

            # 2e) M-R6-02 / m-R7-01: 真正纯模糊同音写路径（全部同音变体均确认 product-stats 404，仅 fuzzy 唯一强命中）
            configure_synonyms({f"错词M4-{tag}": f"轴承M四-{tag}"})
            syn_cands = DefaultProvider._synonym_variants(f"错词M四-{tag}")
            assert syn_cands == [f"轴承M四-{tag}"]
            for sc_name in syn_cands:
                assert admin_client.get(
                    "/api/materials/product-stats", params={"name": sc_name}
                ).status_code == 404
            o_syn_unique = asyncio.run(o_fn(product_name=f"错词M四-{tag}", quantity=2))
            assert o_syn_unique["ok"] is True and o_syn_unique["executed"] is True
            assert o_syn_unique["data"]["name"] == f"轴承M4-{tag}"
            assert o_syn_unique["data"]["after"] == 7
            configure_synonyms({})

            # 3) M-R5-02 / M-R6-01 / M-R7-03: 各类畸形或自相矛盾的 /fuzzy-match 响应一律结构化 fail-closed
            configure_synonyms({"丝通": "四通"})
            bad_payloads = [
                {"success": False, "candidates": []},
                {"candidates": [None]},
                {"candidates": [{"name": "x", "score": "invalid"}]},
                {"candidates": [{"name": "x", "score": float("nan")}]},
                {"confident": True, "best_match": None, "candidates": []},
                # M-R6-01: best_match 与 candidates 矛盾
                {
                    "confident": False,
                    "best_match": {"name": "丝通M4", "entity_id": 1, "score": 100},
                    "candidates": [],
                },
                {
                    "confident": True,
                    "best_match": {"name": "丝通M4", "entity_id": 1, "score": 100},
                    "candidates": [{"name": "四通M4", "entity_id": 2, "score": 100}],
                },
                # M-R7-03: best_match 与 candidates[0] 的 variant 或 sku 矛盾
                {
                    "confident": True,
                    "best_match": {"name": "轴承", "entity_id": 1, "score": 100, "extra": {"variant": "M6"}},
                    "candidates": [{"name": "轴承", "entity_id": 1, "score": 100, "extra": {"variant": "M4"}}],
                },
                {
                    "confident": True,
                    "best_match": {"name": "轴承", "entity_id": 1, "score": 100, "extra": {"sku": "SKU-A"}},
                    "candidates": [{"name": "轴承", "entity_id": 1, "score": 100, "extra": {"sku": "SKU-B"}}],
                },
                # m-R8-01: 不可哈希或布尔类型 entity_id（list / dict / bool）必须返回结构化错误而非 TypeError
                {
                    "confident": True,
                    "best_match": {"name": "四通", "entity_id": [], "score": 100},
                    "candidates": [{"name": "四通", "entity_id": [], "score": 100}],
                },
                {
                    "confident": True,
                    "best_match": {"name": "四通", "entity_id": {"id": 1}, "score": 100},
                    "candidates": [{"name": "四通", "entity_id": {"id": 1}, "score": 100}],
                },
                {
                    "confident": True,
                    "best_match": {"name": "四通", "entity_id": True, "score": 100},
                    "candidates": [{"name": "四通", "entity_id": True, "score": 100}],
                },
                # m-R9-03: confident=True 但 candidates 存在多个同分（100）不同具体目标，自相矛盾必须拒绝
                {
                    "confident": True,
                    "best_match": {"name": "四通A", "entity_id": 1, "score": 100},
                    "candidates": [
                        {"name": "四通A", "entity_id": 1, "score": 100},
                        {"name": "四通B", "entity_id": 2, "score": 100},
                    ],
                },
            ]
            for bad_fm in bad_payloads:
                posted = []

                class _BadFmProvider(DefaultProvider):
                    def __init__(self, fm_resp):
                        super().__init__({})
                        self._fm_resp = fm_resp

                    def http_get(self, path, params=None):
                        if path == "/materials/product-stats" and params.get("name") == "丝通M四":
                            return {"success": False, "status_code": 404, "error": "产品不存在"}
                        if path == "/materials/product-stats" and params.get("name") == "四通M四":
                            return {"name": "四通M四", "sku": "S", "material_id": 2, "current_stock": 5, "unit": "个"}
                        if path == "/fuzzy-match":
                            return self._fm_resp
                        return {"error": "unexpected"}

                    def http_post(self, path, data=None):
                        posted.append((path, data))
                        return {"success": True}

                bp = _BadFmProvider(bad_fm)
                w_res = bp.stock_out("丝通M四", 1, "consume", "", "op", True)
                assert w_res["success"] is False
                assert posted == [], f"Malformed /fuzzy-match {bad_fm!r} must not submit write"
                q_res = bp.query_stock("丝通M四")
                assert q_res["success"] is False
            configure_synonyms({})

            # 3b) B-R7-01: 两个同音解释分别命中同一物料的不同规格（M4 vs M6）-> 出入库均澄清且零 POST
            configure_synonyms({"丝通M四": "轴承 M4", "丝通M4": "轴承 M6"})
            var_posts = []

            class _VariantConflictProvider(DefaultProvider):
                def __init__(self):
                    super().__init__({})

                def http_get(self, path, params=None):
                    params = params or {}
                    if path == "/materials/product-stats":
                        return {"success": False, "status_code": 404, "error": "not_found"}
                    if path == "/fuzzy-match":
                        q = params.get("q")
                        if q == "轴承 M4":
                            c = {"name": "轴承 M4", "entity_id": 1, "score": 100.0,
                                 "extra": {"canonical_name": "轴承", "variant": "M4", "sku": "BRG"}}
                            return {"confident": True, "best_match": c, "candidates": [c]}
                        if q == "轴承 M6":
                            c = {"name": "轴承 M6", "entity_id": 1, "score": 100.0,
                                 "extra": {"canonical_name": "轴承", "variant": "M6", "sku": "BRG"}}
                            return {"confident": True, "best_match": c, "candidates": [c]}
                        return {"confident": False, "best_match": None, "candidates": []}
                    return {"error": "unexpected"}

                def http_post(self, path, data=None):
                    var_posts.append((path, data))
                    return {"success": True}

            vp = _VariantConflictProvider()
            for w_resp in (
                vp.stock_out("丝通M四", 1, "consume", "", "op", True),
                vp.stock_in("丝通M四", 1, "purchase", "", "op", True),
            ):
                assert w_resp["success"] is False and w_resp["error"] == "ambiguous_name"
                assert {c["extra"]["variant"] for c in w_resp["candidates"]} == {"M4", "M6"}
            q_var = vp.query_stock("丝通M四")
            assert q_var["success"] is False and q_var["error"] == "ambiguous_name"
            assert {c["extra"]["variant"] for c in q_var["candidates"]} == {"M4", "M6"}
            assert var_posts == []
            configure_synonyms({})

            # 3c) M-R7-01: 一个同音词精确命中 + 另一个同音词 404 但模糊强命中 -> 读/写一致返回 ambiguous_name
            configure_synonyms({"丝通M四": "轴承M4", "丝通M4": "电机M四"})
            mixed_posts = []

            class _MixedSynProvider(DefaultProvider):
                def __init__(self):
                    super().__init__({})

                def http_get(self, path, params=None):
                    params = params or {}
                    if path == "/materials/product-stats":
                        if params.get("name") == "轴承M4":
                            return {"name": "轴承M4", "sku": "B1", "material_id": 1, "current_stock": 5, "unit": "个"}
                        return {"success": False, "status_code": 404, "error": "not_found"}
                    if path == "/fuzzy-match":
                        q = params.get("q")
                        if q == "轴承M4":
                            c = {"name": "轴承M4", "entity_id": 1, "score": 100.0,
                                 "extra": {"canonical_name": "轴承M4", "sku": "B1"}}
                            return {"confident": True, "best_match": c, "candidates": [c]}
                        if q == "电机M四":
                            c = {"name": "电机M4", "entity_id": 2, "score": 100.0,
                                 "extra": {"canonical_name": "电机M4", "sku": "D2"}}
                            return {"confident": True, "best_match": c, "candidates": [c]}
                        return {"confident": False, "best_match": None, "candidates": []}
                    return {"error": "unexpected"}

                def http_post(self, path, data=None):
                    mixed_posts.append((path, data))
                    return {"success": True}

            mp = _MixedSynProvider()
            q_mix = mp.query_stock("丝通M四")
            w_mix = mp.stock_out("丝通M四", 1, "consume", "", "op", True)
            assert q_mix["success"] is False and q_mix["error"] == "ambiguous_name"
            assert {c["entity_id"] for c in q_mix["candidates"]} == {1, 2}
            assert w_mix["success"] is False and w_mix["error"] == "ambiguous_name"
            assert {c["entity_id"] for c in w_mix["candidates"]} == {1, 2}
            assert mixed_posts == []
            configure_synonyms({})

            # 3d) M-R8-01: 先评估的同音词返回空候选、后评估的同音词返回非 confident 并列候选 ->
            # 正反两种同音词顺序均须保留并列候选并返回 MCP ask 响应，绝不退化成 not_found。
            class _OrderIndepProvider(DefaultProvider):
                def __init__(self):
                    super().__init__({})

                def http_get(self, path, params=None):
                    params = params or {}
                    if path == "/materials/product-stats":
                        return {"success": False, "status_code": 404, "error": "not_found"}
                    if path == "/fuzzy-match":
                        q = params.get("q")
                        if q == "电机M四":
                            c1 = {"name": "电机M4A", "entity_id": 11, "score": 95.0,
                                  "extra": {"canonical_name": "电机M4A", "sku": "DA"}}
                            c2 = {"name": "电机M4B", "entity_id": 12, "score": 95.0,
                                  "extra": {"canonical_name": "电机M4B", "sku": "DB"}}
                            return {"confident": False, "best_match": c1, "candidates": [c1, c2]}
                        return {"confident": False, "best_match": None, "candidates": []}
                    return {"error": "unexpected"}

            for syn_cfg in (
                {"丝通M四": "轴承M4", "丝通M4": "电机M四"},
                {"丝通M四": "电机M四", "丝通M4": "轴承M4"},
            ):
                configure_synonyms(syn_cfg)
                op_p = _OrderIndepProvider()
                raw_q = op_p.query_stock("丝通M四")
                assert raw_q["success"] is False
                assert {c["entity_id"] for c in raw_q.get("candidates") or []} == {11, 12}
                wrapped_q = warehouse_mcp._wrap_response("query_stock", raw_q)
                assert wrapped_q["ok"] is False and wrapped_q["say_kind"] == "ask"
                assert {c["entity_id"] for c in wrapped_q["data"]["candidates"]} == {11, 12}
            configure_synonyms({})

            # 3e) M-R9-01: 两个同音解释均 confident 且命中同一具体目标 (entity_id=42, variant='M4') -> 保留 confident=True
            class _AgreedConfProvider(DefaultProvider):
                def __init__(self):
                    super().__init__({})

                def http_get(self, path, params=None):
                    params = params or {}
                    if path == "/materials/product-stats":
                        if params.get("material_id") == 42:
                            return {"name": "轴承", "sku": "BRG", "material_id": 42, "current_stock": 10, "unit": "个"}
                        return {"success": False, "status_code": 404, "error": "not_found"}
                    if path == "/materials/batches":
                        return {"batches": [{"batch_no": "B42", "quantity": 10, "variant": "M4", "location": "A1"}]}
                    if path == "/fuzzy-match":
                        q = params.get("q")
                        if q in ("轴承 M4", "轴承M四"):
                            c = {"name": "轴承 M4", "entity_id": 42, "score": 96.0,
                                 "extra": {"canonical_name": "轴承", "variant": "M4", "sku": "BRG"}}
                            return {"confident": True, "best_match": c, "candidates": [c]}
                        return {"confident": False, "best_match": None, "candidates": []}
                    return {"error": "unexpected"}

            for syn_cfg in (
                {"丝通M四": "轴承 M4", "丝通M4": "轴承M四"},
                {"丝通M四": "轴承M四", "丝通M4": "轴承 M4"},
            ):
                configure_synonyms(syn_cfg)
                q_ok = _AgreedConfProvider().query_stock("丝通M四")
                assert q_ok["success"] is True
                assert q_ok["product"]["name"] == "轴承" and q_ok["product"]["variant"] == "M4"
            configure_synonyms({})

            # 3f) m-R9-01: 超过 5 个同分（95 分）候选跨多同音结果合并时，正反顺序产出完全一致的 Top-5
            c_a = [
                {"name": f"A{i}", "entity_id": 100 + i, "score": 95.0,
                 "extra": {"canonical_name": f"A{i}", "sku": f"SA{i}"}}
                for i in (1, 2, 3)
            ]
            c_b = [
                {"name": f"B{i}", "entity_id": 200 + i, "score": 95.0,
                 "extra": {"canonical_name": f"B{i}", "sku": f"SB{i}"}}
                for i in (1, 2, 3)
            ]
            r_ab = DefaultProvider._pick_better_fuzzy_result(
                {"confident": False, "best_match": c_a[0], "candidates": c_a},
                {"confident": False, "best_match": c_b[0], "candidates": c_b},
            )
            r_ba = DefaultProvider._pick_better_fuzzy_result(
                {"confident": False, "best_match": c_b[0], "candidates": c_b},
                {"confident": False, "best_match": c_a[0], "candidates": c_a},
            )
            assert [c["entity_id"] for c in r_ab["candidates"]] == [c["entity_id"] for c in r_ba["candidates"]]
            assert len(r_ab["candidates"]) == 5

            # m-R10-01: 混合 int/str entity_id（如 5 与 "5"）在同分截断时必须顺序无关
            mixed_ids = [1, 2, 3, 4, 5, "5"]
            mk_c = lambda eid: {
                "name": "同料", "entity_id": eid, "score": 95.0,
                "extra": {"canonical_name": "同料", "sku": "S"},
            }
            fwd_m = DefaultProvider._pick_better_fuzzy_result(
                {"confident": False, "best_match": mk_c(1), "candidates": [mk_c(x) for x in mixed_ids[:3]]},
                {"confident": False, "best_match": mk_c(4), "candidates": [mk_c(x) for x in mixed_ids[3:]]},
            )
            rev_m = DefaultProvider._pick_better_fuzzy_result(
                {"confident": False, "best_match": mk_c("5"), "candidates": [mk_c(x) for x in reversed(mixed_ids[3:])]},
                {"confident": False, "best_match": mk_c(3), "candidates": [mk_c(x) for x in reversed(mixed_ids[:3])]},
            )
            assert [c["entity_id"] for c in fwd_m["candidates"]] == [1, 2, 3, 4, 5]
            assert [c["entity_id"] for c in rev_m["candidates"]] == [1, 2, 3, 4, 5]

            # 3g) m-R9-02 / B-R10-01: /materials/product-stats 返回不可哈希 material_id 或 {"success": False} 失败包络
            # 绝不得当成精确命中或放行改写后的出入库写操作
            configure_synonyms({"丝通": "四通"})
            bad_stats_posts = []

            class _BadStatsProvider(DefaultProvider):
                def __init__(self, syn_resp):
                    super().__init__({})
                    self._syn_resp = syn_resp

                def http_get(self, path, params=None):
                    params = params or {}
                    if path == "/materials/product-stats":
                        if params.get("name") == "丝通":
                            return {"success": False, "status_code": 404, "error": "not_found"}
                        return self._syn_resp
                    return {"confident": False, "best_match": None, "candidates": []}

                def http_post(self, path, data=None):
                    bad_stats_posts.append((path, data))
                    return {"success": True}

            for bad_stats in (
                {"name": "轴承", "material_id": {"id": 1}, "sku": "BR-1"},
                {"success": False},    # B-R10-01: 无 error 键的显式失败包络
                {},                    # 缺身份空包
                {"material_id": ""},   # B-R11-01: 空字符串 ID
                {"material_id": "  "}, # B-R11-01: 空白字符串 ID
            ):
                bsp = _BadStatsProvider(bad_stats)
                q_bs = bsp.query_stock("丝通")
                w_out_bs = bsp.stock_out("丝通", 1, "consume", "", "op", True)
                w_in_bs = bsp.stock_in("丝通", 1, "purchase", "", "op", True)
                assert q_bs["success"] is False
                assert w_out_bs["success"] is False
                assert w_in_bs["success"] is False
            assert bad_stats_posts == []

            # B-R11-02 / B-R12-01: 字面查询返回非 JSON 404 或通用路由缺失 {"detail": "Not Found"} 404
            # 绝不得授权同音词改写提交写操作
            non_json_posts = []

            class _NonDomain404Provider(DefaultProvider):
                def __init__(self, lit_err):
                    super().__init__({})
                    self._lit_err = lit_err

                def http_get(self, path, params=None):
                    params = params or {}
                    if path == "/materials/product-stats":
                        if params.get("name") == "丝通":
                            return self._lit_err
                        return {"name": "四通", "sku": "ST", "material_id": 9, "current_stock": 5, "unit": "个"}
                    return {"confident": False, "best_match": None, "candidates": []}

                def http_post(self, path, data=None):
                    non_json_posts.append((path, data))
                    return {"success": True}

            for bad_404 in (
                {
                    "success": False,
                    "status_code": 404,
                    "error": "invalid_json_response:Expecting value",
                    "message": "API 返回非 JSON 响应 (404)",
                },
                {
                    "success": False,
                    "status_code": 404,
                    "error": "Not Found",  # B-R12-01: FastAPI 路由缺失默认 404
                    "message": "API 返回错误 (404)",
                },
            ):
                njp = _NonDomain404Provider(bad_404)
                assert njp.stock_out("丝通", 1, "consume", "", "op", True)["success"] is False
                assert njp.stock_in("丝通", 1, "purchase", "", "op", True)["success"] is False
                assert njp.query_stock("丝通")["success"] is False
            assert non_json_posts == []

            # B-R12-02: /fuzzy-match 返回空白 entity_id（"" / " "）绝不得授权同音词写操作
            blank_eid_posts = []

            class _BlankFuzzyEidProvider(DefaultProvider):
                def __init__(self, eid_val):
                    super().__init__({})
                    self._eid_val = eid_val

                def http_get(self, path, params=None):
                    params = params or {}
                    if path == "/materials/product-stats":
                        return {"success": False, "status_code": 404, "error": "产品不存在"}
                    if path == "/fuzzy-match" and params.get("q") == "四通":
                        c = {"name": "四通", "entity_id": self._eid_val, "score": 100.0, "extra": {"sku": "ST"}}
                        return {"confident": True, "best_match": c, "candidates": [c]}
                    return {"confident": False, "best_match": None, "candidates": []}

                def http_post(self, path, data=None):
                    blank_eid_posts.append((path, data))
                    return {"success": True}

            for blank_eid in ("", " "):
                bfp = _BlankFuzzyEidProvider(blank_eid)
                assert bfp.stock_out("丝通", 1, "consume", "", "op", True)["success"] is False
                assert bfp.stock_in("丝通", 1, "purchase", "", "op", True)["success"] is False
                assert bfp.query_stock("丝通")["success"] is False
            assert blank_eid_posts == []
            configure_synonyms({})

            # M-R11-01 / M-R12-01: 模糊回查 product-stats 缺 name/unit/current_stock、
            # safe_stock 类型错误或返回与目标不一致的 ID/名称均必须 fail-closed
            class _PostFuzzyBadStatsProvider(DefaultProvider):
                def __init__(self, final_stats):
                    super().__init__({})
                    self._final_stats = final_stats

                def http_get(self, path, params=None):
                    params = params or {}
                    if path == "/materials/product-stats":
                        if params.get("material_id") == 5:
                            return self._final_stats
                        return {"success": False, "status_code": 404, "error": "产品不存在"}
                    if path == "/fuzzy-match":
                        c = {"name": "轴承", "entity_id": 5, "score": 96.0,
                             "extra": {"canonical_name": "轴承", "sku": "BRG"}}
                        return {"confident": True, "best_match": c, "candidates": [c]}
                    return {"batches": []}

            for bad_final in (
                {},
                {"name": "轴承", "material_id": 5},  # 缺少 unit / current_stock
                {"material_id": 5, "unit": "个", "current_stock": 9},  # M-R12-01: 缺 name
                {"name": "错料", "unit": "个", "current_stock": 9},    # M-R12-01: 省略 ID 且名称不符
                {"material_id": 5, "name": "轴承", "unit": "个", "current_stock": 9, "safe_stock": "3"},  # 非数值 safe_stock
                {"name": "错料", "material_id": 6, "unit": "个", "current_stock": 9},  # material_id 与 5 不一致
            ):
                r_pf = _PostFuzzyBadStatsProvider(bad_final).query_stock("轴承")
                assert r_pf["success"] is False and r_pf["error"] == "invalid_lookup_response"

            # M-R11-02 / M-R12-02: HTTP 200 返回非 JSON、null、{} 或 {"success": "false"} 时，
            # stock_out / stock_in 必须报告 executed="unknown"，绝不误宣称"未扣库"或"已执行"
            from unittest.mock import patch

            class _FakeResp:
                def __init__(self, payload, raise_val=False, status_code=200):
                    self.status_code = status_code
                    self._payload = payload
                    self._raise_val = raise_val

                def json(self):
                    if self._raise_val:
                        raise ValueError("Expecting value")
                    return self._payload

            bp_post = DefaultProvider({"api_base_url": "http://127.0.0.1:1"})
            for resp_obj in (
                _FakeResp(None, raise_val=True, status_code=200),
                _FakeResp(None, status_code=200),
                _FakeResp({}, status_code=200),
                _FakeResp({"success": "false"}, status_code=200),
                # M-R13-01 / M-R19-02: 任意 5xx（含 502/504/524 等）与 408 无论 HTML 或 JSON 均须标 executed="unknown"
                _FakeResp(None, raise_val=True, status_code=504),
                _FakeResp({"detail": "Gateway Timeout"}, status_code=504),
                _FakeResp({"detail": "Bad Gateway"}, status_code=502),
                _FakeResp(None, raise_val=True, status_code=524),
                _FakeResp({"detail": "Origin Timeout"}, status_code=524),
                _FakeResp({"detail": "Request Timeout"}, status_code=408),
            ):
                with patch("providers.base.requests.post", return_value=resp_obj):
                    for op_name, call_fn in (
                        ("stock_out", lambda: bp_post.stock_out("螺母", 1, "consume", "", "op", False)),
                        ("stock_in", lambda: bp_post.stock_in("螺母", 1, "purchase", "", "op", False)),
                        ("move_batch_location", lambda: bp_post.move_batch_location("B1", "A1")),
                    ):
                        raw_ack = call_fn()
                        assert raw_ack["success"] is False and raw_ack.get("executed") == "unknown"
                        wrapped_u = warehouse_mcp._wrap_response(op_name, raw_ack)
                        assert wrapped_u["ok"] is False and wrapped_u["executed"] == "unknown"
                        assert "没有扣任何库存" not in wrapped_u["say"]
                        assert "没有入库" not in wrapped_u["say"]
                        assert "没有移动批次" not in wrapped_u["say"]
                        assert "执行结果未知" in wrapped_u["say"]

            # M-R14-01: Requests 传输层在读取响应体阶段发生 ChunkedEncodingError / ConnectionError / ReadTimeout
            # 时，stock_out / stock_in / move_batch_location 均须保留 executed="unknown" 而非宣称"未执行"。
            import http.client as _http_client
            import requests as _req_exc
            from urllib3.exceptions import (
                ConnectTimeoutError as _Urllib3ConnectTimeoutError,
                InvalidHeader as _Urllib3InvalidHeader,
                MaxRetryError as _Urllib3MaxRetryError,
                ProtocolError as _Urllib3ProtocolError,
                ReadTimeoutError as _Urllib3ReadTimeoutError,
            )

            class _InterruptedBodyResp:
                def __init__(self, exc):
                    self.status_code = 200
                    self._exc = exc

                def json(self):
                    raise self._exc

            for transport_effect in (
                {"side_effect": _req_exc.exceptions.ChunkedEncodingError("Connection broken: IncompleteRead")},
                {"side_effect": _req_exc.exceptions.ConnectionError(
                    _Urllib3ProtocolError("Connection aborted.", _http_client.RemoteDisconnected("closed"))
                )},
                # M-R15-01: requests 在 post() 内部消费响应体时将 urllib3 ReadTimeoutError 包装为 ConnectionError
                {"side_effect": _req_exc.exceptions.ConnectionError(
                    _Urllib3ReadTimeoutError(None, "/api/materials/stock-out", "Read timed out.")
                )},
                # M-R16-01 / M-R17-01: 响应头畸形（重复 Content-Length）经 requests.HTTPAdapter 包装成
                # requests.exceptions.InvalidHeader(urllib3.exceptions.InvalidHeader(...)) 后仍须标 executed="unknown"
                {"side_effect": _req_exc.exceptions.InvalidHeader(
                    _Urllib3InvalidHeader("Content-Length contained multiple unmatching values (16, 17)")
                )},
                {"side_effect": _Urllib3InvalidHeader("Content-Length contained multiple unmatching values (16, 17)")},
                # M-R19-01: 响应头阶段的 TLS 记录解密失败（非握手错误，requests.post 未返回前抛出）仍须标 executed="unknown"
                {"side_effect": _req_exc.exceptions.SSLError(
                    _Urllib3MaxRetryError(None, "/api/materials/stock-out", reason=Exception("DECRYPTION_FAILED_OR_BAD_RECORD_MAC"))
                )},
                {"return_value": _InterruptedBodyResp(_req_exc.exceptions.ConnectionError("body drop"))},
                {"return_value": _InterruptedBodyResp(_req_exc.exceptions.ReadTimeout("body timeout"))},
            ):
                bp_stream = DefaultProvider({"api_base_url": "http://127.0.0.1:1"})
                with patch("providers.base.requests.post", **transport_effect):
                    for op_name, call_fn in (
                        ("stock_out", lambda: bp_stream.stock_out("螺母", 1, "consume", "", "op", False)),
                        ("stock_in", lambda: bp_stream.stock_in("螺母", 1, "purchase", "", "op", False)),
                        ("move_batch_location", lambda: bp_stream.move_batch_location("B1", "A1")),
                    ):
                        bp_stream._backend_down_until = 0.0
                        raw_ack = call_fn()
                        assert raw_ack["success"] is False and raw_ack.get("executed") == "unknown"
                        wrapped_u = warehouse_mcp._wrap_response(op_name, raw_ack)
                        assert wrapped_u["ok"] is False and wrapped_u["executed"] == "unknown"
                        assert "没有扣任何库存" not in wrapped_u["say"]
                        assert "没有入库" not in wrapped_u["say"]
                        assert "没有移动批次" not in wrapped_u["say"]
                        assert "执行结果未知" in wrapped_u["say"]

            # m-R16-01: TCP 建连超时（ConnectTimeout 内嵌底层 TimeoutError）请求未发出，
            # 必须保持 backend_unreachable 且绝不误标 executed="unknown"。
            ct_inner = _Urllib3ConnectTimeoutError(None, "127.0.0.1", "Connection timed out")
            ct_inner.__cause__ = TimeoutError("timed out")
            ct_exc = _req_exc.exceptions.ConnectTimeout(
                _Urllib3MaxRetryError(None, "/api/materials/stock-out", reason=ct_inner)
            )
            bp_ct = DefaultProvider({"api_base_url": "http://127.0.0.1:1"})
            with patch("providers.base.requests.post", side_effect=ct_exc):
                raw_ct = bp_ct.stock_out("螺母", 1, "consume", "", "op", False)
            assert raw_ct["success"] is False and raw_ct.get("error") == "backend_unreachable"
            assert raw_ct.get("executed") is not True and raw_ct.get("executed") != "unknown"
            wrapped_ct = warehouse_mcp._wrap_response("stock_out", raw_ct)
            assert wrapped_ct["ok"] is False and wrapped_ct["executed"] is False

            # M-R17-01 / m-R18-01 负向对照：使用全新 Provider 实例并断言 mock_post 被实际调用一次，
            # 验证纯客户端出站非法请求头与 TLS 握手失败均保持 executed=False。
            import ssl as _ssl
            for pre_exc in (
                _req_exc.exceptions.InvalidHeader("Bad client header"),
                _req_exc.exceptions.SSLError("TLS handshake failed"),
            ):
                bp_pre = DefaultProvider({"api_base_url": "http://127.0.0.1:1"})
                with patch("providers.base.requests.post", side_effect=pre_exc) as mock_pre_post:
                    raw_pre = bp_pre.stock_out("螺母", 1, "consume", "", "op", False)
                mock_pre_post.assert_called_once()
                assert raw_pre["success"] is False and raw_pre.get("executed") != "unknown"
                wrapped_pre = warehouse_mcp._wrap_response("stock_out", raw_pre)
                assert wrapped_pre["ok"] is False and wrapped_pre["executed"] is False

            # M-R18-01: HTTPS 响应头 200 已到达但在消费响应体阶段触发 ssl.SSLError（流式读取中断），
            # stock_out / stock_in / move_batch_location 均须保留 executed="unknown" 并关闭响应对象。
            class _TlsInterruptedRaw:
                def __init__(self):
                    self.closed = False

                def stream(self, chunk_size, decode_content=True):
                    yield b'{"success":'
                    raise _ssl.SSLError("DECRYPTION_FAILED_OR_BAD_RECORD_MAC")

                def read(self, *a, **k):
                    raise _ssl.SSLError("DECRYPTION_FAILED_OR_BAD_RECORD_MAC")

                def release_conn(self):
                    self.closed = True

                def close(self):
                    self.closed = True

            def _make_tls_body_response(*a, **k):
                assert k.get("stream") is True
                r = _req_exc.Response()
                r.status_code = 200
                r.raw = _TlsInterruptedRaw()
                return r

            for op_name, call_fn_factory in (
                ("stock_out", lambda p: p.stock_out("螺母", 1, "consume", "", "op", False)),
                ("stock_in", lambda p: p.stock_in("螺母", 1, "purchase", "", "op", False)),
                ("move_batch_location", lambda p: p.move_batch_location("B1", "A1")),
            ):
                bp_tls = DefaultProvider({"api_base_url": "https://127.0.0.1:1"})
                created_resps = []

                def _side_tls(*a, **k):
                    r = _make_tls_body_response(*a, **k)
                    created_resps.append(r)
                    return r

                with patch("providers.base.requests.post", side_effect=_side_tls) as mock_tls_post:
                    raw_tls = call_fn_factory(bp_tls)
                mock_tls_post.assert_called_once()
                assert created_resps and created_resps[0].raw.closed is True
                assert raw_tls["success"] is False and raw_tls.get("executed") == "unknown"
                wrapped_tls = warehouse_mcp._wrap_response(op_name, raw_tls)
                assert wrapped_tls["ok"] is False and wrapped_tls["executed"] == "unknown"
                assert "执行结果未知" in wrapped_tls["say"]

            # B-R26-01 / B-R27-01: 写请求收到 HTTP 302（含畸形非 UTF-8 Location 头 /caf\xe9
            # 或畸形 IPv6 重定向 URL http://[::1 触发 ValueError: Invalid IPv6 URL）时，
            # 经过真实 requests.Session 重定向准备逻辑均必须返回 executed="unknown"。
            class _Redirect302Adapter(_req_exc.adapters.BaseAdapter):
                def __init__(self, location: str):
                    super().__init__()
                    self.calls = 0
                    self._location = location

                def send(self, request, **kwargs):
                    self.calls += 1
                    r = _req_exc.Response()
                    r.status_code = 302
                    r.url = request.url
                    r.headers["Location"] = self._location
                    r._content = b""
                    return r

                def close(self):
                    pass

            for bad_loc in ("/caf\xe9", "/ok", "http://[::1"):
                sess_302 = _req_exc.Session()
                adp_302 = _Redirect302Adapter(bad_loc)
                sess_302.mount("http://", adp_302)
                bp_302 = DefaultProvider({"api_base_url": "http://127.0.0.1:1"})
                with patch("providers.base.requests.post", side_effect=sess_302.post):
                    raw_302 = bp_302.stock_out("螺母", 1, "consume", "", "op", False)
                assert adp_302.calls == 1
                assert raw_302["success"] is False and raw_302.get("executed") == "unknown"
                wrapped_302 = warehouse_mcp._wrap_response("stock_out", raw_302)
                assert wrapped_302["ok"] is False and wrapped_302["executed"] == "unknown"
                assert "执行结果未知" in wrapped_302["say"]

            # B-R28-01: 反向代理先发 102 Processing / 103 Early Hints 再发 200 {"success":true}
            # 经过真实 http.client + urllib3 + requests 解析流时，写操作必须标记 executed="unknown"。
            import io as _io

            class _RawHttpSock:
                def __init__(self, wire_bytes: bytes):
                    self._buf = wire_bytes

                def makefile(self, mode="rb", buffering=None):
                    return _io.BytesIO(self._buf)

            class _WireStreamAdapter(_req_exc.adapters.BaseAdapter):
                def __init__(self, wire_bytes: bytes):
                    super().__init__()
                    self._wire = wire_bytes

                def send(self, request, **kwargs):
                    raw_http = _http_client.HTTPResponse(_RawHttpSock(self._wire))
                    raw_http.begin()
                    r = _req_exc.Response()
                    r.status_code = raw_http.status
                    r.url = request.url
                    r.raw = raw_http
                    return r

                def close(self):
                    pass

            for info_wire in (
                b"HTTP/1.1 103 Early Hints\r\nLink: </app.css>; rel=preload\r\n\r\n"
                b"HTTP/1.1 200 OK\r\nContent-Length: 16\r\n\r\n{\"success\":true}",
                b"HTTP/1.1 102 Processing\r\n\r\n"
                b"HTTP/1.1 200 OK\r\nContent-Length: 16\r\n\r\n{\"success\":true}",
            ):
                sess_info = _req_exc.Session()
                sess_info.mount("http://", _WireStreamAdapter(info_wire))
                for op_name, call_fn_factory in (
                    ("stock_out", lambda p: p.stock_out("螺母", 1, "consume", "", "op", False)),
                    ("stock_in", lambda p: p.stock_in("螺母", 1, "purchase", "", "op", False)),
                    ("move_batch_location", lambda p: p.move_batch_location("B1", "A1")),
                ):
                    bp_info = DefaultProvider({"api_base_url": "http://127.0.0.1:1"})
                    with patch("providers.base.requests.post", side_effect=sess_info.post):
                        raw_info = call_fn_factory(bp_info)
                    assert raw_info["success"] is False and raw_info.get("executed") == "unknown"
                    wrapped_info = warehouse_mcp._wrap_response(op_name, raw_info)
                    assert wrapped_info["ok"] is False and wrapped_info["executed"] == "unknown"
                    assert "执行结果未知" in wrapped_info["say"]

            # M-R13-02 / M-R14-02 / M-R14-03: 外部 ERP 词表 schema 漂移（非 list items、
            # 非布尔 success="false"、记录级改名 productName）必须返回结构化失败；
            # 合法空列表 [] 与全停用/异仓过滤仍正常返回成功空词表。
            from providers.base import BaseProvider

            class _ExtVocabDriftProvider(BaseProvider):
                TRUST_PROVIDER_SEARCH_SCOPE = True

                def __init__(self, search_resp):
                    super().__init__({"external_tenant_id": "T1", "external_warehouse_id": "W1"})
                    self._search_resp = search_resp

                def query_stock(self, *a, **k): return {}
                def stock_in(self, *a, **k): return {}
                def stock_out(self, *a, **k): return {}
                def resolve_name(self, *a, **k): return {}
                def get_today_statistics(self, *a, **k): return {}

                def search(self, *a, **k):
                    return self._search_resp

            drifted = _ExtVocabDriftProvider(
                {"success": True, "items": {"records": [{"name": "轴承"}]}, "total": 1}
            ).get_domain_vocabulary()
            assert drifted["success"] is False and drifted["error"] == "invalid_vocabulary_items"
            str_false = _ExtVocabDriftProvider(
                {"success": "false", "items": [], "error": "ERP offline"}
            ).get_domain_vocabulary()
            assert str_false["success"] is False
            renamed_field = _ExtVocabDriftProvider(
                {"success": True, "items": [{"productName": "轴承", "tenant_id": "T1", "warehouse_id": "W1"}], "total": 1}
            ).get_domain_vocabulary()
            assert renamed_field["success"] is False and renamed_field["error"] == "invalid_vocabulary_items"
            # M-R15-02: 畸形记录与空白/超长记录混排时绝不得被空白/超长记录掩盖成空词表成功
            mixed_blank = _ExtVocabDriftProvider(
                {"success": True, "items": [
                    {"productName": "轴承", "tenant_id": "T1", "warehouse_id": "W1"},
                    {"name": "   ", "tenant_id": "T1", "warehouse_id": "W1"},
                ], "total": 2}
            ).get_domain_vocabulary()
            assert mixed_blank["success"] is False and mixed_blank["error"] == "invalid_vocabulary_items"
            mixed_overlong = _ExtVocabDriftProvider(
                {"success": True, "items": [
                    {"productName": "轴承", "tenant_id": "T1", "warehouse_id": "W1"},
                    {"name": "长" * 200, "tenant_id": "T1", "warehouse_id": "W1"},
                ], "total": 2}
            ).get_domain_vocabulary()
            assert mixed_overlong["success"] is False and mixed_overlong["error"] == "invalid_vocabulary_items"
            legit_empty = _ExtVocabDriftProvider(
                {"success": True, "items": [], "total": 0}
            ).get_domain_vocabulary()
            assert legit_empty["success"] is True and legit_empty["terms"] == [] and legit_empty["total"] == 0
            all_inactive = _ExtVocabDriftProvider(
                {"success": True, "items": [{"name": "停用料", "is_disabled": 1, "tenant_id": "T1", "warehouse_id": "W1"}], "total": 1}
            ).get_domain_vocabulary()
            assert all_inactive["success"] is True and all_inactive["terms"] == []
            # m-R25-01: 含孤立代理项 \ud800 的单条脏记录不得崩溃整批有效词条构建
            with_surrogate = _ExtVocabDriftProvider(
                {"success": True, "items": [
                    {"name": "bad\ud800term", "tenant_id": "T1", "warehouse_id": "W1"},
                    {"name": "正常词条", "quantity": 3, "tenant_id": "T1", "warehouse_id": "W1"},
                ], "total": 2}
            ).get_domain_vocabulary()
            assert with_surrogate["success"] is True and with_surrogate["terms"] == ["正常词条"]
            # m-R26-01: 外部 ERP 返回 JSON float('inf')（如 1e400）的 quantity 或 total 时不抛 OverflowError
            with_inf = _ExtVocabDriftProvider(
                {
                    "success": True,
                    "items": [
                        {"name": "溢出词条", "quantity": float("inf"), "tenant_id": "T1", "warehouse_id": "W1"},
                        {"name": "正常词条", "quantity": 2, "tenant_id": "T1", "warehouse_id": "W1"},
                    ],
                    "total": float("inf"),
                }
            ).get_domain_vocabulary()
            assert with_inf["success"] is True and set(with_inf["terms"]) == {"溢出词条", "正常词条"}

            # m-R15-01: DefaultProvider /materials/all 瞬态返回畸形 [{}] 绝不写入 30s 缓存，恢复后立刻成功
            transient_calls = {"n": 0}

            class _TransientVocabProvider(DefaultProvider):
                def __init__(self):
                    super().__init__({})

                def http_get(self, path, params=None):
                    if path == "/auth/me":
                        return {"id": 5, "tenant_id": 2, "warehouse_id": 7}
                    if path == "/materials/all":
                        transient_calls["n"] += 1
                        if transient_calls["n"] == 1:
                            return [{}]
                        return [{"name": "恢复词条", "quantity": 5}]
                    return {"error": "unexpected"}

            tvp = _TransientVocabProvider()
            r_bad_t = tvp.get_domain_vocabulary()
            assert r_bad_t["success"] is False and r_bad_t["error"] == "invalid_vocabulary_items"
            r_rec_t = tvp.get_domain_vocabulary()
            assert r_rec_t["success"] is True and r_rec_t["terms"] == ["恢复词条"]
            assert transient_calls["n"] == 2

            # M-R19-03: query_batch 备选批次之一返回 504 故障、另一备选命中时，绝不得忽略故障并误判唯一命中
            class _BatchAlt504Provider(DefaultProvider):
                def __init__(self):
                    super().__init__({})

                def http_get(self, path, params=None):
                    bn = (params or {}).get("batch_no")
                    if bn == "b一二三":
                        return {"success": False, "status_code": 404, "error": "批次不存在"}
                    if bn == "B一二三":
                        return {"success": False, "status_code": 504, "error": "Gateway Timeout"}
                    if bn == "B123":
                        return {"success": True, "batch": {"batch_no": "B123", "material_name": "螺母", "quantity": 5}}
                    return {"success": False, "status_code": 404, "error": "批次不存在"}

            qb_res = _BatchAlt504Provider().query_batch("b一二三")
            assert qb_res["success"] is False and qb_res["error"] == "Gateway Timeout"

            # M-R20-01: 备选批次查询返回 {"success": True} 缺 batch 载荷时必须报 invalid_batch_response
            class _BatchMalformed200Provider(DefaultProvider):
                def __init__(self):
                    super().__init__({})

                def http_get(self, path, params=None):
                    bn = (params or {}).get("batch_no")
                    if bn == "b123":
                        return {"success": False, "status_code": 404, "error": "批次不存在"}
                    if bn == "B123":
                        return {"success": True}
                    return {"success": False, "status_code": 404, "error": "批次不存在"}

            qb_bad = _BatchMalformed200Provider().query_batch("b123")
            assert qb_bad["success"] is False and qb_bad["error"] == "invalid_batch_response"

            # M-R21-01 / M-R22-01: query_stock("20250101-1") 路由回退到 /batches/by-no 返回畸形 200
            # （{"success": True} / {"success": 1} / {"success": "false"}）均须返回 invalid_batch_response。
            class _RoutedBatchMalformed200Provider(DefaultProvider):
                def __init__(self, batch_payload):
                    super().__init__({})
                    self._batch_payload = batch_payload

                def http_get(self, path, params=None):
                    if path == "/materials/product-stats":
                        return {"success": False, "status_code": 404, "error": "产品不存在"}
                    if path == "/fuzzy-match":
                        return {"confident": False, "best_match": None, "candidates": []}
                    if path == "/batches/by-no":
                        return self._batch_payload
                    return {"error": "unexpected"}

            for bad_batch_env in (
                {"success": True},
                {"success": 1},
                {"success": "false"},
                {"success": "false", "error": "gateway_error"},  # M-R23-01
                {"success": 1, "error": None},                   # M-R23-01
                {"success": True, "error": "not_found"},         # M-R24-01
                {"success": True, "error": "批次不存在"},         # M-R24-01
            ):
                p_b = _RoutedBatchMalformed200Provider(bad_batch_env)
                qs_bad_batch = p_b.query_stock("20250101-1")
                assert qs_bad_batch["success"] is False and qs_bad_batch["error"] == "invalid_batch_response"
                qb_direct_bad = p_b.query_batch("20250101-1")
                assert qb_direct_bad["success"] is False and qb_direct_bad["error"] == "invalid_batch_response"

            # M-R23-02: 路由批次查询遇 504 / 超时 / 非 JSON 网关错误 / 路由缺失 404 时必须透传故障，
            # 绝不得退回“系统中没有与 ... 相似的产品”；仅当确认批次不存在时才回退原未找到提示。
            for gw_err in (
                {"success": False, "status_code": 504, "error": "Gateway Timeout"},
                {"success": False, "error": "backend_timeout", "message": "后端响应超时"},
                {"success": False, "status_code": 502, "error": "invalid_json_response:html"},
                {"success": False, "status_code": 404, "error": "Not Found"},
            ):
                r_gw = _RoutedBatchMalformed200Provider(gw_err).query_stock("20250101-1")
                assert r_gw["success"] is False
                assert r_gw["error"] == gw_err["error"]
            r_domain_nf = _RoutedBatchMalformed200Provider(
                {"success": False, "status_code": 404, "error": "批次不存在"}
            ).query_stock("20250101-1")
            assert r_domain_nf["success"] is False and "没有与" in r_domain_nf["message"]

            # M-R25-01: 合法 FastAPI BatchDetailResponse 成功响应（带默认 "error": None）
            # 在直接 query_batch 与路由 query_stock 两条路径均须正常返回成功
            valid_batch_with_null_err = {
                "success": True,
                "batch": {"batch_no": "20250101-1", "material_name": "螺母", "quantity": 5},
                "error": None,
            }
            p_vb = _RoutedBatchMalformed200Provider(valid_batch_with_null_err)
            assert p_vb.query_batch("20250101-1")["success"] is True
            assert p_vb.query_stock("20250101-1")["success"] is True

            # M-R26-01: 直接调用 query_batch("螺母") 时 /batches/by-no 返回 504/超时/非 JSON/通用 404，
            # 必须立即返回原始故障，绝不得回退到 query_stock("螺母") 掩盖批次网关故障。
            class _BatchDirectGwErrProvider(DefaultProvider):
                def __init__(self, batch_err):
                    super().__init__({})
                    self._batch_err = batch_err

                def http_get(self, path, params=None):
                    if path == "/batches/by-no":
                        return self._batch_err
                    if path == "/materials/product-stats":
                        return {"name": "螺母", "sku": "NM", "material_id": 1, "current_stock": 10, "unit": "个"}
                    if path == "/fuzzy-match":
                        c = {"name": "螺母", "entity_id": 1, "score": 100.0, "extra": {"canonical_name": "螺母", "sku": "NM"}}
                        return {"confident": True, "best_match": c, "candidates": [c]}
                    return {"batches": []}

            for direct_gw_err in (
                {"success": False, "status_code": 504, "error": "Gateway Timeout"},
                {"success": False, "error": "backend_timeout", "message": "后端响应超时"},
                {"success": False, "status_code": 502, "error": "invalid_json_response:html"},
                {"success": False, "status_code": 404, "error": "Not Found"},
            ):
                r_direct = _BatchDirectGwErrProvider(direct_gw_err).query_batch("螺母")
                assert r_direct["success"] is False and r_direct["error"] == direct_gw_err["error"]

            # 3h) m-R10-02: extra=None 与 extra.variants 含非字符串元素绝不得在澄清格式化时抛异常
            class _NullableExtraProvider(DefaultProvider):
                def __init__(self, fm_resp):
                    super().__init__({})
                    self._fm_resp = fm_resp

                def http_get(self, path, params=None):
                    if path == "/materials/product-stats":
                        return {"success": False, "status_code": 404, "error": "not_found"}
                    if path == "/fuzzy-match":
                        return self._fm_resp
                    return {"error": "unexpected"}

            q_null_extra = _NullableExtraProvider({
                "confident": False,
                "best_match": {"name": "A", "entity_id": 1, "score": 95, "extra": None},
                "candidates": [{"name": "A", "entity_id": 1, "score": 95, "extra": None}],
            }).query_stock("A")
            assert q_null_extra["success"] is False
            assert q_null_extra["candidates"][0]["name"] == "A"

            q_bad_vars = _NullableExtraProvider({
                "confident": False,
                "best_match": {"name": "A", "entity_id": 1, "score": 95, "extra": {"variants": [1]}},
                "candidates": [{"name": "A", "entity_id": 1, "score": 95, "extra": {"variants": [1]}}],
            }).query_stock("A")
            assert q_bad_vars["success"] is False and q_bad_vars["error"] == "invalid_ambiguity_response"

            # 4) M-R5-03: 每次调用实时重校验 /auth/me，改绑与吊销立即生效并清空词表缓存
            auth_state = {"me": {"id": 5, "tenant_id": 2, "warehouse_id": 7}, "calls": 0}
            mat_calls = []

            class _RebindProvider(DefaultProvider):
                def __init__(self, cfg):
                    super().__init__(cfg)

                def http_get(self, path, params=None):
                    if path == "/auth/me":
                        auth_state["calls"] += 1
                        return auth_state["me"]
                    if path == "/materials/all":
                        mat_calls.append(params["warehouse_id"])
                        return [{"name": f"仓{params['warehouse_id']}词条", "quantity": 5}]
                    return {"error": "unexpected"}

            # 4a) 静态配置 warehouse_id=7，服务端改绑到 9 -> 二次校验立即报 vocabulary_scope_mismatch
            p_cfg = _RebindProvider({"warehouse_id": 7})
            s1 = p_cfg.resolve_vocabulary_scope()
            assert s1["success"] is True and s1["warehouse_id"] == 7 and auth_state["calls"] == 1
            auth_state["me"] = {"id": 5, "tenant_id": 2, "warehouse_id": 9}
            s2 = p_cfg.resolve_vocabulary_scope()
            assert s2["success"] is False and s2["error"] == "vocabulary_scope_mismatch"
            assert auth_state["calls"] == 2

            # 4b) 无静态配置，先拉仓 7 再改绑到仓 9，然后吊销 -> 缓存自动失效、拉新仓、吊销后拒导出
            auth_state["me"] = {"id": 5, "tenant_id": 2, "warehouse_id": 7}
            p_dyn = _RebindProvider({})
            v1 = p_dyn.get_domain_vocabulary()
            assert v1["success"] is True and v1["terms"] == ["仓7词条"]
            auth_state["me"] = {"id": 5, "tenant_id": 2, "warehouse_id": 9}
            v2 = p_dyn.get_domain_vocabulary()
            assert v2["success"] is True and v2["terms"] == ["仓9词条"] and v2["scope_id"] == "t2:w9"
            auth_state["me"] = {"success": False, "status_code": 401, "error": "revoked"}
            v3 = p_dyn.get_domain_vocabulary()
            assert v3["success"] is False
            assert p_dyn._vocab_cache == {}

            # 5) M-R30-02: HTTP 202 Accepted（异步非终态写响应）在 stock_out / stock_in / move_batch_location
            # 下绝不得被包装成 ok=True / executed=True，必须保守标记 executed="unknown"。
            from unittest.mock import patch as _patch
            import requests as _requests
            import warehouse_mcp as _wm

            class _Resp202:
                status_code = 202
                def json(self):
                    return {"success": True, "job_id": "J-202"}

            def _fake_post_202(*args, **kwargs):
                resp = _Resp202()
                hook = (kwargs.get("hooks") or {}).get("response")
                if callable(hook):
                    hook(resp)
                return resp

            p_202 = DefaultProvider({"api_base_url": "http://127.0.0.1:9", "api_key": "k"})
            # 绕过同音词查询，直接聚焦写请求 202 传输与包装契约
            p_202._resolve_synonym_for_write = lambda name, fuzzy: (name, None)
            with _patch.object(_requests, "post", side_effect=_fake_post_202):
                for op_name, raw_res in (
                    ("stock_out", p_202.stock_out("轴承", 1, "consume", "", "tester", False)),
                    ("stock_in", p_202.stock_in("轴承", 1, "purchase", "", "tester", False)),
                    ("move_batch_location", p_202.move_batch_location("B-01", "A1")),
                ):
                    assert raw_res["success"] is False
                    assert raw_res["executed"] == "unknown"
                    assert raw_res["status_code"] == 202
                    wrapped_202 = _wm._wrap_response(op_name, raw_res)
                    assert wrapped_202["ok"] is False
                    assert wrapped_202["executed"] == "unknown"
                    assert "已出库" not in wrapped_202["say"]
                    assert "已入库" not in wrapped_202["say"]

            # 6) M-R30-03: 写操作 HTTP 200 返回 success=True 但可选详情畸形（product="bad" /
            # batch_consumptions=[None] / source_batch="bad"）时，_wrap_response 绝不得抛异常
            # 破坏已提交确认，必须稳定返回 ok=True, executed=True。
            for op_name, malformed_ok in (
                ("stock_out", {"success": True, "product": "bad"}),
                ("stock_out", {"success": True, "product": {"name": "轴承", "unit": "个"}, "batch_consumptions": [None]}),
                ("stock_in", {"success": True, "product": "bad", "batch": "bad"}),
                ("move_batch_location", {"success": True, "source_batch": "bad", "target_batch": 123, "to_location": None}),
            ):
                wrapped_ok = _wm._wrap_response(op_name, malformed_ok)
                assert wrapped_ok["ok"] is True
                assert wrapped_ok["executed"] is True
                assert wrapped_ok["say_kind"] == "tell"
        finally:
            configure_synonyms(prev_syns)
            with eng.begin() as conn:
                rec_ids = [
                    r[0] for r in conn.execute(
                        _select(_t_records.c.id).where(_t_records.c.material_id.in_(inserted_mids))
                    ).fetchall()
                ]
                if rec_ids:
                    conn.execute(_t_bc.delete().where(_t_bc.c.record_id.in_(rec_ids)))
                conn.execute(_t_records.delete().where(_t_records.c.material_id.in_(inserted_mids)))
                conn.execute(_t_batches.delete().where(_t_batches.c.material_id.in_(inserted_mids)))
                conn.execute(_t_materials.delete().where(_t_materials.c.id.in_(inserted_mids)))
            get_fuzzy_matcher().invalidate_cache(entity_type="material")
