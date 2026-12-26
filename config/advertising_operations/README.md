# 广告运营页面配置

页面使用 `tests/fixtures/advertising_operations/normal.json` 与 `missing.json` 的匿名离线 mock；读取时标注 `source=offline_mock`、`is_mock=true`。正常样例覆盖 ACC-034 的两行加权对照（ACOS 14.71%，行平均 31.25%）、品牌/非品牌关键词、搜索词和展示位置；异常样例覆盖零分母、未成熟归因、缺币种/窗口及缺失计数。默认数据使用 `store-A`、`store-A_T恤_白_M`、`US-FBA-01`。

页面通过 `funnel.read_funnel_records` 和 `calculate_funnel` 读取并计算漏斗，通过 `diagnose_advertising`、`decide_inventory_budget`、`create_experiment`、`propose_change` 生成诊断、库存预算、单变量实验和 L2 提案。缺少币种、窗口或必要数据的记录会被阻断；零分母的比率为 `None` 并显示待核实，未成熟窗口为待核实。诊断与 CSV 使用相同的店铺、SKU、归因窗口、币种和品牌筛选；缺币种或窗口的阻断记录另行保留。库存预算使用匹配窗口和币种的漏斗数据及离线库存样例。低样本默认阈值 30 次点击仅是可配置的运营提示，并非任务书要求；低曝光分类另有独立的默认阈值 30 次展示。

独立运行：

```bash
PYTHONPATH=src python -m streamlit run src/ecommerce_agent_platform/interface/streamlit/pages/advertising_operations_tab.py --server.port 8504
```
