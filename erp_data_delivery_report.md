# 三期 `erp_data` 交付报告

- **工作流**：`erp_data`（《跨境电商 Agent 平台三期开发任务书》）
- **开发分支**：`feat/erp-data-layer`
- **基准提交**：`feat/mvp-integration-demo @ 96dab7b0ffc041b1f15aac85a7b06699f01c94a5`
- **交付日期**：2026-12-26（含 Codex 复验协同更新）
- **测试基线变化**：`952 passed` → **`991 passed, 0 failed, 0 skipped`**（新增 39 项离线测试，全量耗时 53.95 秒，`EXTERNAL_NETWORK_ATTEMPTS=0`）

---

## 一、目录边界与新增文件清单

本次仅在 `erp_data` 归属目录内新增文件，**未修改**任何既有文件（包括既有 6 个 `infrastructure/erp/` 模块、`interface/web/*`、`run_web_demo.py`、`streamlit_app.py`、`share/`、`.gitignore`、`pyproject.toml` 及各业务模块）。

| 路径 | 用途 |
|---|---|
| `src/ecommerce_agent_platform/infrastructure/erp/readonly_client.py` | 通用只读 ERP 客户端，复用 `ErpAuthClient`，25 个 GET 白名单、`limit`/`offset` 分页与 `partial` 检测、`sales_orders` 强制筛选及上限、`Decimal` 解析与脱敏异常 |
| `src/ecommerce_agent_platform/infrastructure/erp/replenishment_bridge.py` | 单 SKU 补货桥接，仅经 `DataService.read` 读取 7 次请求并复用 `parse_erp_product` 与 `calculate_replenishment`，缺失字段诚实返回 `pending_verification` |
| `src/ecommerce_agent_platform/infrastructure/database/__init__.py` | 统一数据层包入口 |
| `src/ecommerce_agent_platform/infrastructure/database/contracts.py` | 标准返回信封、mode/status/completeness 校验、禁 `float`、保时区 ISO 8601、标识字段大小写与前导零保留 |
| `src/ecommerce_agent_platform/infrastructure/database/sqlite_store.py` | 线程安全本地 SQLite 存储（`dataset_cache`、`import_records`、`audit_records`），保留原始 `source_updated_at` |
| `src/ecommerce_agent_platform/infrastructure/database/service.py` | 统一门面 `DataService`（`read` / `register_adapter` / `register_mode_handler`），严禁自动降级 `mock` |
| `config/erp_data/erp_config.example.json` | 脱敏配置示例（仅占位域名与环境变量名） |
| `config/erp_data/swe_integration_guide.md` | SWE 集成协同说明（装配示例、`replenishment_bridge` 调用、错误码与筛选映射对齐、证书核查及 26 个接口逐条状态表） |
| `tests/fixtures/erp_data/mock_erp_responses.json` | 离线脱敏测试夹具（字段名对齐《ERP接口测试记录.xlsx》，无真实 PII/IP/密钥） |
| `tests/unit/test_erp_data_readonly_client.py` | 通用只读客户端离线单元测试 |
| `tests/unit/test_erp_data_sqlite_and_service.py` | 契约信封、SQLite 隔离与 `DataService` 单元测试 |
| `tests/integration/test_erp_data_single_sku_flow.py` | 单 SKU 端到端离线集成测试 |
| `erp_data_delivery_report.md` | 本交付报告 |

---

## 二、核心设计与跨模块契约说明（供 SWE 对接）

### 1. `DataService` 统一调用与适配器注册

