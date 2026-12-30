# 跨境电商 AI Agent 平台

[打开统一工作台](http://127.0.0.1:8502/) · [项目总结](跨境电商平台项目总结.md)

第一次看项目，先读[从一个商品看懂工作台](项目说明_从一个商品看懂工作台.md)，跟着一笔采购试算了解数据来源、计算过程和模拟操作。

> **当前默认入口（2026-12 更新）**：全新统一前端位于 [`streamlit_workbench/`](streamlit_workbench/README.md)（shadcn-admin 极简风格，集成「选品调研 / 供应链与补货 / 利润与对账 / 广告运营 / 客服与退货 / 审批中心」）。
> 早期 `run_web_demo.py`（原 8519/8529/8530 演示服务）与旧版 `streamlit_app.py` 已**停运**，仅保留底层代码供适配器与回归测试复用。
>
> **快速启动当前工作台**：
> ```powershell
> python -X utf8 -m pip install -r streamlit_workbench/requirements.txt
> Set-Location streamlit_workbench
> $env:NO_PROXY = "localhost,127.0.0.1,::1"
> python -X utf8 -m streamlit run app.py --server.address 127.0.0.1 --server.port 8502 --browser.gatherUsageStats false
> ```
>
> **数据口径说明**：支持「本地样例（推荐）」离线演示与「教学 ERP / 在线」只读接入；分析草稿保存在会话中，店铺经营记录写入本地模拟库，不会向真实 ERP 或电商平台下单、发信或调价。

---

## 代码与验收

- [统一工作台](streamlit_workbench/) 包含页面、数据适配器和本地店铺账本。
- [业务模块](src/ecommerce_agent_platform/context/) 包含选品、供应链、财务、广告和客服规则。
- [工作台测试](tests/workbench/) 覆盖试算、数据隔离、审批和店铺联动。安装步骤和测试命令见[项目总结](跨境电商平台项目总结.md)。
- [历史验收矩阵](docs/workbench_acceptance/round6_fix/05_统一46项验收矩阵.md) 与配套证据保留用于回归校验。

<details>
<summary>历史版本说明与测试指南（旧入口，仅供参考）</summary>


本工程遵循领域驱动设计（DDD）分层架构，采用 Python + Streamlit 一体化实现。周二联演统一入口按顺序接入三页：选品调研、供应链与模拟采购、利润与对账；三页仍可按独立端口分别启动。

> **重要声明**：当前版本仅支持本地确定性试算，页面与草稿均明确标注**「模拟试算，未下单」**。不连接真实 ERP、不连接 MySQL 数据库、不调用大模型、不创建真实采购订单。

---

## 一、环境准备与启动方式

以下命令均在仓库根目录执行。

### 1. 使用独立 Conda 环境运行

本工程使用独立 Conda 虚拟环境 `ecommerce_agent`（Python 3.10）。

在终端进入工程根目录并激活环境：

```powershell
conda activate ecommerce_agent
```

若需在新机器重建 Conda 环境并安装依赖：

```powershell
conda create -n ecommerce_agent python=3.10 -y
conda activate ecommerce_agent
pip install -r requirements.txt
pip install --no-deps -e .
```

### 2. 启动 Streamlit 页面

> **Windows 编码说明**：因工程目录位于中文路径（`跨境电商`）下，在 Windows 默认 GBK（代码页 936）终端中直接执行 `streamlit` 同样会在 Python 启动加载 `site.py` 时触发 `UnicodeDecodeError`。请从工程根目录使用 `python -X utf8 -m streamlit` 显式开启 UTF-8 模式启动。

**统一入口（默认端口 `8501`，三页导航）**：

```powershell
conda activate ecommerce_agent
$env:PYTHONPATH = "src"
python -X utf8 -m streamlit run streamlit_app.py --server.port 8502
```

启动后默认本地访问地址：`http://localhost:8501`。导航顺序为：选品调研 → 供应链与模拟采购 → 利润与对账。公共入口默认仍打开供应链页，以保持既有补货工作台行为。

**三页独立启动（互不影响）**：

```powershell
# 供应链与模拟采购
python -X utf8 -m streamlit run src/ecommerce_agent_platform/interface/streamlit/pages/replenishment_tab.py --server.port 8501

# 选品调研
python -X utf8 -m streamlit run src/ecommerce_agent_platform/interface/streamlit/pages/product_research_tab.py --server.port 8502

# 利润与对账
python -X utf8 -m streamlit run src/ecommerce_agent_platform/interface/streamlit/pages/profit_reconciliation_tab.py --server.port 8503
```

### 3. 运行自动化测试（无需启动页面）

> **Windows 编码说明**：因工程目录位于中文路径（`跨境电商`）下，可编辑安装生成的 `.pth` 文件为 UTF-8 编码；在 Windows 默认 GBK（代码页 936）终端中直接运行 `pytest` 会在 Python 启动加载 `site.py` 时触发 `UnicodeDecodeError`。请统一使用 `python -X utf8 -m pytest` 显式开启 Python UTF-8 模式运行测试（无需修改系统全局配置）。

```powershell
conda activate ecommerce_agent

# 运行全部测试（单元测试 + 金样测试 + 应用服务集成测试 + Streamlit 页面测试）
python -X utf8 -m pytest -v

# 简明输出模式（快速回归）
python -X utf8 -m pytest -q

# 仅运行纯领域计算测试（完全不依赖 Streamlit）
python -X utf8 -m pytest tests/unit/test_replenishment_calculator.py -v
```

---

## 二、目录结构与分层职责

```text
ecommerce_agent_platform/
├── streamlit_app.py                         # 根薄入口（仅调用 interface/streamlit，不在同级建 pages/）
├── requirements.txt                         # 项目依赖清单
├── pyproject.toml                           # 包结构与 pytest 配置
├── config/
│   └── demo_replenishment_snapshots.json    # 本地演示输入数据快照（不含预期答案）
├── src/ecommerce_agent_platform/
│   ├── share/                               # 跨模块通用金额工具（Decimal 十进制定点数，币种 CNY）
│   ├── context/supply_chain/
│   │   ├── domain/replenishment/            # 领域层：模型、确定性计算内核、仓储端口协议
│   │   ├── application/replenishment/       # 应用层：试算命令/结果 DTO、试算与幂等编排服务
│   │   └── infrastructure/                  # 基础设施层：JSON 快照仓储、内存草稿仓储
│   └── interface/streamlit/                 # 界面层：主壳层 app.py、Tab 1 页面视图、展示组件
└── tests/
    ├── fixtures/supply_chain/golden_cases/  # 金样验收数据集（与计算代码完全分离）
    ├── unit/                                # 领域层纯计算与边界单元测试
    └── integration/                         # 应用服务集成测试 + Streamlit AppTest 页面测试
```

其余在任务 00 中创建的业务上下文目录（选品调研、利润对账、广告经营、客服合规）、控制面（`control_plane`）及共用基础设施目录（`erp` / `database` / `llm` / `logging`）本轮均保持原样，未提前开发。

---

## 三、输入字段说明

单次补货试算基于单店、单仓、单商品、单观察日的本地数据快照（`config/demo_replenishment_snapshots.json`）：

| 分组 | 字段名 | 中文含义 | 说明 |
|---|---|---|---|
| 基本信息 | `store_id` / `warehouse_id` | 店铺 / 仓库标识 | 单店单仓隔离范围 |
| 基本信息 | `sku_key` / `product_name` | 商品 SKU / 名称 | 仅用于展示与货件归属核对，不参与硬编码计算 |
| 基本信息 | `as_of` | 观察日 | 缺失时按关键日期缺失停止 |
| 销量快照 | `net_sales_30d` | 近 30 天净销量 | 扣除取消订单后的 30 天净销量；`0` 为有效零销量，`null` 为销量缺失 |
| 库存事实 | `on_hand_available` | 本地仓可售库存 | 参与净缺口扣减；为负时停止 |
| 库存事实 | `fba_available` | 亚马逊仓可售库存 | 参与净缺口扣减；为负时停止 |
| 库存事实 | `reserved` / `unavailable` | 预留 / 不可用库存 | 仅作为库存事实参照展示，**不重复扣减**；为负时停止 |
| 在途货件 | `shipment_id` / `sku_key` | 货件号 / 归属 SKU | 按货件号去重；同号关键字段冲突时停止 |
| 在途货件 | `status` / `quantity` | 货件状态 / 数量 | 仅 `confirmed`（已确认）可计入 |
| 在途货件 | `available_date` | 预计可售日 | 按 FR-021 判定 `≤ 目标到仓日`；已确认货件缺日期时停止 |
| 规则参数 | `lead_time_days` / `safety_days` | 交期 / 安全天数 | 页面支持动态调整 |
| 规则参数 | `moq` / `carton_qty` | 最低起订量 / 箱规 | 箱规 `≤ 0` 时停止 |
| 规则参数 | `unit_cost_cny` / `budget_cny` | 单件成本 / 预算上限 | `Decimal` 十进制定点数，币种 `CNY`；页面支持调整预算 |
| 幂等控制 | `idempotency_key` | 请求标识（幂等键） | 原样重试复用草稿；同标识改数量拦截停止 |

---

## 四、规则取舍与当前限制

### 1. 本轮规则取舍

- **销量窗口口径**：沿用 `02_replenishment_decision_parameters.md` 的近 30 天净销量口径（`日均销量 = 近 30 天净销量 ÷ 30`），暂不实现平台需求书 9.2.1 的多窗口选择与大促峰值识别。
- **在途时间口径**：沿用平台需求书 FR-021 的**预计可售日（`available_date`）**，示例数据假定到货当天即可售。
- **精确计算与取整**：中间运算（日均销量、目标库存、净缺口）使用精确分数（`Fraction`），**绝不提前取整**；仅在最终阶段对 `max(净缺口, MOQ) ÷ 箱规` 向上取整；金额使用 `Decimal` 十进制定点数，币种固定人民币（`CNY`）。
- **零缺口不触发 MOQ**：净缺口为 `0` 时直接返回 `0` 箱 `0` 件，不套用最低起订量，也不创建模拟草稿。
- **超预算处理**：按 FR-020 整箱后货值超过预算时直接停止并返回原因，**不自动减量**，本轮**不转审批**。

### 2. 当前限制与未完成项

- **查重与草稿范围限制**：模拟草稿与请求标识查重仅保存在当前进程及对应 Streamlit 会话内存中（不同会话互相隔离），服务重启或新开会话后清空，不支持跨进程持久化。
- **外部系统未接入**：本轮不接真实 ERP、不接 MySQL、不调用大模型。
- **后续任务留待开发**：审批路由、控制面（权限/风险分级/审批状态机/审计账本）、供应商合规过滤与加权评分、采购订单执行及到货跟踪均留待后续任务实现。

</details>
