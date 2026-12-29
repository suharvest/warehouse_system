#!/usr/bin/env python3
"""
仓库管理系统 MCP 服务器

支持可插拔 WMS 后端，通过 config.yml 的 provider 字段切换。
默认使用自有后端（DefaultProvider），也可对接第三方 WMS。

提供通用的库存管理功能：
- 名称模糊解析（resolve_name）
- 库存查询（query_stock，内建模糊匹配）
- 入库/出库操作（stock_in / stock_out，内建模糊匹配）
- 统一搜索（search，支持物料/联系方/操作员）
- 当天统计（get_today_statistics）

注意：本服务通过 Provider 调用后端 API 实现所有操作，不直接操作数据库。
"""

from fastmcp import FastMCP
from pydantic import StrictInt
import asyncio
import sys
import os
import logging
import yaml
import functools
import inspect
import json
import re
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime

# 调试模式：MCP_DEBUG=1 时打印每个 tool 的入参和返回值到 stderr（由 mcp_pipe.py 转发到终端）
_MCP_DEBUG = os.environ.get('MCP_DEBUG') == '1'

if _MCP_DEBUG:
    logging.basicConfig(
        level=logging.DEBUG,
        format='%(asctime)s [MCP] %(levelname)s %(message)s',
        stream=sys.stderr,
    )
logger = logging.getLogger('WarehouseMCP')

# MCP Tool 调用日志装饰器（仅 MCP_DEBUG=1 时生效）
def log_mcp_call(func):
    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        def invoke():
            if not _debug_enabled():
                return func(*args, **kwargs)
            logger.info(f"→ {func.__name__}({json.dumps(kwargs, ensure_ascii=False, default=str)})")
            try:
                result = func(*args, **kwargs)
                result_str = json.dumps(result, ensure_ascii=False, default=str)
                logger.info(f"← {func.__name__} => {result_str[:3000]}")
                return result
            except Exception as e:
                logger.error(f"✗ {func.__name__} => {e}", exc_info=True)
                raise

        # FastMCP 2.13 calls synchronous tools directly on its event loop.
        # Providers call this same Uvicorn service over HTTP, so direct execution
        # deadlocks the event loop until requests times out. asyncio.to_thread
        # also copies ContextVars, preserving per-session tenant credentials.
        return await asyncio.to_thread(invoke)
    return wrapper

# 修复 Windows 控制台 UTF-8 编码
if sys.platform == 'win32':
    sys.stderr.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')


# 加载配置文件
def load_config():
    """从 config.yml 加载配置，支持环境变量覆盖"""
    config_path = os.path.join(os.path.dirname(__file__), 'config.yml')
    port = os.environ.get('PORT', '2124')
    config = {
        'api_base_url': f'http://localhost:{port}/api',
        'api_key': '',
        'max_results': 10,  # MCP 搜索结果上限（云端帧 ~13 KB，30 条容易撞 1009）
    }

    # 尝试读取配置文件
    if os.path.exists(config_path):
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                file_config = yaml.safe_load(f) or {}
                config.update(file_config)
        except Exception as e:
            logger.warning(f"读取配置文件失败: {e}，使用默认配置")

    # 环境变量优先级更高
    if os.environ.get("WAREHOUSE_API_URL"):
        config['api_base_url'] = os.environ.get("WAREHOUSE_API_URL")
    if os.environ.get("WAREHOUSE_API_KEY"):
        config['api_key'] = os.environ.get("WAREHOUSE_API_KEY")
    if os.environ.get("WAREHOUSE_PROVIDER"):
        config['provider'] = os.environ.get("WAREHOUSE_PROVIDER")
    # 外部 ERP 模式下本连接绑定的对方租户/仓库。子进程模式（mcp_pipe）靠这两个
    # env 传递；共享运行时模式走 create_runtime_state 的入参，两条路径等价。
    if os.environ.get("WAREHOUSE_EXTERNAL_TENANT_ID"):
        config['external_tenant_id'] = os.environ["WAREHOUSE_EXTERNAL_TENANT_ID"]
    if os.environ.get("WAREHOUSE_EXTERNAL_WAREHOUSE_ID"):
        config['external_warehouse_id'] = os.environ["WAREHOUSE_EXTERNAL_WAREHOUSE_ID"]

    # 兼容旧版顶层 api_key 字段：归一化为 auth.api_key 结构，
    # 让 _face_guard / BaseProvider.get_auth_headers 等统一逻辑都能拿到。
    if config.get('api_key') and not config.get('auth'):
        config['auth'] = {
            'type': 'api_key',
            'key': config['api_key'],
            'header': 'X-API-Key',
        }

    return config


_config = load_config()

# 确保能找到 providers 包（直接运行 warehouse_mcp.py 时需要）
sys.path.insert(0, os.path.dirname(__file__))
from disambiguation import attach_disambiguation_metadata  # noqa: E402
from providers import load_provider  # noqa: E402
from providers.base import BaseProvider  # noqa: E402
from providers.normalize import configure_synonyms, normalize_query_literal  # noqa: E402

# ASR 同音/误听词表走配置（config.yml 的 asr_synonyms），缺省空表 ——
# 同音错法跟声学模型和口音绑定，不同现场不一样，不该硬编码在代码里。
configure_synonyms(_config.get('asr_synonyms'))


def _load_provider_from_db_or_default(default_config: dict):
    """通过后端 API 读取系统模式 / 激活 Provider，按租户隔离加载。

    旧版直接打开 sqlite 用 `SELECT * FROM erp_providers WHERE is_active = 1 LIMIT 1`，
    在多租户部署里会拿到其他租户的 Provider。改为调用
    GET /api/erp/providers/active-for-mcp，由后端按 X-API-Key 推导出的 tenant_id
    做 build_scope_filter 隔离，从根上消除跨租户泄露点。

    任何异常（网络错误、4xx/5xx、文件缺失等）均回退到默认 Provider。
    """
    import requests as _requests

    api_base = (default_config.get('api_base_url') or '').rstrip('/')
    if not api_base:
        logger.warning("未配置 api_base_url，使用默认 Provider")
        return load_provider(default_config)

    headers = {}
    auth = default_config.get('auth') or {}
    if auth.get('type') == 'api_key':
        key = auth.get('key', '')
        if key:
            headers[auth.get('header', 'X-API-Key')] = key
    elif auth.get('type') == 'bearer':
        headers['Authorization'] = f"Bearer {auth.get('token', '')}"

    try:
        resp = _requests.get(
            f"{api_base}/erp/providers/active-for-mcp",
            headers=headers,
            timeout=(5, default_config.get('timeout', 10)),
        )
    except Exception as e:
        logger.warning(f"调用 active-for-mcp 失败: {e}，回退到默认 Provider")
        return load_provider(default_config)

    if resp.status_code == 404:
        logger.warning("系统模式为 external_erp 但当前租户没有激活的 Provider，回退到默认 Provider")
        return load_provider(default_config)

    if resp.status_code >= 400:
        logger.warning(
            f"active-for-mcp 返回 {resp.status_code}: {resp.text[:200]}，回退到默认 Provider"
        )
        return load_provider(default_config)

    try:
        payload = resp.json()
    except Exception as e:
        logger.warning(f"解析 active-for-mcp 响应失败: {e}，回退到默认 Provider")
        return load_provider(default_config)

    mode = payload.get('mode', 'self_owned')
    if mode != 'external_erp':
        return load_provider(default_config)

    provider_info = payload.get('provider') or {}
    provider_name = provider_info.get('provider_name')
    filename = provider_info.get('filename')
    stored_config = provider_info.get('config') or {}

    if not provider_name or not filename:
        logger.warning("active-for-mcp 响应缺少 provider 信息，回退到默认 Provider")
        return load_provider(default_config)

    merged_config = {**default_config, **stored_config}
    merged_config['provider'] = provider_name

    # 连接级的外部作用域比 Provider 存的静态配置更具体，必须在 merge 之后重新覆盖
    # ——否则 stored_config 里若也写了同名键，会把本连接绑定的仓库盖掉，
    # 多个智能体就会全部打到同一个外部仓库。
    for _k in ('external_tenant_id', 'external_warehouse_id'):
        if default_config.get(_k):
            merged_config[_k] = default_config[_k]

    custom_dir = os.path.join(os.path.dirname(__file__), 'providers', 'custom')

    # 上传接口（backend/routers/erp.py:_get_providers_custom_dir）把文件写到
    # custom/<tenant_id>/<filename>，而这里历史上只找扁平的 custom/<filename>，
    # 导致「UI 上传 → 激活」后 MCP 始终找不到文件、静默回退到默认 Provider。
    # 按 租户子目录 → 扁平路径 的顺序解析，两种布局都能命中。
    tenant_id = provider_info.get('tenant_id')
    candidates = []
    if tenant_id is not None:
        candidates.append(os.path.join(custom_dir, str(tenant_id), filename))
    candidates.append(os.path.join(custom_dir, filename))

    filepath = next((p for p in candidates if os.path.exists(p)), None)
    if filepath is None:
        logger.warning(
            f"激活的 Provider 文件不存在（已尝试: {candidates}），回退到默认 Provider"
        )
        return load_provider(default_config)

    try:
        from providers.test_runner import load_provider_from_file
        logger.info(f"使用外部 ERP Provider: {provider_name} ({filename})")
        return load_provider_from_file(filepath, merged_config)
    except Exception as e:
        logger.warning(f"动态加载 Provider 文件失败: {e}，回退到默认 Provider")
        return load_provider(default_config)


