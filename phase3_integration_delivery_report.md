# 三期四线集成交付报告

- 角色：集成（SWE 公共入口接线）
- 集成分支：`integration/phase3-demo`
- 基线：`feat/mvp-integration-demo` @ `96dab7b0ffc041b1f15aac85a7b06699f01c94a5`
- 运行环境：Python 3.10.22
- 启动：`PYTHONPATH=src python -X utf8 run_web_demo.py`，默认 `http://127.0.0.1:8508/`
- 本报告区分 **离线自动化测试**、**本机 HTTP 实测**、**真实外部验证**。未部署服务器，未推送 `main` / `feat/mvp-integration-demo` / 各功能分支，未做真实业务写入。

集成实现提交：`f08efaa04b355fffd1bbcb9a25da3a48acb5161c`。最终分支 SHA 见文末。

## 1. 合并记录

开工前已 fetch 四条功能分支。按各分支当时最新提交做 `--no-ff` 合并，无文本冲突。

| 工作线 | 分支 | 合并的完整 SHA | 说明 |
|---|---|---|---|
| AGY | `feat/erp-data-layer` | `55a8be1a812c12d884cca58c32b3a3a5137fe9e7` | 与任务书核对值一致 |
| Muse | `feat/online-product-research` | `04067ffd7ffd2b39ba57cb34e5bf594b747739dd` | 比任务书核对时的 `c939f46` 更新；该提交已恢复 `_display_text` / `competitor_display_rows` |
| SWE | `feat/module-data-integration` | `1ca58583fca61ca4699281f78a4f71abba1b089d` | 与任务书核对值一致 |
| Cue | `feat/deepseek-agent-workbench` | `49997008c1ee1b326df30ca9861e2e80edc26cc3` | 比 Codex 四线复验时的 `1581a42` 更新 |

合并提交：

- `06d21fc` merge AGY
- `6daa307` merge Muse
- `386e99a` merge SWE
- `9f668aa` merge Cue

未提交任务附件 `01-task.md` / `02-three-line-review.md` / `03-four-line-review.md`。

## 2. 集成改动摘要

### 2.1 对话入口

- 挂载 `GET /chat/`、`/chat/index.html`、`chat.css`、`chat.js`
- 新增 `POST /api/chat`：把前端 `message` / `conversation_id` / `mode` 映射到 `handle_turn(user_message=..., conversation_id=..., mode=...)`，返回 `to_dict()`
- 首页导航与顶栏增加「对话工作台」入口
- 会话按 `user_id + mode + conversation_id` 隔离；切换模式时前端重置 `conversation_id`

### 2.2 数据层 / 选品 / 导入

- 启动时装配 `DataService(erp_client=..., sqlite_store=...)` 并 `register_data_service`
- 未配置 ERP 时仍注册无客户端的 DataService；`erp` 模式明确失败，不自动切 mock
- 不再把 AGY 的 `get_json` / `read_dataset` 客户端直接当作 SWE 的 `get(path, params)` 接口
- `registry.get_data_service()` 不再自动构造缺少客户端的 `DataService()`
- 网关把内部码 `erp_client_missing` 映射为对外码 `erp_client_unconfigured`，未放宽原测试断言
- Web 选品按 `mode` 分发：`online` 走 Muse `handle_online_research`，不携带演示默认价格/评分
- 供应链请求补传 `mode`；`erp` 不可用时返回错误，不生成模拟草稿
- 报表导入沿用 SWE 既有 `/api/module-data/import`，同一文件重复导入不重复入账
- 根依赖增加 `pytrends`（Muse 交付要求）；本次实测时运行环境尚未安装该包

### 2.3 对话调度与五模块

- 默认 `AgentOrchestrator` 仍保持 Cue 原门控：未启用外部模式时，`erp/online/import` 返回 `mode_not_available`，既有单测不改
- Web 对话启用 `external_modes=True`：`mock` 仍须用户显式选择；`erp/online/import` 调用已接入读取服务，失败明确报错，不回退模拟
- 五个白名单工具均可经 `/api/chat` → 编排器 → 业务模块调用；采购/广告调整仍只出建议

### 2.4 保留项

- 保留 SC-01、PR-01、PR-02、PF-01～PF-04
- 保留 Muse 已恢复的 `_display_text`、`competitor_display_rows` 及原集成测试导入
- HTTPS 证书与主机名校验保持开启；未配置 `ERP_CA_BUNDLE` 时不关闭校验
- 密钥只从环境变量读取，未写入代码、前端、日志或本报告

## 3. 离线自动化测试

命令：

```bash
PYTHONPATH=src python -X utf8 -m pytest -q
```

环境：Python 3.10.22；测试前移除 `DEEPSEEK_API_KEY` 与 ERP 凭据；`NO_PROXY=localhost,127.0.0.1`。

结果：**1087 passed, 1 skipped**。跳过项为 `tests/integration/test_agent_chat_deepseek_live.py`（无密钥，按设计跳过）。

覆盖包括：

- 原三线集成文件 `tests/integration/test_mvp_three_line_integration.py` 10 项通过（竞品表函数可导入）
- SWE 错误码用例 `test_erp_without_client_returns_clear_error` 通过，对外码为 `erp_client_unconfigured`
- Cue 编排、脱敏、模拟门控、非法工具、超时不回退
- 新增 `tests/integration/test_phase3_integration.py`：`/chat/`、`POST /api/chat`、五模块模拟调度、online 选品分发、ERP 补货不回退 mock、错误码映射、导入模板

