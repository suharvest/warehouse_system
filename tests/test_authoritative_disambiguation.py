"""Authoritative MCP disambiguation contract tests (Option A — source-side fix).

Verifies that warehouse_system directly emits authoritative ``data["select_param"]``
and per-candidate ``label`` / ``value`` / ``args`` conforming to the generic
``xiaozhi-esp32-server`` ``ui_selector.py`` contract across all read/write tools
and ambiguity types, while remaining fail-closed on ``awaiting_confirm`` and
cross-tenant/cross-warehouse boundaries.
"""

import asyncio
import importlib
import json
import sys
import uuid
from pathlib import Path

import pytest


def _import_warehouse_mcp():
    mcp_dir = Path(__file__).resolve().parents[1] / "mcp"
    if str(mcp_dir) not in sys.path:
        sys.path.insert(0, str(mcp_dir))
    return importlib.import_module("warehouse_mcp")


def _tool_fn(tool_obj):
    fn = getattr(tool_obj, "fn", tool_obj)
    if asyncio.iscoroutinefunction(fn):
        def _sync_wrapper(*args, **kwargs):
            return asyncio.run(fn(*args, **kwargs))
        return _sync_wrapper
    return fn


def _bind_like_xiaozhi(tool_schema: dict, base_args: dict, resp: dict, idx: int) -> dict:
    """Mirror xiaozhi-esp32-server ui_selector.validate_and_bind_selection_args invariants."""
    assert resp["ok"] is False
    assert resp["executed"] is False
    assert resp["say_kind"] == "ask"
    assert resp["awaiting_confirm"] is None

    data = resp["data"]
    select_param = data.get("select_param")
    assert isinstance(select_param, str) and select_param.strip()
    props = tool_schema["properties"]
    required = tool_schema.get("required") or []
    assert select_param in props

    # Mirror ui_selector.validate_and_bind_selection_args base_args identifier check (M-05)
    for bk, bv in base_args.items():
        if bk == select_param:
            continue
        assert bk in props, f"unknown_base_arg:{bk}"
        if bk in ("material_id", "variant", "location", "batch_no"):
            assert bv is not None and (not isinstance(bv, str) or bv.strip()), (
                f"invalid_base_identifier:{bk}"
            )

    cands = data["candidates"]
    assert isinstance(cands, list) and len(cands) > idx
    opt = cands[idx]
    assert isinstance(opt.get("label"), str) and opt["label"].strip()
    assert "value" in opt and opt["value"] is not None
    opt_args = opt.get("args")
    assert isinstance(opt_args, dict) and opt_args
    assert select_param in opt_args
    # Strict type + value equality (bool != int)
    assert not isinstance(opt["value"], bool)
    assert type(opt["value"]) is type(opt_args[select_param])
    assert opt["value"] == opt_args[select_param]

    merged = dict(base_args)
    for k, v in opt_args.items():
        assert k in props, f"opt.args key {k!r} not in MCP tool schema {list(props)}"
        expected_type = props[k].get("type")
        if expected_type == "integer":
            assert isinstance(v, int) and not isinstance(v, bool)
        elif expected_type == "string":
            assert isinstance(v, str) and v.strip()
        if k != select_param and k in base_args and base_args[k] is not None:
            assert base_args[k] == v, f"opt_arg_conflict:{k} ({base_args[k]!r} != {v!r})"
        merged[k] = v

    for req in required:
        assert req in merged and merged[req] not in (None, "")
    return merged


def _make_client_provider(client, default_warehouse_id: int | None = None):
    """Build a DefaultProvider backed by FastAPI TestClient."""
    _import_warehouse_mcp()
    from providers.default import DefaultProvider

    class _TestClientProvider(DefaultProvider):
        def __init__(self):
            super().__init__({"api_base_url": "http://testserver/api"})

        def http_get(self, endpoint: str, params: dict = None) -> dict:
            p = dict(params or {})
            if default_warehouse_id is not None and "warehouse_id" not in p:
                p["warehouse_id"] = default_warehouse_id
            r = client.get(f"/api{endpoint}", params=p)
            body = r.json()
            if r.status_code >= 400:
                detail = body.get("detail", str(body)) if isinstance(body, dict) else str(body)
                return {
                    "success": False,
                    "status_code": r.status_code,
                    "error": detail,
                    "message": f"API 返回错误 ({r.status_code})",
                }
            return body

        def http_post(self, endpoint: str, data: dict = None) -> dict:
            payload = dict(data or {})
            if default_warehouse_id is not None and "warehouse_id" not in payload:
                payload["warehouse_id"] = default_warehouse_id
            r = client.post(f"/api{endpoint}", json=payload)
            body = r.json()
            if r.status_code >= 400:
                detail = body.get("detail", str(body)) if isinstance(body, dict) else str(body)
                return {
                    "success": False,
                    "status_code": r.status_code,
                    "error": detail,
                    "message": f"API 返回错误 ({r.status_code})",
                }
            return body

    return _TestClientProvider()


def _create_material_with_stock(
    admin_client,
    warehouse_id: int,
    name: str,
    sku: str,
    qty: int = 20,
    *,
    variant: str | None = None,
    location: str | None = None,
) -> int:
    from database import get_db_connection
    from app import get_fuzzy_matcher

    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO materials (name, sku, category, quantity, unit, safe_stock, location, warehouse_id, tenant_id)
        VALUES (?, ?, 'Test', 0, 'pcs', 0, '', ?, 1)
        """,
        (name, sku, warehouse_id),
    )
    mid = cur.lastrowid
    conn.commit()
    conn.close()

    if qty > 0:
        payload = {
            "product_name": sku,
            "material_id": mid,
            "quantity": qty,
            "reason_category": "purchase",
            "warehouse_id": warehouse_id,
        }
        if variant is not None:
            payload["variant"] = variant
        if location is not None:
            payload["location"] = location
        r = admin_client.post("/api/materials/stock-in", json=payload)
        assert r.status_code == 200 and r.json()["success"] is True, r.text

    get_fuzzy_matcher().invalidate_cache()
    return mid


def _insert_batch_direct(material_id: int, warehouse_id: int, qty: int, *, variant: str = "", location: str = "", batch_no: str | None = None) -> str:
    from database import get_db_connection
    from app import get_fuzzy_matcher

    bn = batch_no or f"AD-{uuid.uuid4().hex[:10].upper()}"
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO batches (batch_no, material_id, quantity, initial_quantity,
                             is_exhausted, warehouse_id, created_at, location,
                             variant, tenant_id)
        VALUES (?, ?, ?, ?, 0, ?, CURRENT_TIMESTAMP, ?, ?, 1)
        """,
        (bn, material_id, qty, qty, warehouse_id, location, variant),
    )
    conn.commit()
    conn.close()
    get_fuzzy_matcher().invalidate_cache()
    return bn


