# SWE 第三阶段数据接入交付报告

基线：`feat/mvp-integration-demo` @ `96dab7b0ffc041b1f15aac85a7b06699f01c94a5`  
开发分支：`feat/module-data-integration`  
演示日期：2026-12-29  
范围：新版 Web 的广告 / 客服接线、教学 ERP 只读适配、Excel/CSV 导入、数据模式与来源标注。

本报告区分 **离线自动化测试** 与 **尚未完成的线上联调**。未登录教学 ERP，未调用采购写入接口，未部署。

## 1. 变更文件

### 新增

- `src/ecommerce_agent_platform/infrastructure/imports/`：CSV/XLSX 解析、校验、幂等入库、模板
- `src/ecommerce_agent_platform/interface/web/adapters/`：信封、金额读取、分页、规范化、网关、知识库客户端、测试替身
- `src/ecommerce_agent_platform/interface/web/module_data.py`：利润 / 广告 / 客服按数据模式取数并调用既有业务模块
- `config/module_data/`：非机密配置与导入列定义
- `tests/fixtures/module_data/`：离线夹具与导入样例
- `tests/unit/test_module_data_*.py`、`tests/integration/test_module_data_*.py`
- `module_data_delivery_report.md`

### 修改（SWE 共享文件，仅必要改动）

- `src/ecommerce_agent_platform/interface/web/server.py`
- `src/ecommerce_agent_platform/interface/web/services.py`
- `src/ecommerce_agent_platform/interface/web/static/index.html`

未修改其他团队目录：`infrastructure/erp/`、`infrastructure/database/`、`context/product_research/`、`interface/web/research_online.py`、`infrastructure/llm/`、`context/agent_orchestrator/`、`interface/web/static/chat/`。五个既有业务模块、审批规则、旧 Streamlit 入口，以及 SC-01 / PR-01 / PR-02 / PF-01～PF-04 均保持原样。

## 2. 接口合同

### 2.1 数据模式

| 模式 | 含义 |
|---|---|
| `mock` | 仅当用户明确选择。结果 `is_mock=true`，页面标注模拟 |
| `erp` | 老师提供的**教学 ERP**，不是商家正式领星账号 |
| `import` | 用户上传的 Excel/CSV |
| `online` | Amazon / Google Trends。本轮利润 / 广告 / 客服不适用，返回错误，不切 mock |

失败时返回 `status=error` 并停止经营建议，**绝不自动切换到 mock**。不同模式的存储与计算隔离。

### 2.2 统一信封

```json
{"status":"ok","data":[],"meta":{"mode":"erp","source":"erp:/api/v1/inventory","updated_at":"2026-12-26T16:00:00+08:00","completeness":"complete","is_mock":false,"missing_fields":[]},"reason_code":null,"message":null}
```

- `status`：`ok` / `pending_verification` / `stop` / `error`
- `completeness`：`complete` / `partial` / `missing`
- `updated_at`：带时区的 ISO 8601，未知则为 `null`
- 金额交换口径为十进制字符串；分币只在读取层转换；缺失保持 `null`

### 2.3 DataService 注册方法（联调入口）

Antigravity 的统一数据层尚未合入。SWE 适配器通过注册表接入，**不自写 ERP 认证**：

```python
from ecommerce_agent_platform.interface.web.adapters.registry import (
    register_data_service,
    register_erp_read_client,
    register_knowledge_client,
)

# 优先：Antigravity 统一数据层
register_data_service(data_service)  # data_service.read(dataset, filters, mode)

# 或：只读通用客户端（仅 get(path, params)）
register_erp_read_client(erp_client)

# 知识库与 ERP Bearer 分离
register_knowledge_client(knowledge_client)
```

若进程启动时 `ecommerce_agent_platform.infrastructure.database.service.DataService` 已存在，网关会尝试实例化并调用 `read(dataset, filters, mode)`。  
`dataset` 取 ERP 路径最后一段并把连字符换成下划线：`sales_orders`、`ad_traffic`、`sales_returns` 等。  
`/api/v1/exchange-rates/history` 的数据集名固定为 **`exchange_rates_history`**。  
`filters` 支持 `store_id`、`sku_key`、`warehouse_id`、`start_date`、`end_date`、`limit`、`offset`。

未注册客户端时，`erp` 模式返回明确错误：`erp_client_unconfigured`。

### 2.4 本机 Web 新增接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/advertising-operations` | 调用 `context/advertising_operations` |
| GET/POST | `/api/customer-service` | 调用 `context/customer_service` |
| GET | `/api/profit-reconciliation?mode=` | `mock` 仍走原夹具；`erp`/`import` 组装 `DatasetBundle` 后调用 `analyze_bundle` |
| GET | `/api/v1/sales-report` 等 | 见下表 |
| GET | `/api/v1/sales-orders` | 经注入的 DataService / 只读客户端读取（Antigravity 所有） |
| POST | `/api/module-data/import` | Excel/CSV 导入 |
| GET | `/api/module-data/import/template` | 下载模板 |
| GET | `/api/module-data/read` | 按模式读取数据集 |
| POST | `/api/knowledge/search` 与 `/data-lab/knowledge/search` | 知识检索 |
| GET | `/api/knowledge/status` 与 `/data-lab/knowledge/status` | 知识库状态 |

SWE 负责的 `/api/v1` GET：`/sales-report`、`/exchange-rates`、`/exchange-rates/history`、`/commercial-invoices`、`/accounts-receivable`、`/accounts-payable`、`/ad-traffic`、`/ad-report`、`/sales-returns`。

销售订单约 115 万条：非 mock 模式必须提供 `store_id`、`sku_key` 或日期，并使用 `limit/offset`。分页未读完标记 `partial`。

