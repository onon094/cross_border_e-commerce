# SWE 集成协同说明：`erp_data` 装配、补货桥接、错误码与 26 接口状态

- **所属分支**：`feat/erp-data-layer`
- **协同对象**：SWE（`feat/module-data-integration @ 1ca5858`）、Codex 独立验收
- **对应复验文档**：`三期三线独立复验-55a8be1-1ca5858-c939f46.md`、`三期Cue独立验收与四线集成-1581a42.md`
- **安全红线**：始终保持 HTTPS 证书与主机名验证开启（可选 `ERP_CA_BUNDLE`）；严禁写入/下单接口；严禁泄露真实服务器 IP、凭据或令牌；严禁在 `erp` / `online` / `import` 失败时自动回退 `mock`。

---

## 1. ERP 只读客户端、SQLite 与 `DataService` 初始化及接入示例

### 方式 A（推荐）：启动时一键从环境变量装配并注册 `DataService`

`infrastructure/database/service.py` 提供无副作用工厂函数 `build_erp_data_service_from_env()`：
- 仅当 `ERP_BASE_URL`、`ERP_APP_ID`、`ERP_APP_SECRET` 三项同时非空时，才会装配 `ErpReadOnlyClient`（HTTPS 证书校验始终开启，可选 `ERP_CA_BUNDLE`）。
- 任一环境变量缺失时，返回 `erp_client=None` 的 `DataService`；调用 `mode="erp"` 时立即返回 `status="error"`、`reason_code="erp_client_unconfigured"`、`meta.is_mock=False`（不会抛出启动异常，也不会回退 `mock`）。
- 可选设置 `ERP_DATA_SQLITE_PATH` 启用本地 SQLite 缓存、导入去重台账与追加式审计。

```python
from ecommerce_agent_platform.infrastructure.database.service import (
    build_erp_data_service_from_env,
)
from ecommerce_agent_platform.interface.web.adapters.registry import (
    register_data_service,
)

# 在 Web 服务启动入口（例如 server.py / 启动装配函数）调用一次：
data_service = build_erp_data_service_from_env()
register_data_service(data_service)
```

### 方式 B：显式手动装配（含 SQLite 与适配器注册）

```python
import os
from ecommerce_agent_platform.infrastructure.database.service import DataService
from ecommerce_agent_platform.infrastructure.database.sqlite_store import SqliteDataStore
from ecommerce_agent_platform.infrastructure.erp.auth_client import ErpAuthConfig
from ecommerce_agent_platform.infrastructure.erp.readonly_client import ErpReadOnlyClient
from ecommerce_agent_platform.interface.web.adapters.registry import register_data_service

sqlite_store = SqliteDataStore(os.environ.get("ERP_DATA_SQLITE_PATH", "var/erp_data/local_cache.sqlite3"))

auth_config = ErpAuthConfig(
    base_url=os.environ["ERP_BASE_URL"],        # 例：https://erp.example.invalid/lingxing-erp
    app_id=os.environ["ERP_APP_ID"],
    app_secret=os.environ["ERP_APP_SECRET"],
    ca_bundle=os.environ.get("ERP_CA_BUNDLE"),  # 可信自签名证书/CA 路径（可选）
)
erp_client = ErpReadOnlyClient(auth_config=auth_config)

data_service = DataService(erp_client=erp_client, sqlite_store=sqlite_store)

# 如需接入在线或导入数据源，可按 (dataset, mode) 注册：
# data_service.register_adapter("exchange_rates", "online", fx_online_adapter)
# data_service.register_mode_handler("import", import_mode_handler)

register_data_service(data_service)
```