class TestMCPToolSchemasForSelector:
    """All MCP tool schemas must conform to xiaozhi ui_selector strict whitelist."""

    SUPPORTED_ROOT_KEYS = {
        "type", "properties", "required", "additionalProperties",
        "title", "description", "$schema", "default",
    }
    SUPPORTED_PROP_KEYS = {
        "type", "enum", "const", "default", "nullable", "title", "description",
        "minLength", "maxLength", "pattern", "minimum", "maximum",
        "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
        "minItems", "maxItems", "items", "properties", "required",
        "additionalProperties",
    }

    def test_all_disambiguation_tools_expose_supported_schemas(self):
        warehouse_mcp = _import_warehouse_mcp()
        tools = asyncio.run(warehouse_mcp.mcp.get_tools())
        for name in ("query_stock", "stock_in", "stock_out", "query_batch", "resolve_name"):
            schema = tools[name].to_mcp_tool().inputSchema
            assert set(schema.keys()).issubset(self.SUPPORTED_ROOT_KEYS), (name, schema.keys())
            props = schema.get("properties") or {}
            for pk, pschema in props.items():
                assert set(pschema.keys()).issubset(self.SUPPORTED_PROP_KEYS), (name, pk, pschema)

        assert tools["query_stock"].to_mcp_tool().inputSchema["properties"]["material_id"]["type"] == "integer"
        assert tools["query_stock"].to_mcp_tool().inputSchema["properties"]["variant"]["type"] == "string"
        assert tools["stock_in"].to_mcp_tool().inputSchema["properties"]["material_id"]["type"] == "integer"
        assert tools["stock_out"].to_mcp_tool().inputSchema["properties"]["material_id"]["type"] == "integer"
        # Hidden internal args remain excluded
        assert "allow_new_variant" not in tools["stock_in"].to_mcp_tool().inputSchema["properties"]
        assert "allow_partial_fallback" not in tools["stock_out"].to_mcp_tool().inputSchema["properties"]


class TestQueryStockDisambiguationEndToEnd:
    def test_itn_collision_sensor_123_roundtrip(self, admin_client, default_warehouse_id, monkeypatch):
        """M3: 传感器一二三 vs 传感器123 — authoritative material_id avoids normalization folding loop."""
        warehouse_mcp = _import_warehouse_mcp()
        tag = uuid.uuid4().hex[:6].upper()
        mid_cn = _create_material_with_stock(
            admin_client, default_warehouse_id, f"传感器一二三{tag}", f"SN-CN-{tag}", qty=11
        )
        mid_num = _create_material_with_stock(
            admin_client, default_warehouse_id, f"传感器123{tag}", f"SN-NUM-{tag}", qty=27
        )

        provider = _make_client_provider(admin_client, default_warehouse_id)
        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: provider)
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **kw: (None, None))
        tools = asyncio.run(warehouse_mcp.mcp.get_tools())
        schema = tools["query_stock"].to_mcp_tool().inputSchema
        q_fn = _tool_fn(warehouse_mcp.query_stock)

        base_args = {"product_name": f"传感器123{tag}"}
        resp = q_fn(**base_args)
        assert resp["data"]["select_param"] == "material_id"
        cands = resp["data"]["candidates"]
        assert len(cands) == 2
        assert {c["entity_id"] for c in cands} == {mid_cn, mid_num}

        # Re-invoking with bound args for EACH candidate must resolve uniquely to its exact stock
        seen = {}
        for idx in range(len(cands)):
            bound = _bind_like_xiaozhi(schema, base_args, resp, idx)
            res = q_fn(**bound)
            assert res["ok"] is True, res
            assert res["executed"] is False
            seen[res["data"]["name"]] = res["data"]["qty"]

        assert seen == {f"传感器一二三{tag}": 11, f"传感器123{tag}": 27}

    def test_sku_itn_collision_b123_roundtrip(self, admin_client, default_warehouse_id, monkeypatch):
        """Even when SKUs themselves collide under ITN (B一二三 vs B123), material_id resolves cleanly."""
        warehouse_mcp = _import_warehouse_mcp()
        tag = uuid.uuid4().hex[:6].upper()
        mid_a = _create_material_with_stock(
            admin_client, default_warehouse_id, f"B一二三{tag}", f"B一二三{tag}", qty=5
        )
        mid_b = _create_material_with_stock(
            admin_client, default_warehouse_id, f"B123{tag}", f"B123{tag}", qty=9
        )

        provider = _make_client_provider(admin_client, default_warehouse_id)
        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: provider)
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **kw: (None, None))
        tools = asyncio.run(warehouse_mcp.mcp.get_tools())
        schema = tools["query_stock"].to_mcp_tool().inputSchema
        q_fn = _tool_fn(warehouse_mcp.query_stock)

        base_args = {"product_name": f"B一二三{tag}"}
        resp = q_fn(**base_args)
        assert resp["data"]["select_param"] == "material_id"
        assert {c["entity_id"] for c in resp["data"]["candidates"]} == {mid_a, mid_b}

        stocks = {}
        for idx in range(len(resp["data"]["candidates"])):
            bound = _bind_like_xiaozhi(schema, base_args, resp, idx)
            res = q_fn(**bound)
            assert res["ok"] is True, res
            stocks[res["data"]["sku"]] = res["data"]["qty"]
        assert stocks == {f"B一二三{tag}": 5, f"B123{tag}": 9}

    def test_same_material_variant_itn_collision_roundtrip(self, admin_client, default_warehouse_id, monkeypatch):
        """Same material with ITN-colliding variants (M4 vs M四) binds select_param='variant' + material_id."""
        warehouse_mcp = _import_warehouse_mcp()
        tag = uuid.uuid4().hex[:6].upper()
        mat_name = f"轴承{tag}"
        mid = _create_material_with_stock(
            admin_client, default_warehouse_id, mat_name, f"BRG-{tag}", qty=0
        )
        _insert_batch_direct(mid, default_warehouse_id, 6, variant="M4", location="A1")
        _insert_batch_direct(mid, default_warehouse_id, 14, variant="M四", location="A2")

        provider = _make_client_provider(admin_client, default_warehouse_id)
        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: provider)
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **kw: (None, None))
        tools = asyncio.run(warehouse_mcp.mcp.get_tools())
        schema = tools["query_stock"].to_mcp_tool().inputSchema
        q_fn = _tool_fn(warehouse_mcp.query_stock)

        base_args = {"product_name": f"{mat_name} M4"}
        resp = q_fn(**base_args)
        assert resp["data"]["select_param"] == "variant"
        cands = resp["data"]["candidates"]
        assert len(cands) == 2

        by_var = {}
        for idx in range(len(cands)):
            bound = _bind_like_xiaozhi(schema, base_args, resp, idx)
            res = q_fn(**bound)
            assert res["ok"] is True, res
            by_var[res["data"]["variant"]] = res["data"]["qty"]
        assert by_var == {"M4": 6, "M四": 14}


