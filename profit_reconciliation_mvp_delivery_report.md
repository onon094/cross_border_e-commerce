# 利润与对账 Agent MVP 交付报告

- 模块：利润与对账（Grok 线）
- 分支：`feat/profit-reconciliation-mvp`
- 基线：`fddc340fca065554ec5149b1c99b09f73e2c9d94`（752 项测试通过）
- 交付日期：2026-12-26
- 运行边界：全程离线脱敏模拟，不连接真实资金账户，不执行真实付款、退款或自动争议

## 1. 完成功能清单

1. 四类金额口径并列展示：订单额、净实收、贡献利润、平台结算，并附扣费范围对照表。
2. 利润桥：净销售、贡献利润、贡献率；退款仅扣一次。
3. 多 SKU 利润率先合计金额再相除，禁止平均各 SKU 利润率。
4. 汇率换算记录原币、目标币、`fx_rate`、方向、`fx_source`、`fx_date`；缺要素即停，保留原币明细。
5. 平台结算对账：店铺内按 `order_id + 交易类型 + 原币 + 结算周期` 匹配，先按 `record_id` 防重，支持分笔结算。
6. 差异明细可下钻：订单号、原记录 ID、预期、实际、差额、币种、周期、费率版本、证据来源、待核实原因与下一步建议。
7. 缺费率版本只标记差异并提示待核实，不认定平台多收费。
8. 退款成本回转区分退回可售、残次品、仅退款不退货；无证据不自动回转。
9. 缺成本、汇率、明细、匹配键或分母无效时，受影响指标显示待核实，不补零。
10. 敏感性分析：退款、广告费、商品成本分别增加后重算利润，并给出查退货 / 查投放 / 查采购建议。
11. Streamlit 独立中文看板（端口 8503）：正常/缺数切换、筛选、指标卡、瀑布图、费用构成、SKU 排行、差异表、下钻、缺数阻断、敏感性、CSV 导出。
12. 正常与缺数两套离线模拟数据；缺数集支持补齐后恢复计算。

## 2. 计算公式及口径说明

- 订单额 = 标价销售（交易规模，未扣折扣/退款/费用）
- 收款 = 标价销售 − 折扣
- 净实收 = 收款 − 已退款
- 净销售 = 标价销售 − 折扣 − 退款
- 贡献利润 = 净销售 − 商品成本 − 平台费 − 履约费 − 广告费
- 贡献利润率 = 贡献利润 ÷ 净销售；多 SKU 为 Σ贡献利润 ÷ Σ净销售
- 平台结算按实际入账明细单列，独立核算，不与贡献利润直接相减判差
- 卖家视角：入账为正、扣款为负；差额 = 实际金额 − 预期金额
- 汇率方向：`7 CNY/USD` 表示 `1 USD = 7 CNY`；`1400 CNY ÷ 7 = 200 USD`
- 金额全链路使用 `Decimal`，交换用十进制字符串，保留原始分币整数；展示两位 `ROUND_HALF_UP`；中间计算与阈值比较不提前舍入
- 标识 `store_id` / `sku_key` / `warehouse_id` / `order_id` / `po_id` / `record_id` 均为字符串，保留大小写和前导零；一单多行不按 `order_id` 去重
- 状态统一 `ok` / `pending_verification` / `stop` / `error`；缺失为 `null` 并附 `reason_code`，禁止补零
- 每条结果可追溯 `source` 与 `is_mock`

## 3. 修改文件清单

```
config/profit_reconciliation/defaults.json
config/profit_reconciliation/fee_rates.json
profit_reconciliation_mvp_delivery_report.md
src/ecommerce_agent_platform/context/profit_reconciliation/__init__.py
src/ecommerce_agent_platform/context/profit_reconciliation/application/__init__.py
src/ecommerce_agent_platform/context/profit_reconciliation/application/service.py
src/ecommerce_agent_platform/context/profit_reconciliation/domain/__init__.py
src/ecommerce_agent_platform/context/profit_reconciliation/domain/cost_reversal.py
src/ecommerce_agent_platform/context/profit_reconciliation/domain/fx.py
src/ecommerce_agent_platform/context/profit_reconciliation/domain/models.py
src/ecommerce_agent_platform/context/profit_reconciliation/domain/money.py
src/ecommerce_agent_platform/context/profit_reconciliation/domain/profit_bridge.py
src/ecommerce_agent_platform/context/profit_reconciliation/domain/reconciliation.py
src/ecommerce_agent_platform/context/profit_reconciliation/domain/sensitivity.py
src/ecommerce_agent_platform/context/profit_reconciliation/infrastructure/__init__.py
src/ecommerce_agent_platform/context/profit_reconciliation/infrastructure/fixture_loader.py
src/ecommerce_agent_platform/interface/streamlit/pages/profit_reconciliation_tab.py
tests/fixtures/profit_reconciliation/missing/dataset.json
tests/fixtures/profit_reconciliation/normal/dataset.json
tests/integration/test_profit_reconciliation_service.py
tests/integration/test_profit_reconciliation_streamlit_page.py
tests/unit/test_profit_reconciliation_cost_reversal.py
tests/unit/test_profit_reconciliation_fx.py
tests/unit/test_profit_reconciliation_money.py
tests/unit/test_profit_reconciliation_pf_bugs.py
tests/unit/test_profit_reconciliation_profit_bridge.py
tests/unit/test_profit_reconciliation_reconciliation.py
tests/unit/test_profit_reconciliation_sensitivity.py
```

