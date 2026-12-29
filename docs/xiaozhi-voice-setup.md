# 仓管语音对接配置（`xiaozhi-esp32-server` / `SenseCAP Watcher`）

本文档说明如何把本仓库 MCP 服务接入 `xiaozhi-esp32-server` 与 `SenseCAP Watcher`，可直接照抄配置上线。全部能力已在 PR #26 落地，**零业务 SKU 硬编码**。

## 1. 三个标准 MCP 契约

1. **领域热词提取：`get_domain_vocabulary(limit=80)`**
   - 只读、幂等、受查询人脸门禁保护（`_enforce_face("query")`；`readOnlyHint: true`、`idempotentHint: true`、`openWorldHint: false`）。
   - 同时提供同源只读 MCP Resource：`warehouse://vocabulary`（默认 Top 80）与 `warehouse://vocabulary/{limit}`，同样受 `_enforce_face("query")` 保护。
   - 按当前 API Key 绑定的租户/授权仓库提取去重后的启用物料名，活跃库存优先排序，返回 `scope_id` 供客户端分桶缓存，并按 FastMCP `content` + `structuredContent` 双份 JSON-RPC 帧 `<= 10240 B` 严格截断；**不耦合任何特定语音服务端（零 OVS 依赖）**。
2. **多候选歧义选单：`say_kind="ask"` + `data.candidates`**
   - 当名称或短型号（如 `M4`）命中多个相近物料且分差不足时，返回 `ok: false`、`executed: false`、`say_kind: "ask"`，绝不盲目扣减库存。
   - `data.candidates` 返回最多前 3 项，字段为 `name`（优先取真实物料名 `canonical_name`，避免把 SKU 重复当名字展示）、`sku`、`spec`、`score`、`stock`（`stock=0` 精确保留，不丢为 `None`；`(name, spec)` 撞名时播报自动附带 SKU），供 Watcher 触屏/旋钮直接展示选单，用户选中后按确定名称/编码重试即可确定性执行。
3. **执行态契约 + 默认出库类型 + 中/英文口语规格 ITN**
   - 所有响应统一返回 `ok`、`executed`、`say`、`say_kind`、`data`、`awaiting_confirm`；写操作失败（`say_kind: "fail"`）额外注入 `notice` 反幻觉提示，且 `say` 以 `【操作失败，未执行】` 或 `【执行结果未知】` 开头。
   - `stock_out` 默认 `reason_category="consume"`（领用），对齐 `stock_in` 默认 `"purchase"`，用户未说明用途时无需追问即可调用。
   - 中/英文口语规格 ITN 已收拢为**唯一共享模块 `backend/spoken_itn.py`**（由 `mcp/providers/normalize.py` 与 `backend/fuzzy_match.py` 共同加载，零复制漂移）。
   - 匹配策略为**非破坏性**：MCP 入口仅做安全字面清洗（保留原始输入优先字面精确匹配），ITN 仅用于非破坏性候选召回；若字面命中与 ITN 归一化命中不同物料，强制返回 `ambiguous_name`（含全部候选），绝不静默错扣。
   - 具严格词边界与复合数词语法保护：`M四` / `M Four` / `M-four` → `M4`、`CM Four` → `CM4`、`M Four by Twelve` → `M4x12`、`四百瓦` / `four hundred watts` → `400W`、`十千瓦` → `10kW`、`二十四伏五安` / `twenty four volts five amps` → `24V 5A`、`四x零七十五` → `4x0.75`；`三安光电`、`五瓦楞纸箱`、`nut four`、`one by one` 等普通词/品牌名不受误改。

## 2. `xiaozhi-server` 仓管配置示例（即拷即用）

以下参数与双语人设经 **J4012 + Qwen3.5-4B** 真机验证，可直接复制到 `xiaozhi-server` 对应配置中（按需替换你的 LLM / MCP 连接地址）：

```yaml
# 推荐模型与 MCP 调度参数
temperature: 0.15

# 等待设备侧/仓管 MCP 工具注册与热词就绪，避免首轮抢答丢工具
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
  4. 只有工具返回 ok=true 且 executed=true 时，才能告诉用户“已入库/已出库”；若 executed=false 或返回失败，必须严格照 say 内容如实告知未执行及原因，严禁谎称操作已完成。
  5. 若工具返回 say_kind="ask"（多候选歧义或待确认），请简短念出候选名称/编码，请用户选择或确认后再执行，禁止擅自挑选。
  6. 回复简洁自然、适合语音播报，一次说清关键结果（物料名、数量、库位），避免长篇解释。

# 通用英文仓管人设（零 SKU 硬编码）
prompt_en: |
  You are a concise, reliable warehouse management voice assistant. Help users check stock, record stock-in, and record stock-out using the warehouse tools.

  Core rules:
  1. Answer strictly from tool results. Never guess or invent material names, models, specs, quantities, or bin locations from memory.
  2. Pass the user's spoken material name, model, or code verbatim to tools without rewriting, expanding, or trimming it.
  3. When stock-out purpose is omitted, call stock_out directly (it defaults to consume) instead of asking an extra question.
  4. Only confirm an action succeeded when ok=true and executed=true. If executed=false or the call fails, report the exact failure from `say`—never claim stock was added or deducted.
  5. When say_kind="ask" (ambiguous candidates or confirmation needed), read the candidate names/SKUs briefly and wait for the user to choose or confirm. Never pick one on your own.
  6. Keep replies short and speech-friendly: state material name, quantity, and location clearly.
```

## 3. 换新物料库 / 新客户时的改造清单

- [ ] 在仓管后台导入新客户物料表并维护库存批次/库位（确保启用状态 `is_disabled=0`）。
- [ ] 在后台创建或切换对应租户/仓库的 MCP 连接与 API Key。
- [ ] 重启或重连 `xiaozhi-server` / Watcher，使客户端重新拉取 `get_domain_vocabulary` / `warehouse://vocabulary` 热词表。
- [ ] 如有客户专属的 ASR 稳定误听词，可选在 `mcp/config.yml` 配置 `asr_synonyms`（无需改代码）。
- [ ] **无需修改任何业务代码、ITN 规则或 Prompt**（默认人设与 ITN 均零 SKU 硬编码）。