> **重要提醒（切勿混同接口签名）**：
> - **不要**把 `ErpReadOnlyClient` 直接传给 `register_erp_read_client(...)`。`ErpReadOnlyClient` 对外暴露的是 `get_json(dataset_or_path, params)`（保留 `Decimal`）、`fetch_paginated(...)` 和 `read_dataset(dataset, filters)`（返回统一信封且 `Decimal` 已转十进制字符串）。
> - 若 SWE 确需直接注册 `ErpReadClientProtocol`（要求 `client.get(path, params)`），应通过**独立薄适配器**包装且优先使用 `read_dataset`，避免在 `gateway.py` 内绕过 `sales_orders` 上限、`Decimal` 字符串化与 SQLite 审计。参考实现：

```python
class ReadOnlyProtocolAdapter:
    """将 ErpReadOnlyClient 显式适配为 SWE ErpReadClientProtocol.get(path, params)。"""

    def __init__(self, client: ErpReadOnlyClient) -> None:
        self._client = client

    def get(self, path: str, params: dict | None = None) -> dict:
        # get_json 仍受 25 个 GET 白名单约束，禁止写入路径与重定向；
        # 调用方需自行处理返回体中的 Decimal 序列化。
        return self._client.get_json(path, params)
```

---

## 2. `replenishment_bridge` 实际调用方式与真实 SKU 必需字段

调用入口：`ecommerce_agent_platform.infrastructure.erp.replenishment_bridge.run_single_sku_replenishment_from_data_service`

```python
from datetime import date
from decimal import Decimal
from ecommerce_agent_platform.infrastructure.erp.replenishment_bridge import (
    run_single_sku_replenishment_from_data_service,
)

result = run_single_sku_replenishment_from_data_service(
    data_service,
    sku_key="YOUR-EXACT-SKU",       # 精确区分大小写与前导零
    store_id="001",                 # 精确区分大小写与前导零
    warehouse_id="WH-CN-01",
    as_of=date(2026, 9, 30),
    start_date="2026-09-01",
    end_date="2026-09-30",
    safety_days=7,
    budget_cny=Decimal("10000.00"), # 严禁传 float
    mode="erp",                     # erp / online / import / mock；失败不回退 mock
    use_cache=True,
)
```

返回值结构：
- `result["status"]`：`"ok"` / `"stop"` / `"pending_verification"` / `"error"`
- `result["is_mock"]`：`bool`（仅 `mode == "mock"` 时为 `True`）
- `result["missing_fields"]`：`list[str]`（任意缺失字段、币种不明、分页 `partial` 均逐条列出）
- `result["reason_code"]` / `result["message"]`
- `result["sources"]`：全部 7 次 `DataService.read` 调用的来源元数据列表（`products`、`inventory:local`、`inventory:fba`、`stock_balances`、`shipments`、`sales_orders`、`supplier_quotes`）
- `result["supplier_quotes_selected"]`：已筛选 `enabled=True` 且每个供应商最新 `version` 的报价列表
- `result["calculation"]`：仅在所有必需字段完整、分页 `complete` 且币种确认为 `CNY` 时返回 `ReplenishmentCalculation` 对象；否则为 `None`。

### 真实 SKU 必需字段核对表

| 数据集 | 必需字段 | 教学 ERP 原貌缺口与策略 |
|---|---|---|
| `products` | `sku`, `procurement_lead_days`, `moq`, `default_carton_qty`, `cost`, `currency`（或 `official_attributes.currency`）, `listed_on` | 实测顶层缺 `currency` 与 `listed_on` → 不默认 `CNY`，标记 `pending_verification` |
| `inventory` (`local` / `fba`) | `sku`, `store_id`/`store_name`, `warehouse_name`, `available`, `quantity` | `reserved = quantity - available`；非整数或缺失直接拦截 |
| `stock_balances` | `sku`, `warehouse_name`, `defective`, `unavailable_other` | 用于参考量 `unavailable`，缺失置 `None` 不伪造 |
| `shipments` | `shipment_id`, `sku`, `store_id`/`store_name`, `warehouse_name`, `quantity`/`shipped_qty`, `received_qty`, `status`, `expected_arrival_date`（`available_date` 仅展示） | 实测缺 `available_date` 与发货总数 `quantity` → `available_date` 严格保持 `None`（绝不从 ETA 复制），缺 `quantity` 入 `missing_fields` |
| `sales_orders` | `order_time`, `status_text`, `item_list[].sku`, `item_list[].quantity`, `is_campaign_peak`(bool), `is_stockout`(bool), `listed_on` | 实测缺 `listed_on`、`is_campaign_peak`、`is_stockout` → 绝不默认 `False`，阻断自动计算并列出缺项 |
| `supplier_quotes` | `sku`, `enabled`, `supplier_code`, `version`, `unit_price`, `currency` | 仅取 `enabled=True` 最新 `version`，不默认币种 |

