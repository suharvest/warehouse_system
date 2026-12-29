"""R5: FuzzyMatcher incremental invalidation + thread safety tests.

Correctness tests pass against the current code as a baseline.
Granularity / thread-safety / pinyin-cache tests are R5-only and will
fail prior to implementation.
"""
import threading
import time
import uuid

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fresh_matcher():
    from fuzzy_match import FuzzyMatcher
    from database import get_db_connection
    return FuzzyMatcher(get_db_connection)


def _seed_material(name, sku=None, warehouse_id=1, tenant_id=1):
    from database import get_db_connection
    conn = get_db_connection()
    cur = conn.cursor()
    sku = sku or f"S-{uuid.uuid4().hex[:8]}"
    cur.execute(
        "INSERT INTO materials (name, sku, category, quantity, unit, "
        "safe_stock, location, warehouse_id, tenant_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (name, sku, "T", 0, "pcs", 0, "", warehouse_id, tenant_id),
    )
    mid = cur.lastrowid
    conn.commit()
    conn.close()
    return mid


def _seed_contact(name, tenant_id=1, warehouse_id=1):
    from database import get_db_connection
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO contacts (name, is_supplier, is_customer, tenant_id, warehouse_id) "
        "VALUES (?, 1, 0, ?, ?)",
        (name, tenant_id, warehouse_id),
    )
    cid = cur.lastrowid
    conn.commit()
    conn.close()
    return cid


# ---------------------------------------------------------------------------
# 1. Invalidation correctness (must pass on current code AND post-R5)
# ---------------------------------------------------------------------------

class TestInvalidationCorrectness:
    def test_full_invalidate_picks_up_new_material(self, admin_client, default_warehouse_id):
        m = _fresh_matcher()
        # warm cache
        m.search("nonexistent", threshold=70)
        name = f"R5Mat-{uuid.uuid4().hex[:6]}"
        _seed_material(name, warehouse_id=default_warehouse_id)
        m.invalidate_cache()
        results = m.search(name, threshold=70)
        assert any(r["name"] == name for r in results)

    def test_full_invalidate_picks_up_new_contact(self, admin_client, default_warehouse_id):
        m = _fresh_matcher()
        m.search("nonexistent", threshold=70)
        name = f"R5Contact-{uuid.uuid4().hex[:6]}"
        _seed_contact(name, warehouse_id=default_warehouse_id)
        m.invalidate_cache()
        results = m.search(name, entity_type="contact", threshold=70)
        assert any(r["name"] == name for r in results)

    def test_no_args_means_full_invalidate(self, admin_client, default_warehouse_id):
        """Backwards compat: invalidate_cache() with no args = full invalidate."""
        m = _fresh_matcher()
        m.search("warmup", threshold=70)
        name = f"R5Compat-{uuid.uuid4().hex[:6]}"
        _seed_material(name, warehouse_id=default_warehouse_id)
        m.invalidate_cache()  # no args
        results = m.search(name, threshold=70)
        assert any(r["name"] == name for r in results)


# ---------------------------------------------------------------------------
# 2. Granular invalidation (R5-only — baseline-skipped if signature lacks kwargs)
# ---------------------------------------------------------------------------

def _matcher_supports_granular():
    """Detect whether invalidate_cache accepts entity_type kwarg."""
    import inspect
    from fuzzy_match import FuzzyMatcher
    sig = inspect.signature(FuzzyMatcher.invalidate_cache)
    return "entity_type" in sig.parameters


r5_only = pytest.mark.skipif(
    not _matcher_supports_granular(),
    reason="R5 granular invalidate_cache not yet implemented (baseline)",
)


class TestGranularInvalidation:
    @r5_only
    def test_entity_type_only_drops_only_that_partition(self, admin_client, default_warehouse_id):
        m = _fresh_matcher()
        # Seed and warm
        n1 = f"R5GranMat-{uuid.uuid4().hex[:6]}"
        n2 = f"R5GranContact-{uuid.uuid4().hex[:6]}"
        _seed_material(n1, warehouse_id=default_warehouse_id)
        _seed_contact(n2, warehouse_id=default_warehouse_id)
        m.invalidate_cache()
        m.search("warmup", threshold=70)

        # Spy on _build_index_for to count partition rebuilds
        calls = {"material": 0, "contact": 0, "operator": 0}
        original = m._build_partition

        def spy(entity_type, **kw):
            calls[entity_type] = calls.get(entity_type, 0) + 1
            return original(entity_type, **kw)

        m._build_partition = spy

        m.invalidate_cache(entity_type="operator")
        # Force rebuild by searching
        m.search(n1, threshold=70)
        assert calls["operator"] >= 1
        assert calls["material"] == 0, "material partition should NOT have rebuilt"
        assert calls["contact"] == 0, "contact partition should NOT have rebuilt"

    @r5_only
    def test_entity_id_drops_single_row(self, admin_client, default_warehouse_id):
        m = _fresh_matcher()
        name = f"R5SingleDrop-{uuid.uuid4().hex[:6]}"
        mid = _seed_material(name, warehouse_id=default_warehouse_id)
        m.invalidate_cache()
        results = m.search(name, threshold=70)
        assert any(r["entity_id"] == mid for r in results)

        # delete the row, drop just it
        from database import get_db_connection
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("UPDATE materials SET is_disabled = 1 WHERE id = ?", (mid,))
        conn.commit()
        conn.close()

        m.invalidate_cache(entity_type="material", entity_id=mid)
        results = m.search(name, threshold=70)
        assert not any(r["entity_id"] == mid for r in results)


# ---------------------------------------------------------------------------
# 3. Thread safety stress (R5-only)
# ---------------------------------------------------------------------------

class TestThreadSafety:
    @r5_only
    def test_concurrent_search_and_invalidate(self, admin_client, default_warehouse_id):
        m = _fresh_matcher()
        sentinel = f"R5Sentinel-{uuid.uuid4().hex[:8]}"
        _seed_material(sentinel, warehouse_id=default_warehouse_id)
        m.invalidate_cache()
        m.search("warmup", threshold=70)

        errors = []
        stop = threading.Event()

        def reader():
            try:
                while not stop.is_set():
                    res = m.search(sentinel, threshold=70)
                    # sentinel must always survive
                    assert any(r["name"] == sentinel for r in res), "sentinel disappeared"
            except Exception as e:
                errors.append(e)

        def writer():
            try:
                while not stop.is_set():
                    m.invalidate_cache()
                    time.sleep(0.001)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=reader) for _ in range(4)]
        threads += [threading.Thread(target=writer) for _ in range(2)]
        for t in threads:
            t.start()
        time.sleep(1.0)
        stop.set()
        for t in threads:
            t.join(timeout=5)
        assert not errors, f"thread errors: {errors[:3]}"


# ---------------------------------------------------------------------------
# 4. Pinyin cache (R5-only)
# ---------------------------------------------------------------------------

class TestPinyinCache:
    @r5_only
    def test_pinyin_cached_across_searches(self, admin_client, default_warehouse_id, monkeypatch):
        m = _fresh_matcher()
        name = f"R5Pinyin-{uuid.uuid4().hex[:6]}"
        _seed_material(name, warehouse_id=default_warehouse_id)
        m.invalidate_cache()
        m.search(name, threshold=70)  # build pinyin

        import fuzzy_match as fm
        counter = {"n": 0}
        original = fm.lazy_pinyin

        def spy(text, *a, **kw):
            counter["n"] += 1
            return original(text, *a, **kw)

        monkeypatch.setattr(fm, "lazy_pinyin", spy)

        # second & third search shouldn't recompute pinyin for indexed entries
        before = counter["n"]
        m.search(name, threshold=70)
        m.search(name, threshold=70)
        # only the query pinyin should be computed (twice), not per-entry
        # Allow a small slack for query-side pinyin calls.
        assert counter["n"] - before <= 4, (
            f"pinyin called too many times: {counter['n'] - before} (expected <=4)"
        )