```python
from ecommerce_agent_platform.infrastructure.database.service import DataService
from ecommerce_agent_platform.infrastructure.database.sqlite_store import SqliteDataStore
from ecommerce_agent_platform.infrastructure.erp.auth_client import ErpAuthConfig
from ecommerce_agent_platform.infrastructure.erp.readonly_client import ErpReadOnlyClient

store = SqliteDataStore("var/erp_data/local_cache.sqlite3")
erp_client = ErpReadOnlyClient(
    auth_config=ErpAuthConfig(
        base_url=os.environ["ERP_BASE_URL"],
        app_id=os.environ["ERP_APP_ID"],
        app_secret=os.environ["ERP_APP_SECRET"],
        ca_bundle=os.environ.get("ERP_CA_BUNDLE"),
    )
)
data_service = DataService(erp_client=erp_client, sqlite_store=store)

# SWE 注册财务 / 广告 / 退货 / 导入适配器示例
data_service.register_adapter("exchange_rates", "online", my_fx_adapter)
data_service.register_mode_handler("import", my_csv_import_handler)

envelope = data_service.read(
    "products",
    {"sku_key": "00AbC", "store_id": "001"},
    mode="erp",
    use_cache=True,
)
```

标准返回信封：

```json
{
  "status": "ok | pending_verification | stop | error",
  "data": [],
  "meta": {
    "mode": "erp | online | import | mock",
    "source": "erp:/api/v1/products",
    "updated_at": "2026-09-30T09:00:00+08:00",
    "completeness": "complete | partial | missing",
    "is_mock": false,
    "missing_fields": []
  },
  "reason_code": null,
  "message": null
}
```

关键约束：
- `erp` / `online` / `import` 失败时直接返回 `status="error"`（`is_mock=False`），**绝不自动切换 `mock`**。
- 交换信封禁止 Python `float`（`Decimal` 自动转为十进制字符串），禁止无时区 ISO 时间戳（无时区时置 `None`）。
- 严格保留 `store_id`、`sku_key`、`warehouse_id` 的原始大小写与前导零。
- `dataset_cache` 以 `(dataset, mode, filter_hash)` 为主键，缓存命中时设置 `meta.from_cache=True`、`meta.cached_at`，并严格保留原始 `source_updated_at` 作为 `meta.updated_at`。
- `import_records` 以 `(dataset, file_sha256)` 去重；`audit_records` 仅提供追加写入与查询接口。

### 2. `ErpReadOnlyClient` 25 个只读 GET 端点白名单

| dataset | 路径 | 分页 | 认证 | xlsx 2026-12-11 实测 | 归属 |
|---|---|---|---|---|---|
| `health` | `/api/health` | 否 | 否 | 已测 HTTP 200 | `erp_data` |
| `me` | `/api/v1/me` | 否 | 是 | 已测 HTTP 200 | `erp_data` |
| `products` | `/api/v1/products` | 是 | 是 | 已测 HTTP 200 | `erp_data` |
| `inventory` | `/api/v1/inventory` | 是 | 是 | 已测 HTTP 200 | `erp_data` |
| `stock_balances` | `/api/v1/stock/balances` | 是 | 是 | 已测 HTTP 200 | `erp_data` |
| `stock_transfers` | `/api/v1/stock/transfers` | 是 | 是 | 已测 HTTP 200 | `erp_data` |
| `shipments` | `/api/v1/shipments` | 是 | 是 | 已测 HTTP 200 | `erp_data` |
| `suppliers` | `/api/v1/suppliers` | 是 | 是 | 已测 HTTP 200 | `erp_data` |
| `supplier_quotes` | `/api/v1/supplier-quotes` | 是 | 是 | 已测 HTTP 200 | `erp_data` |
| `sales_orders` | `/api/v1/sales-orders` | 是 | 是 | 已测 HTTP 200 | `erp_data` |
| `replenishment` | `/api/v1/replenishment` | 是 | 是 | 已测 HTTP 200 | `erp_data` |
| `purchase_orders` | `/api/v1/purchase-orders` | 是 | 是 | 已测 HTTP 200 | `erp_data` |
| `approvals` | `/api/v1/approvals` | 是 | 是 | 已测 HTTP 200 | `erp_data` |
| `audit_logs` | `/api/v1/audit-logs` | 是 | 是 | 已测 HTTP 200 | `erp_data` |
| `inventory_aging` | `/api/v1/inventory-aging` | 是 | 是 | 未实测（已预留） | `erp_data` |
| `dashboard` | `/api/v1/dashboard` | 否 | 是 | 已测 HTTP 200 | `erp_data` |
| `sales_report` | `/api/v1/sales-report` | 否 | 是 | 已测 HTTP 200 | `module_data` |
| `exchange_rates` | `/api/v1/exchange-rates` | 是 | 是 | 未实测（已预留） | `module_data` |
| `exchange_rates_history` | `/api/v1/exchange-rates/history` | 是 | 是 | 未实测（已预留） | `module_data` |
| `commercial_invoices` | `/api/v1/commercial-invoices` | 是 | 是 | 未实测（已预留） | `module_data` |
| `accounts_receivable` | `/api/v1/accounts-receivable` | 是 | 是 | 未实测（已预留） | `module_data` |
| `accounts_payable` | `/api/v1/accounts-payable` | 是 | 是 | 未实测（已预留） | `module_data` |
| `ad_traffic` | `/api/v1/ad-traffic` | 是 | 是 | 未实测（已预留） | `module_data` |
| `ad_report` | `/api/v1/ad-report` | 否 | 是 | 未实测（已预留） | `module_data` |
| `sales_returns` | `/api/v1/sales-returns` | 是 | 是 | 未实测（已预留） | `module_data` |