_provider = None
_provider_lock = threading.Lock()
_runtime_state: ContextVar[dict | None] = ContextVar(
    'warehouse_mcp_runtime_state', default=None
)


def create_runtime_state(
    api_base_url: str,
    api_key: str,
    *,
    debug: bool = False,
    provider: str | None = None,
    external_tenant_id: str | None = None,
    external_warehouse_id: str | None = None,
) -> dict:
    """Create isolated configuration and provider cache for one MCP session.

    external_tenant_id / external_warehouse_id 是本连接绑定的**对方系统**的
    租户与仓库编码（外部 ERP 模式）。runtime state 每连接一份、Provider 实例
    也缓存在各自的 state 里，所以多个智能体各自绑不同的外部仓库时天然隔离。
    """
    config = deepcopy(_config)
    config['api_base_url'] = api_base_url.rstrip('/')
    config['api_key'] = api_key
    config['auth'] = {
        'type': 'api_key',
        'key': api_key,
        'header': 'X-API-Key',
    }
    if provider:
        config['provider'] = provider
    if external_tenant_id:
        config['external_tenant_id'] = external_tenant_id
    if external_warehouse_id:
        config['external_warehouse_id'] = external_warehouse_id
    return {
        'config': config,
        'provider': None,
        'provider_lock': threading.Lock(),
        'debug': bool(debug),
    }


@contextmanager
def runtime_context(state: dict):
    """Bind one tenant/session runtime to the current async task context."""
    token = _runtime_state.set(state)
    try:
        yield
    finally:
        _runtime_state.reset(token)


def _get_config() -> dict:
    state = _runtime_state.get()
    return state['config'] if state is not None else _config


def _debug_enabled() -> bool:
    state = _runtime_state.get()
    return bool(state['debug']) if state is not None else _MCP_DEBUG


def _get_provider():
    """Load the tenant provider on first tool use, not during MCP startup.

    The watcher expects an initialize response within roughly 30 seconds. A
    production restart starts every configured MCP connection together, and
    eagerly calling the backend API here made all child processes contend
    before they could read the initialize request. Keeping startup side-effect
    free lets the protocol handshake complete immediately.
    """
    state = _runtime_state.get()
    if state is not None:
        if state['provider'] is None:
            with state['provider_lock']:
                if state['provider'] is None:
                    state['provider'] = _load_provider_from_db_or_default(
                        state['config']
                    )
        return state['provider']

    global _provider
    if _provider is None:
        with _provider_lock:
            if _provider is None:
                _provider = _load_provider_from_db_or_default(_config)
    return _provider


# ============ Face Guard (Phase 1) ============
# 仅对 MCP tool 调用生效。通过后端 /api/face/verify-mcp 桥接到
# backend.face.orchestrator.verify_mcp_face；后端用 X-API-Key 识别
# 当前用户、租户与仓库上下文。
def _face_guard(
    operation: str,
    warehouse_id: int = None,
    image_b64: str = None,
    embedding_b64: str = None,
    embedding_model_tag: str = None,
) -> dict:
    """Verify face for an MCP write operation. Returns the decision dict.

    Behavior:
    - status='pass'    -> caller proceeds
    - status='skipped' -> caller proceeds (feature disabled or rule not required)
    - status='deny'    -> caller MUST surface an error to the LLM and abort

    Failure handling (fail-closed):
    - api_base unset -> skipped (face module not deployed in this MCP host)
    - HTTP 4xx/5xx   -> deny (server reachable but rejected; never silently bypass)
    - transport error (network, timeout) -> deny (treat as if face check failed)

    ``image_b64`` is the caller-captured face frame (e.g. xiaozhi vision
    snapshot). The unified face_rec_api backend is stateless so the
    image must be supplied here; when None we still call the backend so
    that disabled-feature / rule-not-required tenants short-circuit to
    'skipped' instead of being blocked on missing camera input.
    """
    import requests as _r
    config = _get_config()
    api_base = config.get('api_base_url', '').rstrip('/')
    if not api_base:
        return {"status": "skipped", "failure_reason": "no_api_base"}
    headers = {}
    auth = config.get('auth') or {}
    if auth.get('type') == 'api_key':
        headers[auth.get('header', 'X-API-Key')] = auth.get('key', '')
    elif auth.get('type') == 'bearer':
        headers['Authorization'] = f"Bearer {auth.get('token', '')}"
    body = {"operation": operation, "warehouse_id": warehouse_id}
    if image_b64:
        body["image_b64"] = image_b64
    if embedding_b64:
        body["embedding_b64"] = embedding_b64
    if embedding_model_tag:
        body["embedding_model_tag"] = embedding_model_tag
    # NOTE: speaker_subject_id / speaker_name are intentionally NOT forwarded.
    # Under B (session mode = backend-direct device pull) the backend derives the
    # identity itself from the physical device and IGNORES any LLM-forwarded
    # identity; interface mode re-matches the embedding. Forwarding LLM-supplied
    # identity would only re-open the prompt-injection surface we closed. The two
    # params remain in the tool signatures as deprecated no-ops for wire compat.
    try:
        # 18s：后端可能同步直连设备拉取身份/拉图。local fresh=1 现拍 ~6s；lan option 3
        # 拉一张 JPEG(~8s，含切 sensor mode 3 + 抓帧 + 编码) 之后还要接一次端点 /infer(≤10s)。
        # 必须给足预算，否则慢路径被过早判 transport_error 而 fail-closed 误杀。
        resp = _r.post(f"{api_base}/face/verify-mcp", json=body, headers=headers, timeout=18)
        if resp.status_code >= 400:
            logger.warning("face verify returned %s: %s", resp.status_code, resp.text[:200])
            return {"status": "deny", "failure_reason": f"http_{resp.status_code}"}
        return resp.json()
    except Exception as e:
        logger.warning("face verify transport error: %s", e)
        return {"status": "deny", "failure_reason": "transport_error"}


# 人脸拒绝原因 → 面向现场操作人的中文话术。
#
# 这些 reason 是内部枚举（spoof / no_face_detected / low_confidence …）。以前
# 兜底分支直接把它拼进播报文案——一个裸英文词扔给中文语音，LLM 只能自己翻译，
# 于是现场听到的是「实体验证失败」这种系统里根本不存在、也没法检索的说法。
# 每条都必须写清「发生了什么 + 现在该怎么办」，且不能出现内部枚举名。
_FACE_DENY_MESSAGES = {
    # 被动活体：照片、屏幕翻拍会被判为非活体（endpoint_client 里 live=false）。
    "spoof": (
        "活体检测未通过，本次操作已阻止。请本人正对摄像头再说一次，"
        "不要使用照片或屏幕翻拍；若光线过暗或强逆光也会判失败，请换个位置重试。"
    ),
    "no_face_detected": (
        "没有在画面里检测到人脸。请正对摄像头、靠近一些再说一次本次操作。"
    ),
    # 设备侧拿不到身份：抓图失败/忙/超时，或没认出是谁。
    "device_no_identity": (
        "没有识别到已登记的操作人。请面向摄像头后再说一次本次操作；"
        "若仍失败，请联系管理员确认人脸是否已录入。"
    ),
    "speaker_unresolved": (
        "没有识别到已登记的操作人。请面向摄像头后再说一次本次操作；"
        "若仍失败，请联系管理员确认人脸是否已录入。"
    ),
    "device_unresolved": (
        "无法连接到人脸识别设备，出入库已阻止。请联系管理员检查设备在线状态。"
    ),
    "endpoint_unreachable": (
        "人脸识别服务连不上，出入库已阻止。请联系管理员检查服务状态。"
    ),
    "endpoint_not_configured": (
        "尚未配置人脸识别服务，出入库已阻止。请联系管理员完成配置。"
    ),
    "no_match": (
        "没有匹配到已登记的人脸。请确认本人已录入，或联系管理员录入后重试。"
    ),
    "low_confidence": (
        "人脸相似度不够，无法确认身份。请正对摄像头、靠近一些再说一次本次操作。"
    ),
    "not_in_allow_list": (
        "你没有执行该操作的权限。请由有权限的同事操作，或联系管理员调整权限规则。"
    ),
}

# 兜底文案里同样不出现 reason 原文，只给管理员一个可追查的方向；具体 reason
# 仍保留在 error 字段（face_auth_denied:<reason>）和后端 face_auth_logs 里。
_FACE_DENY_FALLBACK = (
    "人脸校验未通过，出入库已阻止。请正对摄像头重试；若反复失败，"
    "请联系管理员查看人脸校验日志。"
)


def _face_deny_message(reason: str) -> str:
    """把内部 reason 翻成现场能照做的中文，绝不把枚举名塞进播报。"""
    return _FACE_DENY_MESSAGES.get(reason, _FACE_DENY_FALLBACK)


