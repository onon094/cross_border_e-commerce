# 04-B-7 · Muse 交付（用户端前端 /chat/）

- 基线：`integration/04b7-baseline` @ `e4a4d509841740c79d3020c78f6bc08a394568d0`
- 开发分支：`feat/04b7-chat-ui`
- 功能提交 SHA：`522369ee4c622ba220e4c9189816989b2cbd4f00`（本报告 SHA 更新为其后一提交，分支头以 GitHub 为准）
- 说明：CUE 项目梳理报告尚未就绪，按用户 2026-12-27 指令「你这边开始工作」先行开发；AGY、MUSE 梳理已完成且 SHA 一致。

## 改动文件（仅 chat 前端 + 自有测试 + 本报告）

| 文件 | 类型 |
|---|---|
| `src/ecommerce_agent_platform/interface/web/static/chat/chat.js` | 覆盖基线（在基线 774 行版上增量修改，保留 mount/renderSources/renderTool/renderCard 等全部既有函数） |
| `src/ecommerce_agent_platform/interface/web/static/chat/chat.css` | 覆盖基线（仅文件尾追加新样式，未改既有规则） |
| `tests/unit/test_04b7_MUSE_chat_ui.py` | 新增 |
| `04-B-7-MUSE-交付.md` | 新增（本报告） |

未改后台、接口、共享契约、其他模块；未推 main/集成分支；未强推。`index.html` 未动。

## 实现内容

1. **正文安全渲染**：新增纯函数 `parseRichText`（已导出）+ `renderRichText`，回复正文 `**加粗**` 与 Markdown 表格渲染为 DOM（createElement+textContent）；脚本标签/事件属性等注入文本原样以文本显示；全文件仍无 innerHTML；普通换行保留（pre-wrap）。
2. **原始 JSON 折叠**：每条回复（含错误路径）底部 `<details class="ac-raw-json">` 折叠脱敏后原始 payload，默认收起。
3. **ERP 状态**：服务状态面板新增配置/实测两行 + 手动刷新，页面加载即 GET `/api/erp/status`。字段按基线 `bootstrap.erp_bootstrap_status` 真实返回对接：`configured/category/missing_env_vars/endpoint_count/last_probe{status,steps[]}`。配置已就绪但 `last_probe=null` 显示「尚未实测（配置状态不代表已联网）」；接口失败/网络不可达显示「ERP 状态接口不可达」，不把 configured 当连通。
4. **错误区分**：HTTP 200 且 `status=error/stop` 且有正文/卡片时走正常渲染 + 红色「业务失败」横幅（业务卡片优先，不当网络错误）；`completeness=partial` 显示「部分分页」横幅 + 既有已读范围；缺字段沿用既有缺失提示；fetch 抛错文案明确「网络不可达」+ 重试提示、不自动切模拟。来源与工具记录展示保留。

## 脱敏回放核验（真实 vs 回放）

- 以下均为**脱敏回放**（fixture 假 fetch，无真实 SKU/店铺/凭据，未连真实 ERP/DeepSeek）：零库存卡片（加粗+表格）、店铺缺失（store_id 缺失提示）、利润 400 业务失败（横幅+工具记录保留）、广告分页 partial（50/230 已读范围）。
- 回放页与截图（云端 Chromium headless，未提交仓库）：`~/workspace/04b7-chat-ui/replay/replay.html`、`replay/desktop.png`（1280 宽）、`replay/narrow-390.png`（390 宽）。桌面截图已人工核看四场景与 ERP 两行状态正确。
- 真实验证未做：云端无法在本机 127.0.0.1:8523 运行，未声称跑过；真实 ERP/DeepSeek 连通待本机验收。

## 测试

- 先复现：新增测试在基线代码上 5 failed / 2 passed（富文本、JSON 折叠、ERP 状态、错误区分、JS 逻辑缺失）。
- 修复后：`pytest -q tests/unit/test_04b7_MUSE_chat_ui.py` → **7 passed**（含 node 实测 parseRichText 加粗/表格/注入纯文本；环境有 node v24）。
- 未跑项：全仓库全量回归云端无完整仓库无法运行，待 Codex/本机在工作区执行；既有 chat 相关测试未在云端复跑，改动为增量且保留既有函数与文案契约。

## 本机验证步骤（供用户/Codex，8523，不动 8519）

```powershell
cd C:\Users\Windows\Desktop\跨境电商\ecommerce_agent_platform_04B7_MUSE
git fetch origin; git checkout feat/04b7-chat-ui; git merge --ff-only origin/feat/04b7-chat-ui
D:\Anaconda\Anaconda3\envs\ecommerce_agent\python.exe -X utf8 -m pytest -q tests/unit/test_04b7_MUSE_chat_ui.py
# 以独立临时 SQLite、127.0.0.1:8523 启动后打开 /chat/，核：ERP 两行状态、零库存/店铺缺失/利润400/广告分页、加粗表格、JSON 折叠、桌面与窄屏
```

## 未通过项 / 风险

- CUE 梳理未就绪先行，文件归属冲突如有交 Codex 协调。
- 真实数据下卡片字段形态与回放 fixture 可能有差异，利润 400 的真实 HTTP 语义（400 vs 200 业务失败）两种路径前端均已覆盖，待本机实测确认实际走哪条。
- 全量回归与 8523 实机截图待本机补。

## 正式第二阶段补充（2026-12-27，三方梳理齐备后）

- 三方（AGY/CUE/MUSE）第一阶段梳理报告已全部就绪，首行基线 SHA 均为 `e4a4d509841740c79d3020c78f6bc08a394568d0`，正式进入第二阶段并行开发（8523，不动 8519）。
- **Bug 修复（第 1 项）**：`chat.js` 原 `errorMessage` 用 `/network|网络/` 正则匹配后端 error_code/message，把后端 JSON 业务错误（如 `erp_network_error`、「ERP 网络连接失败」）误显示为「对话服务当前不可达：网络连接中断」。修复：抽纯函数 `classifyChatFailure`（已导出）——后端已返回 JSON（payload 对象或已收到响应）一律判业务错误，保留后端 message 与 error_code（submit 路径改为优先读 `payload.error_code`）、来源与工具记录；仅 fetch reject 或 `navigator.onLine===false` 且无后端响应时判网络不可达；fetch abort/超时单独判超时。业务错误标题统一「业务失败」并附错误码。
- **先复现后修复**：新增 2 项回归测试（源码契约 + node 实测 classifyChatFailure 五场景：后端 502/200 含 network 字样判 business、fetch reject 判 unreachable、离线判 unreachable、abort 判 timeout），修复前 2 failed / 7 passed，修复后全部 **9 passed**。
- **复核 2-5 项不回退**：200 业务失败横幅、partial 已读范围、缺字段统一提示、网络不可达区分、/api/erp/status 配置与实测分开、加粗/表格安全渲染（仍无 innerHTML）、零库存/店铺缺失/利润 400/广告分页卡片、原始 JSON 折叠，均在脱敏回放中复核；回放新增第 5 场景 `erp_network_error`（HTTP 502 后端 JSON）显示「业务失败」+错误码，桌面 1280 与窄屏 390 截图已重截并人工核看（云端 replay/，未提交仓库）。
- 未跑项不变：全仓库全量回归与本机 127.0.0.1:8523 实机云端无法运行，未声称跑过，待 Codex/本机按上文步骤验证。