---

## 3. 统一错误码与筛选参数对齐

1. **未配置 ERP 客户端错误码已统一**：
   - `DataService.read(..., mode="erp")` 在 `erp_client=None` 时，现已统一返回 **`reason_code = "erp_client_unconfigured"`**（导出常量 `ERP_CLIENT_UNCONFIGURED_CODE`），替代原 `erp_client_missing`。
   - `status="error"`、`meta.mode="erp"`、`meta.is_mock=False`、`data=[]`，与 SWE 的 `tests/unit/test_module_data_adapters.py::test_erp_without_client_returns_clear_error` 完全一致。
   - 建议 SWE 在 `gateway.py` 中仍保留防御性映射（若未来接入其他旧版适配器返回 `erp_client_missing` 也映射到 `erp_client_unconfigured`）。
2. **筛选参数差异提醒（务必经 `DataService` 统一入口）**：
   - `ErpReadOnlyClient` 映射规则：`store_id` 在 `inventory` 映射为 `store_id`，在其余多数接口映射为 `store_name`；`warehouse_id` 映射为 `warehouse_name`；`start_date`/`end_date` 映射为 `date_from`/`date_to`；`sku_key` 映射为 `sku`（并对 `products`/`inventory`/`suppliers`/`replenishment` 附带 `match=exact`）。
   - SWE `gateway.py` 的 `_erp_params` 将 `store_id` 统一映射为 `store_id`、将 `warehouse_id` 映射为 `wid`。因此请 SWE 优先注册并走 `DataService`，避免出现两套不同的参数名映射。

---

## 4. 证书与真实联调条件本机核查结果

**核查时间**：2026-12-26（本机只查变量名/长度与文件名，未读值、未联网发送密钥）