def _enforce_face(
    operation: str,
    warehouse_id: int = None,
    image_b64: str = None,
    embedding_b64: str = None,
    embedding_model_tag: str = None,
) -> tuple[dict | None, str | None]:
    """Run the face gate; return ``(blocked, face_name)``.

    ``blocked`` is a tool-error dict to surface, or None to proceed.
    ``face_name`` is the recognized person's name (face_subjects.name) when the
    backend verified a concrete subject — callers pass it through to the stock
    write so the inventory record can snapshot who was physically recognized.

    Single authoritative gate: forward EVERYTHING we have (server-injected
    embedding AND LLM/device-supplied speaker identity) to ``/face/verify-mcp``
    and honour whatever the backend decides. The backend is the sole authority
    on ``verify_mode``:

    * **session**: backend trusts the device-resolved speaker identity but
      still enforces it — an unresolved speaker (or one outside the rule's
      allow-list) gets ``deny``; only a resolved, active subject passes.
    * **interface** (default): backend ignores the speaker params and re-matches
      the embedding, fail-closed.

    Crucially we do NOT branch on which params are present — so a spoofed
    ``speaker_subject_id`` from the (now LLM-visible) tool arg cannot short-
    circuit the interface-mode hard check. ``deny`` (incl. HTTP/transport
    errors → fail-closed) aborts; ``pass``/``skipped`` proceed.
    """
    decision = _face_guard(
        operation, warehouse_id,
        image_b64=image_b64,
        embedding_b64=embedding_b64,
        embedding_model_tag=embedding_model_tag,
    )
    if decision.get("status") == "deny":
        reason = decision.get("failure_reason") or "denied"
        return {
            "success": False,
            "error": f"face_auth_denied:{reason}",
            "message": _face_deny_message(reason),
        }, None
    face_name = decision.get("matched_subject_name")
    return None, (face_name if isinstance(face_name, str) and face_name else None)


# ============================================================================
# 反幻觉响应契约（最小闸门版）
# ============================================================================
# 设计目标：堵住 LLM 凭空编造执行结果的幻觉。
# 真实事故：用户语音"出库批次003共3个"，后端因该批次仅2个返回失败，
# LLM 仍口播"已出库3个，库存4个"，实际数据库零扣减。
#
# 闸门策略（两个硬字段）：
#   1. facts.executed  : 是否真的改了数据库。
#                        写工具（stock_in/out）成功才为 true；查询类永远 false。
#                        失败时为 false，LLM 据此可判断"没扣"。
#                        例外："unknown" —— 请求已送达后端但读超时，执行
#                        结果不可知，此时说"没扣"和说"已扣"一样是幻觉。
#   2. speak/speak_ask/speak_failed : 三选一非空。LLM 必须照搬原文不许改写。
#                        所有数字都已嵌入文本，LLM 无机会自己算。
#
# Prompt 硬规则（注入到每个 tool docstring 的 _RULES_FOOTER）告诉 LLM 怎么用。
# ============================================================================

_RULES_FOOTER = """\
反幻觉硬规则（七条）：
1. 数字只能来自响应字段，不许口算或推测。
2. say 必须照搬原文，不许改写/合并/增减数字。回复=say。禁止在前面加"好的/Okay/让我看看"，禁止在后面加"大概/左右/估计"。
3. executed=false 时禁止说"已/完成/成功/出库了/入库了"；executed="unknown" 时两边都不许说，只照 say 播报。
4. say_kind=ask → 念候选、等用户选；say_kind=fail → 仅播报，禁止重试。
5. awaiting_confirm 非空 → 先问用户，用户同意后才用 patch 重发；拒绝则结束。
6. 用户问"现在/还剩/最新"必须重新调工具，不许引用历史结果。
7. 不需要计算/闲聊/天气/数学时只回一句"我只负责仓库管理"（15字内），禁止展开解释。
"""

# 写操作集合 — 只有这类在 success=true 时才被认为 executed=true
_WRITE_OPS = {"stock_in", "stock_out", "move_batch_location"}


def _fmt_candidate_say(c: dict, *, include_sku_with_spec: bool = False) -> str:
    """歧义候选的播报文案：优先复用碰撞感知构造好的 label；无 label 时按规格/SKU 回退。"""
    lbl = c.get("label")
    if isinstance(lbl, str) and lbl.strip():
        n = lbl.strip()
    else:
        n = c.get("name", "")
        spec = c.get("spec") or ""
        sku = c.get("sku") or ""
        if spec and include_sku_with_spec and sku and sku != n:
            n += f"（{spec}，{sku}）"
        elif spec:
            n += f"（{spec}）"
        elif sku and sku != n:
            n += f"（{sku}）"
    stock = c.get("stock")
    if stock is not None:
        n += f"库存{stock}"
    return n


def _fmt_candidates_say(candidates: list[dict]) -> str:
    """批量格式化候选播报：若存在 (name, spec) 撞名，自动对撞名项附带 SKU。"""
    counts: dict[tuple[str, str], int] = {}
    for c in candidates:
        key = (c.get("name", ""), c.get("spec") or "")
        counts[key] = counts.get(key, 0) + 1
    return "、".join(
        _fmt_candidate_say(
            c,
            include_sku_with_spec=counts.get((c.get("name", ""), c.get("spec") or ""), 0) > 1,
        )
        for c in candidates
    )


def _clarify_tail(shown: int, total: int) -> str:
    """候选念不完时的收尾话术。

    语音场景一次只念 3 个（念多了用户记不住），但**不能静默丢掉剩下的**——
    用户要的那个可能正好没被念到，他会以为系统里就这几个，然后卡住。
    现场就有过：一个「探针」对应 4 个型号，只念 3 个。

    不报剩余个数：Provider 侧通常也做了截断（如 ranked[:6]），我们手上的
    数量未必是真实总数，报一个偏小的数字比不报更误导。
    """
    if total > shown:
        return "，还有其他同名的没念到。请直接说型号或编码。"
    return "。请告诉我具体是哪个。"


def _norm_code(s: str) -> str:
    """物料编码归一化：去掉分隔符/空白后大写，用于判断用户是不是在报编码。

    语音把 "MB-WZ-001" 念成 "MB WZ 001" 或 "mbwz001" 都要能对上。
    """
    return re.sub(r"[^0-9A-Za-z]", "", str(s or "")).upper()


def _asked_by_code(query: str, sku: str, name: str = "") -> bool:
    """用户这次是按编码查的吗？只有是才在播报里回读编码，避免按名字查时啰嗦。

    归一化会抹掉中文，所以名字里带数字时可能和 SKU 撞车：物料名"螺丝001"、
    SKU "001"，用户报名字"螺丝001"归一化后同样是 "001"，会被误判成报编码，
    播出"编码001是螺丝001"这种废话。名字归一化后同样能对上 SKU 时，说明这两者
    根本分不开，一律不回读。
    """
    nq, ns = _norm_code(query), _norm_code(sku)
    if not (nq and ns and nq == ns):
        return False
    return _norm_code(name) != ns


def _low_stock_note(qty, safe_stock, unit: str) -> str:
    """库存跌破安全线时追加的播报文案；库存正常或没配安全库存返回空串。

    分档口径与后端 stock-out 的 warning 一致（低于 50% 算告急，否则偏低），
    但不带 emoji —— 这段文字会被 TTS 直接念出来。
    """
    if isinstance(qty, bool) or isinstance(safe_stock, bool):
        return ""
    if not isinstance(qty, int) or not isinstance(safe_stock, int):
        return ""
    if qty >= safe_stock:
        return ""
    level = "库存告急" if qty < safe_stock * 0.5 else "库存偏低"
    return f"注意，{level}，低于安全库存{safe_stock}{unit}，缺{safe_stock - qty}{unit}。"