未删除或放宽既有测试。

## 4. 本机 HTTP 实测

已启动真实进程：`PYTHONPATH=src python -X utf8 run_web_demo.py --port 8508 --host 127.0.0.1`。以下均为对本机 `http://127.0.0.1:8508` 的实际 HTTP 请求，不是只跑单元测试。

| 请求 | HTTP | 结果摘要 |
|---|---|---|
| `GET /` | 200 | 首页含「对话工作台」入口 |
| `GET /chat/`、`/chat/index.html`、`chat.css`、`chat.js` | 200 | 对话静态资源可访问 |
| `POST /api/product-research` mock | 200 | `is_mock=true`，最高可接受采购价 `9.00` |
| `POST /api/supply-chain/replenishment` mock | 200 | `status=ok`，`is_mock=true`，可生成模拟草稿 |
| `GET /api/profit-reconciliation?dataset=normal&currency=USD` | 200 | 贡献利润 `1499.25`，模拟 |
| `GET /api/advertising-operations?mode=mock` | 200 | 走 `context.advertising_operations` |
| `GET /api/customer-service?mode=mock` | 200 | 走 `CustomerService`，工单 6 条 |
| `POST /api/supply-chain/replenishment` `mode=erp&sku=white` | 200 | `status=error`，`is_mock=false`，`draft=null`，`erp_client_unconfigured` |
| `GET /api/advertising-operations?mode=erp` | 200 | 错误并阻断建议，不切 mock |
| `GET /api/profit-reconciliation?mode=erp` | 200 | 错误并阻断建议 |
| `GET /api/v1/sales-report?mode=erp` | 200 | `erp_client_unconfigured`，`is_mock=false` |
| `POST /api/product-research` `mode=erp` | 200 | `mode_not_applicable`，不使用模拟选品结果 |
| `POST /api/chat` `mode=mock` | 200 | `missing_api_key`，无工具调用，未生成模拟答复 |
| `POST /api/chat` `mode=erp` | 200 | `missing_api_key`，`mode=erp`，`is_mock=false` |
| `POST /api/module-data/import` 同一订单 CSV 两次 | 200 | 第一次写入 2 行，第二次 `imported=0`、`duplicates=2` |
| `GET /api/module-data/read?dataset=sales_orders&mode=import` | 200 | 2 行，`mode=import`，`is_mock=false` |

页面抽查：首页可见对话入口与数据模式选择；`/chat/` 可打开对话工作台，默认模式为教学 ERP。

说明：本机 HTTP 的五模块对话端到端（模拟 DeepSeek 指令调用真实业务模块并返回来源）在离线集成测试中通过；本机真实进程因未配置 `DEEPSEEK_API_KEY`，`POST /api/chat` 按设计返回密钥缺失。

## 5. 真实外部验证

本节只记录实际发生的外部访问，不把离线通过写成联调成功。

### 5.1 教学 ERP

- 环境中无 `ERP_BASE_URL` / `ERP_APP_ID` / `ERP_APP_SECRET` / `ERP_CA_BUNDLE`
- **未做教学 ERP 只读联调，不能记为 ERP 成功**
- 未配置时接口返回明确错误，未关闭证书校验，未自动切 mock

### 5.2 DeepSeek

- 环境中无 `DEEPSEEK_API_KEY`
- 离线用例 `test_agent_chat_deepseek_live.py` 跳过
- 本机 `POST /api/chat` 返回 `missing_api_key`
- **未做真实 DeepSeek 对话，不能记为模型调用成功**

### 5.3 美国站在线采集（一次真实尝试）

对本机服务调用 `POST /api/product-research`，`mode=online`，`keyword=pet water fountain`，`marketplace=US`：

- Amazon：本次返回成功，样本非模拟（`simulated=false`），采集时间 `2026-12-26T08:54:24+00:00`
- Google Trends：HTTP 429（可能限流）；当时 `pytrends` 未安装
- 整体：`status=error`，`completeness=partial`，`is_mock=false`，建议「待核实」
- 未填模拟数据，未给出「谨慎」类经营建议
- **不能记为在线选品完整成功**；单源失败按既定口径停止建议

未绕过限流、验证码或证书校验。

### 5.4 知识库

- 未配置 `KNOWLEDGE_API_KEY` / `DATA_LAB_API_KEY`
- **未做线上知识库检索**

## 6. 未完成项与限制

1. 教学 ERP 实网只读联调待凭据与可信 CA 到位后进行
2. 真实 DeepSeek 多轮对话待配置服务端密钥后进行
3. Google Trends 本次 429，在线选品尚未取得双源成功
4. 接口 18–26 字段仍待 ERP 实测核对
5. 教学 ERP 无客户消息接口；非 mock 客服消息仍依赖导入
6. 非 mock 利润 CSV 导出当前拒绝，避免导出与页面来源不一致；模拟模式导出保持原行为
7. 本轮不部署服务器

## 7. 安全边界

- 不调用采购创建、提交或下单接口
- 不真实投放广告、改价、发消息或退款
- 失败不回退模拟；模拟仅在用户主动选择后出现并标注
- 未写入任何密钥

## 8. 最终 SHA

- 集成实现提交：`f08efaa04b355fffd1bbcb9a25da3a48acb5161c`
- 本报告补记后的分支最终 SHA 以推送后的 `integration/phase3-demo` HEAD 为准，验收时请直接读取远端完整 SHA。