**重要参数映射说明（供 SWE 注意）**：
- `sku_key` → `sku`（对 `products` / `inventory` / `suppliers` / `replenishment` 自动附带 `match=exact`）
- `store_id` → 对 `inventory` 映射为 `store_id`，对其他接口映射为 `store_name`（教学 ERP 多数接口使用 `store_name` 筛选）
- `warehouse_id` → `warehouse_name`
- `start_date` / `end_date` → `date_from` / `date_to`
- `sales_orders`（实测约 115 万条）：强制携带至少一项收窄筛选条件；单次 `max_records` 默认 500，硬上限 5000。
- 分页达到 `max_pages` / `max_records`、缺少 `total`、`total` 变动、`offset > 0` 仅返回局部、`page > pages` 时统一标记 `completeness="partial"`，`status="pending_verification"`。
- 严格禁止一切写接口、下单接口、路径穿越、重定向跟随；HTTPS 证书与主机名验证常开，错误消息 `from None` 脱敏。

### 3. 单 SKU 补货桥接（`replenishment_bridge.py`）

- 依次经 `DataService.read` 拉取 `products`、`inventory (local)`、`inventory (fba)`、`stock_balances`、`shipments`、`sales_orders`、`supplier_quotes`。
- `supplier_quotes` 仅取 `enabled=True` 且精确匹配 SKU 的报价，按供应商保留最新 `version`，不默认币种。
- `inventory` 按 `available` 求和，`reserved = quantity - available`；`stock_balances` 计算 `unavailable = defective + unavailable_other`。
- `shipments` 保留四元组 `(store_id, warehouse_id, shipment_id, sku_key)` 与双日期独立，**绝不将 `expected_arrival_date` 复制为 `available_date`**。
- 完整且经核验为 `CNY` 时直接调用 `calculate_replenishment(snapshot)`（测试样例与白 T 恤金样口径一致：`240 件 / 4800.00 元`）；任一字段缺失、非 `CNY` 或分页 `partial` 时诚实返回 `pending_verification` 及 `missing_fields`。

---

## 三、离线测试与安全检查结果

### 1. 离线测试（带外网 Socket 拦截器）

执行命令（Conda 环境 `ecommerce_agent`）：

```powershell
python -X utf8 run_offline_pytest.py -v tests/unit/test_erp_data_readonly_client.py tests/unit/test_erp_data_sqlite_and_service.py tests/integration/test_erp_data_single_sku_flow.py
python -X utf8 run_offline_pytest.py -q
```

| 批次 | 结果 | 耗时 | 外网尝试 |
|---|---|---:|---:|
| `erp_data` 针对性测试 | **39 passed**（0 failed, 0 skipped） | 1.17s | `EXTERNAL_NETWORK_ATTEMPTS=0` |
| 全量离线回归 | **991 passed**（0 failed, 0 skipped） | 53.95s | `EXTERNAL_NETWORK_ATTEMPTS=0` |

