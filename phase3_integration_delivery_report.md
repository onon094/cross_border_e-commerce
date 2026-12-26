# 三期四线集成交付报告

- 角色：集成
- 集成分支：`integration/phase3-demo`
- 基线：`feat/mvp-integration-demo` @ `96dab7b0ffc041b1f15aac85a7b06699f01c94a5`
- 运行环境：Python 3.10.22
- 启动：`PYTHONPATH=src python -X utf8 run_web_demo.py`，默认 `http://127.0.0.1:8508/`
- 本报告区分 **离线自动化测试**、**本机 HTTP 实测**、**真实外部验证**。未部署服务器，未推送 `main` / `feat/mvp-integration-demo` / 各功能分支，未做真实业务写入。
- 本轮为 Codex 对 `2f78cedaf1e8417e7bb6e7a4798bfb72c7075ea5` 验收后的集中返修。未提交验收附件。

本轮返修提交：`80af581ba2425bf1c8696214a049b39670684b70`。最终分支 SHA 见文末。

## 1. 合并记录

### 1.1 首次集成

| 工作线 | 分支 | 合并的完整 SHA |
|---|---|---|
| AGY | `feat/erp-data-layer` | `55a8be1a812c12d884cca58c32b3a3a5137fe9e7` |
| Muse | `feat/online-product-research` | `04067ffd7ffd2b39ba57cb34e5bf594b747739dd` |
| SWE | `feat/module-data-integration` | `1ca58583fca61ca4699281f78a4f71abba1b089d` |
| Cue | `feat/deepseek-agent-workbench` | `49997008c1ee1b326df30ca9861e2e80edc26cc3` |

### 1.2 本轮补合（先 fetch，再 `--no-ff`）

| 工作线 | 分支 | 合并的完整 SHA | 说明 |
|---|---|---|---|
| AGY | `feat/erp-data-layer` | `32681a4d81f783dd6a7d1c797fe739a32e5a02d5` | 无文本冲突；统一 `erp_client_unconfigured` |
| Cue | `feat/deepseek-agent-workbench` | `00810dde27084f442f39091b1ffe803a26a334bc` | `orchestrator.py`、`static/chat/chat.js` 冲突已手工合并 |

Cue 冲突处理：保留集成版 `external_modes` 与 `user_id + mode + conversation_id` 隔离；采用新版 `erp/online/import_source_unavailable`、请求字段校验和 HTTP 状态码；前端改为按模式保存会话 ID 与记录，并继续展示错误。未整文件覆盖。

Muse / SWE 本轮 fetch 后仍为 `04067ffd7ffd2b39ba57cb34e5bf594b747739dd`、`1ca58583fca61ca4699281f78a4f71abba1b089d`，无更新提交。

## 2. 本轮返修

### 2.1 P0 对话失败后禁止经营建议

- 工具失败或 `recommendations_blocked=true` 时，服务端不再把模型的“建议立即补货999件”作为 `completed` 返回。
- 单工具失败：返回 `status=error`、`error_code=data_read_failed`、缺项与确定性说明。
- 多工具部分失败：返回 `pending_verification` / `partial_data_failure`，只陈述可核实事实。
- 失败轮次不把无依据建议写入后续会话历史。
- 回归：`test_chat_erp_failure_blocks_model_recommendation`、`test_chat_import_failure_blocks_model_recommendation`、`test_chat_partial_tool_failure_shows_only_verifiable_facts`。

### 2.2 P0 供应链实际输入

- 仅 mock 使用白色/红色演示 T 恤与 `US-FBA-01`。
- ERP / 导入通过 `GET /api/supply-chain/catalog` 从有效库存选择店铺、仓库、SKU；目录为空或未选择时提示，不回退演示预设。
- ERP 补货不再把 `sku=white` 映射成演示 SKU。
- 预算必须由用户提供，来源记为 `user_input`；安全天数优先取用户输入，否则取 `erp:products.safety_days`，都没有则停止，不默认 7 天。
- 离线用 FakeDataService 验证第三 SKU `SKU-THIRD-01`、仓库 `EU-FBA-02`、店铺 `store-B`。
- 本机 HTTP 导入库存后，目录出现 `store-B` / `EU-FBA-02` / `SKU-THIRD-01`，补货请求回显该 SKU，且 `is_mock=false`、无草稿。

### 2.3 P1 请求契约

- `POST /api/chat` 只接受 `message`、`conversation_id`、`mode`。
- 缺 `mode`、未知字段、仅传 `simulation_selected=true` 均返回 HTTP 400。
- 缺密钥返回 HTTP 503 `missing_api_key`。
- 前端继续把带 `error` 的响应显示为错误，不生成虚构卡片。

## 3. 离线自动化测试

