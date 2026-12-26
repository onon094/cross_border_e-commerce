# 三期 DeepSeek 对话工作台交付报告

## 完成内容

在 `infrastructure/llm` 新增基于标准库 `urllib` 的 DeepSeek Chat Completions 客户端；读取 `DEEPSEEK_API_KEY`、可选 `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL`，采用 HTTPS，并对缺少密钥、超时、网络、HTTP 和响应格式错误返回独立状态。调用失败不自动生成模拟答复。

在 `context/agent_orchestrator` 新增多轮工具调用编排、严格五模块 allowlist、工具参数校验、注入拦截、买家信息脱敏、跨模块调用和 UI 数据契约。每条工具事件提供调用名、参数、结果、来源、更新时间、模拟标记和审批状态；响应 `to_dict()` 可直接转为 JSON，并带 `reply`、`tool_calls`、`result_cards`、`sources`、`missing_fields`、`follow_up_question`、`conversation_id` 等工作台字段。对话上下文按 `(mode, conversation_id)` 保存；后续轮次仅复用脱敏对话文本及经 fail-closed 验证的最小工具结果、来源、更新时间和审批状态，不保存原始工具参数或原始买家 PII。

## 五模块安全调用边界

- 供应链：列出演示快照或调用既有补货计算器生成建议；此 dispatch 不创建采购单/草稿、不提交审批、不下单。
- 选品：调用既有九步流水线，固定 `online=False`；只有显式选择 `mode="mock"` 才读取本地模拟数据。
- 利润对账：调用既有 `ProfitReconciliationService.analyze`，限定 `normal` / `missing` 本地数据集。
- 广告：调用既有诊断函数；变更请求只调用 `propose_change`，结果标为 `suggestion_only` / `not_submitted`，不触碰广告账户。
- 客服：调用既有工单分析、退货指标和分群；客服消息仅生成已有模块的草稿，不发送消息、不执行退款。

买家邮箱、电话、地址在模型请求、对话历史、工具参数和返回结果中脱敏；带 `SKU`、`ASIN`、订单/工单等明确标签的数字标识会保留。侦测到权限绕过/立即退款类提示注入时会在调用模型和工具前拦截。必填信息缺失时返回澄清问题；不在 allowlist 的工具（包括退款、消息发送）会被拒绝。

## 独立审查后的安全加固

日本格式地址、中文行政区/道路与门牌号（包括末尾单元号）及带标签的地址字段都会完整脱敏；字典键和值、工具来源标签也会递归脱敏。若当前消息、历史、工具参数或工具结果中仍有无法可靠处理的地址样式，工作台会在向模型继续传递前 fail-closed，并只返回通用安全提示。`AgentToolDispatcher` 直接调用也会严格校验 `simulation_selected` 为布尔值、参数结构及操作枚举；非布尔标志和未授权操作在 handler 执行前拒绝。跨模块审批汇总时 `escalation_required` 优先于 `pending_human_review`，后者也优先于普通结果。

## `POST /api/chat` 接入契约与当前边界

`src/ecommerce_agent_platform/context/agent_orchestrator/http_adapter.py` 提供请求适配：严格接受 `message`、`conversation_id`、`mode` 三个字段，把 UI 的 `message` 映射到 `AgentOrchestrator.handle_turn(user_message=...)`，再通过 `AgentResponse.to_dict()` 序列化响应。只由 `mode="mock"` 导出 `simulation_selected=True`；未知字段、非法模式和错误类型会被拒绝。路由必须复用长期存活的同一个编排器实例，以保存多轮上下文。

完整字段、响应、会话隔离要求及建议 HTTP 状态映射见 `docs/agent_chat_api_contract.md`。其中 HTTP 状态表是供接入参考的**建议契约**，并非当前路由的已实现行为。公共 `interface/web/server.py` 与 `services.py` 由 SWE 统一修改；当前分支尚无 `POST /api/chat` 路由，因此仍需项目方指定 SWE 接手人完成服务层接入。

编排器以 `(mode, conversation_id)` 隔离历史；同一会话 ID 在不同模式下不会共享上下文，不同会话也彼此独立。`erp`、`online`、`import` 目前均未接入 Agent 工具链：分别返回 `erp_source_unavailable`、`online_source_unavailable`、`import_source_unavailable`，不会调用模型或静默回退到本地模拟数据。现有在线选品流水线会在特定失败路径读回 mock，因此不直接作为 `online` 模式适配器；当前未发现可用的用户导入数据适配器。

## 验证

- 定向离线测试：37 passed；覆盖中文地址完整脱敏、dispatcher 输入/枚举校验、审批等级优先级、工具证据跨轮保留及模式/会话隔离，并复跑 HTTP 适配器和业务结果卡片测试。
- 完整离线回归：1009 passed、1 skipped（DeepSeek live smoke 因未设置 opt-in 和 API key 跳过）。本轮全回归前已显式清除相关环境变量，未发起新的真实 API 调用。
- 已在授权密钥环境中完成一次显式 opt-in 的真实 DeepSeek smoke：1/1 passed；文本-only 对话收到 `pong`，`mode=live`、`is_mock=false`、无工具调用。未执行业务写入。
- 未部署服务器。

## 交付文件

- `src/ecommerce_agent_platform/infrastructure/llm/deepseek_client.py`
- `src/ecommerce_agent_platform/context/agent_orchestrator/`
- `src/ecommerce_agent_platform/context/agent_orchestrator/http_adapter.py`
- `config/agent_chat/`
- `tests/fixtures/agent_chat/`
- `tests/unit/test_agent_chat_orchestrator.py`
- `tests/unit/test_deepseek_client.py`
- `tests/integration/test_agent_chat_module_dispatch.py`
- `tests/integration/test_agent_chat_http_adapter.py`
- `tests/integration/test_agent_chat_deepseek_live.py`
- `docs/agent_chat_api_contract.md`
