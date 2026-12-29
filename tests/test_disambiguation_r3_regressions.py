"""R3 architectural convergence regression tests covering all 12 findings from R2 Codex Review.

Covers:
- B-01: Mixed-ID fallback fails closed when caller_args already holds material_id.
- B-02: Concrete variants never silently omitted (neither on material_id-only providers nor unique SKU fallback).
- B-03: Explicit executed=True on failed responses is preserved and never emits executable selection metadata.
- B-04: Normal-sized frames enforce final display label uniqueness (and collision-aware shortening on >120-char specs).
- M-01: Disabled materials are rejected on explicit material_id reads (/product-stats, /batches, query_stock) with zero fuzzy fallback.
- M-02: Non-positive material_id (0, -1) rejected at shared MCP boundary before invoking any provider.
- M-03: Explicit material_id response identity validated at shared MCP query_stock boundary across all providers.
- M-04: Candidate uniqueness validated on FINAL merged args (caller_args | cand["args"]).
- M-05: Batch routing fallback disabled when explicit variant filter is provided.
- M-06: Malformed batch rows missing 'variant' or valid 'quantity' fail closed on explicit variant query.
- M-07: Exact-first scoped location matching prevents A-01 vs A01 location disambiguation loop.
- m-01: Escaped lone-surrogate identifiers (\\ud800) handled cleanly in _enforce_ws_frame_budget without UnicodeEncodeError.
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


def _create_material_and_batch(admin_client, warehouse_id: int, name: str, sku: str, batches: list[dict]) -> int:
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
    for b in batches:
        bn = b.get("batch_no") or f"R3-{uuid.uuid4().hex[:10].upper()}"
        cur.execute(
            """
            INSERT INTO batches (batch_no, material_id, quantity, initial_quantity,
                                 is_exhausted, warehouse_id, created_at, location,
                                 variant, tenant_id)
            VALUES (?, ?, ?, ?, 0, ?, CURRENT_TIMESTAMP, ?, ?, 1)
            """,
            (bn, mid, b["qty"], b["qty"], warehouse_id, b.get("location", ""), b.get("variant", "")),
        )
    conn.commit()
    conn.close()
    get_fuzzy_matcher().invalidate_cache()
    return mid


def _make_client_provider(client, default_warehouse_id: int):
    _import_warehouse_mcp()
    from providers.default import DefaultProvider

    class _TestClientProvider(DefaultProvider):
        def __init__(self):
            super().__init__({"api_base_url": "http://testserver/api"})

        def http_get(self, endpoint: str, params: dict = None) -> dict:
            p = dict(params or {})
            if "warehouse_id" not in p:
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
            if "warehouse_id" not in payload:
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


class TestR2BlockerRegressions:
    def test_b01_mixed_id_fallback_rejects_when_caller_holds_material_id(self):
        warehouse_mcp = _import_warehouse_mcp()
        resp = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "X", "score": 100.0, "entity_id": 7, "extra": {"sku": "S7"}},
                    {"name": "X", "score": 100.0, "entity_id": None, "extra": {"sku": "S8"}},
                ],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "X", "quantity": 1, "material_id": 5},
                    "supports_material_id": True,
                    "supports_variant": True,
                },
            },
        )
        assert resp["say_kind"] == "ask"
        assert "select_param" not in resp["data"]
        for c in resp["data"]["candidates"]:
            assert "args" not in c and "value" not in c

    def test_b02_concrete_variant_never_silently_omitted(self):
        warehouse_mcp = _import_warehouse_mcp()

        # 1) Provider supports material_id without variant -> MUST fail closed
        resp_no_var = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "X", "score": 100.0, "entity_id": 7, "extra": {"sku": "S7", "variant": "red"}},
                    {"name": "X", "score": 100.0, "entity_id": 8, "extra": {"sku": "S8", "variant": "green"}},
                ],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "X", "quantity": 1},
                    "supports_material_id": True,
                    "supports_variant": False,
                },
            },
        )
        assert "select_param" not in resp_no_var["data"]
        for c in resp_no_var["data"]["candidates"]:
            assert "args" not in c and "value" not in c

        # 2) Unique SKU fallback on provider that supports variant -> MUST include variant
        resp_sku_var = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "X", "score": 100.0, "extra": {"sku": "S7", "variant": "red"}},
                    {"name": "X", "score": 100.0, "extra": {"sku": "S8", "variant": "green"}},
                ],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "X", "quantity": 1},
                    "supports_material_id": False,
                    "supports_variant": True,
                },
            },
        )
        assert resp_sku_var["data"]["select_param"] == "product_name"
        assert [c["args"] for c in resp_sku_var["data"]["candidates"]] == [
            {"product_name": "S7", "variant": "red"},
            {"product_name": "S8", "variant": "green"},
        ]

        # 3) External provider without variant support + concrete variant -> MUST fail closed
        resp_ext_no_var = warehouse_mcp._wrap_response(
            "query_stock",
            {
                "success": False,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "X", "score": 100.0, "extra": {"sku": "S7", "variant": "red"}},
                    {"name": "X", "score": 100.0, "extra": {"sku": "S8", "variant": "green"}},
                ],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "X"},
                    "supports_material_id": False,
                    "supports_variant": False,
                },
            },
        )
        assert "select_param" not in resp_ext_no_var["data"]
        for c in resp_ext_no_var["data"]["candidates"]:
            assert "args" not in c and "value" not in c

    def test_b03_explicit_executed_true_on_failed_response_never_becomes_executable_ask(self):
        warehouse_mcp = _import_warehouse_mcp()
        resp = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "executed": True,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "A", "score": 100.0, "entity_id": 7, "extra": {"sku": "S7"}},
                    {"name": "B", "score": 100.0, "entity_id": 8, "extra": {"sku": "S8"}},
                ],
            },
        )
        assert resp["ok"] is False
        assert resp["executed"] is True
        assert resp["say_kind"] == "fail"
        assert resp["awaiting_confirm"] is None
        assert "未执行" not in resp["say"]
        assert "select_param" not in resp["data"]
        for c in resp["data"].get("candidates") or []:
            assert "args" not in c and "value" not in c

    def test_b04_normal_frame_long_prefix_variants_stay_distinct_and_identical_labels_fail_closed(self):
        warehouse_mcp = _import_warehouse_mcp()
        prefix = "V" * 120
        v1, v2 = f"{prefix}1", f"{prefix}2"

        # Collision-aware shortening preserves distinct labels on normal-sized frames
        resp_long = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "料", "score": 100.0, "entity_id": 7, "extra": {"sku": "S7", "variant": v1}},
                    {"name": "料", "score": 100.0, "entity_id": 7, "extra": {"sku": "S7", "variant": v2}},
                ],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "料", "quantity": 1},
                    "supports_material_id": True,
                    "supports_variant": True,
                },
            },
        )
        labels = [c["label"] for c in resp_long["data"]["candidates"]]
        assert len(set(labels)) == 2
        assert resp_long["data"]["select_param"] == "variant"
        assert [c["args"]["variant"] for c in resp_long["data"]["candidates"]] == [v1, v2]

        # Genuinely identical final labels (same name, no spec, no sku) MUST fail closed even with distinct entity_ids
        resp_same_lbl = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "同名无码", "score": 100.0, "entity_id": 7, "extra": {}},
                    {"name": "同名无码", "score": 100.0, "entity_id": 8, "extra": {}},
                ],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "同名无码", "quantity": 1},
                    "supports_material_id": True,
                    "supports_variant": True,
                },
            },
        )
        assert "select_param" not in resp_same_lbl["data"]
        for c in resp_same_lbl["data"]["candidates"]:
            assert "args" not in c and "value" not in c


class TestR2MajorAndMinorRegressions:
    def test_m01_disabled_material_rejected_by_explicit_id_reads_with_zero_fuzzy(
        self, admin_client, default_warehouse_id
    ):
        from database import get_db_connection

        tag = uuid.uuid4().hex[:6].upper()
        name = f"禁用读料{tag}"
        mid = _create_material_and_batch(
            admin_client, default_warehouse_id, name, f"DR-{tag}", [{"qty": 9, "location": "A-01"}]
        )
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("UPDATE materials SET is_disabled = 1 WHERE id = ?", (mid,))
        conn.commit()
        conn.close()

        # Direct API endpoints reject disabled material by explicit material_id
        r_stats = admin_client.get(
            "/api/materials/product-stats",
            params={"material_id": mid, "warehouse_id": default_warehouse_id},
        )
        assert r_stats.status_code == 404
        r_batches = admin_client.get(
            "/api/materials/batches",
            params={"material_id": mid, "warehouse_id": default_warehouse_id},
        )
        assert r_batches.status_code == 404

        # DefaultProvider.query_stock fails closed with zero /fuzzy-match calls
        provider = _make_client_provider(admin_client, default_warehouse_id)
        fuzzy_calls = []
        orig_get = provider.http_get

        def _spy(endpoint, params=None):
            if endpoint == "/fuzzy-match":
                fuzzy_calls.append(params)
            return orig_get(endpoint, params=params)

        provider.http_get = _spy
        res = provider.query_stock(name, material_id=mid)
        assert res["success"] is False
        assert fuzzy_calls == []

    def test_m02_nonpositive_material_id_blocked_before_external_provider(self, monkeypatch):
        warehouse_mcp = _import_warehouse_mcp()
        invoked = []

        class _ExternalWithId:
            def query_stock(self, product_name, show_batches=False, material_id=None, variant=None):
                invoked.append(("query_stock", material_id))
                return {"success": True, "product": {"material_id": material_id, "name": product_name, "current_stock": 1, "unit": "个"}}

            def stock_in(self, product_name, quantity, reason_category, reason_note, operator, fuzzy,
                         location=None, contact_id=None, variant=None, allow_new_variant=False,
                         actual_operator=None, material_id=None):
                invoked.append(("stock_in", material_id))
                return {"success": True, "product": {"name": product_name, "in_quantity": quantity, "new_quantity": quantity, "unit": "个"}, "batch": {"batch_no": "B1"}}

            def stock_out(self, product_name, quantity, reason_category, reason_note, operator, fuzzy,
                          variant=None, location=None, batch_no=None, location_fuzzy=False,
                          allow_partial_fallback=False, actual_operator=None, material_id=None):
                invoked.append(("stock_out", material_id))
                return {"success": True, "product": {"name": product_name, "out_quantity": quantity, "new_quantity": 0, "unit": "个"}, "batch_consumptions": []}

        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: _ExternalWithId())
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **kw: (None, None))

        q_fn = _tool_fn(warehouse_mcp.query_stock)
        in_fn = _tool_fn(warehouse_mcp.stock_in)
        out_fn = _tool_fn(warehouse_mcp.stock_out)

        for bad_id in (0, -1, -99):
            assert q_fn(product_name="X", material_id=bad_id)["ok"] is False
            assert in_fn(product_name="X", quantity=1, material_id=bad_id)["ok"] is False
            assert out_fn(product_name="X", quantity=1, material_id=bad_id)["ok"] is False
        assert invoked == [], f"Provider should never be called for non-positive IDs, got {invoked}"

    def test_m03_external_provider_mismatched_or_missing_material_id_rejected(self, monkeypatch):
        warehouse_mcp = _import_warehouse_mcp()

        class _WrongIdProvider:
            def __init__(self, product_payload):
                self._payload = product_payload

            def query_stock(self, product_name, show_batches=False, material_id=None):
                return {"success": True, "product": dict(self._payload)}

        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **kw: (None, None))
        q_fn = _tool_fn(warehouse_mcp.query_stock)

        for bad_product in (
            {"material_id": 4, "name": "Wrong", "current_stock": 10, "unit": "个"},
            {"name": "Missing", "current_stock": 10, "unit": "个"},
            {"material_id": True, "name": "Bool", "current_stock": 10, "unit": "个"},
        ):
            monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda p=bad_product: _WrongIdProvider(p))
            res = q_fn(product_name="X", material_id=7)
            assert res["ok"] is False and res["say_kind"] == "fail"

    def test_m04_post_merge_duplicate_args_fail_closed(self):
        warehouse_mcp = _import_warehouse_mcp()
        resp = warehouse_mcp._wrap_response(
            "query_stock",
            {
                "success": False,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "X", "score": 100.0, "entity_id": 7, "extra": {"sku": "S7"}},
                    {"name": "X", "score": 100.0, "entity_id": 7, "extra": {"sku": "S7", "variant": "red"}},
                ],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "X", "variant": "red"},
                    "supports_material_id": True,
                    "supports_variant": True,
                },
            },
        )
        assert "select_param" not in resp["data"]
        for c in resp["data"]["candidates"]:
            assert "args" not in c and "value" not in c

    def test_m05_batch_routing_fallback_disabled_when_explicit_variant_provided(self):
        _import_warehouse_mcp()
        from providers.default import DefaultProvider

        class _BatchRoutingProvider(DefaultProvider):
            def __init__(self):
                super().__init__({"api_base_url": "http://stub/api"})

            def http_get(self, path, params=None):
                if path == "/materials/product-stats":
                    return {"success": False, "status_code": 404, "error": "产品不存在"}
                if path == "/fuzzy-match":
                    return {"confident": False, "best_match": None, "candidates": []}
                if path == "/batches/by-no":
                    return {
                        "success": True,
                        "batch": {"batch_no": "20261229-1", "material_name": "料", "variant": "blue", "quantity": 8, "unit": "个"},
                    }
                return {"error": "unexpected"}

        res = _BatchRoutingProvider().query_stock("20261229-1", variant="red")
        assert res["success"] is False

    @pytest.mark.parametrize(
        "bad_row",
        [
            {"quantity": 22},                           # missing variant key
            {"variant": "red"},                         # missing quantity key
            {"variant": "red", "quantity": True},       # boolean quantity
            {"variant": "red", "quantity": False},      # boolean quantity
            {"variant": "red", "quantity": "5"},        # numeric string quantity
            {"variant": "red", "quantity": float("nan")},
            {"variant": "red", "quantity": float("inf")},
            {"variant": "red", "quantity": float("-inf")},
        ],
    )
    def test_m06_malformed_batch_rows_fail_closed_on_explicit_variant(self, bad_row):
        _import_warehouse_mcp()
        from providers.default import DefaultProvider

        class _MalformedBatchRowsProvider(DefaultProvider):
            def __init__(self):
                super().__init__({"api_base_url": "http://stub/api"})

            def http_get(self, path, params=None):
                if path == "/materials/product-stats":
                    return {
                        "material_id": 7, "name": "螺母", "sku": "N-7",
                        "current_stock": 22, "unit": "个", "safe_stock": None, "location": "",
                    }
                if path == "/materials/batches":
                    return {"batches": [bad_row]}
                return {"error": "unexpected"}

        res = _MalformedBatchRowsProvider().query_stock("螺母", material_id=7, variant="red")
        assert res["success"] is False
        assert res["error"] == "invalid_batches_response"

    def test_m06_valid_finite_batch_row_control_passes(self):
        _import_warehouse_mcp()
        from providers.default import DefaultProvider

        class _ValidBatchRowsProvider(DefaultProvider):
            def __init__(self):
                super().__init__({"api_base_url": "http://stub/api"})

            def http_get(self, path, params=None):
                if path == "/materials/product-stats":
                    return {
                        "material_id": 7, "name": "螺母", "sku": "N-7",
                        "current_stock": 22, "unit": "个", "safe_stock": None, "location": "",
                    }
                if path == "/materials/batches":
                    return {"batches": [{"batch_no": "B1", "variant": "red", "quantity": 5, "location": "A1"}]}
                return {"error": "unexpected"}

        res = _ValidBatchRowsProvider().query_stock("螺母", material_id=7, variant="red")
        assert res["success"] is True
        assert res["product"]["current_stock"] == 5
        assert res["product"]["variant"] == "red"

    def test_m07_exact_scoped_location_prevents_a01_loop(self, admin_client, default_warehouse_id, monkeypatch):
        warehouse_mcp = _import_warehouse_mcp()
        tag = uuid.uuid4().hex[:6].upper()
        sku = f"LOCLOOP-{tag}"
        mid = _create_material_and_batch(
            admin_client,
            default_warehouse_id,
            f"库位碰撞料{tag}",
            sku,
            [
                {"qty": 10, "location": "A-01"},
                {"qty": 10, "location": "A01"},
            ],
        )

        provider = _make_client_provider(admin_client, default_warehouse_id)
        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: provider)
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **kw: (None, None))
        out_fn = _tool_fn(warehouse_mcp.stock_out)

        # Ambiguous prefix 'A' -> returns location_ambiguous with A-01 and A01
        resp = out_fn(product_name=sku, quantity=3, location="A")
        assert resp["ok"] is False and resp["say_kind"] == "ask"
        assert resp["data"]["select_param"] == "location"
        by_val = {c["value"]: c for c in resp["data"]["candidates"]}
        assert {"A-01", "A01"}.issubset(by_val.keys())

        # Replaying selected exact location 'A-01' must succeed immediately (no loop!)
        res = out_fn(product_name=sku, quantity=3, **by_val["A-01"]["args"])
        assert res["ok"] is True and res["executed"] is True, res

        batches = admin_client.get(
            "/api/materials/batches",
            params={"material_id": mid, "warehouse_id": default_warehouse_id},
        ).json()["batches"]
        by_loc = {b["location"]: b["quantity"] for b in batches}
        assert by_loc == {"A-01": 7, "A01": 10}

    def test_minor01_escaped_lone_surrogate_does_not_crash_frame_compaction(self):
        from mcp_shared_runtime import _enforce_ws_frame_budget

        # Build valid ASCII JSON containing escaped lone surrogate \ud800
        raw_frame = (
            '{"jsonrpc":"2.0","id":11,"result":{"content":[{"type":"text","text":'
            + json.dumps(
                json.dumps(
                    {
                        "ok": False,
                        "executed": False,
                        "say": "存在多个候选：" + ("说明" * 3000),
                        "say_kind": "ask",
                        "data": {
                            "select_param": "variant",
                            "candidates": [
                                {"name": "A", "label": "A", "sku": "S1", "spec": "", "value": "\ud800", "args": {"variant": "\ud800"}},
                                {"name": "B", "label": "B", "sku": "S2", "spec": "", "value": "ok", "args": {"variant": "ok"}},
                            ],
                        },
                        "awaiting_confirm": None,
                    },
                    ensure_ascii=True,
                ),
                ensure_ascii=True,
            )
            + '}],"isError":false}}'
        )
        compacted = _enforce_ws_frame_budget(raw_frame)
        assert len(compacted.encode("utf-8")) <= 12_288
        body = json.loads(json.loads(compacted)["result"]["content"][0]["text"])
        assert body["say_kind"] == "ask"
        assert "select_param" not in body["data"]
        for c in body["data"]["candidates"]:
            assert "args" not in c and "value" not in c


class TestR3AuditRegressions:
    """Regressions for all 10 findings from fresh Codex R3 Review (job-20261229130427-701993)."""

    @pytest.mark.parametrize("bad_exec", [1, "true", "yes", None, {}])
    def test_r3_b01_non_false_explicit_executed_fails_closed_no_bindings(self, bad_exec):
        warehouse_mcp = _import_warehouse_mcp()
        resp = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "executed": bad_exec,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "A", "score": 100.0, "entity_id": 7, "extra": {"sku": "S7"}},
                    {"name": "B", "score": 100.0, "entity_id": 8, "extra": {"sku": "S8"}},
                ],
            },
        )
        assert resp["ok"] is False
        assert resp["executed"] == "unknown"
        assert resp["say_kind"] == "fail"
        assert "select_param" not in resp["data"]
        for c in resp["data"].get("candidates") or []:
            assert "args" not in c and "value" not in c

    def test_r3_b02_mixed_id_candidates_on_id_capable_provider_fail_closed(self):
        warehouse_mcp = _import_warehouse_mcp()
        resp = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "X", "score": 100.0, "entity_id": 7, "extra": {"sku": "X7"}},
                    {"name": "Y", "score": 100.0, "entity_id": None, "extra": {"sku": "Y8"}},
                ],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "X", "quantity": 1},
                    "supports_material_id": True,
                    "supports_variant": True,
                },
            },
        )
        assert resp["say_kind"] == "ask"
        assert "select_param" not in resp["data"]
        for c in resp["data"]["candidates"]:
            assert "args" not in c and "value" not in c

    def test_r3_b03_singleton_extra_variants_bound_explicitly_on_stock_in(self):
        """Same-name materials with singleton extra.variants=['red']/['blue'] bind variant in args."""
        warehouse_mcp = _import_warehouse_mcp()
        resp = warehouse_mcp._wrap_response(
            "stock_in",
            {
                "success": False,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "X", "score": None, "entity_id": 1, "extra": {"sku": "S1", "variants": ["red"]}},
                    {"name": "X", "score": None, "entity_id": 2, "extra": {"sku": "S2", "variants": ["blue"]}},
                ],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "X", "quantity": 5},
                    "supports_material_id": True,
                    "supports_variant": True,
                },
            },
        )
        assert resp["data"]["select_param"] == "material_id"
        assert [c["label"] for c in resp["data"]["candidates"]] == ["X（red）", "X（blue）"]
        assert [c["args"] for c in resp["data"]["candidates"]] == [
            {"material_id": 1, "variant": "red"},
            {"material_id": 2, "variant": "blue"},
        ]

        # When provider does NOT support variant, singleton extra.variants MUST fail closed
        resp_no_var = warehouse_mcp._wrap_response(
            "stock_in",
            {
                "success": False,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "X", "score": None, "entity_id": 1, "extra": {"sku": "S1", "variants": ["red"]}},
                    {"name": "X", "score": None, "entity_id": 2, "extra": {"sku": "S2", "variants": ["blue"]}},
                ],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "X", "quantity": 5},
                    "supports_material_id": True,
                    "supports_variant": False,
                },
            },
        )
        assert "select_param" not in resp_no_var["data"]
        for c in resp_no_var["data"]["candidates"]:
            assert "args" not in c and "value" not in c

    def test_r3_m01_non_bool_truthy_success_rejected_in_query_stock_and_wrap(self, monkeypatch):
        warehouse_mcp = _import_warehouse_mcp()

        class _TruthySuccessProvider:
            def query_stock(self, product_name, show_batches=False, material_id=None):
                return {
                    "success": 1,
                    "product": {"material_id": 8, "name": "wrong", "current_stock": 23, "unit": "个"},
                }

        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: _TruthySuccessProvider())
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **kw: (None, None))
        q_fn = _tool_fn(warehouse_mcp.query_stock)
        res = q_fn(product_name="X", material_id=7)
        assert res["ok"] is False and res["say_kind"] == "fail"

        # Direct _wrap_response also rejects non-bool success=1
        wrapped = warehouse_mcp._wrap_response(
            "query_stock",
            {"success": 1, "product": {"name": "wrong", "current_stock": 23, "unit": "个"}},
        )
        assert wrapped["ok"] is False and wrapped["say_kind"] == "fail"

    def test_r3_m02_upstream_awaiting_confirm_and_non_dict_compaction_block_bindings(self):
        warehouse_mcp = _import_warehouse_mcp()
        from mcp_shared_runtime import _enforce_ws_frame_budget

        # 1) Upstream awaiting_confirm preserved and blocks executable bindings
        resp = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "ambiguous_name",
                "awaiting_confirm": {"patch": {"allow_partial_fallback": True}},
                "candidates": [
                    {"name": "A", "score": 100.0, "entity_id": 7, "extra": {"sku": "S7"}},
                    {"name": "B", "score": 100.0, "entity_id": 8, "extra": {"sku": "S8"}},
                ],
            },
        )
        assert resp["awaiting_confirm"] == {"patch": {"allow_partial_fallback": True}}
        assert "select_param" not in resp["data"]
        for c in resp["data"]["candidates"]:
            assert "args" not in c and "value" not in c

        # 2) Oversized wire payload with non-dict awaiting_confirm=[] strips bindings
        payload = {
            "ok": False,
            "executed": False,
            "say": "存在多个候选：" + ("说明" * 2500),
            "say_kind": "ask",
            "data": {
                "select_param": "material_id",
                "candidates": [
                    {"name": "A", "label": "A", "sku": "S1", "spec": "", "value": 1, "args": {"material_id": 1}},
                    {"name": "B", "label": "B", "sku": "S2", "spec": "", "value": 2, "args": {"material_id": 2}},
                ],
            },
            "awaiting_confirm": [],
        }
        raw_frame = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                    "structuredContent": payload,
                    "isError": False,
                },
            },
            ensure_ascii=False,
        )
        compacted = _enforce_ws_frame_budget(raw_frame)
        body = json.loads(json.loads(compacted)["result"]["content"][0]["text"])
        assert "select_param" not in body["data"]
        for c in body["data"]["candidates"]:
            assert "args" not in c and "value" not in c

    def test_r3_m03_batches_string_false_success_envelope_rejected(self):
        _import_warehouse_mcp()
        from providers.default import DefaultProvider

        class _StringFalseBatchesProvider(DefaultProvider):
            def __init__(self):
                super().__init__({"api_base_url": "http://stub/api"})

            def http_get(self, path, params=None):
                if path == "/materials/product-stats":
                    return {
                        "material_id": 7, "name": "螺母", "sku": "N-7",
                        "current_stock": 22, "unit": "个", "safe_stock": None, "location": "",
                    }
                if path == "/materials/batches":
                    return {"success": "false", "batches": []}
                return {"error": "unexpected"}

        res = _StringFalseBatchesProvider().query_stock("螺母", material_id=7, variant="red")
        assert res["success"] is False

    def test_r3_m04_escaped_lone_surrogates_in_ack_and_unknown_compaction_do_not_crash(self):
        from mcp_shared_runtime import _enforce_ws_frame_budget

        # 1) Executed write ack with escaped \ud800 in say and data.name
        ack_payload = {
            "ok": True,
            "executed": True,
            "say": "已出库\ud800" + ("详情" * 3000),
            "say_kind": "tell",
            "data": {"name": "物料\ud800", "out_qty": 1, "after": 9, "unit": "个"},
            "awaiting_confirm": None,
        }
        ack_frame = (
            '{"jsonrpc":"2.0","id":13,"result":{"content":[{"type":"text","text":'
            + json.dumps(json.dumps(ack_payload, ensure_ascii=True), ensure_ascii=True)
            + '}],"isError":false}}'
        )
        compacted_ack = _enforce_ws_frame_budget(ack_frame)
        assert len(compacted_ack.encode("utf-8")) <= 12_288
        ack_body = json.loads(json.loads(compacted_ack)["result"]["content"][0]["text"])
        assert ack_body["executed"] is True

        # 2) Unknown-execution ack with escaped \ud800 in notice
        unk_payload = {
            "ok": False,
            "executed": "unknown",
            "say": "未知" + ("说明" * 3000),
            "say_kind": "fail",
            "data": {},
            "awaiting_confirm": None,
            "notice": "重要\ud800请核对",
        }
        unk_frame = (
            '{"jsonrpc":"2.0","id":14,"result":{"content":[{"type":"text","text":'
            + json.dumps(json.dumps(unk_payload, ensure_ascii=True), ensure_ascii=True)
            + '}],"isError":false}}'
        )
        compacted_unk = _enforce_ws_frame_budget(unk_frame)
        assert len(compacted_unk.encode("utf-8")) <= 12_288
        unk_body = json.loads(json.loads(compacted_unk)["result"]["content"][0]["text"])
        assert unk_body["executed"] == "unknown"

    def test_r3_m05_leading_space_location_or_variant_fails_closed_without_stripping(self):
        warehouse_mcp = _import_warehouse_mcp()

        # R4 m-01: Negative case uses distinct display labels (" A-01" vs "B-02") so it tests
        # whitespace rejection independently of display-label collision.
        resp_loc_bad = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "location_ambiguous",
                "candidates": [
                    {"name": " A-01", "score": 95.0, "entity_type": "location", "extra": {"location": " A-01"}},
                    {"name": "B-02", "score": 95.0, "entity_type": "location", "extra": {"location": "B-02"}},
                ],
                "_mcp_ctx": {"caller_args": {"product_name": "SKU", "quantity": 1, "location": "A"}},
            },
        )
        assert "select_param" not in resp_loc_bad["data"]
        for c in resp_loc_bad["data"]["candidates"]:
            assert "args" not in c and "value" not in c

        # Positive control: clean "A-01" vs "B-02" binds authoritatively
        resp_loc_ok = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "location_ambiguous",
                "candidates": [
                    {"name": "A-01", "score": 95.0, "entity_type": "location", "extra": {"location": "A-01"}},
                    {"name": "B-02", "score": 95.0, "entity_type": "location", "extra": {"location": "B-02"}},
                ],
                "_mcp_ctx": {"caller_args": {"product_name": "SKU", "quantity": 1, "location": "A"}},
            },
        )
        assert resp_loc_ok["data"]["select_param"] == "location"
        assert [c["args"] for c in resp_loc_ok["data"]["candidates"]] == [
            {"location": "A-01"},
            {"location": "B-02"},
        ]

        # Variant " M4" MUST NOT strip to "M4"
        resp_var = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "variant_ambiguous",
                "candidates": [
                    {"name": " M4", "score": 95.0, "entity_type": "variant", "extra": {"variant": " M4"}},
                    {"name": "M6", "score": 95.0, "entity_type": "variant", "extra": {"variant": "M6"}},
                ],
                "_mcp_ctx": {"caller_args": {"product_name": "SKU", "quantity": 1, "variant": "M"}},
            },
        )
        assert "select_param" not in resp_var["data"]
        for c in resp_var["data"]["candidates"]:
            assert "args" not in c and "value" not in c

    def test_r3_minor01_spoken_say_preserves_distinguishing_suffix_for_long_variants(self):
        warehouse_mcp = _import_warehouse_mcp()
        prefix = "V" * 130
        v_a, v_b = f"{prefix}A", f"{prefix}B"
        resp = warehouse_mcp._wrap_response(
            "query_stock",
            {
                "success": False,
                "error": "ambiguous_name",
                "candidates": [
                    {"name": "料", "score": 100.0, "entity_id": 7, "extra": {"sku": "S7", "variant": v_a}},
                    {"name": "料", "score": 100.0, "entity_id": 7, "extra": {"sku": "S7", "variant": v_b}},
                ],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "料"},
                    "supports_material_id": True,
                    "supports_variant": True,
                },
            },
        )
        assert "A）" in resp["say"] and "B）" in resp["say"]
        assert resp["data"]["candidates"][0]["label"] != resp["data"]["candidates"][1]["label"]


class TestR4AuditRegressions:
    """Regression coverage for every finding from R4 Codex Review (job-20261229140354-2ac0a9)."""

    def test_r4_b01_location_and_variant_labels_match_executable_binding_source(self):
        warehouse_mcp = _import_warehouse_mcp()

        # 1) location_ambiguous with swapped extra.variant vs extra.location
        resp_loc = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "location_ambiguous",
                "candidates": [
                    {"name": "A-01", "extra": {"location": "A-01", "variant": "A-02"}},
                    {"name": "A-02", "extra": {"location": "A-02", "variant": "A-01"}},
                ],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "电阻", "quantity": 1},
                    "supports_location": True,
                },
            },
        )
        assert resp_loc["data"]["select_param"] == "location"
        c0, c1 = resp_loc["data"]["candidates"]
        assert c0["label"] == "A-01" and c0["value"] == "A-01" and c0["args"] == {"location": "A-01"}
        assert c1["label"] == "A-02" and c1["value"] == "A-02" and c1["args"] == {"location": "A-02"}

        # 2) variant_ambiguous with absent extra.variant and present extra.location
        resp_var = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "variant_ambiguous",
                "candidates": [
                    {"name": "M4", "extra": {"location": "A-02"}},
                    {"name": "M6", "extra": {"location": "A-01"}},
                ],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "螺丝", "quantity": 1},
                    "supports_variant": True,
                },
            },
        )
        assert resp_var["data"]["select_param"] == "variant"
        v0, v1 = resp_var["data"]["candidates"]
        assert v0["label"] == "M4" and v0["value"] == "M4" and v0["args"] == {"variant": "M4"}
        assert v1["label"] == "M6" and v1["value"] == "M6" and v1["args"] == {"variant": "M6"}

    def test_r4_m01_variant_and_location_ambiguous_respect_provider_capabilities(self):
        warehouse_mcp = _import_warehouse_mcp()

        resp_var = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "variant_ambiguous",
                "candidates": [{"name": "red"}, {"name": "blue"}],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "线材", "quantity": 1},
                    "supports_variant": False,
                },
            },
        )
        assert "select_param" not in resp_var["data"]
        for c in resp_var["data"]["candidates"]:
            assert "value" not in c and "args" not in c

        resp_loc = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "location_ambiguous",
                "candidates": [{"name": "A-01"}, {"name": "B-02"}],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "线材", "quantity": 1},
                    "supports_location": False,
                },
            },
        )
        assert "select_param" not in resp_loc["data"]
        for c in resp_loc["data"]["candidates"]:
            assert "value" not in c and "args" not in c

    def test_r4_m02_stock_in_and_stock_out_preserve_upstream_awaiting_confirm(self):
        warehouse_mcp = _import_warehouse_mcp()

        upstream_ac = {"patch": {"location": "A-01"}}
        resp_in = warehouse_mcp._wrap_response(
            "stock_in",
            {
                "success": False,
                "error": "variant_ambiguous",
                "awaiting_confirm": upstream_ac,
                "candidates": [{"name": "M4"}, {"name": "M6"}],
            },
        )
        assert resp_in["awaiting_confirm"] == upstream_ac
        assert "select_param" not in resp_in["data"]
        for c in resp_in["data"]["candidates"]:
            assert "args" not in c and "value" not in c

        resp_out = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "batch_insufficient_stock",
                "can_fallback": True,
                "batch_no_requested": "B1",
                "batch_available": 2,
                "shortfall": 3,
                "fallback_total_available": 10,
                "awaiting_confirm": upstream_ac,
            },
        )
        assert resp_out["awaiting_confirm"] == upstream_ac

    @pytest.mark.parametrize("bad_variant", [" red ", "   ", ""])
    def test_r4_m03_query_stock_rejects_noncanonical_explicit_variant(self, bad_variant, monkeypatch):
        warehouse_mcp = _import_warehouse_mcp()
        from providers.default import DefaultProvider

        called = {"http": 0}

        class _NoHitProvider(DefaultProvider):
            def __init__(self):
                super().__init__({"api_base_url": "http://testserver/api"})

            def http_get(self, endpoint, params=None):
                called["http"] += 1
                if endpoint == "/materials/product-stats":
                    return {"id": 7, "name": "X", "sku": "X", "unit": "个", "current_stock": 23}
                return {"batches": [{"variant": " red ", "quantity": 3}, {"variant": "red", "quantity": 20}]}

        prov = _NoHitProvider()
        res_prov = prov.query_stock("X", material_id=7, variant=bad_variant)
        assert res_prov["success"] is False and res_prov["error"] == "invalid_variant"
        assert called["http"] == 0

        monkeypatch.setattr(warehouse_mcp, "_get_provider", lambda: prov)
        monkeypatch.setattr(warehouse_mcp, "_enforce_face", lambda *a, **k: (None, None))
        fn = getattr(warehouse_mcp.query_stock, "fn", warehouse_mcp.query_stock)
        res_mcp = asyncio.run(fn(product_name="X", material_id=7, variant=bad_variant))
        assert res_mcp["ok"] is False and res_mcp["say_kind"] == "fail"
        assert called["http"] == 0

    def test_r4_m04_query_batch_preserves_raw_batch_no_without_stripping(self):
        warehouse_mcp = _import_warehouse_mcp()
        from providers.default import DefaultProvider

        class _WhitespaceBatchProvider(DefaultProvider):
            def __init__(self, alt_hits):
                super().__init__({"api_base_url": "http://testserver/api"})
                self._alt_hits = alt_hits

            def http_get(self, endpoint, params=None):
                bn = (params or {}).get("batch_no")
                if bn in self._alt_hits:
                    return self._alt_hits[bn]
                return {"success": False, "status_code": 404, "error": "not_found"}

        # 1) " B-123" vs "B-123" must NOT collapse into one unique hit
        # Input "b一二三" yields alt1="B一二三" and alt2="B123"
        p_collide = _WhitespaceBatchProvider({
            "b一二三": {"success": False, "status_code": 404, "error": "not_found"},
            "B一二三": {"success": True, "batch": {"batch_no": " B-123", "material_name": "料", "quantity": 3}},
            "B123": {"success": True, "batch": {"batch_no": "B-123", "material_name": "料", "quantity": 20}},
        })
        r1 = p_collide.query_batch("b一二三")
        assert r1["success"] is False and r1["error"] == "ambiguous_batch"
        assert {c["extra"]["batch_no"] for c in r1["candidates"]} == {" B-123", "B-123"}
        w1 = warehouse_mcp._wrap_response("query_batch", r1)
        assert "select_param" not in w1["data"]

        # 2) " B-123" vs "B-456" must keep raw " B-123" and fail closed without rewriting to "B-123"
        p_pad = _WhitespaceBatchProvider({
            "b一二三": {"success": False, "status_code": 404, "error": "not_found"},
            "B一二三": {"success": True, "batch": {"batch_no": " B-123", "material_name": "料", "quantity": 3}},
            "B123": {"success": True, "batch": {"batch_no": "B-456", "material_name": "料", "quantity": 20}},
        })
        r2 = p_pad.query_batch("b一二三")
        assert r2["success"] is False and r2["error"] == "ambiguous_batch"
        assert r2["candidates"][0]["extra"]["batch_no"] == " B-123"
        w2 = warehouse_mcp._wrap_response("query_batch", r2)
        assert "select_param" not in w2["data"]
        for c in w2["data"]["candidates"]:
            assert "args" not in c and "value" not in c

    @pytest.mark.parametrize("bad_ac", [[], {"patch": {"allow_new_variant": True}}])
    def test_r4_m05_normal_sized_wire_frame_strips_bindings_on_non_none_awaiting_confirm(self, bad_ac):
        from mcp_shared_runtime import _enforce_ws_frame_budget

        payload = {
            "ok": False,
            "executed": False,
            "say": "请选择",
            "say_kind": "ask",
            "awaiting_confirm": bad_ac,
            "data": {
                "select_param": "material_id",
                "candidates": [
                    {"label": "A", "value": 1, "args": {"material_id": 1}},
                    {"label": "B", "value": 2, "args": {"material_id": 2}},
                ],
            },
        }
        frame = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 99,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                    "structuredContent": payload,
                    "isError": False,
                },
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        assert len(frame.encode("utf-8")) < 12_288
        out = _enforce_ws_frame_budget(frame)
        parsed = json.loads(out)
        for container in (
            parsed["result"]["structuredContent"],
            json.loads(parsed["result"]["content"][0]["text"]),
        ):
            assert "select_param" not in container["data"]
            for c in container["data"]["candidates"]:
                assert "value" not in c and "args" not in c


class TestR5AuditRegressions:
    """Regression coverage for every finding from R5 Codex Review (job-20261229145546-334d83)."""

    def test_r5_m01_unsupported_op_error_stays_display_only_never_material_fallback(self):
        warehouse_mcp = _import_warehouse_mcp()

        # External stock_in returning location_ambiguous must NOT fall through to product_name binding
        resp = warehouse_mcp._wrap_response(
            "stock_in",
            {
                "success": False,
                "error": "location_ambiguous",
                "candidates": [{"name": "A-01"}, {"name": "A-02"}],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "螺丝", "quantity": 5},
                    "supports_material_id": False,
                    "supports_location": False,
                },
            },
        )
        assert resp["ok"] is False and resp["executed"] is False and resp["say_kind"] == "ask"
        assert "select_param" not in resp["data"]
        for c in resp["data"]["candidates"]:
            assert c.get("label")
            assert "value" not in c and "args" not in c

        # query_stock returning location_ambiguous must also stay display-only
        resp_q = warehouse_mcp._wrap_response(
            "query_stock",
            {
                "success": False,
                "error": "location_ambiguous",
                "candidates": [{"name": "A-01"}, {"name": "A-02"}],
                "_mcp_ctx": {
                    "caller_args": {"product_name": "螺丝"},
                    "supports_material_id": False,
                },
            },
        )
        assert "select_param" not in resp_q["data"]
        for c in resp_q["data"]["candidates"]:
            assert "value" not in c and "args" not in c

    def test_r5_m02_preserved_upstream_awaiting_confirm_does_not_emit_mismatched_spoken_prompt(self):
        warehouse_mcp = _import_warehouse_mcp()

        upstream_ac = {"patch": {"location": "A-01"}}
        resp_in = warehouse_mcp._wrap_response(
            "stock_in",
            {
                "success": False,
                "error": "variant_ambiguous",
                "awaiting_confirm": upstream_ac,
                "message": "请确认是否入库到库位 A-01",
                "candidates": [{"name": "M4"}, {"name": "M6"}],
            },
        )
        assert resp_in["awaiting_confirm"] == upstream_ac
        assert "新建规格" not in resp_in["say"]
        assert "库位 A-01" in resp_in["say"]

        resp_out = warehouse_mcp._wrap_response(
            "stock_out",
            {
                "success": False,
                "error": "batch_insufficient_stock",
                "can_fallback": True,
                "batch_no_requested": "B1",
                "batch_available": 2,
                "shortfall": 3,
                "fallback_total_available": 10,
                "awaiting_confirm": upstream_ac,
                "message": "请确认改用库位 A-01 出库",
            },
        )
        assert resp_out["awaiting_confirm"] == upstream_ac
        assert "其他批次补" not in resp_out["say"]
        assert "库位 A-01" in resp_out["say"]

    def test_r5_m03_escaped_json_keys_cannot_bypass_normal_frame_binding_suppression(self):
        from mcp_shared_runtime import _enforce_ws_frame_budget

        # 1) Escaped keys in structuredContent
        escaped_sc_frame = (
            '{"jsonrpc":"2.0","id":1,"result":{"structuredContent":{'
            '"ok":false,"executed":false,"say":"请选择","say_kind":"ask","awaiting_confirm":{},'
            '"data":{"\\u0073elect_param":"variant","\\u0063andidates":['
            '{"label":"A","value":"A","args":{"variant":"A"}},'
            '{"label":"B","value":"B","args":{"variant":"B"}}'
            ']}}}}'
        )
        assert "select_param" not in escaped_sc_frame and "candidates" not in escaped_sc_frame
        assert len(escaped_sc_frame.encode("utf-8")) < 12_288
        out_sc = json.loads(_enforce_ws_frame_budget(escaped_sc_frame))
        sc_data = out_sc["result"]["structuredContent"]["data"]
        assert "select_param" not in sc_data
        for c in sc_data["candidates"]:
            assert "value" not in c and "args" not in c

        # 2) Escaped keys in content[0].text
        inner_escaped = (
            '{"ok":false,"executed":false,"say":"请选择","say_kind":"ask","awaiting_confirm":[],'
            '"data":{"\\u0073elect_param":"material_id","\\u0063andidates":['
            '{"label":"A","value":1,"args":{"material_id":1}},'
            '{"label":"B","value":2,"args":{"material_id":2}}'
            ']}}'
        )
        escaped_txt_frame = json.dumps(
            {"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": inner_escaped}], "isError": False}},
            ensure_ascii=True,
            separators=(",", ":"),
        )
        assert "select_param" not in escaped_txt_frame and "candidates" not in escaped_txt_frame
        out_txt = json.loads(_enforce_ws_frame_budget(escaped_txt_frame))
        txt_data = json.loads(out_txt["result"]["content"][0]["text"])["data"]
        assert "select_param" not in txt_data
        for c in txt_data["candidates"]:
            assert "value" not in c and "args" not in c

    def test_r5_minor01_resolve_name_preserves_singleton_variants_in_text_binding(self):
        warehouse_mcp = _import_warehouse_mcp()

        resp = warehouse_mcp._wrap_response(
            "resolve_name",
            {
                "confident": False,
                "candidates": [
                    {"name": "X", "extra": {"variants": ["red"]}},
                    {"name": "Y", "extra": {"variants": ["blue"]}},
                ],
                "_mcp_ctx": {"caller_args": {"text": "Z"}},
            },
        )
        assert resp["data"]["select_param"] == "text"
        c0, c1 = resp["data"]["candidates"]
        assert c0["label"] == "X（red）" and c0["value"] == "X red" and c0["args"] == {"text": "X red"}
        assert c1["label"] == "Y（blue）" and c1["value"] == "Y blue" and c1["args"] == {"text": "Y blue"}