```bash
PYTHONPATH=src python -X utf8 -m pytest -q
```

环境：Python 3.10.22；移除 `DEEPSEEK_API_KEY` 与 ERP 凭据；`NO_PROXY=localhost,127.0.0.1`。

结果：**1104 passed, 1 skipped**。跳过项为真实 DeepSeek 冒烟测试。

未删除或放宽既有测试。保留 SC-01、PR-01、PR-02、PF-01～PF-04，以及 Muse 竞品表函数与原集成测试导入。

## 4. 本机 HTTP 实测

已重新启动真实进程：`PYTHONPATH=src python -X utf8 run_web_demo.py --port 8508 --host 127.0.0.1`。

| 请求 | HTTP | 结果摘要 |
|---|---|---|
| `GET /` | 200 | 含对话入口；供应链脚本改为目录选择，不再写死 `US-FBA-01` |
| `GET /chat/`、`chat.js` | 200 | 对话页可访问 |
| `POST /api/chat` mock 无密钥 | 503 | `missing_api_key`，未生成模拟答复 |
| `POST /api/chat` 仅 `simulation_selected=true` | 400 | `unknown_request_field` |
| `POST /api/chat` 缺 mode | 400 | `invalid_mode` |
| `POST /api/chat` mock 带未知字段 | 400 | `unknown_request_field` |
| `POST /api/supply-chain/replenishment` `mode=erp&sku=white` | 200 | `erp_client_unconfigured`，`is_mock=false`，未映射演示 SKU |
| `GET /api/supply-chain/catalog?mode=erp` | 200 | ERP 未配置，目录失败，不返回演示 SKU |
| `GET /api/supply-chain/catalog?mode=mock` | 200 | 仅 mock 返回演示预设 |
| 导入第三 SKU 库存后 `GET /api/supply-chain/catalog?mode=import` | 200 | 含 `store-B`、`EU-FBA-02`、`SKU-THIRD-01` |
| `POST /api/supply-chain/replenishment` import 第三 SKU | 200 | 回显 `SKU-THIRD-01`，`pending_verification`，无草稿 |
| mock 选品 / 补货 | 200 | 模拟模式仍可演示 |
| mock 利润 | 200 | 贡献利润 `1499.25`，`is_mock=true`，本轮观察为 `pending_verification` |

本机真实进程无法注入模型替身，因此“模型回复建议立即补货999件”的反例在离线 HTTP 集成测试中复现并验证，不记为本机真实模型证据。

## 5. 真实外部验证

只记录实际发生的外部访问。

### 5.1 教学 ERP

- 无 `ERP_BASE_URL` / `ERP_APP_ID` / `ERP_APP_SECRET` / `ERP_CA_BUNDLE`
- **未做教学 ERP 只读联调，不能记为 ERP 成功**
- 未关闭证书校验，未自动切 mock

### 5.2 DeepSeek

- 无 `DEEPSEEK_API_KEY`
- **未做真实模型调用外部数据的端到端对话，不能记为成功**
- 本机 `POST /api/chat` 返回 `missing_api_key`

验收要求的“真实模型调用外部数据”证据因此缺席，原因是凭据不可用，不是用模拟结果代替。

### 5.3 美国站在线采集（本轮再次真实尝试）

`POST /api/product-research`，`mode=online`，`keyword=pet water fountain`，`marketplace=US`，时间 `2026-12-26T09:15:40+00:00`：

- Amazon：HTTP 503
- Google Trends：HTTP 429；`pytrends` 仍未安装
- 整体 `status=error`，`completeness=missing`，`is_mock=false`，建议「待核实」
- **不能记为在线选品成功**

### 5.4 知识库

- 未配置知识库密钥，**未做线上检索**

## 6. 未完成项与限制

1. 教学 ERP 实网只读联调待凭据与可信 CA
2. 真实 DeepSeek 调用外部数据的端到端证据待密钥
3. 本轮 Amazon 503、Google Trends 429，在线选品未成功
4. 导入模式补货在仅有库存时仍缺销量/在途/报价，返回待核实，不生成草稿
5. 非 mock 利润 CSV 导出仍拒绝，避免与页面来源不一致
6. 本轮不部署服务器

## 7. 安全边界

- 不调用采购创建、提交或下单接口
- 不真实投放广告、改价、发消息或退款
- 失败不回退模拟；模拟仅在用户主动选择后出现并标注
- HTTPS 证书校验保持开启
- 未写入任何密钥

## 8. 最终 SHA

- 本轮返修提交：`80af581ba2425bf1c8696214a049b39670684b70`
- 报告补记后的最终 SHA 以推送后的 `integration/phase3-demo` HEAD 为准，验收时请直接读取远端完整 SHA。