def _wrap_response(operation: str, resp: dict) -> dict:
    """把 provider 响应压缩为 MCP 对外稳定 schema。"""
    if not isinstance(resp, dict):
        return resp

    # M-01: 严格要求 success 为字面 True（拒绝 1/"true" 等非布尔真值伪装成功）
    raw_success = resp.get("success")
    success = raw_success is True
    malformed_success = "success" in resp and not isinstance(raw_success, bool)
    malformed_write_success = (operation in _WRITE_OPS) and malformed_success
    # B-01 / B-03: 区分 executed 键缺席与显式提供；任何非字面 False 的显式值（含 True/"unknown"/1/"true"/None）
    # 一律按非 False 保守处理，绝不降级成 executed=False 或输出可执行消歧绑定。
    has_raw_executed = "executed" in resp
    raw_executed = resp.get("executed") if has_raw_executed else None
    if has_raw_executed:
        if raw_executed is False:
            executed = False
            executed_unknown = False
            executed_explicit_true = False
        elif raw_executed is True:
            executed = True
            executed_unknown = False
            executed_explicit_true = True
        else:
            executed = "unknown"
            executed_unknown = True
            executed_explicit_true = False
    elif malformed_write_success:
        executed = "unknown"
        executed_unknown = True
        executed_explicit_true = False
    else:
        executed = success and (operation in _WRITE_OPS)
        executed_unknown = False
        executed_explicit_true = False
    say = None
    say_kind = "tell" if success else "fail"
    data = {}
    # M-02: 继承上游已声明的 awaiting_confirm（非 None 一律保留并阻止自动执行选单）
    awaiting_confirm = resp.get("awaiting_confirm") if resp.get("awaiting_confirm") is not None else None

    def _cand_total():
        """Provider 实际给了多少候选（可能已被它自己截断，见 _clarify_tail）。"""
        return len(resp.get("candidates") or [])

    def _truncate_utf8(s: str, max_bytes: int) -> tuple[str, bool]:
        if len(s.encode("utf-8")) <= max_bytes:
            return s, False
        ell = "…"
        ell_b = len(ell.encode("utf-8"))
        budget = max(0, max_bytes - ell_b)
        out_chars = []
        used = 0
        for ch in s:
            cb = len(ch.encode("utf-8"))
            if used + cb > budget:
                break
            out_chars.append(ch)
            used += cb
        return "".join(out_chars) + ell, True

    def _bounded_spec_and_variants(
        extra: dict,
        max_variants: int = 5,
        max_spec_chars: int = 120,
        max_spec_bytes: int = 240,
        max_variant_bytes: int = 180,
        max_variants_total_bytes: int = 720,
    ):
        """M-R8-03 / M-R9-02 / M-R10-01: 按条目数与 UTF-8 字节预算限制规格串与 variants 列表尺寸。"""
        variants_list = extra.get("variants")
        str_variants = (
            [str(v) for v in variants_list if v]
            if isinstance(variants_list, list) and variants_list
            else []
        )
        total_v = len(str_variants)
        truncated = total_v > max_variants
        capped_variants: list[str] | None = None
        if str_variants:
            kept: list[str] = []
            used_bytes = 0
            for v in str_variants[:max_variants]:
                clipped, was_clipped = _truncate_utf8(v, max_variant_bytes)
                if was_clipped:
                    truncated = True
                vb = len(clipped.encode("utf-8"))
                if kept and used_bytes + vb > max_variants_total_bytes:
                    truncated = True
                    break
                kept.append(clipped)
                used_bytes += vb
            capped_variants = kept or None
        raw_var = extra.get("variant")
        if raw_var:
            spec = str(raw_var)
        elif capped_variants:
            spec = "/".join(capped_variants)
            if truncated:
                spec = f"{spec} 等{total_v}种"
        else:
            spec = ""
        if len(spec) > max_spec_chars:
            spec = spec[: max_spec_chars - 1] + "…"
            truncated = True
        spec, spec_clipped = _truncate_utf8(spec, max_spec_bytes)
        if spec_clipped:
            truncated = True
        return spec, capped_variants, truncated, total_v

    def _candidates(limit=3):
        out = []
        for c in (resp.get("candidates") or [])[:limit]:
            extra = c.get("extra") or {}
            spec, capped_variants, _trunc, _tot = _bounded_spec_and_variants(extra)
            # SKU / name+variant 组合索引条目的 c["name"] 可能是纯 SKU（如 "ELC-CM4"），
            # 优先取 extra.canonical_name 展示真实物料名，避免播报成 "ELC-CM4（ELC-CM4）"。
            name = extra.get("canonical_name") or c.get("name", "")
            raw_stock = c.get("stock")
            if raw_stock is None:
                raw_stock = extra.get("stock")
            entry = {
                "name": name,
                "sku": extra.get("sku", "") or c.get("sku", ""),
                "spec": spec or "",
                "score": c.get("score"),
                "stock": raw_stock,
            }
            if c.get("entity_id") is not None:
                entry["entity_id"] = c.get("entity_id")
            if capped_variants:
                entry["variants"] = capped_variants
            if extra.get("batch_no"):
                entry["batch_no"] = str(extra["batch_no"])
            if extra.get("location"):
                entry["location"] = str(extra["location"])
            out.append(entry)
        return out

    raw_cands = resp.get("candidates") or []
    disambig_ctx = resp.get("_mcp_ctx") if isinstance(resp.get("_mcp_ctx"), dict) else None
    resp_err = str(resp.get("error") or "")

    def _finalize_candidates(cands: list[dict], *, op_err: str = "") -> None:
        if not cands:
            return
        attach_disambiguation_metadata(
            operation,
            op_err or resp_err,
            data,
            cands,
            raw_cands,
            say_kind="fail" if malformed_success else say_kind,
            executed=executed,
            awaiting_confirm=awaiting_confirm,
            ctx=disambig_ctx,
        )

    def _copy(keys):
        return {k: resp[k] for k in keys if k in resp}

    def _fail_text(default):
        msg = resp.get("message") or resp.get("error") or default
        return str(msg)

    if operation == "stock_out":
        if success:
            raw_p = resp.get("product")
            p = raw_p if isinstance(raw_p, dict) else {}
            raw_bcs = resp.get("batch_consumptions")
            bcs = (
                [b for b in raw_bcs if isinstance(b, dict)]
                if isinstance(raw_bcs, list)
                else []
            )
            unit = p.get("unit") if isinstance(p.get("unit"), str) and p.get("unit") else "个"
            # M-R4-04 / M-R30-03: 播报文案最多展开前 3 个批次（与 data.batches[:3] 对齐），
            # 且对畸形可选字段容错，确保已提交写操作始终返回 ok=True, executed=True。
            details = "、".join(
                f"批次{b.get('batch_no')}出{b.get('quantity')}{unit}" for b in bcs[:3]
            )
            if len(bcs) > 3:
                details += f"等共{len(bcs)}个批次"
            tail = f"（{details}）" if details else ""
            if p:
                say = (
                    f"已出库{p.get('name', '')}共{p.get('out_quantity', '?')}{unit}{tail}，"
                    f"当前库存{p.get('new_quantity', '?')}{unit}。"
                )
            else:
                say = f"出库操作已完成{tail}（部分详情缺失，请到系统核对）。"
            data = {
                "name": p.get("name"),
                "out_qty": p.get("out_quantity"),
                "after": p.get("new_quantity"),
                "unit": unit,
                "batches": [
                    {"no": b.get("batch_no"), "qty": b.get("quantity")}
                    for b in bcs[:3]
                ],
            }
            # 出库后跌破安全库存要当场提醒，否则用户只听到"当前库存 N"，
            # 不会意识到已经低于阈值。
            safe = p.get("safe_stock")
            low_note = _low_stock_note(p.get("new_quantity"), safe, unit)
            if safe is not None:
                data["safe_stock"] = safe
            if low_note:
                say += low_note
                data["low_stock"] = True
        else:
            err = resp.get("error") or ""
            msg = resp.get("message") or "出库失败"
            data = _copy([
                "batch_no_requested", "batch_available", "shortfall",
                "can_fallback", "fallback_total_available",
            ])
            candidates = _candidates()
            if candidates:
                data["candidates"] = candidates
            if err in ("ambiguous_name", "location_ambiguous", "variant_ambiguous"):
                say_kind = "ask"
                _finalize_candidates(candidates, op_err=err)
                names = _fmt_candidates_say(candidates)
                say = ("我不确定你说的是哪一个，候选有："
                       f"{names}{_clarify_tail(len(candidates), _cand_total())}")
            elif err == "batch_insufficient_stock":
                bn = resp.get("batch_no_requested") or "该批次"
                avail = resp.get("batch_available")
                short = resp.get("shortfall")
                can = resp.get("can_fallback")
                other = resp.get("fallback_total_available")
                if can:
                    say_kind = "ask"
                    default_patch = {"patch": {"allow_partial_fallback": True}}
                    if awaiting_confirm is None:
                        awaiting_confirm = default_patch
                    # R5-M-02: 仅当确认载荷确实对应 allow_partial_fallback 时才播报跨批补扣话术，
                    # 否则保留上游确认说明，避免话术与实际执行 patch 语义背离。
                    if awaiting_confirm == default_patch:
                        say = (
                            f"批次{bn}只有{avail}个，缺{short}个；其他批次合计{other}个可补。"
                            f"要不要先扣完{bn}的{avail}个，再从其他批次补{short}个？请说是或否。"
                        )
                    else:
                        say = _fail_text(
                            f"批次{bn}只有{avail}个，缺{short}个，请确认是否继续操作。"
                        )
                else:
                    say = (
                        f"本次没有扣任何库存。批次{bn}只有{avail}个，"
                        f"其他批次合计{other}个也不够补{short}个，无法完成出库。"
                    )
            else:
                say = f"本次没有扣任何库存。{msg}"

    elif operation == "stock_in":
        if success:
            raw_p = resp.get("product")
            p = raw_p if isinstance(raw_p, dict) else {}
            raw_b = resp.get("batch")
            b = raw_b if isinstance(raw_b, dict) else {}
            unit = p.get("unit") if isinstance(p.get("unit"), str) and p.get("unit") else "个"
            bn = b.get("batch_no") or "-"
            if p or b:
                say = (
                    f"已入库{p.get('name', '')}{p.get('in_quantity', '?')}{unit}，"
                    f"批次号{bn}，当前库存{p.get('new_quantity', '?')}{unit}。"
                )
            else:
                say = "入库操作已完成（部分详情缺失，请到系统核对）。"
            data = {
                "name": p.get("name"),
                "in_qty": p.get("in_quantity"),
                "after": p.get("new_quantity"),
                "unit": unit,
                "batch_no": bn,
            }
        else:
            err = resp.get("error") or ""
            candidates = _candidates()
            if candidates:
                data["candidates"] = candidates
            if err == "variant_ambiguous" and candidates:
                if resp.get("can_create_new_variant") is False:
                    say_kind = "ask"
                    _finalize_candidates(candidates, op_err=err)
                    names = _fmt_candidates_say(candidates)
                    say = ("我不确定你说的是哪一个规格，候选有："
                           f"{names}{_clarify_tail(len(candidates), _cand_total())}")
                else:
                    say_kind = "ask"
                    default_patch = {"patch": {"allow_new_variant": True}}
                    # R4 M-02 + R5 M-02: 仅当上游未提供 awaiting_confirm 时设置默认 allow_new_variant 确认，
                    # 且仅在确认载荷确实对应 allow_new_variant 时才播报"新建规格"话术，
                    # 避免上游传入其他 patch（如 location）时话术与确认载荷语义背离。
                    if awaiting_confirm is None:
                        awaiting_confirm = default_patch
                    # awaiting_confirm 非空：只补展示 label，绝不输出 select_param/value/args，
                    # 防止客户端在用户确认时误自动执行某条已有规格。
                    _finalize_candidates(candidates, op_err=err)
                    names = _fmt_candidates_say(candidates)
                    if awaiting_confirm == default_patch:
                        say = (
                            f"库里已有相近规格：{names}。"
                            f"你要的是其中一个已有规格，还是新建规格？"
                            f"已有请说规格名，新建请确认。"
                        )
                    else:
                        say = _fail_text(
                            f"库里已有相近规格：{names}，请确认后续操作。"
                        )
            elif candidates:
                say_kind = "ask"
                _finalize_candidates(candidates, op_err=err)
                names = _fmt_candidates_say(candidates)
                say = ("我不确定你说的是哪一个，候选有："
                       f"{names}{_clarify_tail(len(candidates), _cand_total())}")
            else:
                say = f"本次没有入库。{_fail_text('入库失败')}"

    elif operation == "query_stock":
        if success:
            p = resp.get("product") or {}
            b = resp.get("batch") or {}
            if b and not p:
                unit = b.get("unit") or "个"
                loc = b.get("location") or "未指定库位"
                say = (
                    f"批次{b.get('batch_no', '')}是{b.get('material_name', '')}，"
                    f"当前余量{b.get('quantity', '?')}{unit}，位于{loc}。"
                )
                data = {
                    "batch_no": b.get("batch_no"),
                    "name": b.get("material_name"),
                    "qty": b.get("quantity"),
                    "unit": unit,
                    "location": loc,
                }
            else:
                unit = p.get("unit") or "个"
                qty = p.get("current_stock", "?")
                blist = resp.get("batches") or []
                batch_count = len(blist)
                extra = f"，共{batch_count}个批次" if batch_count else ""
                variant = p.get("variant")
                disp_name = p.get("name", "")
                if variant:
                    disp_name = f"{disp_name}（{variant}）"
                # 库位聚合：按库位汇总活跃批次数量，让"X放在哪"能直接播报。
                # 批次无库位信息时退回 material 级 location 字段。
                loc_qty: dict = {}
                for b in blist:
                    loc = (b.get("location") or "").strip()
                    if loc:
                        loc_qty[loc] = loc_qty.get(loc, 0) + (b.get("quantity") or 0)
                locations = [
                    {"location": k, "qty": v}
                    for k, v in sorted(loc_qty.items(), key=lambda kv: -kv[1])
                ]
                if not locations and p.get("location"):
                    locations = [{"location": p["location"], "qty": None}]
                if len(locations) == 1:
                    loc_say = f"，位于{locations[0]['location']}"
                elif locations:
                    shown = locations[:3]
                    parts = "、".join(
                        f"{l['location']}({l['qty']}{unit})" for l in shown
                    )
                    more = "等" if len(locations) > 3 else ""
                    loc_say = f"，分布在{parts}{more}"
                else:
                    loc_say = ""
                # 用户报编码来查时，播报里把编码回读一遍，方便他确认认对了料；
                # 按名字查则不念编码，避免每次播报多出一串字母数字。
                sku = p.get("sku") or ""
                if _asked_by_code(resp.get("query") or "", sku, p.get("name") or ""):
                    say = (
                        f"编码{sku}是{disp_name}，"
                        f"当前库存{qty}{unit}{extra}{loc_say}。"
                    )
                else:
                    say = f"{disp_name}当前库存{qty}{unit}{extra}{loc_say}。"
                data = {
                    "name": p.get("name"),
                    "qty": qty,
                    "unit": unit,
                    "batch_count": batch_count,
                }
                # 安全库存只在整料维度比：默认 Provider 按规格过滤时 current_stock
                # 是该规格的量、safe_stock 仍是整料阈值，直接比会把正常库存播成
                # 告急，故由 Provider 打 variant_scoped 标记来跳过。
                #
                # 判据不能是「有没有 variant」——外接 ERP 的 product.variant 是该
                # 备件的型号（如 LH-815），current_stock 就是它自己的库存，本该比；
                # 按 variant 有无来跳过会让这类 Provider 的低库存提醒全部失效。
                safe = p.get("safe_stock")
                low_note = (
                    "" if p.get("variant_scoped")
                    else _low_stock_note(qty, safe, unit)
                )
                if safe is not None:
                    data["safe_stock"] = safe
                if low_note:
                    say += low_note
                    data["low_stock"] = True
                if sku:
                    data["sku"] = sku
                if locations:
                    data["locations"] = locations[:5]
                if variant:
                    data["variant"] = variant
        else:
            candidates = _candidates()
            if candidates:
                data["candidates"] = candidates
                say_kind = "ask"
                _finalize_candidates(candidates)
                names = _fmt_candidates_say(candidates)
                say = ("找到多个相似产品："
                       f"{names}{_clarify_tail(len(candidates), _cand_total())}")
            else:
                say = _fail_text("查询失败，未找到该产品。")

    elif operation == "search":
        total = int(resp.get("total") or 0)
        items = []
        for item in (resp.get("items") or [])[:5]:
            raw_qty = item.get("current_stock")
            if raw_qty is None:
                raw_qty = item.get("quantity")
            entry = {
                "name": item.get("name") or item.get("material_name") or item.get("display_name"),
                "qty": raw_qty,
                "unit": item.get("unit"),
            }
            # m-R12-01: 保留有界 sku 与 location，便于搜索结果在紧凑帧下区分同名物料
            sku_val = item.get("sku")
            if isinstance(sku_val, str) and sku_val.strip():
                entry["sku"], _ = _truncate_utf8(sku_val.strip(), 64)
            loc_val = item.get("location")
            if isinstance(loc_val, str) and loc_val.strip():
                entry["location"], _ = _truncate_utf8(loc_val.strip(), 64)
            items.append(entry)
        data = {"total": total, "items": items}
        if success and total > 0:
            count = len(items)
            say = f"找到{total}条匹配，已返回{count}条。"
            if total > count:
                say += "结果太多已截断，可缩小关键词。"
        elif success:
            say = "没有找到任何匹配的结果。"
            say_kind = "fail"
        else:
            say = _fail_text("搜索失败。")

    elif operation == "resolve_name":
        if (
            resp.get("confident") is True
            and isinstance(resp.get("best_match"), dict)
            and ("success" not in resp or resp.get("success") is True)
        ):
            success = True
            say_kind = "tell"
            best = resp["best_match"]
            extra = best.get("extra") or {}
            best_name = extra.get("canonical_name") or best.get("name", "")
            best_sku = extra.get("sku") or best.get("sku") or ""
            best_spec, capped_variants, var_trunc, var_total = _bounded_spec_and_variants(extra)
            say = f"我识别为{best_name}。"
            data = {"name": best_name}
            if best.get("entity_id") is not None:
                data["entity_id"] = best.get("entity_id")
            if best_sku:
                data["sku"] = best_sku
            if best_spec:
                data["spec"] = best_spec
            if capped_variants:
                data["variants"] = capped_variants
            if var_trunc:
                data["variants_truncated"] = True
                data["variants_total"] = var_total
        elif resp.get("candidates"):
            candidates = _candidates()
            data["candidates"] = candidates
            say_kind = "ask"
            _finalize_candidates(candidates)
            names = _fmt_candidates_say(candidates)
            say = ("我不确定你说的是哪一个，候选有："
                   f"{names}{_clarify_tail(len(candidates), _cand_total())}")
        else:
            say = _fail_text("没有找到匹配的名称。")

    elif operation == "query_batch":
        if success:
            b = resp.get("batch") or {}
            p = resp.get("product") or {}
            if p and not b:
                unit = p.get("unit") or "个"
                qty = p.get("current_stock", "?")
                say = f"{p.get('name', '')}当前库存{qty}{unit}。"
                data = {
                    "name": p.get("name"),
                    "qty": qty,
                    "unit": unit,
                    "batch_count": len(resp.get("batches") or []),
                }
            else:
                unit = b.get("unit") or "个"
                var = f"（{b.get('variant')}）" if b.get("variant") else ""
                loc = b.get("location") or "未指定库位"
                wh = b.get("warehouse_name")
                wh_info = f"，仓库：{wh}" if wh else ""
                if b.get("is_exhausted"):
                    say = (
                        f"批次{b.get('batch_no', '')}已耗尽，原本是"
                        f"{b.get('material_name', '')}{var}，"
                        f"初始数量{b.get('initial_quantity', '?')}{unit}，位于{loc}{wh_info}。"
                    )
                else:
                    say = (
                        f"批次{b.get('batch_no', '')}是{b.get('material_name', '')}{var}，"
                        f"当前余量{b.get('quantity', '?')}{unit}，位于{loc}{wh_info}。"
                    )
                data = {
                    "batch_no": b.get("batch_no"),
                    "name": b.get("material_name"),
                    "qty": b.get("quantity"),
                    "unit": unit,
                    "location": loc,
                }
        else:
            err = resp.get("error") or ""
            candidates = _candidates()
            if candidates and err == "ambiguous_batch":
                data["candidates"] = candidates
                say_kind = "ask"
                _finalize_candidates(candidates, op_err=err)
                names = _fmt_candidates_say(candidates)
                say = ("批次号不够明确，候选批次有："
                       f"{names}{_clarify_tail(len(candidates), _cand_total())}")
            else:
                say = _fail_text("没有找到该批次。")

    elif operation == "move_batch_location":
        if success:
            raw_src = resp.get("source_batch")
            src = raw_src if isinstance(raw_src, dict) else {}
            raw_tgt = resp.get("target_batch")
            tgt = raw_tgt if isinstance(raw_tgt, dict) else {}
            moved = resp.get("moved_quantity", "?")
            full = bool(resp.get("full_move"))
            raw_to_loc = resp.get("to_location")
            to_loc = raw_to_loc if isinstance(raw_to_loc, str) else ""
            if src or tgt:
                if full:
                    say = (
                        f"已把批次{src.get('batch_no', '')}整体挪到"
                        f"{to_loc or '新库位'}，共{moved}件。"
                    )
                else:
                    say = (
                        f"已从批次{src.get('batch_no', '')}拆出{moved}件到"
                        f"{to_loc or '新库位'}，新批次{tgt.get('batch_no', '')}，"
                        f"原批次还剩{src.get('quantity', '?')}件。"
                    )
            else:
                say = "批次移位操作已完成（部分详情缺失，请到系统核对）。"
            data = {
                "batch_no": src.get("batch_no"),
                "to_location": to_loc,
                "moved_qty": moved,
                "full_move": full,
            }
        else:
            say = f"本次没有移动批次。{_fail_text('批次移位失败')}"

    elif operation == "get_today_statistics":
        if success:
            s = resp.get("statistics") or {}
            say = (
                f"今天入库{s.get('today_in', 0)}件、出库{s.get('today_out', 0)}件，"
                f"净变化{s.get('net_change', 0)}件，当前库存总量{s.get('total_stock', 0)}件，"
                f"低库存{s.get('low_stock_count', 0)}个。"
            )
            data = {
                "in": s.get("today_in", 0),
                "out": s.get("today_out", 0),
                "net": s.get("net_change", 0),
                "total": s.get("total_stock", 0),
                "low": s.get("low_stock_count", 0),
            }
        else:
            say = _fail_text("统计查询失败。")

    elif operation == "get_domain_vocabulary":
        if success:
            terms = list(resp.get("terms") or [])
            total = int(resp.get("total") if resp.get("total") is not None else len(terms))
            limit_val = int(resp.get("limit") or len(terms))
            truncated = bool(resp.get("truncated", len(terms) < total))
            scope_id = str(resp.get("scope_id") or "default")
            say = f"已获取领域词表，共{total}条，返回{len(terms)}条。"
            data = {
                "terms": terms,
                "count": len(terms),
                "total": total,
                "limit": limit_val,
                "truncated": truncated,
                "scope_id": scope_id,
            }
        else:
            say = _fail_text("领域词表获取失败。")[:200]

    if say is None:
        say = _fail_text("操作失败。")
        say_kind = "fail"

    if executed_unknown:
        # 各写操作分支的失败话术都以「本次没有扣任何库存」/「本次没有入库」
        # 开头 —— 那是在断言未执行，读超时下是假话。直接用 Provider 的原文。
        say = _fail_text("外部系统响应超时，执行结果未知，请到系统里核对。")
        say_kind = "fail"
        awaiting_confirm = None
    elif executed_explicit_true and not success:
        # B-03: 上游显式声明已执行但返回失败态，绝不降级成未执行或可重放澄清
        say = _fail_text("操作已执行但后续处理异常，请到系统里核对后再决定是否重试。")
        say_kind = "fail"
        awaiting_confirm = None
    elif malformed_success:
        say = _fail_text("后端响应格式异常，已中止操作。")
        say_kind = "fail"
        awaiting_confirm = None

    out = {
        "ok": success,
        "executed": executed,
        "say": say,
        "say_kind": say_kind,
        "data": data,
        "awaiting_confirm": awaiting_confirm,
    }
    # 反幻觉哨兵（写操作失败专用）：实测部分云端 LLM 会无视 ok/executed 字段、
    # 向用户宣称"已出库"。对策是把失败写进 say 的显式前缀 + 顶层祈使句 notice
    # ——LLM 对返回体内自然语言指令的服从度远高于布尔字段。仅 say_kind='fail'
    # 时注入；'ask'（歧义追问/确认）不是失败，不加。
    if operation in _WRITE_OPS and not success and say_kind == "fail":
        if executed_unknown:
            # 执行结果未知：既不能说"已完成"，也不能说"未执行"。
            out["say"] = f"【执行结果未知】{say}"
            out["notice"] = (
                f"重要：本次{operation}是否生效未知，请求已发出但没收到后端响应。"
                "你必须照 say 内容播报，严禁告诉用户操作已完成，"
                "也严禁告诉用户库存没有变化。"
            )
        elif executed_explicit_true:
            out["say"] = f"【操作已执行，存在异常】{say}"
            out["notice"] = (
                f"重要：本次{operation}已执行但存在异常，请先到系统核对库存，严禁重复重试。"
            )
        else:
            out["say"] = f"【操作失败，未执行】{say}"
            out["notice"] = (
                f"重要：本次{operation}没有执行，库存没有任何变化。"
                "你必须如实告知用户操作失败及原因（照 say 内容播报），"
                "严禁告诉用户操作已完成或已出库/已入库。"
            )
    return out


