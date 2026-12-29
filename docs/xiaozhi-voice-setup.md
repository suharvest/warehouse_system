# 仓管语音对接配置（`xiaozhi-esp32-server` / `SenseCAP Watcher`）

本文档说明如何把本仓库 MCP 服务接入 `xiaozhi-esp32-server` 与 `SenseCAP Watcher`。本仓库侧能力已在 PR #26 落地（**零业务 SKU 硬编码**）；伴随端热词拉取与分桶缓存能力需搭配支持 `scope_id` 缓存隔离的 `xiaozhi-esp32-server` 版本（`xiaozhi-esp32-server` PR #5 及以上）。

## 1. 三个标准 MCP 契约

1. **领域热词提取：`get_domain_vocabulary(limit=80)`**
   - 只读、幂等、受查询人脸门禁保护（`_enforce_face("query", warehouse_id=<本地权威仓ID>)`；`readOnlyHint: true`、`idempotentHint: true`、`openWorldHint: false`）。参数 `limit` 在 MCP SDK 边界按严格整数（`StrictInt`）校验，拒绝布尔值与浮点数；`<=0` 回退 80、`>500` 钳制为 500。
   - 同时提供同源只读 MCP Resource：`warehouse://vocabulary`（默认 Top 80）与 `warehouse://vocabulary/{limit}`，同样受查询人脸门禁保护；自有后端优先读取 API Key 权威仓库绑定（`/api/auth/me`），未绑定唯一租户/仓库的凭据（如全局管理员 Key）严格 fail-closed 拒绝导出；外部 ERP 模式下本地人脸策略由服务端按 `X-API-Key` 权威解析，不把外部仓库编码误作本地仓库 ID。
   - 按当前 API Key 绑定的租户/授权仓库提取去重后的启用物料名，活跃库存优先排序，返回经转义与定长限制（`<= 64 B`）的 `scope_id` 供客户端分桶缓存。`total` 表示本次拉取窗口内的去重有效词条数；当返回条数少于 `total` 或上游分页触及拉取上限时均标记 `truncated=true`。帧长按 FastMCP 双份序列化 `<= 10240 B` 与共享运行时 WS 线级 `<= 12288 B`（JSON-RPC `id <= 256 B`）双闸门强制保护；**不耦合任何特定语音服务端（零 OVS 依赖）**。
   - **伴随仓兼容与就绪说明（`xiaozhi-esp32-server` PR #5+）**：
     - 客户端须按返回的 `scope_id`（而非仅按 `endpoint_url`）隔离热词缓存，且在拉取返回空表或失败时清空旧缓存。
     - `llm_prefix_warmup_wait_device_mcp_sec: 1.5` 仅覆盖 MCP 连接建立与 `tools/list` 注册阶段；若开启了查询人脸门禁且为冷缓存，单次人脸校验后端超时预算最高为 **18s**，请勿在首轮 1.5s 启动预热内阻塞等待人脸门禁词表刷新（建议延迟至首次人脸通过后异步刷新或调大热词拉取超时）。
   - **独立打包前提**：`mcp/providers/normalize.py` 与 `mcp/providers/matching.py` 共用 `backend/spoken_itn.py` 单一实现；仓库内 Docker 镜像已同时打包 `backend/` 与 `mcp/`，若单独分发 `mcp/` 须一并包含 `spoken_itn.py`。
2. **多候选歧义选单：`say_kind="ask"` + `data.candidates`**
   - 当名称或短型号（如 `M4`）命中多个相近物料且分差不足时，返回 `ok: false`、`executed: false`、`say_kind: "ask"`，绝不盲目扣减库存。
   - `data.candidates` 返回最多前 3 项，字段为 `name`（优先取真实物料名 `canonical_name`，避免把 SKU 重复当名字展示）、`sku`、`spec`、`score`、`stock`（`stock=0` 精确保留，不丢为 `None`；`(name, spec)` 撞名时播报自动附带 SKU），并保留 `entity_id` 与结构化 `variants` 列表，供 Watcher 触屏/旋钮直接展示选单，用户选中后按确定名称/编码重试即可确定性执行。