# ---------------------------------------------------------------------------
# 5. Performance smoke
# ---------------------------------------------------------------------------

class TestPerformanceSmoke:
    def test_search_latency_under_threshold(self, admin_client, default_warehouse_id):
        from database import get_db_connection
        m = _fresh_matcher()
        # seed a few hundred materials (1000 makes test slow on CI sqlite)
        seeded_ids = []
        for i in range(300):
            seeded_ids.append(_seed_material(
                f"PerfMat{i:04d}-{uuid.uuid4().hex[:4]}",
                warehouse_id=default_warehouse_id,
            ))
        try:
            m.invalidate_cache()
            m.search("warmup", threshold=70)  # build index

            import statistics
            latencies = []
            for _ in range(50):
                t0 = time.perf_counter()
                m.search("PerfMat0123", threshold=70)
                latencies.append((time.perf_counter() - t0) * 1000)
            latencies.sort()
            p95 = latencies[int(len(latencies) * 0.95)]
            # generous threshold; this is a sanity check
            assert p95 < 500, f"p95 latency too high: {p95:.1f}ms (lat={latencies[-3:]})"
        finally:
            # 清理这 300 条 PerfMat：会话级 sqlite 不做 per-test 截断，残留会污染
            # 后续测试的模糊解析置信度（如 test_stock_out 的同名消歧）。
            conn = get_db_connection()
            cur = conn.cursor()
            cur.executemany("DELETE FROM materials WHERE id = ?", [(i,) for i in seeded_ids])
            conn.commit()
            conn.close()


class TestChineseNumeralNormalization:
    """ASR 逐字念出的编号（"一零零二零一"）必须能匹配到阿拉伯数字索引项。

    背景：_get_pinyin 用 lazy_pinyin，对阿拉伯数字原样透传。索引侧 SKU
    "100201" 的拼音仍是 "100201"，而 query "一零零二零一" 的拼音是
    "yi ling ling er ling yi"，两者相似度≈0，拼音层这一路彻底失效；
    _sku_tokens 的 r'[a-z]+\d+|\d+' 也抓不到中文数字，SKU boost 同样不触发。
    修复方式是在 _normalize / _tokenize 里做中文数字还原。
    """

    @pytest.mark.parametrize("src,want", [
        ("一零零二零一", "100201"),
        ("查询型号一零零二零一的库存", "查询型号100201的库存"),
        ("幺九五零", "1950"),          # "幺" 是口语常见的 1
        ("一二三四五六七八九零", "1234567890"),
    ])
    def test_converts_digit_runs(self, src, want):
        from fuzzy_match import _cn_digits_to_arabic
        assert _cn_digits_to_arabic(src) == want

    @pytest.mark.parametrize("src", [
        "三通",          # 单个数字字，不足 3 个
        "一字螺丝刀",
        "四氟垫片",
        "六角螺栓",
        "第一批次",
        "三十五",        # 含位词，是计量不是编号
        "一二三十五",    # 数字串后紧邻「十」，整段不转
        "两百三十五个",
        "二三",          # 不足 3 个
        "100201",        # 已是阿拉伯数字
    ])
    def test_leaves_non_serial_text_intact(self, src):
        from fuzzy_match import _cn_digits_to_arabic
        assert _cn_digits_to_arabic(src) == src

    def test_normalize_and_tokenize_are_idempotent(self):
        from fuzzy_match import FuzzyMatcher
        q = "查询型号一零零二零一的库存"
        assert FuzzyMatcher._normalize(q) == FuzzyMatcher._normalize(
            FuzzyMatcher._normalize(q))
        assert FuzzyMatcher._tokenize(q) == FuzzyMatcher._tokenize(
            FuzzyMatcher._tokenize(q))

    def test_normalize_merges_punctuation_split_serial(self):
        """标点打断的编号先合并再转换。"""
        from fuzzy_match import FuzzyMatcher
        assert FuzzyMatcher._normalize("一零零-二零一") == "100201"

    def test_tokenize_splits_cjk_digit_boundary(self):
        """转成阿拉伯数字后才产生中↔ASCII 边界，供 token_set_ratio 切词。"""
        from fuzzy_match import FuzzyMatcher
        assert FuzzyMatcher._tokenize("型号一零零二零一") == "型号 100201"

    def test_spoken_serial_resolves_to_material(self):
        """端到端：口语念出的编号能命中 SKU 索引项。"""
        matcher = _fresh_matcher()
        sku = "100201"
        _seed_material("上钳口", sku=sku)
        matcher.invalidate_cache()

        spoken = matcher.search("一零零二零一", entity_type="material", top_k=5)
        typed = matcher.search(sku, entity_type="material", top_k=5)

        assert spoken, "口语编号应能召回候选"
        assert [c["entity_id"] for c in spoken] == [c["entity_id"] for c in typed], \
            "口语编号与直接输入阿拉伯数字应召回同一批候选"