def _normalize_query_args(*param_names: str):
    """装饰器：在 MCP 工具入口对指定参数执行非破坏性字面透传（仅去除首尾空白）。

    严禁在精确 SQL / ERP 查询前覆写中文数字、单位、引导前缀或同音词；
    ITN、前缀剥离与同音词均在 Provider/后端层作为非破坏性候选与冲突校验执行
    （``DefaultProvider`` / ``FuzzyMatcher`` 与 ``LocalMatchMixin`` 已内置；
    自定义未继承 ``LocalMatchMixin`` 的外部 Provider 可在模糊分支按需调用
    ``providers.normalize.normalize_query``）。

    位置必须在 ``_antihallucination`` 之上、``log_mcp_call`` 之下；
    用 ``signature.bind_partial`` 同时兼容位置与关键字参数，绑定失败原样透传
    给 ``_antihallucination`` 的 TypeError 分支。
    """
    def deco(fn):
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                bound = sig.bind_partial(*args, **kwargs)
            except TypeError:
                return fn(*args, **kwargs)

            changed = []
            for name in param_names:
                if name not in bound.arguments:
                    continue
                old = bound.arguments[name]
                # 非破坏性字面规整：严禁在精确 SQL 查询前执行单位/英文型号 ITN，
                # 避免误改真实物料名（如 "三安光电" / "nut four"）或 batch_no / new_location。
                new = normalize_query_literal(old)
                if new != old:
                    bound.arguments[name] = new
                    changed.append(f"{name}: {old!r} -> {new!r}")

            if not changed:
                return fn(*args, **kwargs)

            # 归一化改写了用户意图的字面值，出问题时必须能从日志还原，
            # 所以这条按 info 打，不跟随 MCP_DEBUG 开关。
            logger.info(f"查询词归一化 [{fn.__name__}] " + "; ".join(changed))
            return fn(*bound.args, **bound.kwargs)

        return wrapper
    return deco


