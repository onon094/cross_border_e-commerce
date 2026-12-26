# POST /api/chat 前后端联调契约

## 当前接入状态

前端聊天工作台已经固定向 `POST /api/chat` 发送 JSON，但当前分支的 `interface/web/server.py` 还没有该路由。本文定义 UI 与 SWE 后端适配器之间的字段契约；后端路由、`services.py` 和对 `AgentOrchestrator` 的调用由 SWE 实现。

现有编排器接受 `AgentOrchestrator.handle_turn(user_message=..., conversation_id=..., mode=..., simulation_selected=...)`，并由 `AgentResponse.to_dict()` 生成 UI 响应。当前编排器将 `erp`、`online`、`import` 返回 `status=mode_not_available`，并分别给出 `erp_source_unavailable`、`online_source_unavailable`、`import_source_unavailable`；这些数据源尚未接入 Agent 工具链。UI 会原样传递所选模式，不会静默改用模拟数据。

## 请求

- 方法与路径：`POST /api/chat`
- 请求与响应类型：`Content-Type: application/json`，`Accept: application/json`
- 请求体：

```json
{
  "message": "查询某个 SKU 的补货建议",
  "conversation_id": null,
  "mode": "mock"
}
```

| 字段 | 类型 | 必需 | 语义 |
|---|---|---:|---|
| `message` | string | 是 | 当前轮用户文本。空白文本由 UI 阻止；服务端仍需校验。 |
| `conversation_id` | string 或 null | 是（首轮为 null） | 后端上一轮返回的会话 ID；首轮传 `null`，续轮在同一数据模式下原样回传。 |
| `mode` | string | 是 | `erp`、`online`、`import`、`mock` 之一；必须保留用户显式选择。 |

### 请求字段映射

UI 使用字段名 `message`；后端适配器必须将该值作为 `user_message` 参数传入编排器，而不是把请求键名直接传给编排器：

```python
body = parse_json_object(request_body)
mode = body["mode"]
result = orchestrator.handle_turn(
    user_message=body["message"],
    conversation_id=body.get("conversation_id"),
    mode=mode,
    simulation_selected=(mode == "mock"),
)
return result.to_dict()
```

只接受 `message`、`conversation_id`、`mode` 三个字段；未知字段（包括请求方自行传入的 `simulation_selected`）应以 `400` 拒绝。`conversation_id` 仅允许字符串或 `null`；空字符串必须保留并交由编排器拒绝，不能被转换为新会话。`simulation_selected` 只能由 UI 的明确 `mode="mock"` 选择导出为布尔 `true`。`erp`、`online`、`import` 不得因密钥、连接、接口或数据错误而自动变成 `mock`。DeepSeek API 密钥只由服务端读取，不得回传或要求放入请求体。路由须复用同一个长期存活的 `AgentOrchestrator` 实例，才能保留服务端多轮历史。

## 响应

正常对话、澄清、模式不可用及编排器可识别的供应商错误，都应返回 JSON；响应的业务字段采用 `AgentResponse.to_dict()`：

```json
{
  "status": "completed",
  "reply": "已完成分析。",
  "text": "已完成分析。",
  "conversation_id": "server-issued-session-id",
  "mode": "mock",
  "is_mock": true,
  "tool_calls": [],
  "result_cards": [],
  "sources": [],
  "missing_fields": [],
  "follow_up_question": null,
  "updated_at": "2026-12-26T00:00:00+00:00",
  "completeness": "complete",
  "approval_status": "not_requested",
  "error_code": null
}
```

上例只展示主要字段。工具调用对象至少包括 `name`、`arguments`、`status`、`result`、`sources`、`updated_at`、`approval_status` 和 `mode`。结果卡片至少包括 `title`、`status`、`fields`、`sources`、`updated_at`、`completeness`、`approval_status`、`is_mock` 和 `mode`。响应中的 `conversation_id` 是首轮创建会话后的续聊依据。

HTTP/JSON 输入错误沿用服务端统一错误外壳：`{"status":"error","error":"<code>","message":"<readable message>"}`。DeepSeek 配置或网络错误必须保留明确错误类别；不能伪造正常回答。前端会将带有 `error` 的响应显示为错误状态，不生成虚构结果卡片。

**建议契约（尚非已部署路由行为）**：路由可按稳定错误码映射 HTTP 状态；响应体仍保留 `AgentResponse.to_dict()` 的 `status` 与 `error_code`。当前分支尚无 `/api/chat` 路由，最终状态码由 SWE 接入时确认：

| HTTP 状态 | 适用情况 |
|---|---|
| `200` | 已完成、建议、澄清等有效编排响应 |
| `400` | JSON/字段校验、输入、模式或会话 ID 无效 |
| `409` | 业务工具要求先明确选择模拟模式 |
| `422` | 注入拦截、非法工具调用、参数或地址安全拦截 |
| `502` | DeepSeek 网络、HTTP 或响应格式失败 |
| `503` | DeepSeek 密钥缺失，或指定的数据源不可用 |
| `504` | DeepSeek 请求超时 |

## 会话和模式隔离

- 前端按数据模式独立保存后端返回的 `conversation_id`。切换模式使用该模式自己的 ID；首次进入该模式传 `null`。
- 点击“新对话”会清空所有模式的 ID；不同页面挂载或新会话的首轮也传 `null`，由服务端生成唯一 ID。
- 后端必须以 `(mode, conversation_id)` 隔离多轮历史；即使客户端错误地在两个模式复用同一 ID，也必须读取不同的历史分区，绝不混用上下文或数据源。当前编排器已按此复合键保存上下文。
- UI 不发送完整历史。编排器只依据复合会话键读取服务端历史；同一会话可保留经 fail-closed 脱敏的最小工具结果、来源、更新时间与审批状态供后续追问使用，不保存原始工具参数或买家 PII。若工具证据无法可靠脱敏，则不纳入后续历史。

## 数据模式行为

| `mode` | UI 当前行为 | 后端接入要求 |
|---|---|---|
| `erp` | 发送 `mode="erp"`，使用独立会话 ID | 仓库存在只读 ERP 商品查询适配器，但尚未接入 Agent 工具链；当前明确返回 `erp_source_unavailable`，不发起 ERP 请求、不转用 mock。 |
| `online` | 发送 `mode="online"`，使用独立会话 ID | 选品流水线有 Amazon/Google Trends 网络 provider，但当前流水线在演示关键词失败时会回读 mock，不能直接作为本模式后端；在严格无回退适配完成前返回 `online_source_unavailable`。 |
| `import` | 发送 `mode="import"`，使用独立会话 ID | 当前没有可用的用户导入数据适配器；返回 `import_source_unavailable`，不转用 mock。 |
| `mock` | 仅在用户选择“本地模拟”时发送 | `simulation_selected=True`；所有工具和卡片保留模拟标记。 |

## 测试约定

联调至少覆盖：前端 `message` 到编排器 `user_message` 的映射；首轮、同模式续聊、新对话；模式切换后各模式会话 ID 独立；多会话历史互不混合；四种模式均原样传递且错误不静默回退；真实只读业务工具调用产生 `tool_calls`/`result_cards`；模拟来源标记；没有真实业务写入；无 DeepSeek 密钥时返回明确失败。真实 DeepSeek 调用仅在获授权且已配置密钥的环境中运行。
