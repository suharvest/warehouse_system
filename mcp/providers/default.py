"""DefaultProvider — 对接自有仓库管理系统后端（端口 2124）

从原 warehouse_mcp.py 提取的全部业务逻辑，包括：
- 模糊匹配回退（query_stock）
- 候选项提取（stock_in / stock_out）
- 响应归一化（search）
- 净变化计算（get_today_statistics）
"""

import json
import logging
import math
import os
import re
import threading
import time
from datetime import datetime, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .base import BaseProvider
from .normalize import apply_synonyms, get_synonyms, normalize_query

# DefaultProvider 领域词表短 TTL 缓存（按 (tenant_id, warehouse_id) 分桶，实例级隔离）。
_VOCAB_CACHE_TTL_SEC = 30.0
_VOCAB_FETCH_CAP = 1000
_VOCAB_FETCH_MIN = 200


def _utc_tz() -> tzinfo:
    try:
        return ZoneInfo("UTC")
    except (ZoneInfoNotFoundError, ValueError, KeyError, OSError):
        return timezone.utc


def _resolve_mcp_timezone() -> tuple[tzinfo, str | None]:
    """Resolve business timezone for headless MCP requests: APP_TIMEZONE -> TZ -> UTC.

    Returns ``(tz, header_name)``. ``header_name`` is ``None`` when no valid
    explicit timezone env is configured, so standalone MCP callers do not
    override the backend's own ``APP_TIMEZONE``.
    """
    for raw in (os.environ.get("APP_TIMEZONE"), os.environ.get("TZ")):
        name = (raw or "").strip().lstrip(":")
        if not name or len(name) > 128:
            continue
        try:
            return ZoneInfo(name), name
        except (ZoneInfoNotFoundError, ValueError, KeyError, OSError):
            continue
    return _utc_tz(), None

# Cloud WS gateway (watcher-agent-api.seeed.cc) caps inbound frames around 13 KB.
# Trim per-tool responses to a safer threshold so a single big result can't kill
# the WebSocket with 1009. Critical for `search` with include_batches=True.
_MCP_RESPONSE_BUDGET_BYTES = 10_000

logger = logging.getLogger("WarehouseMCP")

_BATCH_NO_RE = re.compile(r"^\d{8}-\d+$")

# reason_category 归一化映射：覆盖 LLM 口语 / 中文别名 / 常见英文同义词。
# 目标是把 4B 模型胡乱传的"production / use / scrap / 领用"等映射回后端枚举。
# 后端权威枚举（database.py:21）：
#   in:  purchase return refund produce transfer_in other_in
#   out: sell lend consume loss transfer_out other_out
_REASON_ALIAS = {
    # ===== IN =====
    "purchase": "purchase", "采购": "purchase", "进货": "purchase", "采购入库": "purchase",
    "buy": "purchase", "buying": "purchase",
    "return": "return", "退还": "return", "归还": "return", "借还": "return",
    "refund": "refund", "退货": "refund", "退货入库": "refund", "退款": "refund",
    "produce": "produce", "生产": "produce", "生产入库": "produce", "production": "produce",
    "produced": "produce", "manufacture": "produce", "completed": "produce",
    "transfer_in": "transfer_in", "调入": "transfer_in", "调拨入库": "transfer_in",
    "other_in": "other_in", "其他入库": "other_in",
    # ===== OUT =====
    "sell": "sell", "sale": "sell", "sold": "sell", "出售": "sell", "销售": "sell",
    "销售出库": "sell",
    "lend": "lend", "borrow": "lend", "loan": "lend", "借出": "lend",
    "consume": "consume", "use": "consume", "used": "consume", "using": "consume",
    "usage": "consume", "consumption": "consume", "consumed": "consume",
    "领用": "consume", "消耗": "consume", "研发领用": "consume", "生产领料": "consume",
    "生产领用": "consume",
    "loss": "loss", "scrap": "loss", "scrapped": "loss", "损耗": "loss", "损失": "loss",
    "report_loss": "loss",
    "transfer_out": "transfer_out", "调出": "transfer_out", "调拨出库": "transfer_out",
    "transfer": "transfer_out",  # 不带方向的歧义 -> 按出库处理（更安全）
    "other_out": "other_out", "其他出库": "other_out", "返修出库": "other_out",
    "返修": "other_out",
}


# 跨枚举误传映射：LLM 可能把 stock_in 的枚举值传给 stock_out（反之亦然）。
# 在语义上做最佳匹配。例如 produce（入库枚举）在出库语境下 → consume（领用）。
_CROSS_ENUM_ALIAS = {
    # IN → OUT
    ("produce", "stock_out"): "consume",
    ("purchase", "stock_out"): "other_out",
    ("refund", "stock_out"): "other_out",
    # OUT → IN
    ("consume", "stock_in"): "produce",
    ("sell", "stock_in"): "other_in",
    ("lend", "stock_in"): "transfer_in",
    ("loss", "stock_in"): "other_in",
    ("report_loss", "stock_in"): "other_in",
}


def _normalize_reason_category(value, operation: str | None = None):
    """把 LLM/用户传来的 reason_category 归一化为后端合法枚举值。

    未命中映射时返回原值，由后端做最终拒绝（fail-closed）。
    operation 可选 "stock_in" / "stock_out"，用于解决跨枚举误传。"""
    if value is None:
        return value
    key = str(value).strip().lower()
    # 先查通用别名
    mapped = _REASON_ALIAS.get(key)
    if mapped is not None:
        # 检查是否跨枚举误传：当前枚举里没有映射后的值，但另一个枚举里有
        if operation and mapped == key:
            cross = _CROSS_ENUM_ALIAS.get((key, operation))
            if cross is not None:
                return cross
        return mapped
    return value


def _normalize_batch_no(batch_no: str) -> str:
    """归一化批次号，覆盖 ASR / 用户口语输入的常见噪声。

    支持的归一化：
    1. 大小写：包含字母时统一大写（"b-2026-003" → "B-2026-003"）
    2. 全角/中文连字符 / em-dash 转半角连字符
    3. 空格分隔 → 连字符（"SEED BRG NJ409" → "SEED-BRG-NJ409"）
    4. 纯数字 YYYYMMDDNNN（11+ 位）→ 第 8 位后插 -（"20260513023" → "20260513-023"）
    5. 多个连续连字符压缩
    标准格式（"B-2026-003", "SEED-BRG-NJ409"）→ 大小写归一后不变
    """
    if not batch_no:
        return batch_no
    s = batch_no.strip()
    # 全角/中文连字符 → 半角；全角空格 → 半角空格
    s = s.translate(str.maketrans({'－': '-', '–': '-', '—': '-', '　': ' '}))
    # 含字母 → 大写
    if re.search(r'[a-zA-Z]', s):
        s = s.upper()
    # 空格 → 连字符
    s = re.sub(r'\s+', '-', s)
    # 多个连续连字符压成一个
    s = re.sub(r'-+', '-', s)
    # 纯数字 YYYYMMDDNNN：去掉所有 - 后第 8 位插 -
    digits_only = s.replace('-', '')
    m = re.fullmatch(r'(\d{8})(\d+)', digits_only)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    return s