class TestStockOutDisambiguationEndToEnd:
    def test_itn_collision_deducts_exact_selected_material(self, admin_client, default_warehouse_id, monkeypatch):
        warehouse_mcp = _import_warehouse_mcp()
        tag = uuid.uuid4().hex[:6].upper()
        mid_cn = _create_material_with_stock(
            admin_client, default_warehouse_id, f"传感器一二三{tag}", f"OUT-CN-{tag}", qty=20
        )
        mid_num = _create_material_with_stock(
            admin_client, default_warehouse_id, f"传感器123{tag}", f"OUT-NUM-{tag}", qty=20
        )

        provider = _make_client_provider(admin_client, default_warehouse_id)
        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: provider)
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **kw: (None, None))
        tools = asyncio.run(warehouse_mcp.mcp.get_tools())
        schema = tools["stock_out"].to_mcp_tool().inputSchema
        out_fn = _tool_fn(warehouse_mcp.stock_out)

        base_args = {"product_name": f"传感器123{tag}", "quantity": 3}
        resp = out_fn(**base_args)
        assert resp["data"]["select_param"] == "material_id"
        cn_idx = next(i for i, c in enumerate(resp["data"]["candidates"]) if c["entity_id"] == mid_cn)

        bound = _bind_like_xiaozhi(schema, base_args, resp, cn_idx)
        res = out_fn(**bound)
        assert res["ok"] is True and res["executed"] is True, res
        assert res["data"]["after"] == 17

        # Verify mid_num untouched
        s_num = admin_client.get(
            "/api/materials/product-stats",
            params={"material_id": mid_num, "warehouse_id": default_warehouse_id},
        ).json()
        assert s_num["current_stock"] == 20

    def test_variant_ambiguous_and_location_ambiguous_roundtrip(self, admin_client, default_warehouse_id, monkeypatch):
        warehouse_mcp = _import_warehouse_mcp()
        tag = uuid.uuid4().hex[:6].upper()
        sku = f"VL-{tag}"
        mid = _create_material_with_stock(
            admin_client, default_warehouse_id, f"紧固件{tag}", sku, qty=0
        )
        _insert_batch_direct(mid, default_warehouse_id, 10, variant="黑色 10mm", location="A-01")
        _insert_batch_direct(mid, default_warehouse_id, 10, variant="黑色 12mm", location="A-02")

        provider = _make_client_provider(admin_client, default_warehouse_id)
        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: provider)
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **kw: (None, None))
        tools = asyncio.run(warehouse_mcp.mcp.get_tools())
        schema = tools["stock_out"].to_mcp_tool().inputSchema
        out_fn = _tool_fn(warehouse_mcp.stock_out)

        # 1) variant_ambiguous
        v_base = {"product_name": sku, "quantity": 2, "variant": "黑色"}
        v_resp = out_fn(**v_base)
        assert v_resp["data"]["select_param"] == "variant"
        idx_10 = next(i for i, c in enumerate(v_resp["data"]["candidates"]) if c["value"] == "黑色 10mm")
        v_bound = _bind_like_xiaozhi(schema, v_base, v_resp, idx_10)
        v_res = out_fn(**v_bound)
        assert v_res["ok"] is True and v_res["executed"] is True, v_res

        # 2) location_ambiguous
        l_base = {"product_name": sku, "quantity": 3, "location": "A"}
        l_resp = out_fn(**l_base)
        assert l_resp["data"]["select_param"] == "location"
        idx_a2 = next(i for i, c in enumerate(l_resp["data"]["candidates"]) if c["value"] == "A-02")
        l_bound = _bind_like_xiaozhi(schema, l_base, l_resp, idx_a2)
        l_res = out_fn(**l_bound)
        assert l_res["ok"] is True and l_res["executed"] is True, l_res

        batches = admin_client.get(
            "/api/materials/batches",
            params={"material_id": mid, "warehouse_id": default_warehouse_id},
        ).json()["batches"]
        by_loc = {b["location"]: b["quantity"] for b in batches}
        assert by_loc == {"A-01": 8, "A-02": 7}

    def test_two_step_material_then_variant_no_arg_conflict(self, admin_client, default_warehouse_id, monkeypatch):
        """Caller passes ambiguous material name + ambiguous variant -> step 1 picks material_id, step 2 picks variant."""
        warehouse_mcp = _import_warehouse_mcp()
        tag = uuid.uuid4().hex[:6].upper()
        name = f"双步螺母{tag}"
        mid_a = _create_material_with_stock(admin_client, default_warehouse_id, name, f"TS-A-{tag}", qty=0)
        mid_b = _create_material_with_stock(admin_client, default_warehouse_id, name, f"TS-B-{tag}", qty=0)
        _insert_batch_direct(mid_a, default_warehouse_id, 10, variant="红色 10mm")
        _insert_batch_direct(mid_a, default_warehouse_id, 10, variant="红色 12mm")
        _insert_batch_direct(mid_b, default_warehouse_id, 10, variant="红色 20mm")

        provider = _make_client_provider(admin_client, default_warehouse_id)
        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: provider)
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **kw: (None, None))
        tools = asyncio.run(warehouse_mcp.mcp.get_tools())
        schema = tools["stock_out"].to_mcp_tool().inputSchema
        out_fn = _tool_fn(warehouse_mcp.stock_out)

        # Step 1: ambiguous_name across mid_a and mid_b while caller already passed variant="红色"
        step1_base = {"product_name": name, "quantity": 4, "variant": "红色"}
        step1_resp = out_fn(**step1_base)
        assert step1_resp["data"]["select_param"] == "material_id"
        idx_a = next(i for i, c in enumerate(step1_resp["data"]["candidates"]) if c["entity_id"] == mid_a)
        step2_base = _bind_like_xiaozhi(schema, step1_base, step1_resp, idx_a)

        # Step 2: variant_ambiguous within mid_a ("红色 10mm" vs "红色 12mm")
        step2_resp = out_fn(**step2_base)
        assert step2_resp["data"]["select_param"] == "variant"
        idx_12 = next(i for i, c in enumerate(step2_resp["data"]["candidates"]) if c["value"] == "红色 12mm")
        step3_args = _bind_like_xiaozhi(schema, step2_base, step2_resp, idx_12)

        # Step 3: deterministic execution
        final_resp = out_fn(**step3_args)
        assert final_resp["ok"] is True and final_resp["executed"] is True, final_resp

        batches_a = admin_client.get(
            "/api/materials/batches",
            params={"material_id": mid_a, "warehouse_id": default_warehouse_id},
        ).json()["batches"]
        by_v = {b["variant"]: b["quantity"] for b in batches_a}
        assert by_v == {"红色 10mm": 10, "红色 12mm": 6}

    def test_batch_insufficient_awaiting_confirm_has_no_select_param(self, admin_client, default_warehouse_id, monkeypatch):
        warehouse_mcp = _import_warehouse_mcp()
        tag = uuid.uuid4().hex[:6].upper()
        sku = f"BF-{tag}"
        mid = _create_material_with_stock(admin_client, default_warehouse_id, f"补扣料{tag}", sku, qty=0)
        b1 = _insert_batch_direct(mid, default_warehouse_id, 2)
        _insert_batch_direct(mid, default_warehouse_id, 10)

        provider = _make_client_provider(admin_client, default_warehouse_id)
        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: provider)
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **kw: (None, None))
        out_fn = _tool_fn(warehouse_mcp.stock_out)

        resp = out_fn(product_name=sku, quantity=5, batch_no=b1)
        assert resp["ok"] is False
        assert resp["say_kind"] == "ask"
        assert resp["awaiting_confirm"] == {"patch": {"allow_partial_fallback": True}}
        assert "select_param" not in resp["data"]
        assert "candidates" not in resp["data"]


