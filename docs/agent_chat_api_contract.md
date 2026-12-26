# POST /api/chat 前后端联调契约

## 当前接入状态

前端聊天工作台已经固定向 `POST /api/chat` 发送 JSON，但当前分支的 `interface/web/server.py` 还没有该路由。本文定义 UI 与 SWE 后端适配器之间的字段契约；后端路由、`services.py` 和对 `AgentOrchestrator` 的调用由 SWE 实现。

现有编排器接受 `AgentOrchestrator.handle_turn(user_message=..., conversation_id=..., mode=..., simulation_selected=...)`，并由 `AgentResponse.to_dict()` 生成 UI 响应。当前编排器明确将 `erp`、`online`、`import` 返回为 `mode_not_available`；这些真实数据源仍需后端接入。UI 会原样传递所选模式，不会静默改用模拟数据。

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
    conversation_id=body.get("conversation_id") or None,
    mode=mode,
    simulation_selected=(mode == "mock"),
)
return result.to_dict()
```

`simulation_selected` 只能由 UI 的明确 `mode="mock"` 选择导出为布尔 `true`。`erp`、`online`、`import` 不得因密钥、连接、接口或数据错误而自动变成 `mock`。DeepSeek API 密钥只由服务端读取，不得回传或要求放入请求体。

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

## 会话和模式隔离

- 前端按数据模式独立保存后端返回的 `conversation_id`。切换模式使用该模式自己的 ID；首次进入该模式传 `null`。
- 点击“新对话”会清空所有模式的 ID；不同页面挂载或新会话的首轮也传 `null`，由服务端生成唯一 ID。
- 后端必须以会话 ID 隔离多轮历史，并将会话绑定到创建时的数据模式；同一个 ID 携带不同模式时应拒绝或要求新会话，不得混用上下文或数据源。
- UI 不发送完整历史。编排器只依据会话 ID 取服务端保存的、已脱敏的历史。

## 数据模式行为

| `mode` | UI 当前行为 | 后端接入要求 |
|---|---|---|
| `erp` | 发送 `mode="erp"`，使用独立会话 ID | 调用获授权的教学 ERP 只读数据适配器；未配置或不可用时明确报错，不转用 mock。 |
| `online` | 发送 `mode="online"`，使用独立会话 ID | 调用在线采集适配器；明确来源/更新时间；失败时不转用 mock。 |
| `import` | 发送 `mode="import"`，使用独立会话 ID | 使用当前用户显式导入的数据；失败或无数据时明确提示，不转用 mock。 |
| `mock` | 仅在用户选择“本地模拟”时发送 | `simulation_selected=True`；所有工具和卡片保留模拟标记。 |

## 测试约定

联调至少覆盖：前端 `message` 到编排器 `user_message` 的映射；首轮、同模式续聊、新对话；模式切换后各模式会话 ID 独立；多会话历史互不混合；四种模式均原样传递且错误不静默回退；真实只读业务工具调用产生 `tool_calls`/`result_cards`；模拟来源标记；没有真实业务写入；无 DeepSeek 密钥时返回明确失败。真实 DeepSeek 调用仅在获授权且已配置密钥的环境中运行。