class TestSpokenSpecFuzzyResolution:
    """口语规格 ITN 端到端模糊匹配验证：高置信度自动命中。"""

    def test_spoken_specs_achieve_confident_auto_match(self, admin_client):
        from db import get_engine
        from metadata import materials as _t_materials, warehouses as _t_warehouses

        tag = uuid.uuid4().hex[:6]
        catalog = [
            ("螺母 M4", f"SPEC-NUT-{tag}"),
            ("伺服电机 400W", f"SPEC-SERVO-{tag}"),
            ("拖链电缆 4x0.75", f"SPEC-CABLE-{tag}"),
            ("开关电源 24V 5A", f"SPEC-PSU-{tag}"),
            ("核心板 CM4", f"SPEC-BOARD-{tag}"),
        ]
        eng = get_engine()
        seeded_ids = []
        isolated_wh = None
        try:
            with eng.begin() as conn:
                res = conn.execute(_t_warehouses.insert().values(
                    slug=f"spec-wh-{tag}", name=f"规格测试仓-{tag}",
                    is_default=0, is_disabled=0, tenant_id=1,
                ))
                isolated_wh = res.inserted_primary_key[0]
                for name, sku in catalog:
                    r = conn.execute(_t_materials.insert().values(
                        name=name, sku=sku, category="T", quantity=0,
                        unit="pcs", safe_stock=0, location="",
                        warehouse_id=isolated_wh, tenant_id=1, is_disabled=0,
                    ))
                    seeded_ids.append(r.inserted_primary_key[0])

            matcher = _fresh_matcher()
            matcher.invalidate_cache(entity_type="material")

            cases = [
                ("螺母 M四", "螺母 M4", 100.0),
                ("罗姆M四", "螺母 M4", 85.0),
                ("伺服电机 四百瓦", "伺服电机 400W", 100.0),
                ("拖链电缆 四x零七十五", "拖链电缆 4x0.75", 100.0),
                ("开关电源 二十四伏五安", "开关电源 24V 5A", 100.0),
                ("核心板 CM四", "核心板 CM4", 100.0),
            ]
            for query, expected_name, expected_score in cases:
                res = matcher.resolve(query, entity_type="material", warehouse_id=isolated_wh)
                assert res["confident"] is True, f"{query!r} 未达到 confident: {res}"
                assert res["best_match"]["name"] == expected_name, f"{query!r} 命中错误: {res}"
                assert res["best_match"]["score"] == expected_score, (
                    f"{query!r} 分数期望 {expected_score}，实际 {res['best_match']['score']}"
                )
        finally:
            with eng.begin() as conn:
                if seeded_ids:
                    conn.execute(_t_materials.delete().where(_t_materials.c.id.in_(seeded_ids)))
                if isolated_wh is not None:
                    conn.execute(_t_warehouses.delete().where(_t_warehouses.c.id == isolated_wh))

    def test_short_substring_ambiguity_is_not_confident(self, admin_client):
        """回归：'M4'/'M四' 命中短名 '螺母 M4' 得 95.0 且存在 93.3/92.9 竞争候选时，
        绝不能盲短路判 confident=True；精确 '螺母 M4'/'螺母 M四' 仍应 confident=True。"""
        from db import get_engine
        from metadata import materials as _t_materials, warehouses as _t_warehouses

        tag = uuid.uuid4().hex[:6]
        catalog = [
            ("螺母 M4", f"MCH-NUT-{tag}"),
            ("螺栓 M4x12", f"MCH-BOLT-{tag}"),
            ("树莓派 CM4 模组", "ELC-CM4"),
        ]
        eng = get_engine()
        seeded_ids = []
        isolated_wh = None
        try:
            with eng.begin() as conn:
                res = conn.execute(_t_warehouses.insert().values(
                    slug=f"m4-ambig-{tag}", name=f"M4歧义测试仓-{tag}",
                    is_default=0, is_disabled=0, tenant_id=1,
                ))
                isolated_wh = res.inserted_primary_key[0]
                for name, sku in catalog:
                    r = conn.execute(_t_materials.insert().values(
                        name=name, sku=sku, category="T", quantity=0,
                        unit="pcs", safe_stock=0, location="",
                        warehouse_id=isolated_wh, tenant_id=1, is_disabled=0,
                    ))
                    seeded_ids.append(r.inserted_primary_key[0])

            matcher = _fresh_matcher()
            matcher.invalidate_cache(entity_type="material")

            for q in ("M4", "M四", "M Four", "M-four"):
                res = matcher.resolve(q, entity_type="material", warehouse_id=isolated_wh)
                assert res["confident"] is False, f"{q!r} 存在多候选竞争，不应判 confident: {res}"
                assert len(res["candidates"]) >= 3
                assert res["candidates"][0]["score"] == 95.0
                assert res["candidates"][0]["extra"]["canonical_name"] == "螺母 M4"
                cnames = [c["extra"]["canonical_name"] for c in res["candidates"]]
                assert "螺栓 M4x12" in cnames
                assert "树莓派 CM4 模组" in cnames

            # 精确匹配（100.0 且无平分）仍应直接 confident=True
            for q in ("螺母 M4", "螺母 M四", "螺母 M Four"):
                res = matcher.resolve(q, entity_type="material", warehouse_id=isolated_wh)
                assert res["confident"] is True, f"精确查询 {q!r} 应为 confident: {res}"
                assert res["best_match"]["name"] == "螺母 M4"
                assert res["best_match"]["score"] == 100.0

            # 英文复合规格命中螺栓 M4x12 / CM4
            res_bolt = matcher.resolve("M Four by Twelve", entity_type="material", warehouse_id=isolated_wh)
            assert res_bolt["best_match"]["extra"]["canonical_name"] == "螺栓 M4x12"
            res_cm4 = matcher.resolve("CM Four", entity_type="material", warehouse_id=isolated_wh)
            assert res_cm4["best_match"]["extra"]["canonical_name"] == "树莓派 CM4 模组"

            # 边界单测：单候选 >= 75.0 仍 confident；95.0 分差 > 5.0 仍 confident
            assert matcher._judge_confident([{"score": 75.0}]) is True
            assert matcher._judge_confident([{"score": 95.0}, {"score": 93.3}]) is False
            assert matcher._judge_confident([{"score": 95.0}, {"score": 89.5}]) is True
            assert matcher._judge_confident([{"score": 100.0}, {"score": 96.0}]) is True
            assert matcher._judge_confident([{"score": 100.0}, {"score": 100.0}]) is False
        finally:
            with eng.begin() as conn:
                if seeded_ids:
                    conn.execute(_t_materials.delete().where(_t_materials.c.id.in_(seeded_ids)))
                if isolated_wh is not None:
                    conn.execute(_t_warehouses.delete().where(_t_warehouses.c.id == isolated_wh))

    def test_literal_and_itn_conflict_and_non_corruption(self, admin_client):
        """Blocker 1 回归：汉语词素/非法复合数词/英文名词不误改；
        字面 'M四' 与 ITN 'M4' 并存时必须判 confident=False。"""
        from db import get_engine
        from metadata import materials as _t_materials, warehouses as _t_warehouses

        tag = uuid.uuid4().hex[:6]
        catalog = [
            ("三安光电", f"SA-OPT-{tag}"),
            ("3A光电", f"A3-OPT-{tag}"),
            ("M四", f"LIT-M4CN-{tag}"),
            ("M4", f"ITN-M4-{tag}"),
            ("伺服电机 10kW", f"KW-10-{tag}"),
        ]
        eng = get_engine()
        seeded_ids = []
        isolated_wh = None
        try:
            with eng.begin() as conn:
                isolated_wh = conn.execute(_t_warehouses.insert().values(
                    slug=f"itn-safe-{tag}", name=f"ITN安全仓-{tag}",
                    is_default=0, is_disabled=0, tenant_id=1,
                )).inserted_primary_key[0]
                for name, sku in catalog:
                    mid = conn.execute(_t_materials.insert().values(
                        name=name, sku=sku, category="T", quantity=0,
                        unit="pcs", safe_stock=0, location="",
                        warehouse_id=isolated_wh, tenant_id=1, is_disabled=0,
                    )).inserted_primary_key[0]
                    seeded_ids.append(mid)

            matcher = _fresh_matcher()
            matcher.invalidate_cache(entity_type="material")

            # 三安光电 必须精确命中自己，绝不与 3A光电 混淆
            sa = matcher.resolve("三安光电", entity_type="material", warehouse_id=isolated_wh)
            assert sa["confident"] is True
            assert sa["best_match"]["name"] == "三安光电"

            # M四 与 M4 并存时必须返回非 confident 供人工澄清
            m4_conflict = matcher.resolve("M四", entity_type="material", warehouse_id=isolated_wh)
            assert m4_conflict["confident"] is False
            cnames = {c["extra"]["canonical_name"] for c in m4_conflict["candidates"]}
            assert {"M四", "M4"}.issubset(cnames)

            # 十千瓦 正确归一为 10kW（非 1010W）
            kw = matcher.resolve("伺服电机 十千瓦", entity_type="material", warehouse_id=isolated_wh)
            assert kw["confident"] is True
            assert kw["best_match"]["name"] == "伺服电机 10kW"

            # M-R2-09: "四百瓦 风扇" 与 "400W风扇" 在 _normalize 下一致
            assert matcher._normalize("四百瓦 风扇") == "400w风扇"
            assert matcher._normalize("400W 风扇") == "400w风扇"
        finally:
            with eng.begin() as conn:
                if seeded_ids:
                    conn.execute(_t_materials.delete().where(_t_materials.c.id.in_(seeded_ids)))
                if isolated_wh is not None:
                    conn.execute(_t_warehouses.delete().where(_t_warehouses.c.id == isolated_wh))

    def test_judge_confident_threshold_across_entity_types(self):
        """m-R2-03: 验证 _judge_confident（精确 100 分直通，95 分相近次优需满足 gap > 5）对各实体一致安全。"""
        matcher = _fresh_matcher()
        for et in ("material", "contact", "operator", "location", "variant"):
            # 唯一精确 100 分即使次优 96 分仍直通
            assert matcher._judge_confident([
                {"name": "张三", "score": 100.0, "entity_type": et},
                {"name": "张三丰", "score": 96.0, "entity_type": et},
            ]) is True
            # 两个 100 分平分绝不直通
            assert matcher._judge_confident([
                {"name": "A", "score": 100.0, "entity_type": et},
                {"name": "B", "score": 100.0, "entity_type": et},
            ]) is False
            # 95 分但次优 93 分（gap <= 5）不盲选
            assert matcher._judge_confident([
                {"name": "张三公司", "score": 95.0, "entity_type": et},
                {"name": "张三有限公司", "score": 93.0, "entity_type": et},
            ]) is False
            # 95 分且次优 88 分（gap > 5）放行
            assert matcher._judge_confident([
                {"name": "张三公司", "score": 95.0, "entity_type": et},
                {"name": "李四公司", "score": 88.0, "entity_type": et},
            ]) is True

    def test_competing_variants_on_same_material_not_collapsed_by_order(self, admin_client):
        """B-R3-04: 同一物料下存在 M4 与 M四 两个规格时，无论索引顺序如何，
        查 '材料 M四' 均返回 confident=False 并保留两个竞争规格。"""
        from db import get_engine
        from metadata import (
            batches as _t_batches,
            materials as _t_materials,
            warehouses as _t_warehouses,
        )

        tag = uuid.uuid4().hex[:6]
        eng = get_engine()
        isolated_wh = None
        mid = None
        try:
            with eng.begin() as conn:
                isolated_wh = conn.execute(_t_warehouses.insert().values(
                    slug=f"var-ord-{tag}", name=f"变体冲突仓-{tag}",
                    is_default=0, is_disabled=0, tenant_id=1,
                )).inserted_primary_key[0]
                mid = conn.execute(_t_materials.insert().values(
                    name=f"材料-{tag}", sku=f"VARORD-{tag}", category="T", quantity=0,
                    unit="pcs", safe_stock=0, location="",
                    warehouse_id=isolated_wh, tenant_id=1, is_disabled=0,
                )).inserted_primary_key[0]
                for idx, v in enumerate(("M4", "M四")):
                    conn.execute(_t_batches.insert().values(
                        batch_no=f"BVO-{tag}-{idx}", material_id=mid,
                        quantity=5, initial_quantity=5, is_exhausted=0,
                        warehouse_id=isolated_wh, location="A1", variant=v, tenant_id=1,
                    ))

            matcher = _fresh_matcher()
            matcher.invalidate_cache(entity_type="material")

            # 正序与倒序分区均必须返回 confident=False 且包含 M4、M四
            for reverse_order in (False, True):
                matcher._ensure_index()
                if reverse_order:
                    matcher._partitions["material"] = list(reversed(matcher._partitions["material"]))
                res = matcher.resolve(f"材料-{tag} M四", entity_type="material", warehouse_id=isolated_wh)
                assert res["confident"] is False
                variants = {(c.get("extra") or {}).get("variant") for c in res["candidates"]}
                assert {"M4", "M四"}.issubset(variants)
        finally:
            with eng.begin() as conn:
                if mid is not None:
                    conn.execute(_t_batches.delete().where(_t_batches.c.material_id == mid))
                    conn.execute(_t_materials.delete().where(_t_materials.c.id == mid))
                if isolated_wh is not None:
                    conn.execute(_t_warehouses.delete().where(_t_warehouses.c.id == isolated_wh))

    def test_o1_norm_key_index_and_incremental_invalidation(self, admin_client):
        """M-R4-05: 验证规范化键倒排索引 O(1) 定位冲突物料并随单行失效同步清理。"""
        from db import get_engine
        from metadata import materials as _t_materials, warehouses as _t_warehouses

        tag = uuid.uuid4().hex[:6]
        eng = get_engine()
        isolated_wh = None
        seeded_ids = []
        try:
            with eng.begin() as conn:
                isolated_wh = conn.execute(_t_warehouses.insert().values(
                    slug=f"norm-idx-{tag}", name=f"倒排索引仓-{tag}",
                    is_default=0, is_disabled=0, tenant_id=1,
                )).inserted_primary_key[0]
                m1 = conn.execute(_t_materials.insert().values(
                    name="四百瓦 风扇", sku=f"NI1-{tag}", category="T", quantity=0,
                    unit="pcs", safe_stock=0, location="",
                    warehouse_id=isolated_wh, tenant_id=1, is_disabled=0,
                )).inserted_primary_key[0]
                m2 = conn.execute(_t_materials.insert().values(
                    name="400W风扇", sku=f"NI2-{tag}", category="T", quantity=0,
                    unit="pcs", safe_stock=0, location="",
                    warehouse_id=isolated_wh, tenant_id=1, is_disabled=0,
                )).inserted_primary_key[0]
                seeded_ids.extend([m1, m2])

            matcher = _fresh_matcher()
            matcher.invalidate_cache(entity_type="material")

            found = matcher.find_material_ids_by_norm_keys(
                {"400w风扇"}, tenant_id=1, warehouse_id=isolated_wh
            )
            assert found == {m1, m2}

            # 精准单行失效后倒排表同步剔除 m2
            matcher.invalidate_cache(entity_type="material", entity_id=m2)
            found_after = matcher.find_material_ids_by_norm_keys(
                {"400w风扇"}, tenant_id=1, warehouse_id=isolated_wh
            )
            assert found_after == {m1}
        finally:
            with eng.begin() as conn:
                if seeded_ids:
                    conn.execute(_t_materials.delete().where(_t_materials.c.id.in_(seeded_ids)))
                if isolated_wh is not None:
                    conn.execute(_t_warehouses.delete().where(_t_warehouses.c.id == isolated_wh))

    def test_no_nested_pool_checkout_deadlock_on_cold_index_rebuild(self, admin_client, monkeypatch):
        """M-R5-05: 脏索引冷重建时，_lookup_material_exact_with_itn_conflict 绝不持有外层连接
        再嵌套借用连接池——在 pool_size=1, max_overflow=0 有界连接池 + 6 并发屏障压测下零死锁。"""
        import threading
        import sqlalchemy as sa
        from sqlalchemy.pool import QueuePool
        import app as app_mod
        import fuzzy_match as fm_mod
        from db import get_engine
        from metadata import materials as _t_materials, warehouses as _t_warehouses

        tag = uuid.uuid4().hex[:6]
        orig_eng = get_engine()
        # 仅在 SQLite 文件库上构造独立 pool_size=1, max_overflow=0 的有界连接池引擎模拟 MySQL 池耗尽场景
        if orig_eng.dialect.name != "sqlite":
            pytest.skip("bounded QueuePool test uses sqlite file engine")

        isolated_wh = None
        seeded_ids = []
        bounded_eng = sa.create_engine(
            str(orig_eng.url),
            poolclass=QueuePool,
            pool_size=1,
            max_overflow=0,
            pool_timeout=2,
            connect_args={"check_same_thread": False},
        )
        try:
            with orig_eng.begin() as conn:
                isolated_wh = conn.execute(_t_warehouses.insert().values(
                    slug=f"pool-wh-{tag}", name=f"池压测仓-{tag}",
                    is_default=0, is_disabled=0, tenant_id=1,
                )).inserted_primary_key[0]
                m1 = conn.execute(_t_materials.insert().values(
                    name=f"池料-{tag}", sku=f"PL1-{tag}", category="T", quantity=0,
                    unit="pcs", safe_stock=0, location="",
                    warehouse_id=isolated_wh, tenant_id=1, is_disabled=0,
                )).inserted_primary_key[0]
                seeded_ids.append(m1)

            matcher = app_mod.get_fuzzy_matcher()
            matcher.invalidate_cache(entity_type="material")
            monkeypatch.setattr(app_mod, "get_engine", lambda: bounded_eng)
            monkeypatch.setattr(fm_mod, "get_engine", lambda: bounded_eng)

            barrier = threading.Barrier(6)
            errors = []
            results = []

            def _worker():
                try:
                    barrier.wait(timeout=3)
                    rows, conflict = app_mod._lookup_material_exact_with_itn_conflict(
                        f"池料-{tag}",
                        [_t_materials.c.warehouse_id == isolated_wh, _t_materials.c.tenant_id == 1],
                        (_t_materials.c.id, _t_materials.c.name, _t_materials.c.sku),
                        check_normalized_conflict=True,
                        tenant_id=1,
                        warehouse_id=isolated_wh,
                    )
                    results.append((len(rows), conflict))
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=_worker) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            assert not errors, f"Bounded pool deadlocked or errored: {errors}"
            assert len(results) == 6
            assert all(r == (1, False) for r in results)
        finally:
            bounded_eng.dispose()
            with orig_eng.begin() as conn:
                if seeded_ids:
                    conn.execute(_t_materials.delete().where(_t_materials.c.id.in_(seeded_ids)))
                if isolated_wh is not None:
                    conn.execute(_t_warehouses.delete().where(_t_warehouses.c.id == isolated_wh))
            app_mod.get_fuzzy_matcher().invalidate_cache(entity_type="material")

    def test_base_sku_tie_with_competing_variants_is_order_independent_and_blocks_writes(
        self, admin_client, default_warehouse_id
    ):
        """B-R8-01: 基础 SKU('轴承M4') 与同物料竞争变体('M4'/'M四') 同得 100 分时，
        无论索引顺序如何（SKU 在前或变体在前）均须返回 confident=False 且保留全部竞争变体，
        stock_in / stock_out 均返回 ambiguous_name 且库存零改动。"""
        from app import get_fuzzy_matcher
        from db import get_engine
        from fuzzy_match import FuzzyMatcher
        import sqlalchemy as sa
        from metadata import (
            batch_consumptions as _t_bc,
            batches as _t_batches,
            inventory_records as _t_records,
            materials as _t_materials,
        )

        # 1) 单元级验证：SKU 在前 vs 变体在前，顺序无关
        def _probe(sku_first: bool) -> dict:
            m = FuzzyMatcher(lambda: None)
            sku_entry = {
                "name": "轴承M4", "entity_type": "material", "entity_id": 1,
                "tenant_id": 1, "warehouse_id": 1,
                "extra": {"sku": "轴承M4", "canonical_name": "轴承", "variants": ["M4", "M四"]},
                "tokens": m._tokenize("轴承M4"), "pinyin": m._get_pinyin(m._normalize("轴承M4")),
            }
            v1_entry = {
                "name": "轴承 M4", "entity_type": "material", "entity_id": 1,
                "tenant_id": 1, "warehouse_id": 1,
                "extra": {"sku": "轴承M4", "canonical_name": "轴承", "variant": "M4", "variants": ["M4", "M四"]},
                "tokens": m._tokenize("轴承 M4"), "pinyin": m._get_pinyin(m._normalize("轴承 M4")),
            }
            v2_entry = {
                "name": "轴承 M四", "entity_type": "material", "entity_id": 1,
                "tenant_id": 1, "warehouse_id": 1,
                "extra": {"sku": "轴承M4", "canonical_name": "轴承", "variant": "M四", "variants": ["M4", "M四"]},
                "tokens": m._tokenize("轴承 M四"), "pinyin": m._get_pinyin(m._normalize("轴承 M四")),
            }
            entries = [sku_entry, v1_entry, v2_entry] if sku_first else [v2_entry, v1_entry, sku_entry]
            m._partitions["material"] = entries
            m._dirty_partitions.clear()
            return m.resolve("轴承 M Four", entity_type="material", tenant_id=1, warehouse_id=1)

        r_sku_first = _probe(sku_first=True)
        r_var_first = _probe(sku_first=False)
        for res in (r_sku_first, r_var_first):
            assert res["confident"] is False
            assert {c["extra"]["variant"] for c in res["candidates"]} == {"M4", "M四"}

        # 2) DB 端到端验证：口语 '轴承 M Four' 与字面 SKU '轴承M4' 在 stock_out / stock_in 均报歧义且零变更
        tag = uuid.uuid4().hex[:6]
        eng = get_engine()
        mid = None
        try:
            with eng.begin() as conn:
                mid = conn.execute(_t_materials.insert().values(
                    name=f"轴承{tag}", sku=f"轴承{tag}M4", category="Test", quantity=0,
                    unit="个", safe_stock=0, location="",
                    warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
                )).inserted_primary_key[0]
                conn.execute(_t_batches.insert().values(
                    batch_no=f"BR8A-{tag}", material_id=mid, variant="M4",
                    quantity=6, initial_quantity=6, is_exhausted=0,
                    warehouse_id=default_warehouse_id, location="R8A", tenant_id=1,
                ))
                conn.execute(_t_batches.insert().values(
                    batch_no=f"BR8B-{tag}", material_id=mid, variant="M四",
                    quantity=9, initial_quantity=9, is_exhausted=0,
                    warehouse_id=default_warehouse_id, location="R8B", tenant_id=1,
                ))
            get_fuzzy_matcher().invalidate_cache(entity_type="material")

            for q_text in (f"轴承{tag} M Four", f"轴承{tag}M4"):
                r_out = admin_client.post("/api/materials/stock-out", json={
                    "product_name": q_text, "quantity": 1, "reason_category": "consume",
                    "operator": "tester", "fuzzy": True, "warehouse_id": default_warehouse_id,
                })
                assert r_out.status_code == 200
                body_out = r_out.json()
                assert body_out["success"] is False and body_out["error"] == "ambiguous_name"
                assert {c["extra"]["variant"] for c in body_out["candidates"]} == {"M4", "M四"}

                r_in = admin_client.post("/api/materials/stock-in", json={
                    "product_name": q_text, "quantity": 1, "reason_category": "purchase",
                    "operator": "tester", "fuzzy": True, "warehouse_id": default_warehouse_id,
                })
                assert r_in.status_code == 200
                body_in = r_in.json()
                assert body_in["success"] is False and body_in["error"] == "ambiguous_name"
                assert {c["extra"]["variant"] for c in body_in["candidates"]} == {"M4", "M四"}

            with eng.connect() as conn:
                qtys = dict(conn.execute(
                    sa.select(_t_batches.c.batch_no, _t_batches.c.quantity)
                    .where(_t_batches.c.material_id == mid)
                ).fetchall())
                recs = conn.execute(
                    sa.select(_t_records.c.id).where(_t_records.c.material_id == mid)
                ).fetchall()
                bcs = conn.execute(
                    sa.select(_t_bc.c.id).where(
                        _t_bc.c.batch_id.in_(
                            sa.select(_t_batches.c.id).where(_t_batches.c.material_id == mid)
                        )
                    )
                ).fetchall()
            assert qtys == {f"BR8A-{tag}": 6, f"BR8B-{tag}": 9}
            assert recs == []
            assert bcs == []

            # m-R11-02: 另一仓库的孤立批次变体绝不得污染当前仓库的 _lookup_material_exact_with_itn_conflict 冲突校验
            from metadata import warehouses as _t_warehouses
            import app as app_mod
            other_wh = None
            m_iso1 = m_iso2 = None
            try:
                with eng.begin() as conn:
                    other_wh = conn.execute(_t_warehouses.insert().values(
                        slug=f"r11-wh-{tag}", name=f"异仓-{tag}",
                        is_default=0, is_disabled=0, tenant_id=1,
                    )).inserted_primary_key[0]
                    m_iso1 = conn.execute(_t_materials.insert().values(
                        name=f"隔离料{tag}M四", sku=f"ISO1-{tag}", category="T", quantity=0,
                        unit="个", safe_stock=0, location="",
                        warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
                    )).inserted_primary_key[0]
                    m_iso2 = conn.execute(_t_materials.insert().values(
                        name=f"隔离料{tag}", sku=f"ISO2-{tag}", category="T", quantity=0,
                        unit="个", safe_stock=0, location="",
                        warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
                    )).inserted_primary_key[0]
                    # 仅在 other_wh 挂上 variant='M4' 的批次，当前仓 default_warehouse_id 不应将其算入冲突
                    conn.execute(_t_batches.insert().values(
                        batch_no=f"BISO-{tag}", material_id=m_iso2, variant="M4",
                        quantity=3, initial_quantity=3, is_exhausted=0,
                        warehouse_id=other_wh, location="OW1", tenant_id=1,
                    ))
                get_fuzzy_matcher().invalidate_cache(entity_type="material")
                rows_iso, has_conf_iso = app_mod._lookup_material_exact_with_itn_conflict(
                    f"隔离料{tag}M四",
                    [_t_materials.c.warehouse_id == default_warehouse_id, _t_materials.c.tenant_id == 1],
                    (_t_materials.c.id, _t_materials.c.name, _t_materials.c.sku),
                    check_normalized_conflict=True,
                    tenant_id=1,
                    warehouse_id=default_warehouse_id,
                )
                assert [r.id for r in rows_iso] == [m_iso1]
                assert has_conf_iso is False

                # B-R19-02: 异仓批次变体绝不得进入本仓 FuzzyMatcher 组合索引，也不得引导本仓模糊入库写入异仓规格
                r_f_match = get_fuzzy_matcher().resolve(
                    f"隔离料{tag} M4", entity_type="material",
                    tenant_id=1, warehouse_id=default_warehouse_id,
                )
                assert not (
                    r_f_match.get("best_match")
                    and (r_f_match["best_match"].get("extra") or {}).get("variant") == "M4"
                )
                r_foreign = admin_client.post("/api/materials/stock-in", json={
                    "product_name": f"隔离料{tag} M4", "quantity": 1, "reason_category": "purchase",
                    "operator": "tester", "fuzzy": True, "warehouse_id": default_warehouse_id,
                })
                assert r_foreign.status_code == 200
                body_foreign = r_foreign.json()
                if body_foreign.get("success"):
                    assert (body_foreign.get("batch") or {}).get("variant") != "M4"
                    with eng.begin() as conn:
                        conn.execute(_t_records.delete().where(_t_records.c.material_id.in_([m_iso1, m_iso2])))
                        conn.execute(_t_batches.delete().where(
                            sa.and_(_t_batches.c.material_id.in_([m_iso1, m_iso2]), _t_batches.c.warehouse_id == default_warehouse_id)
                        ))

                # B-R19-01: 补货已耗尽规格 M4（同时存在活跃规格 M40）时，模糊入库 '补货螺栓 M Four'
                # 必须保留授权历史规格 M4，绝不得被仅查活跃批次的 resolve_variant_in_scope 静默改写成 M40。
                m_rep = None
                try:
                    with eng.begin() as conn:
                        m_rep = conn.execute(_t_materials.insert().values(
                            name=f"补货螺栓{tag}", sku=f"REP-{tag}", category="T", quantity=0,
                            unit="个", safe_stock=0, location="",
                            warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
                        )).inserted_primary_key[0]
                        conn.execute(_t_batches.insert().values(
                            batch_no=f"BREP-M4-{tag}", material_id=m_rep, variant="M4",
                            quantity=0, initial_quantity=5, is_exhausted=1,
                            warehouse_id=default_warehouse_id, location="P1", tenant_id=1,
                        ))
                        conn.execute(_t_batches.insert().values(
                            batch_no=f"BREP-M40-{tag}", material_id=m_rep, variant="M40",
                            quantity=10, initial_quantity=10, is_exhausted=0,
                            warehouse_id=default_warehouse_id, location="P2", tenant_id=1,
                        ))
                    get_fuzzy_matcher().invalidate_cache(entity_type="material")
                    r_rep = admin_client.post("/api/materials/stock-in", json={
                        "product_name": f"补货螺栓{tag} M Four", "quantity": 4, "reason_category": "purchase",
                        "operator": "tester", "fuzzy": True, "warehouse_id": default_warehouse_id,
                    })
                    assert r_rep.status_code == 200
                    body_rep = r_rep.json()
                    assert body_rep["success"] is True
                    assert body_rep["batch"]["variant"] == "M4"

                    # B-R20-01: 显式传归一化历史规格（'M Four' / 'm4' / 'Ｍ４'）且仅有已耗尽 M4 + 活跃 M40，
                    # 必须保留历史规格 M4，绝不得被 M40 覆盖。
                    with eng.begin() as conn:
                        conn.execute(_t_batches.update().where(
                            _t_batches.c.material_id == m_rep, _t_batches.c.variant == "M4"
                        ).values(quantity=0, is_exhausted=1))
                    # B-R30-01: 同一库况（M4 已耗尽 qty=0，M40 活跃 qty=10）下，显式出库 variant='M Four'/'M4'
                    # 必须识别历史规格 M4 并按库存不足拦截，绝不得由 active-only 模糊匹配误扣活跃 M40！
                    with eng.begin() as conn:
                        conn.execute(_t_records.delete().where(_t_records.c.material_id == m_rep))
                    for out_v in ("M Four", "M4"):
                        r_out_ex = admin_client.post("/api/materials/stock-out", json={
                            "product_name": f"补货螺栓{tag}", "variant": out_v, "quantity": 1,
                            "reason_category": "consume", "operator": "tester",
                            "fuzzy": True, "warehouse_id": default_warehouse_id,
                        })
                        assert r_out_ex.status_code == 200
                        assert r_out_ex.json()["success"] is False
                    with eng.connect() as conn:
                        m40_qty = conn.execute(
                            sa.select(_t_batches.c.quantity).where(
                                _t_batches.c.material_id == m_rep, _t_batches.c.variant == "M40"
                            )
                        ).scalar_one()
                        m_rep_recs = conn.execute(
                            sa.select(_t_records.c.id).where(_t_records.c.material_id == m_rep)
                        ).fetchall()
                    assert m40_qty == 10
                    assert m_rep_recs == []
                    for exp_v in ("M Four", "m4", "Ｍ４"):
                        r_ev = admin_client.post("/api/materials/stock-in", json={
                            "product_name": f"补货螺栓{tag}", "variant": exp_v, "quantity": 2,
                            "reason_category": "purchase", "operator": "tester",
                            "fuzzy": True, "warehouse_id": default_warehouse_id,
                        })
                        assert r_ev.status_code == 200
                        assert r_ev.json()["success"] is True
                        assert r_ev.json()["batch"]["variant"] == "M4"
                        with eng.begin() as conn:
                            conn.execute(_t_batches.update().where(
                                _t_batches.c.material_id == m_rep, _t_batches.c.variant == "M4"
                            ).values(quantity=0, is_exhausted=1))

                    # B-R20-02: 同名两料（料 A 含已耗尽 M4、料 B 含活跃 M40），入库指定同名 + variant='M4'
                    # 绝不得越过料 A 直接把货入到料 B 的 M40！
                    m_dup_a = m_dup_b = None
                    try:
                        with eng.begin() as conn:
                            m_dup_a = conn.execute(_t_materials.insert().values(
                                name=f"同名螺钉{tag}", sku=f"DA-{tag}", category="T", quantity=0,
                                unit="个", safe_stock=0, location="",
                                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
                            )).inserted_primary_key[0]
                            m_dup_b = conn.execute(_t_materials.insert().values(
                                name=f"同名螺钉{tag}", sku=f"DB-{tag}", category="T", quantity=0,
                                unit="个", safe_stock=0, location="",
                                warehouse_id=default_warehouse_id, tenant_id=1, is_disabled=0,
                            )).inserted_primary_key[0]
                            conn.execute(_t_batches.insert().values(
                                batch_no=f"BDA-{tag}", material_id=m_dup_a, variant="M4",
                                quantity=0, initial_quantity=5, is_exhausted=1,
                                warehouse_id=default_warehouse_id, location="DA1", tenant_id=1,
                            ))
                            conn.execute(_t_batches.insert().values(
                                batch_no=f"BDB-{tag}", material_id=m_dup_b, variant="M40",
                                quantity=8, initial_quantity=8, is_exhausted=0,
                                warehouse_id=default_warehouse_id, location="DB1", tenant_id=1,
                            ))
                        r_dup = admin_client.post("/api/materials/stock-in", json={
                            "product_name": f"同名螺钉{tag}", "variant": "M4", "quantity": 3,
                            "reason_category": "purchase", "operator": "tester",
                            "fuzzy": True, "warehouse_id": default_warehouse_id,
                        })
                        assert r_dup.status_code == 200
                        body_dup = r_dup.json()
                        assert body_dup["success"] is False and body_dup["error"] == "ambiguous_name"

                        # B-R30-01 (多料同类入口): 同名两料（料 A 含已耗尽 M4、料 B 含活跃 M40），
                        # 出库指定 variant='M Four' 绝不得越过料 A 误扣料 B 的活跃 M40！
                        r_dup_out = admin_client.post("/api/materials/stock-out", json={
                            "product_name": f"同名螺钉{tag}", "variant": "M Four", "quantity": 2,
                            "reason_category": "consume", "operator": "tester",
                            "fuzzy": True, "warehouse_id": default_warehouse_id,
                        })
                        assert r_dup_out.status_code == 200
                        body_dup_out = r_dup_out.json()
                        assert body_dup_out["success"] is False and body_dup_out["error"] == "ambiguous_name"
                        with eng.connect() as conn:
                            db_qty = conn.execute(
                                sa.select(_t_batches.c.quantity).where(_t_batches.c.material_id == m_dup_b)
                            ).scalar_one()
                            assert db_qty == 8

                        # B-R22-01: 同名两料（料 A 仅有已耗尽 M40、料 B 无任何规格），入库指定 variant='M4'
                        # 无论 allow_new_variant=False 或 True，均须返回 ambiguous_name 且零写入，
                        # 绝不得让料 A 的已耗尽近似规格 M40 替用户选定料 A 并入库到 M40。
                        with eng.begin() as conn:
                            conn.execute(_t_batches.delete().where(_t_batches.c.material_id.in_([m_dup_a, m_dup_b])))
                            conn.execute(_t_batches.insert().values(
                                batch_no=f"BDA-EX40-{tag}", material_id=m_dup_a, variant="M40",
                                quantity=0, initial_quantity=5, is_exhausted=1,
                                warehouse_id=default_warehouse_id, location="DA2", tenant_id=1,
                            ))
                        for allow_nv in (False, True):
                            r_dup2 = admin_client.post("/api/materials/stock-in", json={
                                "product_name": f"同名螺钉{tag}", "variant": "M4", "quantity": 3,
                                "allow_new_variant": allow_nv,
                                "reason_category": "purchase", "operator": "tester",
                                "fuzzy": True, "warehouse_id": default_warehouse_id,
                            })
                            assert r_dup2.status_code == 200
                            body_d2 = r_dup2.json()
                            assert body_d2["success"] is False and body_d2["error"] == "ambiguous_name"

                        # B-R23-01: 同名两料（料 A 有活跃 M40、料 B 无规格），入库指定 variant='M4' 且 allow_new_variant=True
                        # 绝不得让料 A 的活跃 M40 以 96.7 分替用户选定料 A 并覆盖新规格，必须报 ambiguous_name 且零写入。
                        with eng.begin() as conn:
                            conn.execute(_t_batches.update().where(
                                _t_batches.c.material_id == m_dup_a, _t_batches.c.variant == "M40"
                            ).values(quantity=5, is_exhausted=0))
                        r_dup3 = admin_client.post("/api/materials/stock-in", json={
                            "product_name": f"同名螺钉{tag}", "variant": "M4", "quantity": 3,
                            "allow_new_variant": True,
                            "reason_category": "purchase", "operator": "tester",
                            "fuzzy": True, "warehouse_id": default_warehouse_id,
                        })
                        assert r_dup3.status_code == 200
                        body_d3 = r_dup3.json()
                        assert body_d3["success"] is False and body_d3["error"] == "ambiguous_name"

                        # B-R24-01: 长规格串（ITN 展开后规范化长度 > 200、原始长度 <= VARCHAR(191)）
                        # 在 round(score, 1) 舍入成 100.0 时，规范化字符串并不相等，
                        # allow_new_variant=True 下绝不得替用户选中料 A 并覆盖新规格。
                        long_prefix = "一千毫安 " * 36  # 180 chars <= VARCHAR(191); ITN expands to 216 chars -> round(score, 1) == 100.0
                        with eng.begin() as conn:
                            conn.execute(_t_batches.update().where(
                                _t_batches.c.material_id == m_dup_a, _t_batches.c.variant == "M40"
                            ).values(variant=f"{long_prefix}M40"))
                        r_dup4 = admin_client.post("/api/materials/stock-in", json={
                            "product_name": f"同名螺钉{tag}", "variant": f"{long_prefix}M4", "quantity": 3,
                            "allow_new_variant": True,
                            "reason_category": "purchase", "operator": "tester",
                            "fuzzy": True, "warehouse_id": default_warehouse_id,
                        })
                        assert r_dup4.status_code == 200
                        body_d4 = r_dup4.json()
                        assert body_d4["success"] is False and body_d4["error"] == "ambiguous_name"

                        # B-R25-01: 同名两料 A/B 均含精确规格 q，且 B 额外含 5 条舍入 100.0 的近似规格 1+q..5+q；
                        # 完整作用域精确集合校验不受 [:5] 截断影响，必须报 ambiguous_name 且零写入。
                        q_exact = f"{long_prefix}M4"
                        with eng.begin() as conn:
                            conn.execute(_t_batches.delete().where(_t_batches.c.material_id.in_([m_dup_a, m_dup_b])))
                            conn.execute(_t_batches.insert().values(
                                batch_no=f"BDA-Q-{tag}", material_id=m_dup_a, variant=q_exact,
                                quantity=3, initial_quantity=3, is_exhausted=0,
                                warehouse_id=default_warehouse_id, location="DAQ", tenant_id=1,
                            ))
                            conn.execute(_t_batches.insert().values(
                                batch_no=f"BDB-Q-{tag}", material_id=m_dup_b, variant=q_exact,
                                quantity=3, initial_quantity=3, is_exhausted=0,
                                warehouse_id=default_warehouse_id, location="DBQ", tenant_id=1,
                            ))
                            for k in range(1, 6):
                                conn.execute(_t_batches.insert().values(
                                    batch_no=f"BDB-P{k}-{tag}", material_id=m_dup_b, variant=f"{k}{q_exact}",
                                    quantity=1, initial_quantity=1, is_exhausted=0,
                                    warehouse_id=default_warehouse_id, location=f"DP{k}", tenant_id=1,
                                ))
                        r_dup5 = admin_client.post("/api/materials/stock-in", json={
                            "product_name": f"同名螺钉{tag}", "variant": q_exact, "quantity": 2,
                            "allow_new_variant": True,
                            "reason_category": "purchase", "operator": "tester",
                            "fuzzy": True, "warehouse_id": default_warehouse_id,
                        })
                        assert r_dup5.status_code == 200
                        body_d5 = r_dup5.json()
                        assert body_d5["success"] is False and body_d5["error"] == "ambiguous_name"
                        with eng.connect() as conn:
                            assert conn.execute(
                                sa.select(_t_records.c.id).where(_t_records.c.material_id.in_([m_dup_a, m_dup_b]))
                            ).fetchall() == []
                    finally:
                        with eng.begin() as conn:
                            for did in (m_dup_a, m_dup_b):
                                if did is not None:
                                    conn.execute(_t_records.delete().where(_t_records.c.material_id == did))
                                    conn.execute(_t_batches.delete().where(_t_batches.c.material_id == did))
                                    conn.execute(_t_materials.delete().where(_t_materials.c.id == did))
                finally:
                    if m_rep is not None:
                        with eng.begin() as conn:
                            conn.execute(_t_records.delete().where(_t_records.c.material_id == m_rep))
                            conn.execute(_t_batches.delete().where(_t_batches.c.material_id == m_rep))
                            conn.execute(_t_materials.delete().where(_t_materials.c.id == m_rep))
                        get_fuzzy_matcher().invalidate_cache(entity_type="material")

                # M-R12-03: _find_same_material_variant_conflicts 同样按 tenant_id 隔离，
                # 跨租户批次变体绝不得污染当前租户的同料规格冲突检测。
                from metadata import tenants as _t_tenants
                other_tid = None
                try:
                    with eng.begin() as conn:
                        other_tid = conn.execute(_t_tenants.insert().values(
                            slug=f"r12-t-{tag}", name=f"异租户-{tag}",
                        )).inserted_primary_key[0]
                        conn.execute(_t_batches.insert().values(
                            batch_no=f"BISO-T1-{tag}", material_id=m_iso2, variant="M4",
                            quantity=2, initial_quantity=2, is_exhausted=0,
                            warehouse_id=default_warehouse_id, location="T1L", tenant_id=1,
                        ))
                        conn.execute(_t_batches.insert().values(
                            batch_no=f"BISO-T2-{tag}", material_id=m_iso2, variant="M四",
                            quantity=2, initial_quantity=2, is_exhausted=0,
                            warehouse_id=default_warehouse_id, location="T2L", tenant_id=other_tid,
                        ))
                    row_stub = type("R", (), {"id": m_iso2, "name": f"隔离料{tag}", "sku": f"ISO2-{tag}"})()
                    assert app_mod._find_same_material_variant_conflicts(
                        row_stub, f"隔离料{tag}M4", default_warehouse_id, tenant_id=1
                    ) == []

                    # B-R20-03: 跨租户批次（tenant=other_tid, variant='M40'）绝不得被本租户显式 variant='M4' 模糊回退选中
                    with eng.begin() as conn:
                        conn.execute(_t_batches.delete().where(_t_batches.c.material_id == m_iso2))
                        conn.execute(_t_batches.insert().values(
                            batch_no=f"BISO-T2-M40-{tag}", material_id=m_iso2, variant="M40",
                            quantity=5, initial_quantity=5, is_exhausted=0,
                            warehouse_id=default_warehouse_id, location="T2M40", tenant_id=other_tid,
                        ))
                    r_t_var = admin_client.post("/api/materials/stock-in", json={
                        "product_name": f"隔离料{tag}", "variant": "M4", "quantity": 1,
                        "reason_category": "purchase", "operator": "tester",
                        "fuzzy": True, "warehouse_id": default_warehouse_id,
                    })
                    assert r_t_var.status_code == 200
                    body_tv = r_t_var.json()
                    assert body_tv["success"] is True
                    assert body_tv["batch"]["variant"] == "M4"
                    with eng.begin() as conn:
                        conn.execute(_t_records.delete().where(_t_records.c.material_id == m_iso2))

                    # B-R21-01: 仅有已耗尽历史规格 M40（无活跃规格、无历史 M4）时，
                    # 显式入库新规格 variant='M4'（allow_new_variant=False 与 True 两种取值）
                    # 绝不得被已耗尽的 M40 以 96.7 分静默替换。
                    for allow_new in (False, True):
                        with eng.begin() as conn:
                            conn.execute(_t_batches.delete().where(_t_batches.c.material_id == m_iso2))
                            conn.execute(_t_batches.insert().values(
                                batch_no=f"BISO-EXM40-{tag}", material_id=m_iso2, variant="M40",
                                quantity=0, initial_quantity=5, is_exhausted=1,
                                warehouse_id=default_warehouse_id, location="EX40", tenant_id=1,
                            ))
                        r_new_v = admin_client.post("/api/materials/stock-in", json={
                            "product_name": f"隔离料{tag}", "variant": "M4", "quantity": 2,
                            "allow_new_variant": allow_new,
                            "reason_category": "purchase", "operator": "tester",
                            "fuzzy": True, "warehouse_id": default_warehouse_id,
                        })
                        assert r_new_v.status_code == 200
                        body_nv = r_new_v.json()
                        assert body_nv["success"] is True
                        assert body_nv["batch"]["variant"] == "M4"
                        with eng.begin() as conn:
                            conn.execute(_t_records.delete().where(_t_records.c.material_id == m_iso2))
                finally:
                    with eng.begin() as conn:
                        conn.execute(_t_batches.delete().where(_t_batches.c.material_id == m_iso2))
                        if other_tid is not None:
                            conn.execute(_t_tenants.delete().where(_t_tenants.c.id == other_tid))
            finally:
                with eng.begin() as conn:
                    if m_iso2 is not None:
                        conn.execute(_t_batches.delete().where(_t_batches.c.material_id == m_iso2))
                    for del_id in (m_iso1, m_iso2):
                        if del_id is not None:
                            conn.execute(_t_materials.delete().where(_t_materials.c.id == del_id))
                    if other_wh is not None:
                        conn.execute(_t_warehouses.delete().where(_t_warehouses.c.id == other_wh))
        finally:
            if mid is not None:
                with eng.begin() as conn:
                    conn.execute(_t_batches.delete().where(_t_batches.c.material_id == mid))
                    conn.execute(_t_materials.delete().where(_t_materials.c.id == mid))
            get_fuzzy_matcher().invalidate_cache(entity_type="material")