def _antihallucination(operation: str):
    """装饰器：包装返回值，注入 facts.executed / speak* / next_action / retry_hint。

    设计变更（2026-05-15）：之前把 _RULES_FOOTER 追加到每个 tool 的 docstring，
    导致 ListToolsRequest 响应体超过 xiaozhi WS 缓冲（实测 ~17KB），云端用
    1009 (message too big) 直接关闭连接。
    现在规则只通过 FastMCP(instructions=...) 在 initialize 阶段一次性下发，
    不在每个 tool 描述里重复，将 ListTools 响应大小压回到 ~2KB 量级。

    硬化（2026-05-22）：增加 try/except 包住整个 fn 调用 + _wrap_response。
    LLM 偶尔会编造 schema 外的关键字参数（如给 query_stock 多传 location='A-01'），
    Python 在 wrapper 调 fn(**kwargs) 时直接抛 TypeError，未捕获会冒出到
    FastMCP stdio handler 让整个 server task group 崩溃、stdio 断（BrokenResourceError），
    导致评测 / 生产长跑后 MCP 服务突然失联。这里把任何异常都转为结构化 error
    返回，进程不死。
    """
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                raw = fn(*args, **kwargs)
            except TypeError as e:
                # LLM 传了 schema 外的 kwarg 或类型不对
                logger.warning(f"{operation} TypeError: {e}; args={args} kwargs={kwargs}")
                raw = {
                    "success": False,
                    "error": "invalid_arguments",
                    "message": f"参数有误：{e}。请检查参数名和类型后重试。",
                }
            except Exception as e:  # noqa: BLE001
                logger.error(f"{operation} unhandled: {e}", exc_info=True)
                raw = {
                    "success": False,
                    "error": "internal_error",
                    "message": f"{operation} 内部错误：{e}。请稍后重试。",
                }
            try:
                return _wrap_response(operation, raw)
            except Exception as e:  # noqa: BLE001
                logger.error(f"{operation} wrap_response failed: {e}", exc_info=True)
                return {
                    "ok": False,
                    "executed": False,
                    "say": "系统繁忙，请稍后重试。",
                    "say_kind": "fail",
                    "data": {},
                    "awaiting_confirm": None,
                }
        return wrapper
    return deco


# 通用异常兜底：无论 provider 内部抛什么，都返回结构化 dict，让 AI 告知用户重试
def _tool_error(op: str, e: Exception) -> dict:
    logger.error(f"{op} 异常: {e}", exc_info=True)
    return {
        "success": False,
        "error": str(e),
        "message": f"{op}时遇到错误，请稍后重试。",
    }