class TestStockInDisambiguationEndToEnd:
    def test_itn_collision_stocks_into_exact_material(self, admin_client, default_warehouse_id, monkeypatch):
        warehouse_mcp = _import_warehouse_mcp()
        tag = uuid.uuid4().hex[:6].upper()
        mid_cn = _create_material_with_stock(
            admin_client, default_warehouse_id, f"传感器一二三{tag}", f"IN-CN-{tag}", qty=10
        )
        mid_num = _create_material_with_stock(
            admin_client, default_warehouse_id, f"传感器123{tag}", f"IN-NUM-{tag}", qty=10
        )

        provider = _make_client_provider(admin_client, default_warehouse_id)
        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: provider)
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **kw: (None, None))
        tools = asyncio.run(warehouse_mcp.mcp.get_tools())
        schema = tools["stock_in"].to_mcp_tool().inputSchema
        in_fn = _tool_fn(warehouse_mcp.stock_in)

        base_args = {"product_name": f"传感器一二三{tag}", "quantity": 6}
        resp = in_fn(**base_args)
        assert resp["data"]["select_param"] == "material_id"
        num_idx = next(i for i, c in enumerate(resp["data"]["candidates"]) if c["entity_id"] == mid_num)
        bound = _bind_like_xiaozhi(schema, base_args, resp, num_idx)

        res = in_fn(**bound)
        assert res["ok"] is True and res["executed"] is True, res
        assert res["data"]["after"] == 16

        s_cn = admin_client.get(
            "/api/materials/product-stats",
            params={"material_id": mid_cn, "warehouse_id": default_warehouse_id},
        ).json()
        assert s_cn["current_stock"] == 10

    def test_variant_ambiguous_new_variant_confirm_omits_select_param_and_args(
        self, admin_client, default_warehouse_id, monkeypatch
    ):
        """When awaiting_confirm={patch:{allow_new_variant:True}} is set, NEVER emit select_param/value/args."""
        warehouse_mcp = _import_warehouse_mcp()
        tag = uuid.uuid4().hex[:6].upper()
        sku = f"NV-{tag}"
        mid = _create_material_with_stock(admin_client, default_warehouse_id, f"新规格料{tag}", sku, qty=0)
        _insert_batch_direct(mid, default_warehouse_id, 5, variant="黑色 10mm")
        _insert_batch_direct(mid, default_warehouse_id, 5, variant="黑色 12mm")

        provider = _make_client_provider(admin_client, default_warehouse_id)
        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: provider)
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **kw: (None, None))
        in_fn = _tool_fn(warehouse_mcp.stock_in)

        resp = in_fn(product_name=sku, quantity=3, variant="黑色 11mm")
        assert resp["ok"] is False
        assert resp["executed"] is False
        assert resp["say_kind"] == "ask"
        assert resp["awaiting_confirm"] == {"patch": {"allow_new_variant": True}}
        assert "select_param" not in resp["data"]
        cands = resp["data"]["candidates"]
        assert len(cands) == 2
        for c in cands:
            assert c["name"] in ("黑色 10mm", "黑色 12mm")
            assert c["label"] == c["name"]
            assert "args" not in c
            assert "value" not in c

    def test_variant_ambiguous_hist_norm_collision_emits_select_param_no_awaiting_confirm(
        self, admin_client, default_warehouse_id, monkeypatch
    ):
        """Historical normalized-equivalent variants (M4 vs M四) cannot create new variant; must bind variant."""
        warehouse_mcp = _import_warehouse_mcp()
        tag = uuid.uuid4().hex[:6].upper()
        sku = f"HN-{tag}"
        mid = _create_material_with_stock(admin_client, default_warehouse_id, f"历史规格料{tag}", sku, qty=0)
        _insert_batch_direct(mid, default_warehouse_id, 5, variant="M4")
        _insert_batch_direct(mid, default_warehouse_id, 5, variant="M四")

        provider = _make_client_provider(admin_client, default_warehouse_id)
        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: provider)
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **kw: (None, None))
        tools = asyncio.run(warehouse_mcp.mcp.get_tools())
        schema = tools["stock_in"].to_mcp_tool().inputSchema
        in_fn = _tool_fn(warehouse_mcp.stock_in)

        base_args = {"product_name": sku, "quantity": 4, "variant": "m4"}
        resp = in_fn(**base_args)
        assert resp["awaiting_confirm"] is None
        assert resp["data"]["select_param"] == "variant"
        idx_cn = next(i for i, c in enumerate(resp["data"]["candidates"]) if c["value"] == "M四")
        bound = _bind_like_xiaozhi(schema, base_args, resp, idx_cn)

        res = in_fn(**bound)
        assert res["ok"] is True and res["executed"] is True, res
        batches = admin_client.get(
            "/api/materials/batches",
            params={"material_id": mid, "warehouse_id": default_warehouse_id},
        ).json()["batches"]
        by_v = {}
        for b in batches:
            by_v[b["variant"]] = by_v.get(b["variant"], 0) + b["quantity"]
        assert by_v == {"M4": 5, "M四": 9}


class TestQueryBatchAndResolveNameDisambiguation:
    def test_ambiguous_batch_emits_select_param_and_roundtrips(self, monkeypatch):
        warehouse_mcp = _import_warehouse_mcp()
        from providers.default import DefaultProvider

        batches_db = {
            "B-123": {
                "batch_no": "B-123",
                "material_name": "螺丝",
                "material_sku": "SCR-1",
                "quantity": 10,
                "initial_quantity": 10,
                "unit": "个",
                "location": "A-01",
                "variant": "M4",
                "is_exhausted": False,
            },
            "B-一二三": {
                "batch_no": "B-一二三",
                "material_name": "螺母",
                "material_sku": "NUT-1",
                "quantity": 20,
                "initial_quantity": 20,
                "unit": "个",
                "location": "B-02",
                "variant": "",
                "is_exhausted": False,
            },
        }

        class _StubBatchProvider(DefaultProvider):
            def __init__(self):
                super().__init__({"api_base_url": "http://stub/api"})

            def http_get(self, endpoint: str, params: dict = None) -> dict:
                bn = (params or {}).get("batch_no")
                if endpoint == "/batches/by-no" and bn in batches_db:
                    return {"success": True, "batch": batches_db[bn], "message": "ok"}
                return {"success": False, "error": "batch_not_found", "message": "not found"}

        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: _StubBatchProvider())
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **kw: (None, None))
        tools = asyncio.run(warehouse_mcp.mcp.get_tools())
        schema = tools["query_batch"].to_mcp_tool().inputSchema
        qb_fn = _tool_fn(warehouse_mcp.query_batch)

        # "b 一二三" normalizes to "B-一二三" via _normalize_batch_no and "B-123" via normalize_query
        base_args = {"batch_no": "b 一二三"}
        resp = qb_fn(**base_args)
        assert resp["ok"] is False
        assert resp["executed"] is False
        assert resp["say_kind"] == "ask"
        assert resp["awaiting_confirm"] is None
        assert resp["data"]["select_param"] == "batch_no"
        assert {c["value"] for c in resp["data"]["candidates"]} == {"B-123", "B-一二三"}

        for idx in range(2):
            bound = _bind_like_xiaozhi(schema, base_args, resp, idx)
            res = qb_fn(**bound)
            assert res["ok"] is True
            assert res["data"]["batch_no"] == bound["batch_no"]

    def test_resolve_name_emits_select_param_text(self, monkeypatch):
        warehouse_mcp = _import_warehouse_mcp()
        tools = asyncio.run(warehouse_mcp.mcp.get_tools())
        schema = tools["resolve_name"].to_mcp_tool().inputSchema

        raw = {
            "confident": False,
            "best_match": None,
            "candidates": [
                {"name": "传感器一二三", "score": 90.0, "entity_id": 1, "extra": {"sku": "SN-001"}},
                {"name": "传感器123", "score": 90.0, "entity_id": 2, "extra": {"sku": "SN-002"}},
            ],
        }
        resp = warehouse_mcp._wrap_response("resolve_name", raw)
        assert resp["data"]["select_param"] == "text"
        bound = _bind_like_xiaozhi(schema, {"text": "传感器"}, resp, 0)
        assert bound == {"text": "SN-001"}