### 2. 安全与仓库卫生扫描

对全部 13 个 `erp_data` 新增代码/配置/协同文档/夹具/测试文件执行正则扫描（检查服务器真实 IP、`app_secret` 明文、JWT、私钥、IPv4 字面量）并扫描仓库内 SQLite 文件：
- `SECRET_HITS=0`
- `DB_FILES_IN_REPO=0`
- 未修改任何现有受控文件。

---

## 四、真实联调状态与已知缺口（诚实声明）

### 1. 真实教学 ERP 联调：**尚未执行（环境阻塞）**
- 教学 ERP 当前使用自签名 HTTPS 证书，需老师提供可信 CA 证书（`ERP_CA_BUNDLE`）或正式域名，并在运行环境安全注入 `ERP_APP_ID` / `ERP_APP_SECRET`。
- 本轮全程遵守安全规范：**未关闭证书校验、未发送真实凭据、未联网探测服务器、未用离线模拟结果冒充真实联调**。

### 2. 真实 ERP 字段缺口（已如实暴露，未造假）
根据《ERP接口测试记录.xlsx》，以下字段在实测原貌响应中缺失，桥接层已全部列入 `missing_fields` 并阻断自动试算：
- `products` 顶层缺少 `currency`（需核实 `official_attributes.currency` 或由业务确认）；
- `shipments` 缺少 `available_date` 与发货总件数 `quantity`（`available_date` 严格保持 `None`）；
- `sales_orders` 缺少 `listed_on`、`is_campaign_peak`、`is_stockout`（严格拒绝默认补 `False`）。

### 3. 给 SWE 的 `.gitignore` 建议
因遵守目录边界，本分支未修改 `.gitignore`。当前仓库 `.gitignore` 尚未忽略本地数据库与缓存目录，建议公共集成时补充：

```gitignore
*.db
*.sqlite
*.sqlite3
*.sqlite3-wal
*.sqlite3-shm
var/
```

---

## 五、Codex 复验后的 SWE 协同更新

完整对接文档见 [swe_integration_guide.md](config/erp_data/swe_integration_guide.md)，本次补齐要点：
1. **统一错误码**：`DataService.read(..., mode="erp")` 在 `erp_client=None` 时已由 `erp_client_missing` 统一改为 **`erp_client_unconfigured`**（常量 `ERP_CLIENT_UNCONFIGURED_CODE`），与 SWE `tests/unit/test_module_data_adapters.py::test_erp_without_client_returns_clear_error` 对齐；`status="error"`、`meta.is_mock=False`。
2. **启动装配工厂**：在 `infrastructure/database/service.py` 新增无副作用工厂 `build_erp_data_service_from_env()`，缺配置时返回 `erp_client=None` 的 `DataService`（不抛启动异常、不回退 `mock`）；凭据齐全时构造开启 TLS 校验的 `ErpReadOnlyClient`。
3. **接口签名与映射提示**：明确不要将 `ErpReadOnlyClient` 直接当作 SWE 的 `get(path, params)` 客户端注册，优先经 `register_data_service(...)` 统一调用；并显式列出 `store_id` / `warehouse_id` 参数映射差异（`inventory` 用 `store_id`，其他多数接口用 `store_name`；`warehouse_id` → `warehouse_name`）。
4. **证书核查与 26 接口总表**：2026-12-26 本机核查无 `ERP_*` 环境变量、桌面三个目录均无 `.pem/.crt/.cer/.der` 证书文件；全部 26 个接口（17 个 xlsx 历史实测 HTTP 200、9 个无实测记录，本轮真实联调 **0/26**）均已在协同文档逐条列明阻塞原因。

---

## 六、交付状态

- 仅推送功能分支 **`feat/erp-data-layer`**，未动 `main` 与 `feat/mvp-integration-demo`，未强推，未部署服务器。
- 完成后停止，等待独立验收与后续联调指令。