未修改 `streamlit_app.py`、`share/`、`interface/streamlit/app.py`、公共组件、根依赖、`control_plane/` 及其他业务线目录。会话键前缀为 `pf_`。

## 4. 五组验收样例实测

| 样例 | 输入 | 实测结果 |
|---|---|---|
| 1 | 标价 1000，折扣 50，退款 100，成本 200，平台费 120，履约费 80，广告费 150 | 净销售 850，贡献利润 300，贡献率 35.29% |
| 2 | SKU A 净销售 100 / 利润 10；SKU B 净销售 1000 / 利润 900 | 合计利润率 82.73%（不是 50%） |
| 3 | 预期扣费 -12，实际 -15，缺费率版本 | 差额 -3.00，状态待核实，可下钻，不认定平台多收费；同时覆盖订单缺失、平台缺失、分笔结算、重复记录 |
| 4 | 退款 / 广告 / 成本分别单独 +50 | 贡献利润均由 300 降至 250，建议分别为查退货 / 查投放 / 查采购 |
| 5 | 缺数集删除商品成本与汇率来源 | 贡献利润与换算受控停止，原币明细仍可见；补齐后贡献利润恢复为 430.00，1400 CNY 换算为 200 USD |

选择 SKU `store-A_T恤_白_M` 时，看板复算样例 1：净销售 850.00、贡献利润 300.00、贡献率 35.29%。

## 5. 测试统计

- 基线回归：752 passed
- 本模块新增：29 passed（含 PF-01～PF-04 专项测试与 Streamlit AppTest）
- 全量命令：`PYTHONPATH=src python -X utf8 -m pytest -q`
- 全量结果：**781 passed**
- AppTest：正常看板渲染、缺数切换与补齐恢复均通过

## 5.1 PF-01～PF-04 修复说明

| 编号 | 根因 | 修复 |
|---|---|---|
| PF-01 | 同一订单同一 SKU 有多行销售时，退款按销售行重复扣减 | 先按订单+SKU 合计销售行，再按退款 `record_id` 去重后只扣一次。复现口径：折后销售 1900、退款 100 → 净销售 1800、贡献利润 700 |
| PF-02 | 无 SKU 结算在按 SKU 筛选时被放行，计入具体商品结算 | 未归属 SKU 结算进入独立待核实桶；按 SKU 筛选时不计入该 SKU 结算 |
| PF-03 | 无结算明细时合计从 0 起算，缺失被显示成 0 | 缺失结算保持 `None`，页面与 CSV 显示「缺失 / 待核实」；真实零结算仍显示 0.00 |
| PF-04 | 重复 `record_id` 按输入顺序保留第一条，冲突金额会随排列变化 | 关键字段一致则幂等去重；金额冲突则 `status=stop` 并给出冲突证据。对账结果与输入排列无关 |

## 6. 正常与异常模拟数据

- 正常集：`tests/fixtures/profit_reconciliation/normal/dataset.json`
  - 含课堂样例订单、两 SKU 合计样例、前导零订单 `000123` 的两行明细、CNY 成本 1400、缺费率差异、分笔结算、平台缺失、订单缺失、重复 `record_id`
- 缺数集：`tests/fixtures/profit_reconciliation/missing/dataset.json`
  - 课堂订单商品成本缺失，CNY 成本汇率来源缺失；`restore_patch` 用于补齐恢复
- 配置：`config/profit_reconciliation/defaults.json`、`config/profit_reconciliation/fee_rates.json`
- 演示标识复用：`store-A`、`store-A_T恤_白_M`、`US-FBA-01`

## 7. 页面演示证据

启动后无头浏览器截取：

- 正常看板：四口径指标卡、扣费范围表、利润桥、SKU 排行、课堂 850 / 300 / 35.29% 与两 SKU 合计 82.73%
- 差异下钻：`ORD-FEE-DIFF` 预期 -12.00、实际 -15.00、差额 -3.00，提示缺费率版本、待核实
- 缺数阻断：贡献利润显示待核实，列出 `missing_cogs` 与 `missing_fx_source`，净实收等可核对明细仍可见
- 补齐恢复：勾选补齐后贡献利润恢复为 430.00，课堂 SKU 恢复 35.29%

AppTest 文件：`tests/integration/test_profit_reconciliation_streamlit_page.py`

## 8. 安装及启动命令

```bash
# 仓库根目录，Python 3.10+，已安装 streamlit 与 pytest
PYTHONPATH=src python -m streamlit run src/ecommerce_agent_platform/interface/streamlit/pages/profit_reconciliation_tab.py --server.port 8503
```

访问：`http://127.0.0.1:8503`

全量回归：

```bash
PYTHONPATH=src python -X utf8 -m pytest -q
```

## 9. 已知限制与公共交接事项

1. 本模块未接入公共导航；周二联演需由集成负责人把 `profit_reconciliation_tab.render()` 挂到公共入口。本线未改 `streamlit_app.py` 与 `app.py`。
2. 未改根依赖。页面仅使用基线已有的 Streamlit 能力。
3. 当前数据为本地 JSON 脱敏模拟，未对接真实 ERP、结算接口或资金账户。
4. 广告费在演示数据中按订单行给出，真实投放通常需另行分摊，本 MVP 不自动分摊。
5. 缺费率版本只输出待核实差异，不自动生成争议单。
6. 月末回刷与口径版本（FR-054）仅保留 `as_of` 与 `formula_version` 追溯字段，未做历史报表版本库。
7. 财务解释为确定性文本，不调用大模型；无证据原因不写成事实。
8. 跨币种目前支持 USD/CNY，方向固定为 `1 USD = rate CNY`。