- **环境变量**：未配置 `ERP_BASE_URL`、`ERP_APP_ID`、`ERP_APP_SECRET`、`ERP_CA_BUNDLE`、`ERP_DEMO_SKU`（仅存在 Conda 默认 `SSL_CERT_FILE`）。
- **证书文件**：排查 `C:\Users\Windows\Desktop\1222\`、`C:\Users\Windows\Desktop\跨境电商\`、`C:\Users\Windows\Desktop\跨境电商项目分析\`，未发现任何 `.pem` / `.crt` / `.cer` / `.der` / `.p12` / `.pfx` / `.jks` 证书文件。
- **既有严格 TLS 探活结论（`03-H-R2`，2026-12-26T00:33:51+08:00）**：在 `check_hostname=True` 与 `CERT_REQUIRED` 下请求教学 ERP `/api/health` 失败，报错为 `SSL: CERTIFICATE_VERIFY_FAILED: self-signed certificate`；已立即停止，未发送任何密钥。
- **解除阻塞所需的 3 项条件**：
  1. 老师提供可信证书（`.pem`/`.crt`，通过本地 `ERP_CA_BUNDLE` 仅注入本次客户端），**或**提供带正式受信任证书且主机名匹配的 HTTPS 域名；
  2. 本地终端注入 `ERP_BASE_URL`、`ERP_APP_ID`、`ERP_APP_SECRET`（禁止写入代码、仓库或聊天记录）；
  3. 明确指定要精确查询的唯一演示商品 SKU（`ERP_DEMO_SKU`），不要把历史搜索词直接当作已确认 SKU。

---

## 5. 有可信证书与授权后的单 SKU 只读验证步骤

补齐上述 3 项条件后，仅在当前终端临时注入环境变量并执行只读校验（禁止关闭 TLS 校验、禁止写接口）：

1. 校验 `/api/health`（无认证，验证证书链与主机名匹配）。
2. 调用 `build_erp_data_service_from_env()` 并通过 `ErpReadOnlyClient.get_me()` 验证认证与权限（`code == 0`）。
3. 调用 `run_single_sku_replenishment_from_data_service(ds, sku_key=os.environ["ERP_DEMO_SKU"], ..., mode="erp")`。
4. 记录脱敏后的 HTTP 状态、字段实测情况、`missing_fields`（如无 `currency` / `available_date` / `is_campaign_peak` / `is_stockout` / `listed_on` 则如实保持 `pending_verification`），严禁将凭据、Token 或买家 PII 写入日志或报告。

**当前状态**：因上述 3 项条件尚未具备，**本轮未执行任何真实单 SKU 联调**。

---

## 6. 全部 26 个接口状态总表

依据《ERP接口测试记录.xlsx》（`接口总览` 工作表，共 26 个接口）：
- **代码已接入**：25 个只读 GET 已全部加入 `ERP_READ_ENDPOINTS` 白名单；#2 认证 POST 仅由既有 `ErpAuthClient` 执行（`readonly_client` 白名单禁止直接调用）。
- **xlsx 历史实测（2026-12-11）**：17 个曾记录 HTTP 200（#1–#17），9 个无实测记录（#18–#26）。
- **本轮真实联调（Antigravity 环境）**：**0 / 26**（统一受自签名证书、无凭据、无确认域名/SKU 阻塞）。

| # | 分类 | 接口路径 | 方法 | 认证 | 代码已接入 | 离线测试 | xlsx 2026-12-11 历史实测 | 本轮真实联调 |
|---:|---|---|---|---|---|---|---|---|
| 1 | 系统 | `/api/health` | GET | 无 | 是（`health`） | 是 | 已测 HTTP 200 | 阻塞（自签名证书） |
| 2 | 认证 | `/api/auth-server/oauth/access-token` | POST | Body 凭据 | 是（仅 `ErpAuthClient`） | 是 | 已测 HTTP 200 | 阻塞（自签名证书 + 缺凭据） |
| 3 | 认证 | `/api/v1/me` | GET | Bearer | 是（`me`） | 是 | 已测 HTTP 200 | 阻塞（自签名证书 + 缺凭据） |
| 4 | 库存 | `/api/v1/inventory` | GET | Bearer | 是（`inventory`） | 是 | 已测 HTTP 200 | 阻塞（自签名证书 + 缺凭据） |
| 5 | 库存 | `/api/v1/stock/balances` | GET | Bearer | 是（`stock_balances`） | 是 | 已测 HTTP 200 | 阻塞（自签名证书 + 缺凭据） |
| 6 | 库存 | `/api/v1/stock/transfers` | GET | Bearer | 是（`stock_transfers`） | 白名单已校验 | 已测 HTTP 200 | 阻塞（自签名证书 + 缺凭据） |
| 7 | 商品 | `/api/v1/products` | GET | Bearer | 是（`products`） | 是 | 已测 HTTP 200 | 阻塞（自签名证书 + 缺凭据） |
| 8 | 供应商 | `/api/v1/suppliers` | GET | Bearer | 是（`suppliers`） | 白名单已校验 | 已测 HTTP 200 | 阻塞（自签名证书 + 缺凭据） |
| 9 | 供应商 | `/api/v1/supplier-quotes` | GET | Bearer | 是（`supplier_quotes`） | 是 | 已测 HTTP 200 | 阻塞（自签名证书 + 缺凭据） |
| 10 | 补货 | `/api/v1/replenishment` | GET | Bearer | 是（`replenishment`） | 白名单已校验 | 已测 HTTP 200 | 阻塞（自签名证书 + 缺凭据） |
| 11 | 销售 | `/api/v1/sales-orders` | GET | Bearer | 是（`sales_orders`） | 是 | 已测 HTTP 200 | 阻塞（自签名证书 + 缺凭据） |
| 12 | 销售 | `/api/v1/sales-report` | GET | Bearer | 是（`sales_report`） | 是 | 已测 HTTP 200 | 阻塞（自签名证书 + 缺凭据） |
| 13 | 报表 | `/api/v1/dashboard` | GET | Bearer | 是（`dashboard`） | 白名单已校验 | 已测 HTTP 200 | 阻塞（自签名证书 + 缺凭据） |
| 14 | 物流 | `/api/v1/shipments` | GET | Bearer | 是（`shipments`） | 是 | 已测 HTTP 200 | 阻塞（自签名证书 + 缺凭据） |
| 15 | 采购 | `/api/v1/purchase-orders` | GET | Bearer | 是（`purchase_orders`） | 白名单已校验 | 已测 HTTP 200 | 阻塞（自签名证书 + 缺凭据） |
| 16 | 审批 | `/api/v1/approvals` | GET | Bearer | 是（`approvals`） | 白名单已校验 | 已测 HTTP 200 | 阻塞（自签名证书 + 缺凭据） |
| 17 | 审计 | `/api/v1/audit-logs` | GET | Bearer | 是（`audit_logs`） | 白名单已校验 | 已测 HTTP 200 | 阻塞（自签名证书 + 缺凭据） |
| 18 | 财务 | `/api/v1/exchange-rates` | GET | Bearer | 是（`exchange_rates`） | 白名单已校验 | 未实测 | 阻塞（未实测 + 证书/凭据） |
| 19 | 财务 | `/api/v1/exchange-rates/history` | GET | Bearer | 是（`exchange_rates_history`） | 白名单已校验 | 未实测 | 阻塞（未实测 + 证书/凭据） |
| 20 | 财务 | `/api/v1/commercial-invoices` | GET | Bearer | 是（`commercial_invoices`） | 白名单已校验 | 未实测 | 阻塞（未实测 + 证书/凭据） |
| 21 | 财务 | `/api/v1/accounts-receivable` | GET | Bearer | 是（`accounts_receivable`） | 白名单已校验 | 未实测 | 阻塞（未实测 + 证书/凭据） |
| 22 | 财务 | `/api/v1/accounts-payable` | GET | Bearer | 是（`accounts_payable`） | 白名单已校验 | 未实测 | 阻塞（未实测 + 证书/凭据） |
| 23 | 广告 | `/api/v1/ad-traffic` | GET | Bearer | 是（`ad_traffic`） | 白名单已校验 | 未实测 | 阻塞（未实测 + 证书/凭据） |
| 24 | 广告 | `/api/v1/ad-report` | GET | Bearer | 是（`ad_report`） | 白名单已校验 | 未实测 | 阻塞（未实测 + 证书/凭据） |
| 25 | 客服 | `/api/v1/sales-returns` | GET | Bearer | 是（`sales_returns`） | 白名单已校验 | 未实测 | 阻塞（未实测 + 证书/凭据） |
| 26 | 库存 | `/api/v1/inventory-aging` | GET | Bearer | 是（`inventory_aging`） | 白名单已校验 | 未实测 | 阻塞（未实测 + 证书/凭据） |

> 注：以上“白名单已校验”表示已纳入 `ERP_READ_ENDPOINTS` 并经白名单测试确认；“是”表示另有专项请求/响应/解析测试覆盖。所有 26 个接口**均未**在本次离线测试中访问真实服务器。