# 创建 MCP 服务器
# instructions 字段会在 MCP initialize 响应里下发给客户端（xiaozhi 会注入到系统 prompt），
# 比塞进每个 tool 的 docstring 高效得多（避免 ListTools 响应过大触发 WS 1009 message too big）。
mcp = FastMCP("Warehouse System", instructions=_RULES_FOOTER.strip())


@mcp.tool()
@log_mcp_call
@_normalize_query_args("text")
@_antihallucination("resolve_name")
def resolve_name(text: str, entity_type: str = "all") -> dict:
    """仅"先确认实体再下一步"时用；查库存/批次/出入库已内建模糊匹配，请直接调对应工具。"""
    try:
        resp = _get_provider().resolve_name(text, entity_type)
    except Exception as e:
        resp = _tool_error("名称解析", e)
    return _with_disambig_ctx(
        resp,
        caller_args={"text": text, "entity_type": entity_type},
    )


def _validate_explicit_material_id(material_id) -> dict | None:
    """M-02: Validate explicit positive integer material_id at the shared MCP boundary
    before dispatching to any provider (default or external)."""
    if material_id is None:
        return None
    if isinstance(material_id, bool) or not isinstance(material_id, int) or material_id <= 0:
        return {
            "success": False,
            "error": "invalid_material_id",
            "message": "物料 ID 必须为正整数，已中止操作。",
        }
    return None