class TestExternalERPAndFailClosedSafety:
    def test_external_erp_without_material_id_binds_sku_via_product_name(self, monkeypatch):
        warehouse_mcp = _import_warehouse_mcp()

        class _ExternalStubProvider:
            def query_stock(self, product_name, show_batches=False):
                if product_name == "EXT-001":
                    return {"success": True, "product": {"name": "传感器一二三", "sku": "EXT-001", "current_stock": 8, "unit": "个"}}
                return {
                    "success": False,
                    "error": "ambiguous_name",
                    "candidates": [
                        {"name": "传感器一二三", "score": 0.9, "entity_type": "material", "extra": {"sku": "EXT-001"}},
                        {"name": "传感器123", "score": 0.9, "entity_type": "material", "extra": {"sku": "EXT-002"}},
                    ],
                }

        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: _ExternalStubProvider())
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **kw: (None, None))
        tools = asyncio.run(warehouse_mcp.mcp.get_tools())
        schema = tools["query_stock"].to_mcp_tool().inputSchema
        q_fn = _tool_fn(warehouse_mcp.query_stock)

        base_args = {"product_name": "传感器"}
        resp = q_fn(**base_args)
        assert resp["data"]["select_param"] == "product_name"
        bound = _bind_like_xiaozhi(schema, base_args, resp, 0)
        assert bound == {"product_name": "EXT-001"}

        res = q_fn(**bound)
        assert res["ok"] is True and res["data"]["qty"] == 8

        # Calling unsupported material_id on external provider fails closed
        bad = q_fn(product_name="传感器", material_id=99)
        assert bad["ok"] is False and bad["say_kind"] == "fail"

    def test_indistinguishable_candidates_fail_closed_no_select_param(self):
        warehouse_mcp = _import_warehouse_mcp()
        resp = warehouse_mcp._wrap_response(
            "query_stock",
            {
                "success": False,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "重复项", "score": 90.0, "extra": {}},
                    {"name": "重复项", "score": 90.0, "extra": {}},
                ],
            },
        )
        assert resp["say_kind"] == "ask"
        assert "select_param" not in resp["data"]
        for c in resp["data"]["candidates"]:
            assert "args" not in c
            assert "value" not in c

    def test_executed_unknown_never_emits_select_param(self):
        warehouse_mcp = _import_warehouse_mcp()
        resp = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "executed": "unknown",
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "A", "score": 100.0, "entity_id": 1, "extra": {"sku": "S1"}},
                    {"name": "B", "score": 100.0, "entity_id": 2, "extra": {"sku": "S2"}},
                ],
            },
        )
        assert resp["executed"] == "unknown"
        assert "select_param" not in resp["data"]
        for c in resp["data"].get("candidates") or []:
            assert "args" not in c
            assert "value" not in c

    def test_b01_conflicting_variant_or_material_id_never_silently_omitted(self):
        """B-01: Never drop concrete candidate variant or material_id on conflict; either rebind cleanly or fail-closed."""
        warehouse_mcp = _import_warehouse_mcp()

        # 1) Mixed candidates (one concrete variant 'red', one no variant) + caller variant='blue':
        # cannot overwrite variant for candidate 2 -> MUST fail-closed (no select_param/args/value).
        resp_mixed = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "X", "score": 100.0, "entity_id": 7, "extra": {"sku": "S7", "variant": "red"}},
                    {"name": "X", "score": 100.0, "entity_id": 8, "extra": {"sku": "S8"}},
                ],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "X", "quantity": 1, "variant": "blue"},
                    "supports_material_id": True,
                    "supports_variant": True,
                },
            },
        )
        assert "select_param" not in resp_mixed["data"]
        for c in resp_mixed["data"]["candidates"]:
            assert "args" not in c and "value" not in c

        # 2) All concrete variants ('red' vs 'green') + caller variant='blue' (no material_id conflict):
        # switches to select_param='variant' with BOTH material_id and variant so merged args match displayed label.
        resp_all_v = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "X", "score": 100.0, "entity_id": 7, "extra": {"sku": "S7", "variant": "red"}},
                    {"name": "X", "score": 100.0, "entity_id": 8, "extra": {"sku": "S8", "variant": "green"}},
                ],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "X", "quantity": 1, "variant": "blue"},
                    "supports_material_id": True,
                    "supports_variant": True,
                },
            },
        )
        assert resp_all_v["data"]["select_param"] == "variant"
        assert resp_all_v["data"]["candidates"][0]["args"] == {"material_id": 7, "variant": "red"}
        assert resp_all_v["data"]["candidates"][1]["args"] == {"material_id": 8, "variant": "green"}

        # 3) Inverse conflict: caller passed conflicting material_id=5 AND variant='blue' -> MUST fail-closed.
        resp_both_conflict = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "X", "score": 100.0, "entity_id": 7, "extra": {"sku": "S7", "variant": "red"}},
                    {"name": "X", "score": 100.0, "entity_id": 7, "extra": {"sku": "S7", "variant": "green"}},
                ],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "X", "quantity": 1, "material_id": 5, "variant": "blue"},
                    "supports_material_id": True,
                    "supports_variant": True,
                },
            },
        )
        assert "select_param" not in resp_both_conflict["data"]
        for c in resp_both_conflict["data"]["candidates"]:
            assert "args" not in c and "value" not in c

    def test_m05_empty_string_base_arg_triggers_conflict_and_fail_closed(self):
        """M-05: Empty string caller_args['variant']='' conflicts with concrete variant when select_param!='variant'."""
        warehouse_mcp = _import_warehouse_mcp()
        resp = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "X", "score": 100.0, "entity_id": 7, "extra": {"sku": "S7", "variant": "M4"}},
                    {"name": "X", "score": 100.0, "entity_id": 8, "extra": {"sku": "S8"}},
                ],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "X", "quantity": 1, "variant": ""},
                    "supports_material_id": True,
                    "supports_variant": True,
                },
            },
        )
        assert "select_param" not in resp["data"]
        for c in resp["data"]["candidates"]:
            assert "args" not in c and "value" not in c

    def test_m06_generic_kwargs_provider_not_mistaken_for_material_id_support(self, monkeypatch):
        """M-06: Legacy provider accepting **kwargs must NOT be treated as supporting material_id/variant."""
        warehouse_mcp = _import_warehouse_mcp()

        class _KwargsLegacyProvider:
            def query_stock(self, product_name, show_batches=False, **kwargs):
                return {
                    "success": False,
                    "error": "ambiguous_name",
                    "candidates": [
                        {"name": "传感器一二三", "score": 0.95, "entity_id": 11, "extra": {"sku": "LEG-1"}},
                        {"name": "传感器123", "score": 0.95, "entity_id": 12, "extra": {"sku": "LEG-2"}},
                    ],
                }

        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: _KwargsLegacyProvider())
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **kw: (None, None))
        q_fn = _tool_fn(warehouse_mcp.query_stock)

        resp = q_fn(product_name="传感器")
        assert resp["data"]["select_param"] == "product_name"
        assert [c["args"] for c in resp["data"]["candidates"]] == [
            {"product_name": "LEG-1"},
            {"product_name": "LEG-2"},
        ]
        # Explicit material_id fails closed rather than silently ignored by **kwargs
        bad = q_fn(product_name="传感器", material_id=11)
        assert bad["ok"] is False and bad["say_kind"] == "fail"

    def test_m02_m03_m04_default_provider_query_stock_invariants(self):
        """M-02: batch failure on explicit variant fails closed;
        M-03: explicit material_id requires matching response material_id;
        M-04: explicit variant beats fuzzy-inferred variant."""
        _import_warehouse_mcp()
        from providers.default import DefaultProvider

        # M-02: explicit variant + batches timeout -> fail-closed (never report whole-material stock)
        class _BatchErrProvider(DefaultProvider):
            def __init__(self):
                super().__init__({"api_base_url": "http://stub/api"})

            def http_get(self, path, params=None):
                if path == "/materials/product-stats":
                    return {
                        "material_id": 7, "name": "螺母", "sku": "N-7",
                        "current_stock": 25, "unit": "个", "safe_stock": None, "location": "",
                    }
                if path == "/materials/batches":
                    return {"success": False, "error": "backend_timeout", "message": "timeout"}
                return {"error": "unexpected"}

        r_m02 = _BatchErrProvider().query_stock("螺母", material_id=7, variant="red")
        assert r_m02["success"] is False
        assert r_m02["error"] == "backend_timeout"

        # M-03: explicit material_id=7 receives product-stats missing material_id -> fail-closed
        class _MissingIdProvider(DefaultProvider):
            def __init__(self):
                super().__init__({"api_base_url": "http://stub/api"})

            def http_get(self, path, params=None):
                if path == "/materials/product-stats":
                    return {
                        "name": "Y", "sku": "SKU-Y",
                        "current_stock": 18, "unit": "个", "safe_stock": None, "location": "",
                    }
                return {"error": "unexpected"}

        r_m03 = _MissingIdProvider().query_stock("X", material_id=7)
        assert r_m03["success"] is False
        assert r_m03["error"] == "invalid_lookup_response"

        # M-04: fuzzy resolves extra.variant='M4' while caller explicitly asked variant='M6' -> must filter by M6
        class _PrecedenceProvider(DefaultProvider):
            def __init__(self):
                super().__init__({"api_base_url": "http://stub/api"})

            def http_get(self, path, params=None):
                if path == "/materials/product-stats":
                    if (params or {}).get("material_id") == 30:
                        return {
                            "material_id": 30, "name": "轴承", "sku": "B-30",
                            "current_stock": 15, "unit": "个", "safe_stock": None, "location": "",
                        }
                    return {"success": False, "status_code": 404, "error": "产品不存在"}
                if path == "/fuzzy-match":
                    return {
                        "confident": True,
                        "best_match": {
                            "name": "轴承 M4", "score": 96.0, "entity_type": "material",
                            "entity_id": 30,
                            "extra": {"sku": "B-30", "canonical_name": "轴承", "variant": "M4"},
                        },
                        "candidates": [],
                    }
                if path == "/materials/batches":
                    return {
                        "batches": [
                            {"batch_no": "B1", "quantity": 10, "location": "A1", "variant": "M4"},
                            {"batch_no": "B2", "quantity": 5, "location": "A2", "variant": "M6"},
                        ]
                    }
                return {"error": "unexpected"}

        r_m04 = _PrecedenceProvider().query_stock("轴承 M4", variant="M6")
        assert r_m04["success"] is True
        assert r_m04["product"]["variant"] == "M6"
        assert r_m04["product"]["current_stock"] == 5