3. **执行态契约 + 默认出库类型 + 中/英文口语规格 ITN**
   - 所有响应统一返回 `ok`、`executed`、`say`、`say_kind`、`data`、`awaiting_confirm`；写操作失败（`say_kind: "fail"`）额外注入 `notice` 反幻觉提示，且 `say` 以 `【操作失败，未执行】` 或 `【执行结果未知】` 开头（当 `executed="unknown"` 表示读超时结果未知时，严禁声称已执行，也严禁声称未扣减）。
   - `stock_out` 默认 `reason_category="consume"`（领用），对齐 `stock_in` 默认 `"purchase"`，用户未说明用途时无需追问即可调用。
   - 中/英文口语规格 ITN 与基础匹配规整已收拢为**唯一共享模块 `backend/spoken_itn.py`**（由 `mcp/providers/normalize.py`、`mcp/providers/matching.py` 与 `backend/fuzzy_match.py` 共同加载，零复制漂移）。
   - 匹配策略为**严格非破坏性**：MCP 入口仅去除首尾空白原样透传原始字面值（`batch_no` / `new_location` 不经通用查询规整），ITN/前缀/同音词仅用于非破坏性候选召回与冲突检测；若字面命中与归一化命中不同物料，强制返回 `ambiguous_name`（含全部候选），绝不静默错扣。
   - 具严格词边界、长度上限（256 字符）与复合数词语法保护：`M四` / `M Four` / `M-four` → `M4`、`CM Four` → `CM4`、`M Four by Twelve` → `M4x12`、`四百瓦` / `four hundred watts` → `400W`、`十千瓦` → `10kW`、`一千二百三十四瓦` → `1234W`、`二十四伏五安` / `twenty four volts five amps` → `24V 5A`、`四x零七十五` → `4x0.75`、`二点五乘三` → `2.5x3`；`三安光电`、`五瓦楞纸箱`、`A一字螺丝刀`、`nut four`、`one by one`、`one and two watts`、`five g` 等普通词/品牌名不受误改。

## 2. `xiaozhi-server` 仓管配置示例（即拷即用）

以下参数与双语人设经 **J4012 + Qwen3.5-4B** 真机验证，可直接复制到 `xiaozhi-server` 对应配置中（按需替换你的 LLM / MCP 连接地址）：

```yaml
# 推荐模型与 MCP 调度参数
temperature: 0.15

# 等待设备侧/仓管 MCP 工具列表注册完成（仅针对 tools/list，不含人脸门禁下的冷缓存词表拉取）
llm_prefix_warmup_wait_device_mcp_sec: 1.5

# 供 ASR 热词偏置后台调用，对 LLM 隐藏以防误调为库存查询
hidden_llm_tools:
  - get_domain_vocabulary

# 通用中文仓管人设（零 SKU 硬编码）
prompt: |
  你是一名专业、简洁的智能仓库管理助手，通过语音帮助用户查询库存、办理入库和出库。

  【核心规则】
  1. 只能根据仓管工具的返回结果作答，严禁凭记忆猜测、编造物料型号、规格、库存数量或库位。
  2. 调用工具时，必须原样透传用户说出的物料词、型号或编码，不要自行改写、补全或删减。
  3. 出库未说明用途时，直接调用 stock_out（默认领用 consume），不要为此多问一轮。
  4. 只有工具返回 ok=true 且 executed=true 时，才能告诉用户“已入库/已出库”；若 executed=false 必须照 say 告知未执行及原因；若 executed="unknown"（响应超时）严禁声称已执行，也严禁声称未扣减，必须照 say 提示用户到系统核对。
  5. 若工具返回 say_kind="ask"（多候选歧义或待确认），请简短念出候选名称/编码，请用户选择或确认后再执行，禁止擅自挑选。
  6. 回复简洁自然、适合语音播报，一次说清关键结果（物料名、数量、库位），避免长篇解释。

# 通用英文仓管人设（零 SKU 硬编码）
prompt_en: |
  You are a concise, reliable warehouse management voice assistant. Help users check stock, record stock-in, and record stock-out using the warehouse tools.

  Core rules:
  1. Answer strictly from tool results. Never guess or invent material names, models, specs, quantities, or bin locations from memory.
  2. Pass the user's spoken material name, model, or code verbatim to tools without rewriting, expanding, or trimming it.
  3. When stock-out purpose is omitted, call stock_out directly (it defaults to consume) instead of asking an extra question.
  4. Only confirm an action succeeded when ok=true and executed=true. If executed=false, report the exact failure from `say`; if executed="unknown" (timeout), neither claim it succeeded nor claim stock is unchanged—read `say` verbatim and ask the user to verify in the system.
  5. When say_kind="ask" (ambiguous candidates or confirmation needed), read the candidate names/SKUs briefly and wait for the user to choose or confirm. Never pick one on your own.
  6. Keep replies short and speech-friendly: state material name, quantity, and location clearly.
```

## 3. 换新物料库 / 新客户时的改造清单

- [ ] 在仓管后台导入新客户物料表并维护库存批次/库位（确保启用状态 `is_disabled=0`）。
- [ ] 在后台创建或切换对应租户/仓库的 MCP 连接与 API Key。
- [ ] 重启或重连 `xiaozhi-server` / Watcher，使客户端重新拉取 `get_domain_vocabulary` / `warehouse://vocabulary` 热词表。
- [ ] 如有客户专属的 ASR 稳定误听词，可选在 `mcp/config.yml` 配置 `asr_synonyms`（无需改代码）。
- [ ] **无需修改任何业务代码、ITN 规则或 Prompt**（默认人设与 ITN 均零 SKU 硬编码）。