def _provider_accepts_param(fn, param_name: str) -> bool:
    """Require an explicitly declared named parameter (never treat generic ``**kwargs``
    as authoritative capability for ``material_id`` or ``variant``)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    param = sig.parameters.get(param_name)
    if param is None:
        return False
    return param.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )


def _validate_explicit_variant(variant) -> dict | None:
    """R4 M-03: Reject blank or whitespace-padded explicit variant at the shared MCP boundary
    without silent stripping."""
    if variant is None:
        return None
    if (
        not isinstance(variant, str)
        or not variant
        or not variant.strip()
        or variant != variant.strip()
    ):
        return {
            "success": False,
            "error": "invalid_variant",
            "message": "规格参数无效（不能为空或包含首尾空白），请重新选择或提供准确规格。",
        }
    return None


def _with_disambig_ctx(resp, *, provider_fn=None, caller_args: dict | None = None):
    if not isinstance(resp, dict) or resp.get("success") is True:
        return resp
    ctx = {
        "caller_args": {k: v for k, v in (caller_args or {}).items() if v is not None},
        "supports_material_id": _provider_accepts_param(provider_fn, "material_id") if provider_fn else True,
        "supports_variant": _provider_accepts_param(provider_fn, "variant") if provider_fn else True,
        "supports_location": _provider_accepts_param(provider_fn, "location") if provider_fn else True,
    }
    out = dict(resp)
    out["_mcp_ctx"] = ctx
    return out


@mcp.tool()
@log_mcp_call
@_normalize_query_args("product_name")
@_antihallucination("query_stock")
def query_stock(product_name: str, material_id: StrictInt = None, variant: str = None) -> dict:
    """按产品名或物料编码/SKU 查库存数量和存放位置（"X还有多少/放在哪/在哪个库位"）。

    用户只报一串编码（如 MB-WZ-001、"MB WZ 001"、mbwz001）时也直接调本工具，
    把编码原样填进 product_name，不要先调 resolve_name。
    消歧选中后可直接传 material_id（及可选 variant）精确定位物料。
    """
    # 查询类共用 operation='query' 规则（按名称/SKU/批次/今日统计一体配置）。
    # 未配置规则时后端返回 skipped，零开销放行。
    blocked, _ = _enforce_face("query")
    if blocked is not None:
        return blocked
    bad_mid = _validate_explicit_material_id(material_id)
    if bad_mid is not None:
        return bad_mid
    bad_var = _validate_explicit_variant(variant)
    if bad_var is not None:
        return bad_var
    provider = None
    try:
        provider = _get_provider()
        if material_id is None and variant is None:
            resp = provider.query_stock(product_name, show_batches=True)
        else:
            extra_kw = {}
            if material_id is not None:
                if not _provider_accepts_param(provider.query_stock, "material_id"):
                    return {
                        "success": False,
                        "error": "unsupported_material_id",
                        "message": "当前外部系统不支持按物料 ID 查询，请提供物料编码或名称。",
                    }
                extra_kw["material_id"] = material_id
            if variant is not None:
                if not _provider_accepts_param(provider.query_stock, "variant"):
                    return {
                        "success": False,
                        "error": "unsupported_variant",
                        "message": "当前外部系统不支持按规格过滤查询，请提供物料编码或名称。",
                    }
                extra_kw["variant"] = variant
            resp = provider.query_stock(product_name, show_batches=True, **extra_kw)
    except Exception as e:
        resp = _tool_error("查询库存", e)
    # M-01 / M-03: Shared envelope & response identity validation for explicit material_id across ALL providers.
    if material_id is not None and isinstance(resp, dict):
        raw_ok = resp.get("success")
        if "success" in resp and not isinstance(raw_ok, bool):
            resp = {
                "success": False,
                "error": "invalid_lookup_response",
                "message": "物料查询响应 success 字段格式异常，已中止查询。",
            }
        elif raw_ok is True:
            prod = resp.get("product")
            prod_mid = prod.get("material_id") if isinstance(prod, dict) else None
            if isinstance(prod_mid, bool) or not isinstance(prod_mid, int) or prod_mid != material_id:
                resp = {
                    "success": False,
                    "error": "invalid_lookup_response",
                    "message": "物料查询响应缺少或不符合目标物料 ID，已中止查询。",
                }
    # 原始查询词带给 _wrap_response，用来判断要不要在播报里回读编码。
    # setdefault：provider 若已自带 query 字段则不覆盖。
    if isinstance(resp, dict):
        resp = dict(resp)
        resp.setdefault("query", product_name)
    return _with_disambig_ctx(
        resp,
        provider_fn=getattr(provider, "query_stock", None),
        caller_args={"product_name": product_name, "material_id": material_id, "variant": variant},
    )


@mcp.tool()
@log_mcp_call
@_antihallucination("query_batch")
def query_batch(batch_no: str) -> dict:
    """按批次号查批次。"""
    blocked, _ = _enforce_face("query")
    if blocked is not None:
        return blocked
    provider = None
    try:
        provider = _get_provider()
        resp = provider.query_batch(batch_no)
    except Exception as e:
        resp = _tool_error("批次查询", e)
    return _with_disambig_ctx(
        resp,
        provider_fn=getattr(provider, "query_batch", None),
        caller_args={"batch_no": batch_no},
    )


@mcp.tool(
    exclude_args=["contact_id", "allow_new_variant",
                  "face_image_b64", "face_embedding_b64", "face_model_tag"],
    # requires_face 已移除：拍照/识别决策统一在后端按规则驱动（option 3——规则需要时
    # 后端直连设备拉图/拉身份），不再靠 xiaozhi 运行时看静态 meta 预抓拍。
)
@log_mcp_call
@_normalize_query_args("product_name")
@_antihallucination("stock_in")
def stock_in(product_name: str, quantity: int,
             reason_category: str = "purchase", reason_note: str = "",
             operator: str = "MCP系统",
             location: str = None, contact_id: int = None,
             variant: str = None,
             material_id: StrictInt = None,
             allow_new_variant: bool = False,
             face_image_b64: str = None,
             face_embedding_b64: str = None,
             face_model_tag: str = None) -> dict:
    """入库。reason_category: purchase|return|refund|produce|transfer_in|other_in（也接受中文别名）。
    同名多规格物料歧义时，候选会带规格；追问用户后把规格填入 variant 参数（或直接传消歧候选的 material_id）。"""
    blocked, face_name = _enforce_face(
        "stock_in",
        image_b64=face_image_b64,
        embedding_b64=face_embedding_b64,
        embedding_model_tag=face_model_tag,
    )
    if blocked is not None:
        return blocked
    bad_mid = _validate_explicit_material_id(material_id)
    if bad_mid is not None:
        return bad_mid
    provider = None
    try:
        provider = _get_provider()
        extra_kw = {}
        if material_id is not None:
            if not _provider_accepts_param(provider.stock_in, "material_id"):
                return {
                    "success": False,
                    "error": "unsupported_material_id",
                    "message": "当前外部系统不支持按物料 ID 入库，请提供物料编码或名称。",
                }
            extra_kw["material_id"] = material_id
        resp = provider.stock_in(
            product_name, quantity, reason_category, reason_note,
            operator, True, location, contact_id, variant,
            allow_new_variant=allow_new_variant,
            actual_operator=face_name,
            **extra_kw,
        )
    except Exception as e:
        resp = _tool_error("入库", e)
    return _with_disambig_ctx(
        resp,
        provider_fn=getattr(provider, "stock_in", None),
        caller_args={
            "product_name": product_name,
            "quantity": quantity,
            "reason_category": reason_category,
            "location": location,
            "variant": variant,
            "material_id": material_id,
        },
    )


@mcp.tool(
    exclude_args=["allow_partial_fallback",
                  "face_image_b64", "face_embedding_b64", "face_model_tag"],
    # requires_face 已移除：拍照/识别决策统一在后端按规则驱动（option 3——规则需要时
    # 后端直连设备拉图/拉身份），不再靠 xiaozhi 运行时看静态 meta 预抓拍。
)
@log_mcp_call
@_normalize_query_args("product_name")
@_antihallucination("stock_out")
def stock_out(product_name: str, quantity: int,
              reason_category: str = "consume", reason_note: str = "",
              operator: str = "MCP系统",
              variant: str = None, location: str = None,
              batch_no: str = None,
              material_id: StrictInt = None,
              allow_partial_fallback: bool = False,
              face_image_b64: str = None,
              face_embedding_b64: str = None,
              face_model_tag: str = None) -> dict:
    """出库。reason_category: sell|lend|consume|loss|transfer_out|other_out（默认 consume，也接受中文别名/use→consume/scrap→loss）。
    同名多规格物料歧义时，候选会带规格；追问用户后把规格填入 variant 参数（或直接传消歧候选的 material_id）。"""
    blocked, face_name = _enforce_face(
        "stock_out",
        image_b64=face_image_b64,
        embedding_b64=face_embedding_b64,
        embedding_model_tag=face_model_tag,
    )
    if blocked is not None:
        return blocked
    bad_mid = _validate_explicit_material_id(material_id)
    if bad_mid is not None:
        return bad_mid
    provider = None
    try:
        provider = _get_provider()
        extra_kw = {}
        if material_id is not None:
            if not _provider_accepts_param(provider.stock_out, "material_id"):
                return {
                    "success": False,
                    "error": "unsupported_material_id",
                    "message": "当前外部系统不支持按物料 ID 出库，请提供物料编码或名称。",
                }
            extra_kw["material_id"] = material_id
        resp = provider.stock_out(
            product_name, quantity, reason_category, reason_note,
            operator, True, variant, location,
            batch_no=batch_no, location_fuzzy=True,
            allow_partial_fallback=allow_partial_fallback,
            actual_operator=face_name,
            **extra_kw,
        )
    except Exception as e:
        resp = _tool_error("出库", e)
    return _with_disambig_ctx(
        resp,
        provider_fn=getattr(provider, "stock_out", None),
        caller_args={
            "product_name": product_name,
            "quantity": quantity,
            "reason_category": reason_category,
            "variant": variant,
            "location": location,
            "batch_no": batch_no,
            "material_id": material_id,
        },
    )


@mcp.tool(exclude_args=["category", "status", "contact_type", "include_batches", "max_results"])
@log_mcp_call
@_normalize_query_args("query")
@_antihallucination("search")
def search(query: str = None, entity_type: str = "material",
           category: str = None, status: str = None,
           contact_type: str = None, include_batches: bool = False,
           max_results: int = 0) -> dict:
    """搜索物料、联系方或操作员。"""
    blocked, _ = _enforce_face("query")
    if blocked is not None:
        return blocked
    try:
        return _get_provider().search(query, entity_type, category, status, contact_type, True,
                                include_batches, max_results)
    except Exception as e:
        return _tool_error("搜索", e)


@mcp.tool(
    exclude_args=["face_image_b64", "face_embedding_b64", "face_model_tag"],
    # requires_face 已移除：拍照/识别决策统一在后端按规则驱动（option 3——规则需要时
    # 后端直连设备拉图/拉身份），不再靠 xiaozhi 运行时看静态 meta 预抓拍。
)
@log_mcp_call
@_antihallucination("move_batch_location")
def move_batch_location(batch_no: str, new_location: str,
                         quantity: int = None,
                         operator: str = "MCP系统",
                         face_image_b64: str = None,
                         face_embedding_b64: str = None,
                         face_model_tag: str = None) -> dict:
    """批次库位移位。batch_no 精确指定批次，new_location 目标库位。
    quantity 不传=整批移；传了=拆分（该数量移到新库位，余量留在原位）。
    注意：不需要传 product_name 或 from_location，batch_no 已足够定位。
    """
    blocked, _face_name = _enforce_face(
        "move_batch_location",
        image_b64=face_image_b64,
        embedding_b64=face_embedding_b64,
        embedding_model_tag=face_model_tag,
    )
    if blocked is not None:
        return blocked
    try:
        # 该工具有意不暴露 from_location / product_name（batch_no 已足够定位），
        # provider 对应参数默认为 None。此前误传了未定义的 from_location/product_name
        # 名字，触发 NameError → 批次移位永远失败。
        return _get_provider().move_batch_location(
            batch_no, new_location, quantity, operator=operator
        )
    except Exception as e:
        return _tool_error("批次移位", e)


@mcp.tool()
@log_mcp_call
@_antihallucination("get_today_statistics")
def get_today_statistics() -> dict:
    """今日入出库与库存概览。"""
    blocked, _ = _enforce_face("query")
    if blocked is not None:
        return blocked
    try:
        return _get_provider().get_today_statistics()
    except Exception as e:
        return _tool_error("统计查询", e)


def _resolve_vocab_gate_scope(provider) -> tuple[int | None, dict | None, dict | None]:
    """实时解析词表导出将访问的本地仓库 ID，供人脸门禁在同一仓库作用域下验权。

    M-R3-02：仅当作用域明确标记 ``is_local_warehouse=True``（自有后端 DefaultProvider）
    时才把本地整数 warehouse_id 透传给 ``_enforce_face``；外部 ERP 编码（如 ``"W2"`` 或
    ``"42"``）属于对方系统命名空间，绝不冒充本地仓库 ID，留 ``None`` 由服务端按
    ``X-API-Key`` 绑定的权威本地仓库完成人脸规则匹配。
    """
    resolver = getattr(provider, "resolve_vocabulary_scope", None)
    if not callable(resolver):
        return None, None, None
    try:
        scope = resolver()
    except Exception as e:
        return None, _tool_error("领域词表作用域解析", e), None
    if isinstance(scope, dict) and not scope.get("success", True):
        return None, scope, None
    if not (isinstance(scope, dict) and scope.get("is_local_warehouse") is True):
        return None, None, scope if isinstance(scope, dict) else None
    wh_id = scope.get("warehouse_id")
    if isinstance(wh_id, int) and not isinstance(wh_id, bool):
        return wh_id, None, scope
    if isinstance(wh_id, str) and wh_id.strip().isdigit():
        return int(wh_id.strip()), None, scope
    return None, None, scope


def _fetch_domain_vocabulary(limit: int = 80) -> dict:
    """只读提取当前租户/仓库的物料词表（统一先实时解析权威仓库作用域并过人脸门禁）。"""
    eff_limit = BaseProvider._normalize_vocab_limit(limit)
    try:
        provider = _get_provider()
    except Exception as e:
        return _tool_error("领域词表获取", e)
    wh_id, scope_err, resolved_scope = _resolve_vocab_gate_scope(provider)
    blocked, _ = _enforce_face("query", warehouse_id=wh_id)
    if blocked is not None:
        return blocked
    if scope_err is not None:
        return scope_err
    try:
        sig = inspect.signature(provider.get_domain_vocabulary)
        kwargs: dict = {"limit": eff_limit}
        if wh_id is not None and "warehouse_id" in sig.parameters:
            kwargs["warehouse_id"] = wh_id
        if resolved_scope is not None and "_resolved_scope" in sig.parameters:
            kwargs["_resolved_scope"] = resolved_scope
        return provider.get_domain_vocabulary(**kwargs)
    except Exception as e:
        return _tool_error("领域词表获取", e)


@mcp.tool(
    annotations={
        "readOnlyHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
@log_mcp_call
@_antihallucination("get_domain_vocabulary")
def get_domain_vocabulary(limit: StrictInt = 80) -> dict:
    """只读：返回当前仓库去重物料词表（供客户端 ASR 热词偏置，非库存查询工具）。"""
    return _fetch_domain_vocabulary(limit=limit)


def _domain_vocabulary_resource_payload(limit: int = 80) -> dict:
    eff_limit = BaseProvider._normalize_vocab_limit(limit)
    raw = _fetch_domain_vocabulary(limit=eff_limit)
    if not isinstance(raw, dict) or not raw.get("success"):
        return {
            "ok": False,
            "terms": [],
            "count": 0,
            "total": 0,
            "limit": eff_limit,
            "truncated": False,
            "scope_id": "default",
            "error": str(
                raw.get("error") if isinstance(raw, dict) else "vocabulary_fetch_failed"
            )[:120],
            "message": str(
                raw.get("message") if isinstance(raw, dict) else "领域词表获取失败"
            )[:200],
        }
    terms = list(raw.get("terms") or [])
    total = int(raw.get("total") if raw.get("total") is not None else len(terms))
    out_limit = BaseProvider._normalize_vocab_limit(raw.get("limit") if raw.get("limit") is not None else eff_limit)
    return {
        "ok": True,
        "terms": terms,
        "count": len(terms),
        "total": total,
        "limit": out_limit,
        "truncated": bool(raw.get("truncated", len(terms) < total)),
        "scope_id": str(raw.get("scope_id") or "default"),
    }


@mcp.resource(
    "warehouse://vocabulary",
    name="domain_vocabulary",
    description="当前租户/仓库只读物料词表（默认 Top 80，供 ASR 热词偏置）",
    mime_type="application/json",
)
async def domain_vocabulary_resource() -> str:
    payload = await asyncio.to_thread(_domain_vocabulary_resource_payload, 80)
    return json.dumps(payload, ensure_ascii=False)


@mcp.resource(
    "warehouse://vocabulary/{limit}",
    name="domain_vocabulary_limited",
    description="当前租户/仓库只读物料词表（按 limit 截断，供 ASR 热词偏置）",
    mime_type="application/json",
)
async def domain_vocabulary_limited_resource(limit: int) -> str:
    payload = await asyncio.to_thread(_domain_vocabulary_resource_payload, limit)
    return json.dumps(payload, ensure_ascii=False)


# 启动服务器
if __name__ == "__main__":
    mcp.run(transport="stdio")