class DefaultProvider(BaseProvider):
    """自有后端 Provider。"""

    PROVIDER_NAME = "default"

    def __init__(self, config: dict):
        # 兼容旧配置格式：顶层 api_key 字段
        if "auth" not in config and config.get("api_key"):
            config["auth"] = {
                "type": "api_key",
                "key": config["api_key"],
            }
        super().__init__(config)
        self.max_results = int(config.get("max_results", 10))
        self._vocab_lock = threading.Lock()
        self._vocab_fetch_locks: dict[tuple, threading.Lock] = {}
        self._vocab_cache: dict[tuple, tuple[float, int, list]] = {}
        self._vocab_cache_gen = 0
        self._scope_lock = threading.Lock()
        self._scope_resolved = False
        self._scope_tenant_id = config.get("tenant_id")
        self._scope_warehouse_id = config.get("warehouse_id")

    def get_auth_headers(self) -> dict:
        headers = super().get_auth_headers()
        _, tz_name = _resolve_mcp_timezone()
        if tz_name:
            headers["X-Timezone"] = tz_name
        return headers

    def resolve_name(self, text, entity_type="all"):
        return self.http_get("/fuzzy-match", params={"q": text, "entity_type": entity_type})

    def query_stock(
        self,
        product_name,
        show_batches=False,
        _routing_fallback=False,
        material_id=None,
        variant=None,
    ):
        # R4 M-03: 显式 variant 不得静默裁剪空白或回落为无过滤查询，非规范值直接 fail-closed
        if variant is not None:
            if (
                not isinstance(variant, str)
                or not variant
                or not variant.strip()
                or variant != variant.strip()
            ):
                return {
                    "success": False,
                    "error": "invalid_variant",
                    "message": "规格参数无效（不能为空或包含首尾空白），请重新选择或提供准确规格",
                }
            explicit_variant = variant
        else:
            explicit_variant = None

        def _batch_fallback(original_resp):
            # M-05: 显式指定 variant 时禁用批次号路由回退，避免静默忽略显式规格过滤条件
            if (
                _routing_fallback
                or explicit_variant
                or not _BATCH_NO_RE.fullmatch(str(product_name or "").strip())
            ):
                return original_resp
            batch_resp = self.query_batch(product_name, _routing_fallback=True)
            if isinstance(batch_resp, dict):
                # M-R22-01: 仅当通过严格 _is_valid_batch_hit 校验时才采信路由命中
                if self._is_valid_batch_hit(batch_resp):
                    return batch_resp
                # M-R21-01 / M-R22-01 / M-R23-02: 除非批次端点明确确认领域级不存在，
                # 否则所有故障（504/超时/非 JSON/路由缺失 404/畸形包）均透传给调用方。
                if not self._is_confirmed_not_found(batch_resp):
                    return batch_resp
            return original_resp

        # 显式 material_id 精确查询（消歧回填路径）：直接按 ID 查 product-stats，
        # 绕过名称/ITN 归一化碰撞，未命中或异常时直接 fail-closed 不做模糊回退。
        if material_id is not None:
            if isinstance(material_id, bool) or not isinstance(material_id, int) or material_id <= 0:
                return {
                    "success": False,
                    "error": "invalid_material_id",
                    "message": "物料 ID 无效，请重新选择或提供物料名称",
                }
            resolved_material_id = material_id
            data = self.http_get("/materials/product-stats", params={"material_id": material_id})
            if not self._is_stats_hit(data):
                if self._is_confirmed_not_found(data):
                    return {
                        "success": False,
                        "error": f"未找到物料 ID={material_id}",
                        "message": f"未找到指定物料 (ID={material_id})",
                    }
                return {
                    "success": False,
                    "error": (data.get("error") if isinstance(data, dict) else None) or "lookup_failed",
                    "message": (data.get("message") if isinstance(data, dict) else None)
                    or "查询产品失败，请稍后重试",
                }
            final_stats_err = self._validate_stats_payload(
                data,
                require_stock_fields=True,
                expected_material_id=resolved_material_id,
                require_material_id=True,
            )
            if final_stats_err is not None:
                return final_stats_err
            data = dict(data)
            if explicit_variant:
                data["resolved_variant"] = explicit_variant
        else:
            # 先尝试精确查询，同时做多义检测
            resolved_material_id = None
            data = self.http_get("/materials/product-stats", params={"name": product_name})

        def _spec_of(c):
            """候选的规格描述：单值 variant 优先，其次 variants 列表用 / 连接。"""
            extra = c.get("extra") or {}
            return extra.get("variant") or "/".join(extra.get("variants") or [])

        def _fmt(c):
            disp_name = (c.get("extra") or {}).get("canonical_name") or c["name"]
            spec = _spec_of(c)
            if spec:
                return f"{disp_name}（{spec}）"
            sku = (c.get("extra") or {}).get("sku", "")
            return f"{disp_name}（SKU: {sku}）" if sku and sku != disp_name else disp_name

        def _check_exact_ambiguity(
            lookup_name: str,
            stats_data: dict,
            *,
            check_synonym: bool = True,
            pre_fuzzy: dict | None = None,
        ):
            """检查精确统计命中的物料是否存在同名多条或规范化/同音词冲突（M-R4-02：校验失败即中止）。"""
            mid = stats_data.get("material_id")
            if pre_fuzzy is not None:
                resolve_result = pre_fuzzy
            else:
                resolve_result, fm_err = self._fuzzy_match_materials(lookup_name)
                if fm_err is not None:
                    return fm_err
            candidates = list(resolve_result.get("candidates", []))
            stats_entry = {
                "name": stats_data.get("name", lookup_name),
                "score": 100.0,
                "entity_type": "material",
                "entity_id": mid,
                "extra": {
                    "sku": stats_data.get("sku", ""),
                    "canonical_name": stats_data.get("name", lookup_name),
                },
            }
            exact_key = self._candidate_key(stats_entry)
            exact_raw: list[dict] = [stats_entry]
            for c in candidates:
                is_exact_or_itn = (
                    c.get("name") == lookup_name
                    or (c.get("extra") or {}).get("canonical_name") == lookup_name
                    or float(c.get("score") or 0) >= 100.0
                )
                if is_exact_or_itn:
                    exact_raw.append(c)

            syn_hit_conflict = False
            if check_synonym:
                for syn_name in self._synonym_variants(lookup_name):
                    syn_data = self.http_get("/materials/product-stats", params={"name": syn_name})
                    if self._is_stats_hit(syn_data):
                        stats_err = self._validate_stats_payload(syn_data)
                        if stats_err is not None:
                            return stats_err
                        syn_entry = {
                            "name": syn_data.get("name", syn_name),
                            "score": 100.0,
                            "entity_type": "material",
                            "entity_id": syn_data.get("material_id"),
                            "extra": {
                                "sku": syn_data.get("sku", ""),
                                "canonical_name": syn_data.get("name", syn_name),
                            },
                        }
                        if self._candidate_key(syn_entry) != exact_key:
                            exact_raw.append(syn_entry)
                            syn_hit_conflict = True
                    elif not self._is_confirmed_not_found(syn_data):
                        return {
                            "success": False,
                            "error": (syn_data.get("error") if isinstance(syn_data, dict) else None) or "lookup_failed",
                            "message": (syn_data.get("message") if isinstance(syn_data, dict) else None)
                            or "同音词冲突校验失败，已中止查询",
                        }
                    # M-R5-01 / B-R6-02 / B-R7-01: 即使同音词未精确命中 product-stats，
                    # 也须检查其经 ITN/模糊的强命中（含同物料不同规格）冲突
                    syn_fm, syn_fm_err = self._fuzzy_match_materials(syn_name)
                    if syn_fm_err is not None:
                        return syn_fm_err
                    for sc in self._collect_strong_candidates(syn_fm):
                        if self._candidate_key(sc) != exact_key:
                            exact_raw.append(sc)
                            syn_hit_conflict = True

            exact_same = self._merge_distinct_candidates(exact_raw)
            # m-R9-03: 只要去重后存在多个不同具体精确/满分等价目标，无论上游 confident 标记如何均须澄清
            if len(exact_same) > 1:
                items = "、".join(_fmt(c) for c in exact_same[:6])
                return {
                    "success": False,
                    "error": "ambiguous_name",
                    "candidates": exact_same[:6],
                    "message": (
                        f"'{product_name}' 在系统中有 {len(exact_same)} 个同名或规格冲突产品：{items}。"
                        "请告知需要查询哪个（可指定规格或 SKU）"
                    ),
                }
            return None

        # 精确查询成功时，仍需检查是否存在同名多条或字面/ITN/同音词冲突（精确匹配只返回第一条）
        if material_id is None and self._is_stats_hit(data):
            stats_err = self._validate_stats_payload(data)
            if stats_err is not None:
                return stats_err
            resolved_material_id = data.get("material_id")
            ambig = _check_exact_ambiguity(product_name, data, check_synonym=True)
            if ambig is not None:
                return ambig

        # 精确查询确认 404 时，若配置了同音词（含 ITN 后触发的同音键），须与写路径统一口径：
        # 联合拉取原文模糊候选 + 每个同音变体的精确命中与模糊强命中，全部按 concrete target 去重后再决策（M-R7-01 / B-R7-01）。
        pre_orig_fm = None
        pre_best_syn_res = None
        syn_evaluated = False
        if material_id is None and not self._is_stats_hit(data) and self._is_confirmed_not_found(data):
            syn_variants = self._synonym_variants(product_name)
            if syn_variants:
                syn_evaluated = True
                pre_orig_fm, orig_fm_err = self._fuzzy_match_materials(product_name)
                if orig_fm_err is not None:
                    return orig_fm_err
                strong_all = list(self._collect_strong_candidates(pre_orig_fm))
                syn_hits: list[tuple[str, dict]] = []
                for syn_name in syn_variants:
                    syn_data = self.http_get("/materials/product-stats", params={"name": syn_name})
                    syn_exact_ok = self._is_stats_hit(syn_data)
                    if syn_exact_ok:
                        stats_err = self._validate_stats_payload(syn_data)
                        if stats_err is not None:
                            return stats_err
                    elif not self._is_confirmed_not_found(syn_data):
                        return {
                            "success": False,
                            "error": (syn_data.get("error") if isinstance(syn_data, dict) else None) or "lookup_failed",
                            "message": (syn_data.get("message") if isinstance(syn_data, dict) else None)
                            or "查询产品失败，请稍后重试",
                        }
                    syn_res, syn_fm_err = self._fuzzy_match_materials(syn_name)
                    if syn_fm_err is not None:
                        return syn_fm_err
                    if syn_exact_ok:
                        ambig = _check_exact_ambiguity(
                            syn_name, syn_data, check_synonym=False, pre_fuzzy=syn_res
                        )
                        if ambig is not None:
                            return ambig
                        syn_hits.append((syn_name, syn_data))
                        strong_all.append({
                            "name": syn_data.get("name", syn_name),
                            "score": 100.0,
                            "entity_type": "material",
                            "entity_id": syn_data.get("material_id"),
                            "extra": {
                                "sku": syn_data.get("sku", ""),
                                "canonical_name": syn_data.get("name", syn_name),
                            },
                        })
                    strong_all.extend(self._collect_strong_candidates(syn_res))
                    pre_best_syn_res = self._pick_better_fuzzy_result(pre_best_syn_res, syn_res)

                merged_cands = self._merge_distinct_candidates(strong_all)
                if len(merged_cands) > 1:
                    items = "、".join(_fmt(c) for c in merged_cands[:6])
                    return {
                        "success": False,
                        "error": "ambiguous_name",
                        "candidates": merged_cands[:6],
                        "message": (
                            f"'{product_name}' 与同音词同时命中 {len(merged_cands)} 个不同产品：{items}。"
                            "请告知需要查询哪个（可指定规格或 SKU）"
                        ),
                    }
                if syn_hits:
                    data = syn_hits[0][1]
                    resolved_material_id = data.get("material_id")
                    data["resolved_from"] = product_name

        if not self._is_stats_hit(data):
            if not self._is_confirmed_not_found(data) and (
                not isinstance(data, dict)
                or data.get("status_code") is not None
                or data.get("success") is False
            ):
                return {
                    "success": False,
                    "error": (data.get("error") if isinstance(data, dict) else None) or "lookup_failed",
                    "message": (data.get("message") if isinstance(data, dict) else None)
                    or "查询产品失败，请稍后重试",
                }
            if syn_evaluated and pre_orig_fm is not None:
                resolve_result = self._pick_better_fuzzy_result(pre_orig_fm, pre_best_syn_res)
            else:
                resolve_result, fm_err = self._fuzzy_match_materials(product_name)
                if fm_err is not None:
                    return fm_err
                # M-R5-01 / B-R6-02 / M-R8-01: 无论原文模糊结果是否 confident，均对称评估全部同音变体（字面+ITN后）
                syn_variants = self._synonym_variants(product_name)
                if syn_variants:
                    strong_all = list(self._collect_strong_candidates(resolve_result))
                    best_syn_res = None
                    for syn_name in syn_variants:
                        syn_res, syn_fm_err = self._fuzzy_match_materials(syn_name)
                        if syn_fm_err is not None:
                            return syn_fm_err
                        strong_all.extend(self._collect_strong_candidates(syn_res))
                        best_syn_res = self._pick_better_fuzzy_result(best_syn_res, syn_res)
                    merged = self._merge_distinct_candidates(strong_all)
                    if len(merged) > 1:
                        items = "、".join(_fmt(c) for c in merged[:6])
                        return {
                            "success": False,
                            "error": "ambiguous_name",
                            "candidates": merged[:6],
                            "message": (
                                f"'{product_name}' 与同音词同时命中 {len(merged)} 个不同产品：{items}。"
                                "请告知需要查询哪个（可指定规格或 SKU）"
                            ),
                        }
                    resolve_result = self._pick_better_fuzzy_result(resolve_result, best_syn_res)

            if resolve_result.get("confident") and resolve_result.get("best_match"):
                best = resolve_result["best_match"]
                extra = best.get("extra") or {}
                resolved_variant = extra.get("variant")
                resolved_name = extra.get("canonical_name")
                # name+variant 组合匹配时，用原始物料名查询
                if not resolved_name and resolved_variant:
                    resolved_name = best["name"].replace(f" {resolved_variant}", "").strip()
                elif not resolved_name:
                    resolved_name = best["name"]
                # entity_id 可直接精确定位物料，避免同名多行时按 name 回查盲取错料
                resolved_material_id = best.get("entity_id")
                if resolved_material_id:
                    stats_params = {"material_id": resolved_material_id}
                else:
                    stats_params = {"name": resolved_name}
                data = self.http_get("/materials/product-stats", params=stats_params)
                if not self._is_stats_hit(data):
                    return _batch_fallback({
                        "success": False,
                        "error": (data.get("error") if isinstance(data, dict) else None) or "lookup_failed",
                        "message": f"产品 '{resolved_name}' 查询失败",
                    })
                # M-R11-01 / M-R12-01: 模糊回查 product-stats 同样必须通过完整载荷校验与目标身份一致性核验
                post_stats_err = self._validate_stats_payload(
                    data,
                    require_stock_fields=True,
                    expected_material_id=resolved_material_id,
                    expected_name=resolved_name,
                )
                if post_stats_err is not None:
                    return post_stats_err
                # 标记名称经过了模糊解析
                data["resolved_from"] = product_name
                if resolved_variant:
                    data["resolved_variant"] = resolved_variant
            else:
                # 模糊匹配也无法确定，返回候选列表（带 SKU 方便区分同名项）
                candidates = resolve_result.get("candidates", [])
                if candidates:
                    def _fmt_candidate(c):
                        disp_name = (c.get("extra") or {}).get("canonical_name") or c["name"]
                        spec = _spec_of(c)
                        score = c["score"]
                        if spec:
                            return f"{disp_name}（{spec}，{score}分）"
                        sku = (c.get("extra") or {}).get("sku", "")
                        if sku and sku != disp_name:
                            return f"{disp_name}（SKU: {sku}，{score}分）"
                        return f"{disp_name}（{score}分）"
                    ranked = [_fmt_candidate(c) for c in candidates[:5]]
                    return {
                        "success": False,
                        "error": f"名称 '{product_name}' 不够明确",
                        "candidates": candidates[:5],
                        "message": f"找到以下候选产品：{', '.join(ranked)}。请告知是哪个（可指定规格或 SKU）",
                    }
                return _batch_fallback({
                    "success": False,
                    "error": f"未找到与 '{product_name}' 匹配的产品",
                    "message": f"系统中没有与 '{product_name}' 相似的产品",
                })

        # M-R11-01 / M-R12-01: 统一校验最终 product-stats 必需库存字段与 ID/名称一致性
        final_stats_err = self._validate_stats_payload(
            data,
            require_stock_fields=True,
            expected_material_id=resolved_material_id,
            require_material_id=(material_id is not None),
        )
        if final_stats_err is not None:
            return final_stats_err

        unit = data["unit"]
        quantity = data["current_stock"]
        # M-04: 显式传入的 variant 优先于模糊推导出的 resolved_variant，绝不被模糊推导静默覆盖
        inferred_variant = data.pop("resolved_variant", None)
        resolved_variant = explicit_variant or inferred_variant

        # 始终获取批次明细（用于多位置/多变体展示）；优先按 material_id 查询避免同名多 SKU 串批次
        if not resolved_material_id:
            resolved_material_id = data.get("material_id")
        if resolved_material_id:
            batch_params = {"material_id": resolved_material_id}
        else:
            batch_params = {"name": data["name"]}
        batches_data = self.http_get("/materials/batches", params=batch_params)
        batches_ok = (
            isinstance(batches_data, dict)
            and "error" not in batches_data
            and ("success" not in batches_data or batches_data.get("success") is True)
            and isinstance(batches_data.get("batches"), list)
        )
        # M-02: 当调用方显式指定 variant 过滤查询时，若批次接口失败或返回畸形载荷，
        # 绝不能退回整料总量冒充该规格库存，必须 fail-closed 报错。
        if explicit_variant and not batches_ok:
            return {
                "success": False,
                "error": (batches_data.get("error") if isinstance(batches_data, dict) else None)
                or "batches_lookup_failed",
                "message": (batches_data.get("message") if isinstance(batches_data, dict) else None)
                or f"获取规格 '{explicit_variant}' 的批次明细失败，无法确认该规格库存，请稍后重试",
            }
        batches_list = batches_data.get("batches", []) if batches_ok else []
        # M-06: 显式指定 variant 过滤时，必须校验每条批次行包含合法的 variant 与有限数值 quantity，
        # 防止缺 variant 键的畸形行被静默滤除而误报 0 库存。
        if explicit_variant and batches_ok:
            for row in batches_list:
                if (
                    not isinstance(row, dict)
                    or "variant" not in row
                    or (row.get("variant") is not None and not isinstance(row.get("variant"), str))
                    or isinstance(row.get("quantity"), bool)
                    or not isinstance(row.get("quantity"), (int, float))
                    or not math.isfinite(row.get("quantity"))
                ):
                    return {
                        "success": False,
                        "error": "invalid_batches_response",
                        "message": f"批次明细格式异常，无法确认规格 '{explicit_variant}' 的库存，请稍后重试",
                    }

        # 按 variant 过滤批次并重算库存
        # variant_filtered 记录「过滤是否真的发生」：
        # - 显式 variant 且批次接口成功返回列表（即使为空列表）→ 过滤已生效（空列表则该规格库存确为 0）；
        # - 仅模糊推导的 variant 且批次接口报错或无批次 → 保持兼容：quantity 仍是整料总量，不打 variant_scoped。
        variant_filtered = bool(
            (explicit_variant and batches_ok) or (resolved_variant and batches_list)
        )
        if variant_filtered:
            batches_list = [b for b in batches_list if b.get("variant") == resolved_variant]
            quantity = sum(b["quantity"] for b in batches_list)

        safe_stock = data.get("safe_stock")
        if safe_stock is not None:
            if quantity >= safe_stock:
                status = "正常"
            elif quantity >= safe_stock * 0.5:
                status = "偏低"
            else:
                status = "告急"
        else:
            status = None

        status_info = f"，状态：{status}" if status else ""
        display_name = f"{data['name']} [{resolved_variant}]" if resolved_variant else data['name']

        # 多批次时自动展示每批明细（位置、变体），单批次只显示位置
        if len(batches_list) > 1:
            msg = f"查询成功：{display_name} 当前库存 {quantity} {unit}{status_info}"
            details = []
            for b in batches_list:
                label = b["batch_no"]
                if b.get("variant"):
                    label += f" [{b['variant']}]"
                details.append(f"{label}: {b['quantity']}{unit} @ {b['location'] or '未指定'}")
            msg += f"\n批次明细：\n" + "\n".join(f"  - {d}" for d in details)
        elif len(batches_list) == 1:
            loc = batches_list[0].get("location", "")
            v = batches_list[0].get("variant", "")
            loc_info = f"，位置：{loc}" if loc else ""
            var_info = f"，变体：{v}" if v else ""
            msg = f"查询成功：{display_name} 当前库存 {quantity} {unit}{status_info}{var_info}{loc_info}"
        else:
            location = data.get("location", "")
            loc_info = f"，位置：{location}" if location else ""
            msg = f"查询成功：{display_name} 当前库存 {quantity} {unit}{status_info}{loc_info}"

        product_data = {**data}
        if resolved_variant:
            # variant 过滤后重算的库存必须写回 product，否则下游
            # _wrap_response 播报 product.current_stock 时读到全规格总量
            product_data["current_stock"] = quantity
            product_data["variant"] = resolved_variant
        if variant_filtered:
            # 标记「本次 current_stock 是按规格过滤后的子集」。safe_stock 是整料
            # 阈值，拿它比子集会误报，下游据此跳过低库存提醒。
            #
            # 只在过滤真的发生时才打：解析出了规格但批次列表为空（接口报错/无
            # 批次）时 quantity 没被重算，仍是可比的整料总量，打了标记会把真实
            # 的低库存提醒静默吃掉。外接 ERP 的 product.variant 只是该件型号、
            # 库存就是它自己的，同样不设此标记。
            product_data["variant_scoped"] = True
        if status:
            product_data["status"] = status
        else:
            product_data.pop("safe_stock", None)
            product_data.pop("status", None)

        result = {
            "success": True,
            "product": product_data,
            "message": msg,
        }

        if show_batches:
            result["batches"] = batches_list

        return result

    @staticmethod
    def _is_confirmed_not_found(resp) -> bool:
        """仅把后端明确返回的产品/批次领域不存在响应（如 detail='产品不存在' / 'not_found'）判为不存在；
        绝不把 5xx、401/403、HTML 404（B-R11-02）、通用路由缺失 {'detail': 'Not Found'}（B-R12-01）、
        连接失败或超时误判为“字面物料不存在”。"""
        if not isinstance(resp, dict):
            return False
        if "error" not in resp and resp.get("success", True):
            return False
        err = resp.get("error")
        if not isinstance(err, str):
            return False
        err_s = err.strip()
        if (
            not err_s
            or err_s.startswith("invalid_json_response")
            or err_s == "backend_unreachable"
            or "timeout" in err_s.lower()
        ):
            return False
        sc = resp.get("status_code")
        if sc is not None and sc != 404:
            return False
        return (
            "产品不存在" in err_s
            or "批次不存在" in err_s
            or err_s in ("not_found", "product_not_found", "batch_not_found")
        )

    @staticmethod
    def _synonym_variants(text: str) -> list[str]:
        """生成与原文不同的同音词候选（B-R6-02：同时覆盖字面同音与 ITN/规整后触发的同音键）。"""
        if not isinstance(text, str) or not text:
            return []
        if not get_synonyms():
            return []
        out: list[str] = []
        raw_syn = apply_synonyms(text)
        if raw_syn and raw_syn != text:
            out.append(raw_syn)
        norm_no_syn = normalize_query(text, synonyms={})
        norm_syn = normalize_query(text)
        if norm_syn and norm_syn != norm_no_syn and norm_syn != text and norm_syn not in out:
            out.append(norm_syn)
        return out

    @staticmethod
    def _candidate_identity(item: dict) -> tuple:
        """用于校验 best_match 与 candidates[0] 的完整具体目标身份（M-R6-01 / M-R7-03）。"""
        extra = item.get("extra") or {}
        eid = item.get("entity_id")
        name = item.get("name") or ""
        canon = extra.get("canonical_name") or name
        variant = str(extra.get("variant") or "").strip()
        sku = str(extra.get("sku") or "").strip()
        return (eid, name, canon, variant, sku)

    @staticmethod
    def _candidate_key(item: dict) -> tuple:
        """用于跨候选去重与冲突判定的具体目标键（B-R7-01：保留 concrete variant，防同物料不同规格塌缩）。"""
        extra = item.get("extra") or {}
        variant = str(extra.get("variant") or "").strip()
        eid = item.get("entity_id")
        if eid is not None:
            return ("id", eid, variant)
        return (
            "name",
            extra.get("canonical_name") or item.get("name"),
            str(extra.get("sku") or "").strip(),
            variant,
        )

    @staticmethod
    def _is_stats_hit(stats_data) -> bool:
        """B-R10-01 / M-03: 判定 /materials/product-stats 是否为有效精确命中（仅允许 success 缺席或严格 True）。"""
        return (
            isinstance(stats_data, dict)
            and "error" not in stats_data
            and ("success" not in stats_data or stats_data.get("success") is True)
        )

    @staticmethod
    def _is_valid_id(val) -> bool:
        """B-R11-01 / B-R12-02: 统一实体 ID 合法性判定（允许 None、非布尔 int 或非空白 str）。"""
        if val is None:
            return True
        if isinstance(val, bool) or not isinstance(val, (int, str)):
            return False
        if isinstance(val, str) and not val.strip():
            return False
        return True

    @classmethod
    def _validate_stats_payload(
        cls,
        stats_data,
        *,
        require_stock_fields: bool = False,
        expected_material_id=None,
        expected_name: str | None = None,
        require_material_id: bool = False,
    ) -> dict | None:
        """m-R9-02 / B-R10-01 / B-R11-01 / M-R11-01 / M-R12-01: 校验 /materials/product-stats 响应合法性，
        拒绝失败包络、空白或不可哈希 ID、缺身份包，以及可选的必需库存字段、safe_stock 与目标身份一致性校验。"""
        if not isinstance(stats_data, dict) or (
            "success" in stats_data and stats_data.get("success") is not True
        ):
            return {
                "success": False,
                "error": (stats_data.get("error") if isinstance(stats_data, dict) else None)
                or "invalid_lookup_response",
                "message": (stats_data.get("message") if isinstance(stats_data, dict) else None)
                or "物料查询返回失败或格式异常，已中止操作",
            }
        mid = stats_data.get("material_id")
        if not cls._is_valid_id(mid):
            return {
                "success": False,
                "error": "invalid_lookup_response",
                "message": "物料查询返回 ID 格式异常，已中止操作",
            }
        for field in ("name", "sku"):
            val = stats_data.get(field)
            if val is not None and not isinstance(val, str):
                return {
                    "success": False,
                    "error": "invalid_lookup_response",
                    "message": "物料查询返回字段格式异常，已中止操作",
                }
        raw_name = stats_data.get("name")
        has_valid_mid = mid is not None
        has_valid_name = isinstance(raw_name, str) and bool(raw_name.strip())
        if not has_valid_mid and not has_valid_name:
            return {
                "success": False,
                "error": "invalid_lookup_response",
                "message": "物料查询响应缺少有效物料标识，已中止操作",
            }
        if expected_material_id is not None:
            if mid is not None:
                if mid != expected_material_id:
                    return {
                        "success": False,
                        "error": "invalid_lookup_response",
                        "message": "物料查询响应与目标物料 ID 不一致，已中止操作",
                    }
            elif require_material_id:
                return {
                    "success": False,
                    "error": "invalid_lookup_response",
                    "message": "物料查询响应缺少目标物料 ID，无法确认身份一致性，已中止操作",
                }
            elif expected_name is not None and raw_name != expected_name:
                return {
                    "success": False,
                    "error": "invalid_lookup_response",
                    "message": "物料查询响应缺少物料 ID 且名称与解析目标不一致，已中止操作",
                }
        if require_stock_fields:
            if not has_valid_name:
                return {
                    "success": False,
                    "error": "invalid_lookup_response",
                    "message": "物料库存响应缺少有效物料名称，已中止查询",
                }
            unit = stats_data.get("unit")
            stock = stats_data.get("current_stock")
            if (
                not isinstance(unit, str)
                or isinstance(stock, bool)
                or not isinstance(stock, (int, float))
                or not math.isfinite(stock)
            ):
                return {
                    "success": False,
                    "error": "invalid_lookup_response",
                    "message": "物料库存响应缺少有效库存或单位字段，已中止查询",
                }
            safe_stock = stats_data.get("safe_stock")
            if safe_stock is not None and (
                isinstance(safe_stock, bool)
                or not isinstance(safe_stock, (int, float))
                or not math.isfinite(safe_stock)
            ):
                return {
                    "success": False,
                    "error": "invalid_lookup_response",
                    "message": "物料库存响应 safe_stock 字段格式异常，已中止查询",
                }
        return None

    @staticmethod
    def _validate_write_ack(resp) -> dict:
        """M-R12-02: 校验写操作 HTTP 响应包络。
        2xx 下缺失/非布尔 success 或非 dict 载荷无法证实是否已执行，一律标记 executed='unknown'。"""
        if not isinstance(resp, dict):
            return {
                "success": False,
                "executed": "unknown",
                "error": "invalid_write_ack",
                "message": "写操作响应格式异常，执行结果未知，请到系统核对后再决定是否重试",
            }
        if resp.get("executed") == "unknown":
            return resp
        sc = resp.get("status_code")
        if isinstance(sc, int) and not isinstance(sc, bool):
            if BaseProvider._is_definitive_rejection_status(sc):
                return resp
            # M-R30-02: 仅 200 / 201 为同步写终态；202 Accepted、204 等非终态 2xx 与 1xx/3xx/408/5xx 均标记 unknown
            if sc not in (200, 201):
                out = dict(resp)
                out["success"] = False
                out["executed"] = "unknown"
                if 200 <= sc < 300 and not out.get("error"):
                    out["error"] = f"nonterminal_status:{sc}"
                out["message"] = (
                    f"服务端或网关返回 {sc}，写操作执行结果未知，请先到系统核对库存后再决定是否重试"
                )
                return out
        if not isinstance(resp.get("success"), bool):
            return {
                "success": False,
                "executed": "unknown",
                "error": "invalid_write_ack",
                "message": "写操作响应缺少有效执行状态，执行结果未知，请到系统核对后再决定是否重试",
            }
        return resp

    @classmethod
    def _candidate_sort_key(cls, item: dict) -> tuple:
        """m-R9-01 / m-R10-01: 确定性全序键（分数降序 + ID 类型判别 + 具体目标身份升序）。"""
        extra = item.get("extra") or {}
        eid = item.get("entity_id")
        eid_type = 0 if (isinstance(eid, int) and not isinstance(eid, bool)) else (
            1 if isinstance(eid, str) else 2
        )
        return (
            -float(item.get("score") or 0.0),
            eid_type,
            str(eid) if eid is not None else "",
            str(extra.get("canonical_name") or item.get("name") or ""),
            str(extra.get("variant") or "").strip(),
            str(extra.get("sku") or "").strip(),
            str(item.get("name") or ""),
        )

    @classmethod
    def _is_valid_candidate_item(cls, item) -> bool:
        if not isinstance(item, dict):
            return False
        if not cls._is_valid_id(item.get("entity_id")):
            return False
        name = item.get("name")
        extra = item.get("extra")
        if extra is not None and not isinstance(extra, dict):
            return False
        extra_dict = extra or {}
        for opt_k in ("variant", "sku", "canonical_name"):
            v = extra_dict.get(opt_k)
            if v is not None and not isinstance(v, str):
                return False
        # m-R10-02: 校验 extra.variants 元素必须全为 str，防澄清格式化 join 抛 TypeError
        variants = extra_dict.get("variants")
        if variants is not None:
            if not isinstance(variants, list) or not all(isinstance(v, str) for v in variants):
                return False
        canon = extra_dict.get("canonical_name")
        if not (isinstance(name, str) and name) and not (isinstance(canon, str) and canon):
            return False
        score = item.get("score")
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
            return False
        return True

    def _fuzzy_match_materials(self, q: str) -> tuple[dict | None, dict | None]:
        """调用 /fuzzy-match 并严格 fail-closed（M-R5-02 / M-R6-01 / M-R7-03）：
        校验顶层失败标记、候选元素结构、有限数值 score 及 best_match 与 candidates[0] 的完整一致性（含 variant/sku）。"""
        res = self.http_get("/fuzzy-match", params={"q": q, "entity_type": "material"})
        if (
            not isinstance(res, dict)
            or "error" in res
            or res.get("success") is False
            or not isinstance(res.get("candidates"), list)
        ):
            err = (res.get("error") if isinstance(res, dict) else None) or "ambiguity_check_failed"
            msg = (res.get("message") if isinstance(res, dict) else None) or "物料歧义校验失败，已中止操作"
            return None, {"success": False, "error": err, "message": msg}
        cands = res["candidates"]
        if not all(self._is_valid_candidate_item(c) for c in cands):
            return None, {
                "success": False,
                "error": "invalid_ambiguity_response",
                "message": "物料歧义校验返回格式异常，已中止操作",
            }
        confident = res.get("confident")
        if confident is not None and not isinstance(confident, bool):
            return None, {
                "success": False,
                "error": "invalid_ambiguity_response",
                "message": "物料歧义校验返回格式异常，已中止操作",
            }
        best = res.get("best_match")
        if confident:
            if not self._is_valid_candidate_item(best):
                return None, {
                    "success": False,
                    "error": "invalid_ambiguity_response",
                    "message": "物料歧义校验返回格式异常，已中止操作",
                }
        if best is not None:
            if not self._is_valid_candidate_item(best):
                return None, {
                    "success": False,
                    "error": "invalid_ambiguity_response",
                    "message": "物料歧义校验返回格式异常，已中止操作",
                }
            if not cands:
                # 兼容既有单元测试 stub（confident=True + best_match + candidates=[]），
                # 但 confident=False 且 candidates=[] 却携带 best_match 属自相矛盾（会导致漏判强命中），必须拒绝。
                if not confident:
                    return None, {
                        "success": False,
                        "error": "invalid_ambiguity_response",
                        "message": "物料歧义校验返回格式异常，已中止操作",
                    }
            # M-R6-01 / M-R7-03: candidates 非空时 best_match 必须与 candidates[0] 在完整目标身份（含 variant/sku）与分数上完全一致
            elif (
                self._candidate_identity(best) != self._candidate_identity(cands[0])
                or float(best["score"]) != float(cands[0]["score"])
            ):
                return None, {
                    "success": False,
                    "error": "invalid_ambiguity_response",
                    "message": "物料歧义校验返回自相矛盾，已中止操作",
                }
            # m-R9-03: confident=True 时 candidates 中不得存在多个同最高分（或 >=100）的不同具体目标
            if confident and len(cands) >= 2:
                best_score = float(best["score"])
                top_keys = {
                    self._candidate_key(c)
                    for c in cands
                    if float(c["score"]) >= best_score or float(c["score"]) >= 100.0
                }
                if len(top_keys) > 1:
                    return None, {
                        "success": False,
                        "error": "invalid_ambiguity_response",
                        "message": "物料歧义校验返回自相矛盾，已中止操作",
                    }
        return res, None

    @staticmethod
    def _collect_strong_candidates(fm_result: dict) -> list[dict]:
        """提取 /fuzzy-match 返回的强命中候选（score >= 100 或 confident best_match）。"""
        out = []
        if not isinstance(fm_result, dict):
            return out
        for c in fm_result.get("candidates") or []:
            if float(c.get("score") or 0) >= 100.0:
                out.append(c)
        if fm_result.get("confident") and fm_result.get("best_match"):
            out.append(fm_result["best_match"])
        return out

    @classmethod
    def _merge_distinct_candidates(cls, cands: list[dict]) -> list[dict]:
        seen = set()
        merged = []
        for c in cands:
            key = cls._candidate_key(c)
            if key not in seen:
                seen.add(key)
                merged.append(c)
        return merged

    @classmethod
    def _pick_better_fuzzy_result(cls, cur: dict | None, nxt: dict | None) -> dict | None:
        """M-R8-01 / M-R9-01 / m-R9-01: 顺序无关地合并多个解释的模糊匹配结果。

        - 若一方 confident 另一方非 confident，保留 confident 方；
        - 若双方均 confident 且指向同一具体目标（entity_id + variant 一致），保留 confident=True（M-R9-01）；
        - 其余情形（双方均非 confident 或双方 confident 但指向不同目标），按确定性身份次序合并去重（m-R9-01）。
        """
        if cur is None:
            return nxt
        if nxt is None:
            return cur
        cur_conf = bool(cur.get("confident") and cur.get("best_match"))
        nxt_conf = bool(nxt.get("confident") and nxt.get("best_match"))
        if cur_conf and not nxt_conf:
            return cur
        if nxt_conf and not cur_conf:
            return nxt
        if cur_conf and nxt_conf:
            if cls._candidate_key(cur["best_match"]) == cls._candidate_key(nxt["best_match"]):
                return cur if cls._candidate_sort_key(cur["best_match"]) <= cls._candidate_sort_key(nxt["best_match"]) else nxt
        combined = list(cur.get("candidates") or []) + list(nxt.get("candidates") or [])
        if cur_conf and cur.get("best_match"):
            combined.append(cur["best_match"])
        if nxt_conf and nxt.get("best_match"):
            combined.append(nxt["best_match"])
        combined.sort(key=cls._candidate_sort_key)
        merged = cls._merge_distinct_candidates(combined)[:5]
        return {
            "confident": False,
            "best_match": merged[0] if merged else None,
            "candidates": merged,
        }

    def _resolve_synonym_for_write(self, product_name: str, fuzzy: bool) -> tuple[str, dict | None]:
        """B-R4-02 / B-R6-02 / M-R6-02：联合评估原文与全部同音变体（字面 + ITN 后）。

        - 任何非 404 后端故障（5xx/超时/鉴权失败）或 /fuzzy-match 校验失败均直接中止；
        - 原文与同音变体的强命中候选跨多个不同 material_id 时直接返回 ambiguous_name；
        - 当原文无强命中且唯一强命中来自某同音变体（无论精确或模糊）时，在 fuzzy=True 下
          将该唯一验证过的同音变体透传给后端执行（保持读写一致性）。
        """
        if not isinstance(product_name, str) or not product_name:
            return product_name, None
        syn_variants = self._synonym_variants(product_name)
        if not syn_variants:
            return product_name, None

        lit = self.http_get("/materials/product-stats", params={"name": product_name})
        lit_ok = self._is_stats_hit(lit)
        if lit_ok:
            stats_err = self._validate_stats_payload(lit)
            if stats_err is not None:
                return product_name, stats_err
        elif not self._is_confirmed_not_found(lit):
            return product_name, {
                "success": False,
                "error": (lit.get("error") if isinstance(lit, dict) else None) or "lookup_failed",
                "message": (lit.get("message") if isinstance(lit, dict) else None)
                or "查询字面物料状态失败，已中止写操作",
            }

        orig_collected: list[dict] = []
        if lit_ok:
            orig_collected.append({
                "name": lit.get("name", product_name),
                "score": 100.0,
                "entity_type": "material",
                "entity_id": lit.get("material_id"),
                "extra": {"sku": lit.get("sku", ""), "canonical_name": lit.get("name", product_name)},
            })

        if fuzzy:
            orig_fm, orig_fm_err = self._fuzzy_match_materials(product_name)
            if orig_fm_err is not None:
                return product_name, orig_fm_err
            orig_collected.extend(self._collect_strong_candidates(orig_fm))

        syn_exact_hit: str | None = None
        syn_fuzzy_hit: str | None = None
        syn_collected: list[dict] = []
        for syn_name in syn_variants:
            syn = self.http_get("/materials/product-stats", params={"name": syn_name})
            syn_ok = self._is_stats_hit(syn)
            if syn_ok:
                stats_err = self._validate_stats_payload(syn)
                if stats_err is not None:
                    return product_name, stats_err
            elif not self._is_confirmed_not_found(syn):
                return product_name, {
                    "success": False,
                    "error": (syn.get("error") if isinstance(syn, dict) else None) or "lookup_failed",
                    "message": (syn.get("message") if isinstance(syn, dict) else None)
                    or "同音词冲突检查失败，已中止写操作",
                }
            if syn_ok:
                if syn_exact_hit is None:
                    syn_exact_hit = syn_name
                syn_collected.append({
                    "name": syn.get("name", syn_name),
                    "score": 100.0,
                    "entity_type": "material",
                    "entity_id": syn.get("material_id"),
                    "extra": {"sku": syn.get("sku", ""), "canonical_name": syn.get("name", syn_name)},
                })
            if fuzzy:
                syn_fm, syn_fm_err = self._fuzzy_match_materials(syn_name)
                if syn_fm_err is not None:
                    return product_name, syn_fm_err
                strong_syn = self._collect_strong_candidates(syn_fm)
                if strong_syn and syn_fuzzy_hit is None:
                    syn_fuzzy_hit = syn_name
                syn_collected.extend(strong_syn)

        merged = self._merge_distinct_candidates(orig_collected + syn_collected)
        if len(merged) > 1:
            return product_name, {
                "success": False,
                "error": "ambiguous_name",
                "candidates": merged[:6],
                "message": (
                    f"'{product_name}' 与同音词同时命中多个不同产品，"
                    "请明确具体名称或 SKU"
                ),
            }
        if lit_ok:
            return product_name, None
        if fuzzy:
            if syn_exact_hit is not None:
                return syn_exact_hit, None
            if not orig_collected and len(merged) == 1 and syn_fuzzy_hit is not None:
                return syn_fuzzy_hit, None
        return product_name, None

    def stock_in(self, product_name, quantity, reason_category, reason_note,
                 operator, fuzzy, location=None, contact_id=None, variant=None,
                 allow_new_variant=False, actual_operator=None, material_id=None):
        if material_id is not None:
            if isinstance(material_id, bool) or not isinstance(material_id, int) or material_id <= 0:
                return {
                    "success": False,
                    "error": "invalid_material_id",
                    "message": "物料 ID 无效，已中止入库",
                }
            eff_name = product_name
        else:
            eff_name, conflict_resp = self._resolve_synonym_for_write(product_name, fuzzy)
            if conflict_resp is not None:
                return conflict_resp
        payload = {
            "product_name": eff_name,
            "quantity": quantity,
            "reason_category": _normalize_reason_category(reason_category, "stock_in"),
            "reason_note": reason_note or None,
            "operator": operator,
            "fuzzy": fuzzy,
        }
        if material_id is not None:
            payload["material_id"] = material_id
        if location is not None:
            payload["location"] = location
        if contact_id is not None:
            payload["contact_id"] = contact_id
        if variant is not None:
            payload["variant"] = variant
        if allow_new_variant:
            payload["allow_new_variant"] = True
        if actual_operator:
            payload["actual_operator"] = actual_operator

        resp = self._validate_write_ack(self.http_post("/materials/stock-in", payload))
        if isinstance(resp, dict) and resp.get("success"):
            self._invalidate_vocab_cache()
        return resp

    def stock_out(self, product_name, quantity, reason_category, reason_note,
                  operator, fuzzy, variant=None, location=None,
                  batch_no=None, location_fuzzy=False,
                  allow_partial_fallback=False, actual_operator=None,
                  material_id=None):
        if material_id is not None:
            if isinstance(material_id, bool) or not isinstance(material_id, int) or material_id <= 0:
                return {
                    "success": False,
                    "error": "invalid_material_id",
                    "message": "物料 ID 无效，已中止出库",
                }
            eff_name = product_name
        else:
            eff_name, conflict_resp = self._resolve_synonym_for_write(product_name, fuzzy)
            if conflict_resp is not None:
                return conflict_resp
        payload = {
            "product_name": eff_name,
            "quantity": quantity,
            "reason_category": _normalize_reason_category(reason_category, "stock_out"),
            "reason_note": reason_note or None,
            "operator": operator,
            "fuzzy": fuzzy,
        }
        if material_id is not None:
            payload["material_id"] = material_id
        if variant is not None:
            payload["variant"] = variant
        if location is not None:
            payload["location"] = location
        if batch_no is not None:
            # 写操作严禁破坏性改写 batch_no（防止 "A 1" 被误改成 "A-1" 扣错批次）
            payload["batch_no"] = batch_no.strip() if isinstance(batch_no, str) else batch_no
        if location_fuzzy:
            payload["location_fuzzy"] = True
        if allow_partial_fallback:
            payload["allow_partial_fallback"] = True
        if actual_operator:
            payload["actual_operator"] = actual_operator
        resp = self._validate_write_ack(self.http_post("/materials/stock-out", payload))
        if isinstance(resp, dict) and resp.get("success"):
            self._invalidate_vocab_cache()
        return resp

    def search(self, query, entity_type, category, status, contact_type, fuzzy,
               include_batches=False, max_results=0):
        limit = max_results if max_results > 0 else self.max_results
        params = {"entity_type": entity_type, "page": 1, "page_size": limit, "fuzzy": fuzzy}
        if query:
            params["q"] = query
        if category:
            params["category"] = category
        if status:
            params["status"] = status
        if contact_type:
            params["contact_type"] = contact_type
        if include_batches:
            params["include_batches"] = True

        data = self.http_get("/search", params=params)

        if isinstance(data, dict) and "error" in data:
            return {"success": False, "error": data["error"], "message": f"搜索失败: {data['error']}"}

        items = data.get("items", [])

        # Size guard: items is already sorted by relevance score desc from backend,
        # so dropping from the tail keeps the most relevant matches. A fuzzy query
        # like "D015343" can match 26 materials and with include_batches=True the
        # serialized response easily exceeds 16 KB — the cloud gateway then rejects
        # with WS close 1009. Trim by relevance until under _MCP_RESPONSE_BUDGET_BYTES.
        truncated_by_size = False
        while items and len(json.dumps(items, ensure_ascii=False).encode("utf-8")) > _MCP_RESPONSE_BUDGET_BYTES:
            items.pop()  # tail = lowest score
            truncated_by_size = True

        type_label = {"material": "物料", "contact": "联系方", "operator": "操作员"}.get(
            entity_type, entity_type
        )
        total = data.get("total", 0)
        msg = f"搜索{type_label}成功，找到 {total} 条匹配记录"
        if total > len(items):
            if truncated_by_size:
                msg += (
                    f"（结果较大，已截断到前 {len(items)} 条以避免传输上限；"
                    "如需更多细节请用更具体的 query 或改用 query_stock/query_batch）"
                )
            else:
                msg += f"（已返回前 {len(items)} 条，可通过 max_results 参数调整上限）"
        result = {
            "success": True,
            "count": len(items),
            "total": total,
            "items": items,
            "message": msg,
        }
        if truncated_by_size:
            result["truncated"] = True
        return result

    def get_today_statistics(self):
        try:
            tz, _ = _resolve_mcp_timezone()
            data = self.http_get("/dashboard/stats")

            if isinstance(data, dict) and "error" in data:
                return {
                    "success": False,
                    "error": data["error"],
                    "message": f"查询统计数据失败: {data['error']}",
                }

            today = (
                data.get("business_date")
                or datetime.now(timezone.utc).astimezone(tz).strftime("%Y-%m-%d")
            )

            return {
                "success": True,
                "date": today,
                "statistics": {
                    "today_in": data.get("today_in", 0),
                    "today_out": data.get("today_out", 0),
                    "total_stock": data.get("total_stock", 0),
                    "low_stock_count": data.get("low_stock_count", 0),
                    "net_change": data.get("today_in", 0) - data.get("today_out", 0),
                },
                "message": (
                    f"查询成功：{today} 入库 {data.get('today_in', 0)} 件，"
                    f"出库 {data.get('today_out', 0)} 件，"
                    f"当前库存总量 {data.get('total_stock', 0)} 件"
                ),
            }

        except Exception as e:
            logger.error(f"查询统计数据失败: {e}")
            return {
                "success": False,
                "error": str(e),
                "message": f"查询统计数据失败: {e}",
            }

    @staticmethod
    def _is_valid_batch_hit(resp) -> bool:
        """M-R20-01: 校验 /batches/by-no 成功响应包含有效 batch 对象与非空 batch_no。"""
        if not isinstance(resp, dict) or resp.get("success") is not True:
            return False
        batch = resp.get("batch")
        if not isinstance(batch, dict):
            return False
        bno = batch.get("batch_no")
        return isinstance(bno, str) and bool(bno.strip())

    @classmethod
    def _validate_batch_response(cls, resp) -> dict | None:
        """M-R20-01 / M-R21-01 / M-R22-01 / M-R23-01: 校验 /batches/by-no 响应包络，
        先拒收存在但非布尔的 success（即使携带 error 键，如 {'success':'false','error':'...'}），
        再对非确认失败包络严格要求有效 batch 对象与非空 batch_no。"""
        if not isinstance(resp, dict):
            return {
                "success": False,
                "error": "invalid_batch_response",
                "message": "批次查询响应格式异常，缺少有效批次信息",
            }
        # M-R23-01: 只要存在 success 键，其值必须为严格布尔型（防 {"success":"false","error":"..."} 绕过）
        if "success" in resp and not isinstance(resp.get("success"), bool):
            return {
                "success": False,
                "error": "invalid_batch_response",
                "message": "批次查询响应 success 字段格式异常",
            }
        # M-R24-01 / M-R25-01: 凡声明 success=True 的响应必须满足合法 batch 载荷且不得夹带非空 error
        # （FastAPI BatchDetailResponse 成功响应默认序列化 "error": None，须放行 None）。
        if resp.get("success") is True:
            if resp.get("error") is not None or not cls._is_valid_batch_hit(resp):
                return {
                    "success": False,
                    "error": "invalid_batch_response",
                    "message": "批次查询响应格式异常，缺少有效批次信息",
                }
            return None
        if cls._is_confirmed_not_found(resp):
            return None
        if resp.get("success") is False or "error" in resp:
            return None
        return {
            "success": False,
            "error": "invalid_batch_response",
            "message": "批次查询响应格式异常，缺少有效批次信息",
        }

    def query_batch(self, batch_no, _routing_fallback=False):
        raw_bn = batch_no.strip() if isinstance(batch_no, str) else batch_no
        # 首次查询严格使用字面批次号，避免 "A 1" 绕过自身直接命中 "A-1"
        resp = self.http_get(
            "/batches/by-no",
            params={"batch_no": raw_bn, "include_exhausted": True},
        )
        # M-R20-01 / M-R21-01 / M-R22-01: 在 _routing_fallback 提前返回前即校验主路径批次包络
        bad_err = self._validate_batch_response(resp)
        if bad_err is not None:
            return bad_err
        if self._is_valid_batch_hit(resp):
            return resp
        if _routing_fallback:
            return resp
        # M-R26-01: 主批次查询若非确认领域级不存在（如 504 / 超时 / 非 JSON / 路由缺失 404），
        # 立即返回原始故障，绝不继续回退备选批次或商品库存查询以掩盖网关故障。
        if not self._is_confirmed_not_found(resp):
            return resp
        # 仅在字面未命中（明确不存在）时做只读归一化回退，且仅当唯一命中时才返回
        alt_candidates = []
        for cand in (
            _normalize_batch_no(raw_bn) if isinstance(raw_bn, str) else None,
            _normalize_batch_no(normalize_query(raw_bn)) if isinstance(raw_bn, str) else None,
        ):
            if cand and cand != raw_bn and cand not in alt_candidates:
                alt_candidates.append(cand)
        hits = []
        for alt_bn in alt_candidates:
            alt_resp = self.http_get(
                "/batches/by-no",
                params={"batch_no": alt_bn, "include_exhausted": True},
            )
            alt_bad = self._validate_batch_response(alt_resp)
            if alt_bad is not None:
                return alt_bad
            if self._is_valid_batch_hit(alt_resp):
                hits.append(alt_resp)
            elif not self._is_confirmed_not_found(alt_resp):
                # M-R19-03: 任一备选批次查询返回非确认不存在故障（如 504/超时）时，
                # 绝不得将其静默丢弃并误判剩余命中唯一
                return {
                    "success": False,
                    "error": (alt_resp.get("error") if isinstance(alt_resp, dict) else None)
                    or "batch_lookup_failed",
                    "message": (alt_resp.get("message") if isinstance(alt_resp, dict) else None)
                    or "备选批次查询失败，无法确认唯一批次，请稍后重试",
                }
        # R4 M-04: 按精确原始 batch_no 去重与构建候选（严禁 .strip()，防止折叠 " B-123" 与 "B-123" 或改写权威标识符）
        dedup_hits = []
        seen_batch_nos: set[str] = set()
        for h in hits:
            raw_b_no = (h.get("batch") or {}).get("batch_no")
            if isinstance(raw_b_no, str) and raw_b_no and raw_b_no.strip():
                if raw_b_no not in seen_batch_nos:
                    seen_batch_nos.add(raw_b_no)
                    dedup_hits.append(h)
        if len(dedup_hits) == 1:
            return dedup_hits[0]
        if len(dedup_hits) > 1:
            batch_cands = []
            for h in dedup_hits[:5]:
                b = h.get("batch") or {}
                raw_b_no = b.get("batch_no")
                bno = raw_b_no if isinstance(raw_b_no, str) else ""
                mat_name = str(b.get("material_name") or "").strip()
                batch_cands.append({
                    "name": bno,
                    "score": 100.0,
                    "entity_type": "batch",
                    "entity_id": None,
                    "extra": {
                        "batch_no": bno,
                        "canonical_name": bno,
                        "material_name": mat_name,
                        "sku": str(b.get("material_sku") or ""),
                        "variant": str(b.get("variant") or ""),
                        "location": str(b.get("location") or ""),
                        "stock": b.get("quantity"),
                    },
                })
            listed = "、".join(c["name"].strip() or c["name"] for c in batch_cands)
            return {
                "success": False,
                "error": "ambiguous_batch",
                "candidates": batch_cands,
                "message": f"批次号 '{raw_bn}' 匹配到多个候选批次：{listed}，请明确完整批次号",
            }
        text = str(batch_no or "").strip()
        looks_like_product = bool(re.search(r"[\u4e00-\u9fff]", text)) or not _BATCH_NO_RE.fullmatch(
            _normalize_batch_no(text)
        )
        if looks_like_product:
            stock_resp = self.query_stock(text, _routing_fallback=True)
            if isinstance(stock_resp, dict) and stock_resp.get("success"):
                return stock_resp
        return resp

    def move_batch_location(self, batch_no, new_location, quantity=None,
                            from_location=None, product_name=None,
                            operator="MCP系统"):
        # 写操作严格保留字面批次号与目标库位，严禁把 "A 1" 静默改写成 "A-1"
        payload = {
            "batch_no": batch_no.strip() if isinstance(batch_no, str) else batch_no,
            "new_location": new_location.strip() if isinstance(new_location, str) else new_location,
            "operator": operator,
        }
        if quantity is not None:
            payload["quantity"] = quantity
        if from_location is not None:
            payload["from_location"] = from_location
        if product_name is not None:
            payload["product_name"] = product_name
        return self._validate_write_ack(self.http_post("/materials/batches/move-location", payload))

    def _invalidate_vocab_cache(self) -> None:
        lock = getattr(self, "_vocab_lock", None)
        if lock is None:
            return
        with lock:
            self._vocab_cache_gen = getattr(self, "_vocab_cache_gen", 0) + 1
            self._vocab_cache.clear()

    def _vocab_fetch_lock_for(self, key: tuple) -> threading.Lock:
        with self._vocab_lock:
            lk = self._vocab_fetch_locks.get(key)
            if lk is None:
                lk = self._vocab_fetch_locks[key] = threading.Lock()
            return lk

    def resolve_vocabulary_scope(self) -> dict:
        """每次调用均向服务端 ``/auth/me`` 实时重校验权威作用域，严格 fail-closed（M-R5-03）。

        - 绝不永久缓存授权作用域：凭据改绑仓库或吊销后立即感知，并在绑定变化或
          鉴权失败时主动清空词表缓存；
        - 静态配置 ``tenant_id`` / ``warehouse_id`` 不可跳过 ``/auth/me`` 或覆盖绑定，
          冲突即拒绝（``vocabulary_scope_mismatch``）。
        """
        def _fail(err: str, msg: str) -> dict:
            with self._scope_lock:
                self._scope_tenant_id = None
                self._scope_warehouse_id = None
                self._scope_resolved = False
            self._invalidate_vocab_cache()
            return {"success": False, "error": err, "message": msg}

        cfg_tid = self.config.get("tenant_id")
        cfg_wh = self.config.get("warehouse_id")

        me = self.http_get("/auth/me")
        if not isinstance(me, dict) or "error" in me or me.get("success") is False:
            return _fail(
                (me.get("error") if isinstance(me, dict) else None) or "vocabulary_scope_unavailable",
                "获取当前租户作用域失败，拒绝导出领域词表",
            )
        tid = me.get("tenant_id")
        if tid is None:
            return _fail("vocabulary_scope_required", "全局管理员未绑定租户，拒绝导出跨租户领域词表")
        if cfg_tid is not None and str(cfg_tid) != str(tid):
            return _fail("vocabulary_scope_mismatch", "配置的租户与当前凭据绑定不一致，拒绝导出领域词表")

        auth_wh = me.get("warehouse_id")
        if auth_wh is not None:
            if cfg_wh is not None and str(cfg_wh) != str(auth_wh):
                return _fail("vocabulary_scope_mismatch", "配置的仓库与当前凭据绑定不一致，拒绝导出领域词表")
            wh_id = auth_wh
        else:
            wh_resp = self.http_get("/auth/warehouses")
            if (
                not isinstance(wh_resp, dict)
                or "error" in wh_resp
                or wh_resp.get("success") is False
                or not isinstance(wh_resp.get("warehouses"), list)
            ):
                return _fail(
                    (wh_resp.get("error") if isinstance(wh_resp, dict) else None) or "vocabulary_scope_unavailable",
                    "获取当前仓库作用域失败，拒绝导出领域词表",
                )
            whs = [
                w for w in wh_resp["warehouses"]
                if isinstance(w, dict) and (w.get("tenant_id") is None or str(w.get("tenant_id")) == str(tid))
            ]
            wh_id = None
            if cfg_wh is not None:
                matched_cfg = next((w for w in whs if str(w.get("id")) == str(cfg_wh)), None)
                if matched_cfg is None:
                    return _fail("vocabulary_scope_mismatch", "配置的仓库不在当前凭据授权列表中，拒绝导出领域词表")
                wh_id = matched_cfg.get("id")
            else:
                default_whs = [w for w in whs if w.get("is_default")]
                if len(default_whs) == 1:
                    wh_id = default_whs[0].get("id")
                elif len(whs) == 1:
                    wh_id = whs[0].get("id")
            if wh_id is None:
                return _fail("vocabulary_scope_required", "当前凭据未绑定唯一默认仓库，拒绝导出领域词表")

        changed = False
        with self._scope_lock:
            if self._scope_resolved and (
                self._scope_tenant_id != tid or self._scope_warehouse_id != wh_id
            ):
                changed = True
            self._scope_tenant_id = tid
            self._scope_warehouse_id = wh_id
            self._scope_resolved = True
        if changed:
            self._invalidate_vocab_cache()

        return {
            "success": True,
            "tenant_id": tid,
            "warehouse_id": wh_id,
            "scope_id": self._format_scope_id(tid, wh_id),
            "is_local_warehouse": True,
        }

    def get_domain_vocabulary(
        self,
        limit: int = BaseProvider.DEFAULT_VOCABULARY_LIMIT,
        *,
        warehouse_id: int | None = None,
        _resolved_scope: dict | None = None,
    ) -> dict:
        """从当前租户/仓库作用域提取去重物料词表（只读，每次重校验权威作用域 + single-flight + 版本防脏写）。"""
        eff_limit = self._normalize_vocab_limit(limit)
        scope = _resolved_scope if isinstance(_resolved_scope, dict) else self.resolve_vocabulary_scope()
        if not scope.get("success"):
            return {
                "success": False,
                "error": scope.get("error", "vocabulary_scope_required"),
                "message": str(scope.get("message") or "未绑定有效作用域，拒绝导出领域词表")[:200],
            }
        tid = scope["tenant_id"]
        wh_id = scope["warehouse_id"]
        if warehouse_id is not None and str(warehouse_id) != str(wh_id):
            return {
                "success": False,
                "error": "vocabulary_scope_mismatch",
                "message": "请求的仓库作用域与当前会话授权不一致，拒绝导出领域词表",
            }
        scope_id = scope["scope_id"]
        fetch_limit = min(_VOCAB_FETCH_CAP, max(eff_limit * 4, _VOCAB_FETCH_MIN))
        cache_key = (tid, wh_id)

        def _read_cache():
            now = time.monotonic()
            with self._vocab_lock:
                entry = self._vocab_cache.get(cache_key)
                if entry is not None and (now - entry[0]) < _VOCAB_CACHE_TTL_SEC:
                    cached_cap, cached_rows = entry[1], entry[2]
                    if cached_cap >= fetch_limit or len(cached_rows) < cached_cap:
                        return cached_cap, cached_rows
            return None, None

        effective_fetch_cap, cached_items = _read_cache()
        if cached_items is None:
            with self._vocab_fetch_lock_for(cache_key):
                effective_fetch_cap, cached_items = _read_cache()
                if cached_items is None:
                    with self._vocab_lock:
                        fetch_gen = self._vocab_cache_gen
                    data = self.http_get(
                        "/materials/all",
                        params={"warehouse_id": wh_id, "limit": fetch_limit},
                    )
                    if isinstance(data, dict):
                        return {
                            "success": False,
                            "error": str(data.get("error", "vocabulary_fetch_failed"))[:120],
                            "message": str(
                                data.get("message") or f"获取领域词表失败: {data.get('error', '')}"
                            )[:200],
                        }
                    if not isinstance(data, list):
                        return {
                            "success": False,
                            "error": "invalid_vocabulary_response",
                            "message": "获取领域词表失败：后端返回格式异常",
                        }
                    cached_items = data
                    effective_fetch_cap = fetch_limit
                    result = self._build_vocabulary_result(
                        cached_items,
                        eff_limit,
                        scope_id=scope_id,
                        expected_tenant_id=tid,
                        expected_warehouse_id=wh_id,
                        strict_scope_fields=False,
                    )
                    # m-R15-01: 仅在词表校验通过后才写入缓存，避免瞬态畸形响应污染 30s 缓存
                    if result.get("success") is True:
                        with self._vocab_lock:
                            if self._vocab_cache_gen == fetch_gen:
                                self._vocab_cache[cache_key] = (
                                    time.monotonic(),
                                    fetch_limit,
                                    cached_items,
                                )
                        if effective_fetch_cap is not None and len(cached_items) >= effective_fetch_cap:
                            result["truncated"] = True
                    return result

        result = self._build_vocabulary_result(
            cached_items,
            eff_limit,
            scope_id=scope_id,
            expected_tenant_id=tid,
            expected_warehouse_id=wh_id,
            strict_scope_fields=False,
        )
        # m-R3-02: 若上游分页触及拉取上限（len >= cap），保守标记 truncated=True，
        # 避免“前 cap 条同名物料、第 cap+1 条以后还有新词条”时误报 truncated=False。
        if result.get("success") is True and effective_fetch_cap is not None and len(cached_items) >= effective_fetch_cap:
            result["truncated"] = True
        return result