### 2.5 导入

类型：`orders`、`inventory`、`advertising`、`settlements`、`customer_messages`。  
校验必填列、币种、日期；无效行返回行号与原因。同一业务键重复导入计入 `duplicates`，不新增记录。订单按 `store_id + order_id + line_id` 区分来源行，不按订单号去重。

### 2.6 知识库

- `POST /data-lab/knowledge/search`：`query` + `limit`；hits 含 `id, score, source, title, section, text, role, sha256, version`
- HTTP 429 时回传 `Retry-After`
- 使用 `X-API-Key`，环境变量 `KNOWLEDGE_API_KEY` 或 `DATA_LAB_API_KEY`，与 ERP Bearer 分离
- 密钥只从服务端环境变量读取，不写入代码、前端、日志、夹具或本报告

## 3. 未知字段假设（接口 18–26 无原始实测记录）

以下字段按需求文档与接口表推断，联调后需核对：

| 数据集 | 假设字段 |
|---|---|
| `exchange_rates` | `from_currency`、`to_currency`、`rate`、`effective_date`、方向 `1 USD = rate CNY` |
| `exchange_rates_history` | `order_id`/`order_sn`、`fx_rate`/`rate`、`fx_date`、`fx_source`；缺失保持 `null`，不回退到今日汇率 |
| `commercial_invoices` | `invoice_no`、`invoice_type`、`amount`、`currency`、`invoice_date` |
| `accounts_receivable` / `accounts_payable` | `amount`、`currency`、`status`、关联单号 |
| `ad_traffic` | `campaign_id`、`store_id`、`sku`、`business_date`、`keyword_text`、`search_term`、`placement`、`attribution_window_days`、`impressions`、`clicks`、`attributed_orders`、`spend_cents`、`attributed_sales_cents`、`currency` |
| `ad_report` | 花费、归因销售及汇总粒度；不同币种不加总 |
| `sales_returns` | `rma_id`/`id`、`order_sn`、`sku`、`stage`、申请/实收件数、退款金额或 `refund_cents` |

补充：

- 教学 ERP **没有客户消息 API**。客服消息需导入，否则标记 `pending_verification`。
- 平台结算与费用明细完整性未验证。`erp` 模式下对账结算标记待核实，不把缺失当 0。
- 成本币种不默认 CNY；有成本金额但无 `cogs_currency` 时记入 `missing_fields`。
- 接口 18–26 即使读取成功，也返回 `pending_verification` / `unverified_endpoint`。

HTTPS 证书与主机名校验保持开启，沿用 `ERP_CA_BUNDLE`。本轮不接 Amazon SP-API / Amazon Ads。ERP 只读，不调用采购创建、提交或下单。

## 4. 启动说明

```bash
# 离线演示（默认 mock）
PYTHONPATH=src python -X utf8 run_web_demo.py --port 8508

# 全量离线测试（不依赖外网）
PYTHONPATH=src python -X utf8 -m pytest -q
```

运行时目标为 Python 3.10（部署环境亦使用 3.11）。本交付在 Python 3.12.3 上跑通全量测试；代码未使用 3.11+ 专有语法。

联调教学 ERP 时，由集成方注册 DataService 或只读客户端，并在服务端配置 `ERP_*` 与 `KNOWLEDGE_*`。页面将数据模式选为「教学 ERP」或「导入报表」。

旧入口仍可用：

```bash
PYTHONPATH=src python -X utf8 -m streamlit run streamlit_app.py --server.port 8501
```

## 5. 测试结果

### 5.1 离线自动化测试（已执行）

命令：`PYTHONPATH=src python -X utf8 -m pytest -q`  
结果：**985 passed**（含原有 952 项与新增 33 项 `module_data` 测试）  
环境：本机 Python 3.12.3，无外网依赖。

覆盖：

- 广告 / 客服页调用既有业务模块
- 同一文件导入两次不产生重复
- ERP 未配置或读取失败时返回错误，不切 mock
- mock 模式利润演示仍为贡献利润 `1499.25`
- 信封、金额字符串、前导零、订单行不去重、知识库 429

### 5.2 本机页面冒烟（已执行）

`run_web_demo.py` 启动后：

- `/api/health` 显示广告 / 客服 `connected`
- mock 广告返回漏斗分组；mock 客服退货率 `0.05`
- `mode=erp` 且未注册客户端时返回错误并阻断建议
- 导入同一 CSV 两次：第一次写入 2 行，第二次 `duplicates=2`

### 5.3 线上联调（未执行）

- 未连接教学 ERP 实网，接口 18–26 字段仍待实测
- 未调用知识库线上检索
- Muse 在线选品、Cue 对话页按计划后续集成
- Antigravity `DataService` / 通用客户端合入后，只需按第 2.3 节注册

## 6. 未完成项

1. 与 Antigravity 数据层 / 只读客户端的实网联调  
2. 接口 18–26 实测与字段校正  
3. 平台结算、费用明细完整性核实；当前 `erp` 对账结算为待核实  
4. 教学 ERP 无客户消息，客服工单在非 mock 模式依赖导入  
5. `online` 模式的选品采集由 Muse 分支负责，本分支仅保留模式位并在不适用模块报错  
6. 知识库线上 `X-API-Key` 联调  
7. 未在 Python 3.10 解释器上复跑（环境仅有 3.12）；语法保持 3.10 兼容  

## 7. 安全与边界

- 不写真实采购、订单、支付、广告调价、消息、退款或争议
- 密钥不入库、不进前端
- 模拟结果必须由用户选择 mock 后才出现，并标注模拟
