# 广告运营 Agent MVP 交付报告

## 交付范围

- 基线：`feat/mvp-integration-demo`，提交 `3e9a9c05017cdffd1b9a7ae4dcc407e22f0fc625`。
- 功能分支：`feat/advertising-operations-mvp`。
- 独立中文页面：`src/ecommerce_agent_platform/interface/streamlit/pages/advertising_operations_tab.py`，入口为 `render()`，会话键使用 `ad_` 前缀。
- 离线匿名数据：`tests/fixtures/advertising_operations/normal.json` 和 `missing.json`，默认店铺 `store-A`、SKU `store-A_T恤_白_M`、仓库 `US-FBA-01`。
- 数据来源标记为 `offline_mock` 和 `is_mock=true`。页面仅生成诊断、实验单和模拟拦截记录，无外部广告平台执行能力。

## 启动与回归

```bash
PYTHONPATH=src python -m streamlit run src/ecommerce_agent_platform/interface/streamlit/pages/advertising_operations_tab.py --server.port 8504
PYTHONPATH=src python -X utf8 -m pytest -q
```

本次修复后使用 Python 3.12.3 完成完整离线回归：**885 passed，0 failed**；广告决策单测与页面 AppTest 合计 **31 passed**（其中 AppTest 10 项）。独立基线副本曾以 Python 3.12 跑出 837 项通过。

## 主要功能与验收

- ACC-033：`10000` 展示、`200` 点击、`20` 订单、`100 USD` 花费、`800 USD` 归因销售额，测试 CTR `2.00%`、CPC `0.50 USD`、CVR `10.00%`、ACOS `12.50%`、ROAS `8.00`。
- ACC-034：`10/20` 与 `40/320` 先加总后相除，加权 ACOS `14.71%`，错误的行均值 `31.25%`。页面按当前实际筛选动态对照。
- ACC-035：按币种及 7/14 天归因窗口分组；缺窗口或币种的记录标记 `stop` 并保留原因，其他有效分组仍可用。已知组内必要字段缺失时，该组汇总及比率为 `None`、状态为 `stop`。
- ACC-036：实验单包含单一主变量、主指标、护栏指标、预算上限、停止线、负责人、回退、混杂因素与观察限制，并可导出 CSV。
- ACC-042：零分母返回 `None`，页面显示“待核实”；未成熟归因标记待核实，并注明归因不代表因果增量。
- ACC-043：竞价、预算、否定关键词三类请求只生成 L2 提案；未经授权的模拟执行被阻断并留记录，任何授权状态均不会触发外部真实操作。
- 库存决策使用同币种、同归因窗口的归因销售及广告前贡献率估算预算上限，并结合仓库可售天数与补货 ETA 给出风险、负责人和分经营模式建议。铺货、精品、品牌分别显示专属只读建议，优先读取离线库存 `mode_recommendations[mode].action`，缺省时支持 per-mode `action` 或安全默认值；预算口径或库存资料缺失时阻止盲增预算。

## 输入输出与集成契约

本节是 MVP 约定，不代表任务书定义了完整 API 或 JSON schema。数据读取与计算分层：交换金额可用十进制字符串，读取时转为 `Decimal`；计算层只接受 `Decimal` 或 `int`，拒绝字符串和 `float`。件数是非负整数；店铺、SKU、仓库、记录等标识应为字符串并保留大小写和前导零。金额及比率展示使用两位 `ROUND_HALF_UP`，中间值不提前舍入。业务日期采用 `YYYY-MM-DD`，时间戳使用含时区 ISO 8601。

- `funnel.read_funnel_records(rows, source=..., is_mock=..., collected_at=...)`：读取行字段 `ad_id`、`currency`、`attribution_window_days`、`impressions`、`clicks`、`conversions`（亦接受 `orders`）、`spend`、`revenue`、`window_matured` 与来源标记；读取层负责金额字符串解析。
- `funnel.calculate_funnel(records, low_sample_cutoff=...)`：接收规范化记录，输出 `FunnelReport`；`groups` 按 `(currency, attribution_window_days)` 隔离，含聚合原值、CTR/CPC/CVR/ACOS/ROAS、`row_average_acos`、状态及提示；`rejected_records` 记录被阻断行及原因。零分母和缺失输出 `None`，不是零或无穷大。
- `decisions.diagnose_advertising(records, filters=..., low_sample_cutoff=..., low_exposure_cutoff=...)`：记录包括 `id`、`keyword`、`search_term`、`placement`、`brand_class`、漏斗计数及数值；输出保留筛选的三个维度结果、诊断、缺失项与来源。品牌分类为 `brand`、`non_brand` 或 `unknown`。
- `decisions.decide_inventory_budget(...)`：输入同口径销售额、广告前贡献率、ACOS、币种、归因窗口、可售天数、补货 ETA、经营模式和负责人；可选 `mode_advice` 用于传入离线模式建议，返回的 `alternatives[0]` 即该模式建议，其后保留通用备选动作。币种为 `USD`/`CNY`，窗口为 `7`/`14`；输出 `budget_cap`、库存风险、是否可盲增预算、建议及状态。简化上限公式为广告前贡献率 × 归因销售额，前提是币种、归因窗口和业务口径一致。
- `decisions.create_experiment(...)` 生成实验单；`decisions.propose_change(...)` 对 `bid`、`budget`、`negative_keyword` 产生提案、原生审批状态及阻断日志，不执行实际变更。
- 交换状态使用 `ok`、`pending_verification`、`stop`、`error`；`ok` 不是审批通过。保留来源与 mock 标记，缺数及阻断提供原因。

低样本默认以 **30 次点击**为提示边界：低于 30 提醒数据少，不判定无效；这是本实现可配置的保守演示默认值，目的是提醒小样本波动，不是任务书规定或统计显著性结论。低曝光分类另设可配置的 **30 次展示**默认边界，便于演示低曝光诊断，同样不是任务书规定。单测分别覆盖点击数和展示数阈值以下、恰好及以上；点击 warning 断言 29 次触发、30 次与 31 次不触发。

## 公共集成交接

本分支没有修改公共入口、公共组件或根依赖。后续由集成负责人决定是否在统一 Streamlit 主入口接入页面，并统一跨模块字段映射、页面配置与展示；当前可独立使用 8504 端口演示。不得将模拟审批状态解释为真实授权，也不得将模拟数据或提案直接连接真实广告平台执行。