class TestMaterialIdSecurityBoundaries:
    @staticmethod
    def _cleanup_warehouse(wh_id: int) -> None:
        from database import get_db_connection
        from app import get_fuzzy_matcher

        conn = get_db_connection()
        try:
            cur = conn.cursor()
            for tbl in ("batch_consumptions", "inventory_records", "batches", "materials", "user_warehouses"):
                cur.execute(f"DELETE FROM {tbl} WHERE warehouse_id = ?", (wh_id,))
            cur.execute("DELETE FROM warehouses WHERE id = ?", (wh_id,))
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()
        get_fuzzy_matcher().invalidate_cache()

    def test_m01_malformed_boolean_float_zero_material_id_rejected_at_boundary(
        self, admin_client, default_warehouse_id
    ):
        """M-01: Boolean, fractional, string, zero, and negative material_ids must be rejected (HTTP 422)."""
        for endpoint, reason in (
            ("/api/materials/stock-in", "purchase"),
            ("/api/materials/stock-out", "consume"),
        ):
            for bad_id in (True, False, 0, -1, 1.5, "1"):
                r = admin_client.post(
                    endpoint,
                    json={
                        "product_name": "任何料",
                        "material_id": bad_id,
                        "quantity": 1,
                        "reason_category": reason,
                        "warehouse_id": default_warehouse_id,
                    },
                )
                assert r.status_code == 422, (endpoint, bad_id, r.status_code, r.text)

    def test_invalid_or_out_of_scope_material_id_never_falls_back_to_fuzzy(
        self, admin_client, default_warehouse_id
    ):
        tag = uuid.uuid4().hex[:6].upper()
        name = f"边界测试料{tag}"
        mid = _create_material_with_stock(
            admin_client, default_warehouse_id, name, f"SEC-{tag}", qty=15
        )

        # Create a second warehouse and ALWAYS clean it up so session SQLite stays single-warehouse
        wh2_resp = admin_client.post(
            "/api/warehouses",
            json={"name": f"隔离仓-{tag}", "slug": f"iso-{tag.lower()}"},
        )
        assert wh2_resp.status_code in (200, 201), wh2_resp.text
        wh2_id = wh2_resp.json()["id"]
        try:
            mid_wh2 = _create_material_with_stock(
                admin_client, wh2_id, f"异仓料{tag}", f"SEC2-{tag}", qty=15
            )

            # 1) Cross-warehouse material_id in stock_out MUST fail (must NOT fall back to fuzzy name)
            r_cross_out = admin_client.post(
                "/api/materials/stock-out",
                json={
                    "product_name": name,
                    "material_id": mid_wh2,
                    "quantity": 5,
                    "reason_category": "consume",
                    "fuzzy": True,
                    "warehouse_id": default_warehouse_id,
                },
            )
            assert r_cross_out.status_code == 200
            assert r_cross_out.json()["success"] is False

            # 2) Cross-warehouse material_id in stock_in MUST fail (m-01)
            r_cross_in = admin_client.post(
                "/api/materials/stock-in",
                json={
                    "product_name": name,
                    "material_id": mid_wh2,
                    "quantity": 5,
                    "reason_category": "purchase",
                    "fuzzy": True,
                    "warehouse_id": default_warehouse_id,
                },
            )
            assert r_cross_in.status_code == 200
            assert r_cross_in.json()["success"] is False

            # 3) Non-existent material_id in stock_in MUST fail (must NOT fall back to fuzzy name)
            r_missing = admin_client.post(
                "/api/materials/stock-in",
                json={
                    "product_name": name,
                    "material_id": 99999999,
                    "quantity": 5,
                    "reason_category": "purchase",
                    "fuzzy": True,
                    "warehouse_id": default_warehouse_id,
                },
            )
            assert r_missing.status_code == 200
            assert r_missing.json()["success"] is False

            # 4) Explicit-ID query_stock rejection must perform ZERO /fuzzy-match calls (m-01)
            provider = _make_client_provider(admin_client, default_warehouse_id)
            fuzzy_calls = []
            orig_get = provider.http_get

            def _spied_get(endpoint, params=None):
                if endpoint == "/fuzzy-match":
                    fuzzy_calls.append(params)
                return orig_get(endpoint, params=params)

            provider.http_get = _spied_get
            q_cross = provider.query_stock(name, material_id=mid_wh2)
            assert q_cross["success"] is False
            assert fuzzy_calls == [], f"Expected zero fuzzy fallback calls, got {fuzzy_calls}"

            # Verify neither warehouse's material stock changed
            s1 = admin_client.get(
                "/api/materials/product-stats",
                params={"material_id": mid, "warehouse_id": default_warehouse_id},
            ).json()
            s2 = admin_client.get(
                "/api/materials/product-stats",
                params={"material_id": mid_wh2, "warehouse_id": wh2_id},
            ).json()
            assert s1["current_stock"] == 15
            assert s2["current_stock"] == 15
        finally:
            self._cleanup_warehouse(wh2_id)

    def test_cross_tenant_and_restricted_user_material_id_rejected(
        self, admin_client, app_instance, default_warehouse_id, monkeypatch
    ):
        """m-01: Separate tenant and restricted warehouse user cannot read/write foreign material_id."""
        from fastapi.testclient import TestClient
        from database import get_db_connection
        from app import get_fuzzy_matcher

        monkeypatch.setenv("DEPLOY_MODE", "multi_tenant")

        tag = uuid.uuid4().hex[:6].upper()
        mid_t1 = _create_material_with_stock(
            admin_client, default_warehouse_id, f"租户1料{tag}", f"T1-{tag}", qty=12
        )

        # Temporarily promote admin to global admin to create Tenant 2, then always restore tenant_id=1
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("UPDATE users SET tenant_id = NULL WHERE username = 'admin'")
        conn.commit()
        conn.close()

        t2_id = None
        t2_wh_id = None
        restricted_uid = None
        wh2_t1_id = None
        try:
            t2_resp = admin_client.post(
                "/api/tenants",
                json={"name": f"隔离租户-{tag}", "slug": f"t-iso-{tag.lower()}"},
            )
            assert t2_resp.status_code == 200, t2_resp.text
            t2_id = t2_resp.json()["id"]

            w2_resp = admin_client.post(
                "/api/warehouses",
                json={"name": f"T2默认仓-{tag}", "slug": f"wh-t2-{tag.lower()}", "tenant_id": t2_id},
            )
            assert w2_resp.status_code == 200, w2_resp.text
            t2_wh_id = w2_resp.json()["id"]

            u2_name = f"t2op_{tag.lower()}"
            u2_resp = admin_client.post(
                "/api/users",
                json={
                    "username": u2_name,
                    "password": "Password123!",
                    "display_name": f"T2Op {tag}",
                    "role": "operate",
                    "tenant_id": t2_id,
                },
            )
            assert u2_resp.status_code == 200, u2_resp.text
            u2_id = u2_resp.json()["id"]
            grant2 = admin_client.put(
                f"/api/users/{u2_id}/warehouses",
                json={"warehouse_ids": [t2_wh_id]},
            )
            assert grant2.status_code == 200, grant2.text

            # Also create a restricted user in Tenant 1 bound ONLY to a second warehouse wh2_t1_id
            w_res = admin_client.post(
                "/api/warehouses",
                json={"name": f"T1受限仓-{tag}", "slug": f"wh-res-{tag.lower()}", "tenant_id": 1},
            )
            assert w_res.status_code == 200, w_res.text
            wh2_t1_id = w_res.json()["id"]

            ru_name = f"t1res_{tag.lower()}"
            ru_resp = admin_client.post(
                "/api/users",
                json={
                    "username": ru_name,
                    "password": "Password123!",
                    "display_name": f"Restricted {tag}",
                    "role": "operate",
                    "tenant_id": 1,
                },
            )
            assert ru_resp.status_code == 200, ru_resp.text
            restricted_uid = ru_resp.json()["id"]
            grant_r = admin_client.put(
                f"/api/users/{restricted_uid}/warehouses",
                json={"warehouse_ids": [wh2_t1_id]},
            )
            assert grant_r.status_code == 200, grant_r.text

            # Restore admin back to tenant 1 immediately before exercising foreign clients
            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("UPDATE users SET tenant_id = 1 WHERE username = 'admin'")
            conn.commit()
            conn.close()

            # 1) Foreign tenant client
            t2_client = TestClient(app_instance)
            login2 = t2_client.post("/api/auth/login", json={"username": u2_name, "password": "Password123!"})
            assert login2.status_code == 200 and login2.json().get("success") is True, login2.text

            r_out = t2_client.post(
                "/api/materials/stock-out",
                json={
                    "product_name": f"租户1料{tag}",
                    "material_id": mid_t1,
                    "quantity": 2,
                    "reason_category": "consume",
                    "warehouse_id": t2_wh_id,
                },
            )
            assert r_out.status_code == 200 and r_out.json()["success"] is False

            r_in = t2_client.post(
                "/api/materials/stock-in",
                json={
                    "product_name": f"租户1料{tag}",
                    "material_id": mid_t1,
                    "quantity": 2,
                    "reason_category": "purchase",
                    "warehouse_id": t2_wh_id,
                },
            )
            assert r_in.status_code == 200 and r_in.json()["success"] is False

            r_stats = t2_client.get(
                "/api/materials/product-stats",
                params={"material_id": mid_t1, "warehouse_id": t2_wh_id},
            )
            assert r_stats.status_code == 404

            # 2) Restricted Tenant 1 user (only authorized for wh2_t1_id, NOT default_warehouse_id)
            res_client = TestClient(app_instance)
            login_r = res_client.post("/api/auth/login", json={"username": ru_name, "password": "Password123!"})
            assert login_r.status_code == 200 and login_r.json().get("success") is True, login_r.text

            # Trying unauthorized warehouse_id directly -> 403
            r_unauth_wh = res_client.post(
                "/api/materials/stock-out",
                json={
                    "product_name": f"租户1料{tag}",
                    "material_id": mid_t1,
                    "quantity": 2,
                    "reason_category": "consume",
                    "warehouse_id": default_warehouse_id,
                },
            )
            assert r_unauth_wh.status_code == 403

            # Trying own authorized warehouse_id with foreign warehouse's material_id -> fail-closed
            r_cross_wh = res_client.post(
                "/api/materials/stock-out",
                json={
                    "product_name": f"租户1料{tag}",
                    "material_id": mid_t1,
                    "quantity": 2,
                    "reason_category": "consume",
                    "warehouse_id": wh2_t1_id,
                },
            )
            assert r_cross_wh.status_code == 200 and r_cross_wh.json()["success"] is False

            r_cross_stats = res_client.get(
                "/api/materials/product-stats",
                params={"material_id": mid_t1, "warehouse_id": wh2_t1_id},
            )
            assert r_cross_stats.status_code == 404

            # Tenant 1 inventory remains completely untouched
            s1 = admin_client.get(
                "/api/materials/product-stats",
                params={"material_id": mid_t1, "warehouse_id": default_warehouse_id},
            ).json()
            assert s1["current_stock"] == 12
        finally:
            conn = get_db_connection()
            try:
                cur = conn.cursor()
                cur.execute("UPDATE users SET tenant_id = 1 WHERE username = 'admin'")
                if restricted_uid is not None:
                    cur.execute("DELETE FROM sessions WHERE user_id = ?", (restricted_uid,))
                    cur.execute("DELETE FROM api_keys WHERE user_id = ?", (restricted_uid,))
                    cur.execute("DELETE FROM inventory_records WHERE operator_user_id = ?", (restricted_uid,))
                    cur.execute("DELETE FROM user_warehouses WHERE user_id = ?", (restricted_uid,))
                    cur.execute("DELETE FROM users WHERE id = ?", (restricted_uid,))
                if wh2_t1_id is not None:
                    for tbl in ("batch_consumptions", "inventory_records", "batches", "materials", "contacts", "api_keys", "mcp_connections", "user_warehouses"):
                        cur.execute(f"DELETE FROM {tbl} WHERE warehouse_id = ?", (wh2_t1_id,))
                    cur.execute("DELETE FROM warehouses WHERE id = ?", (wh2_t1_id,))
                if t2_id is not None:
                    for tbl in ("batch_consumptions", "inventory_records", "batches", "materials", "contacts", "api_keys", "mcp_connections", "erp_providers"):
                        cur.execute(f"DELETE FROM {tbl} WHERE tenant_id = ?", (t2_id,))
                    cur.execute(
                        "DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE tenant_id = ?)",
                        (t2_id,),
                    )
                    cur.execute(
                        "DELETE FROM user_warehouses WHERE user_id IN (SELECT id FROM users WHERE tenant_id = ?)",
                        (t2_id,),
                    )
                    cur.execute("DELETE FROM users WHERE tenant_id = ?", (t2_id,))
                    cur.execute("DELETE FROM warehouses WHERE tenant_id = ?", (t2_id,))
                    cur.execute("DELETE FROM tenants WHERE id = ?", (t2_id,))
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
            finally:
                conn.close()
            get_fuzzy_matcher().invalidate_cache()

    def test_disabled_material_id_rejected_in_write(self, admin_client, default_warehouse_id):
        from database import get_db_connection

        tag = uuid.uuid4().hex[:6].upper()
        name = f"禁用料{tag}"
        mid = _create_material_with_stock(
            admin_client, default_warehouse_id, name, f"DIS-{tag}", qty=10
        )
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("UPDATE materials SET is_disabled = 1 WHERE id = ?", (mid,))
        conn.commit()
        conn.close()

        r_out = admin_client.post(
            "/api/materials/stock-out",
            json={
                "product_name": name,
                "material_id": mid,
                "quantity": 2,
                "reason_category": "consume",
                "warehouse_id": default_warehouse_id,
            },
        )
        assert r_out.json()["success"] is False

        r_in = admin_client.post(
            "/api/materials/stock-in",
            json={
                "product_name": name,
                "material_id": mid,
                "quantity": 2,
                "reason_category": "purchase",
                "warehouse_id": default_warehouse_id,
            },
        )
        assert r_in.json()["success"] is False


