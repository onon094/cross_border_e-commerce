# 三期 DeepSeek 对话工作台交付报告

## 完成内容

在 `infrastructure/llm` 新增基于标准库 `urllib` 的 DeepSeek Chat Completions 客户端；读取 `DEEPSEEK_API_KEY`、可选 `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL`，采用 HTTPS，并对缺少密钥、超时、网络、HTTP 和响应格式错误返回独立状态。调用失败不自动生成模拟答复。

在 `context/agent_orchestrator` 新增多轮工具调用编排、严格五模块 allowlist、工具参数校验、注入拦截、买家信息脱敏、跨模块调用和 UI 数据契约。每条工具事件提供调用名、参数、结果、来源、更新时间、模拟标记和审批状态；响应 `to_dict()` 可直接转为 JSON，并带 `reply`、`tool_calls`、`result_cards`、`sources`、`missing_fields`、`follow_up_question`、`conversation_id` 等工作台字段。对话上下文按进程内会话 ID 保存，仅保留脱敏文本。

## 五模块安全调用边界

- 供应链：列出演示快照或调用既有补货计算器生成建议；此 dispatch 不创建采购单/草稿、不提交审批、不下单。
- 选品：调用既有九步流水线，固定 `online=False`；只有显式选择 `mode="mock"` 才读取本地模拟数据。
- 利润对账：调用既有 `ProfitReconciliationService.analyze`，限定 `normal` / `missing` 本地数据集。
- 广告：调用既有诊断函数；变更请求只调用 `propose_change`，结果标为 `suggestion_only` / `not_submitted`，不触碰广告账户。
- 客服：调用既有工单分析、退货指标和分群；客服消息仅生成已有模块的草稿，不发送消息、不执行退款。

买家邮箱、电话、地址在模型请求、对话历史、工具参数和返回结果中脱敏；带 `SKU`、`ASIN`、订单/工单等明确标签的数字标识会保留。侦测到权限绕过/立即退款类提示注入时会在调用模型和工具前拦截。必填信息缺失时返回澄清问题；不在 allowlist 的工具（包括退款、消息发送）会被拒绝。

## 独立审查后的安全加固

日本格式地址及带标签的地址字段会被脱敏；字典键和值、工具来源标签也会递归脱敏。若当前消息、历史、工具参数或工具结果中仍有无法可靠处理的地址样式，工作台会在向模型继续传递前 fail-closed，并只返回通用安全提示。`simulation_selected` 仅接受布尔值；字符串 `"false"` 等非布尔值不会启用模拟模式。跨模块结果中只要存在客服 `pending_human_review`，最终审批状态就保留人工复核要求。

## UI 对接约定

聊天请求可将 UI 的 `message`、`conversation_id`、`mode` 传给 `AgentOrchestrator.handle_turn(...)`，再调用 `AgentResponse.to_dict()` 返回 JSON。当前 `mock` 是唯一可运行的业务数据模式；`erp`、`online`、`import` 尚未接入，会返回 `mode_not_available` 且不切换到模拟数据。DeepSeek key 缺失时返回 `missing_api_key`；超时/网络错误也分别返回，不切换模式。

## 验证

- 安全定向测试：19 passed；覆盖合成日本地址脱敏与 fail-closed、字典键/来源标签脱敏、模拟选择类型校验和跨模块审批状态。
- 相关测试：26 passed，1 skipped；完整离线回归：991 passed，1 skipped，共 992 项。DeepSeek API key 在运行前已移除，真实对话测试跳过；未发起真实 API 调用。
- 本轮未部署服务器。

## 交付文件

- `src/ecommerce_agent_platform/infrastructure/llm/deepseek_client.py`
- `src/ecommerce_agent_platform/context/agent_orchestrator/`
- `config/agent_chat/`
- `tests/fixtures/agent_chat/`
- `tests/unit/test_agent_chat_orchestrator.py`
- `tests/unit/test_deepseek_client.py`
- `tests/integration/test_agent_chat_module_dispatch.py`
- `tests/integration/test_agent_chat_deepseek_live.py`