class TestSharedRuntimeAskCompactionDisambiguation:
    def test_compaction_preserves_intact_select_param_and_args(self):
        from mcp_shared_runtime import _enforce_ws_frame_budget

        huge_payload = {
            "ok": False,
            "executed": False,
            "say": "存在多个候选：" + ("很长说明" * 2000),
            "say_kind": "ask",
            "data": {
                "select_param": "material_id",
                "candidates": [
                    {
                        "name": "传感器一二三",
                        "label": "传感器一二三（SN-001）",
                        "sku": "SN-001",
                        "spec": "",
                        "entity_id": 101,
                        "value": 101,
                        "args": {"material_id": 101},
                    },
                    {
                        "name": "传感器123",
                        "label": "传感器123（SN-002）",
                        "sku": "SN-002",
                        "spec": "",
                        "entity_id": 102,
                        "value": 102,
                        "args": {"material_id": 102},
                    },
                ],
            },
            "awaiting_confirm": None,
        }
        raw_frame = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(huge_payload, ensure_ascii=False)}],
                    "structuredContent": huge_payload,
                    "isError": False,
                },
            },
            ensure_ascii=False,
        )
        compacted = _enforce_ws_frame_budget(raw_frame)
        assert len(compacted.encode("utf-8")) <= 12_288
        parsed = json.loads(compacted)
        body = json.loads(parsed["result"]["content"][0]["text"])
        assert body["say_kind"] == "ask"
        assert body["data"]["select_param"] == "material_id"
        assert [c["args"] for c in body["data"]["candidates"]] == [
            {"material_id": 101},
            {"material_id": 102},
        ]
        assert [c["value"] for c in body["data"]["candidates"]] == [101, 102]

    def test_compaction_drops_oversized_args_atomically(self):
        from mcp_shared_runtime import _enforce_ws_frame_budget

        huge_val = "X" * 500
        huge_payload = {
            "ok": False,
            "executed": False,
            "say": "存在多个候选：" + ("很长说明" * 2000),
            "say_kind": "ask",
            "data": {
                "select_param": "variant",
                "candidates": [
                    {
                        "name": "规格1",
                        "label": "规格1",
                        "sku": "",
                        "spec": huge_val,
                        "value": huge_val,
                        "args": {"variant": huge_val},
                    },
                    {
                        "name": "规格2",
                        "label": "规格2",
                        "sku": "",
                        "spec": "短规格",
                        "value": "短规格",
                        "args": {"variant": "短规格"},
                    },
                ],
            },
            "awaiting_confirm": None,
        }
        raw_frame = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(huge_payload, ensure_ascii=False)}],
                    "structuredContent": huge_payload,
                    "isError": False,
                },
            },
            ensure_ascii=False,
        )
        compacted = _enforce_ws_frame_budget(raw_frame)
        body = json.loads(json.loads(compacted)["result"]["content"][0]["text"])
        assert body["say_kind"] == "ask"
        # Oversized args cannot be truncated safely -> atomically stripped
        assert "select_param" not in body["data"]
        for c in body["data"]["candidates"]:
            assert "args" not in c
            assert "value" not in c

    def test_m07_compaction_keeps_shared_long_prefix_labels_visually_distinct(self):
        """M-07: Labels sharing 96-char prefix differing at char 97 stay visually distinct; identical labels fail-closed."""
        from mcp_shared_runtime import _enforce_ws_frame_budget

        prefix = "P" * 96
        payload_diff = {
            "ok": False,
            "executed": False,
            "say": "存在多个候选：" + ("很长说明" * 2000),
            "say_kind": "ask",
            "data": {
                "select_param": "variant",
                "candidates": [
                    {
                        "name": "料A",
                        "label": f"{prefix}A",
                        "sku": "S1",
                        "spec": f"{prefix}A",
                        "value": f"{prefix}A",
                        "args": {"variant": f"{prefix}A"},
                    },
                    {
                        "name": "料A",
                        "label": f"{prefix}B",
                        "sku": "S1",
                        "spec": f"{prefix}B",
                        "value": f"{prefix}B",
                        "args": {"variant": f"{prefix}B"},
                    },
                ],
            },
            "awaiting_confirm": None,
        }
        frame_diff = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 9,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload_diff, ensure_ascii=False)}],
                    "structuredContent": payload_diff,
                    "isError": False,
                },
            },
            ensure_ascii=False,
        )
        compacted_diff = _enforce_ws_frame_budget(frame_diff)
        body_diff = json.loads(json.loads(compacted_diff)["result"]["content"][0]["text"])
        labels_diff = [c["label"] for c in body_diff["data"]["candidates"]]
        assert len(set(labels_diff)) == 2
        assert body_diff["data"]["select_param"] == "variant"

        # Visually identical labels MUST strip executable bindings atomically
        payload_same = {
            "ok": False,
            "executed": False,
            "say": "存在多个候选：" + ("很长说明" * 2000),
            "say_kind": "ask",
            "data": {
                "select_param": "material_id",
                "candidates": [
                    {"name": "相同", "label": "相同", "sku": "", "spec": "", "value": 1, "args": {"material_id": 1}},
                    {"name": "相同", "label": "相同", "sku": "", "spec": "", "value": 2, "args": {"material_id": 2}},
                ],
            },
            "awaiting_confirm": None,
        }
        frame_same = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload_same, ensure_ascii=False)}],
                    "structuredContent": payload_same,
                    "isError": False,
                },
            },
            ensure_ascii=False,
        )
        compacted_same = _enforce_ws_frame_budget(frame_same)
        body_same = json.loads(json.loads(compacted_same)["result"]["content"][0]["text"])
        assert "select_param" not in body_same["data"]
        for c in body_same["data"]["candidates"]:
            assert "args" not in c and "value" not in c
