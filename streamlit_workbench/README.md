# 跨境电商 Agent 平台 · Streamlit 统一工作台（shadcn-admin 风格）

当前项目默认统一前端入口，已集成至主仓库 `streamlit_workbench/` 目录，并自动定位仓库根目录下的 `src/` 与 `config/`（也可通过环境变量 `ECOM_REPO_ROOT` 覆盖）。

## 统一首页

直接访问根地址。原来的六张业务卡片下方展示模拟店铺经营概览。五个业务页在本地样例模式下可以展开“店铺经营”。商品联查、日期推进和备份位于同一侧栏。演示角色默认计划员，完整模拟流程可选择管理员。

## 快速运行（Windows PowerShell）

```powershell
# 在仓库根目录执行（推荐开启 UTF-8 模式以兼容中文路径）
Set-Location streamlit_workbench
pip install -r requirements.txt
$env:NO_PROXY = "localhost,127.0.0.1,::1"
python -X utf8 -m streamlit run app.py --server.address 127.0.0.1 --server.port 8502 --browser.gatherUsageStats false
```

启动后访问：`http://127.0.0.1:8502/`。

## 目录结构

```text
streamlit_workbench/
├── .streamlit/config.toml        # 主题配色（Slate 浅灰画布 + 炭黑主色）
├── app.py                        # 统一入口：侧栏可收放二级导航 + 审批中心（含角色权限与行内审批）
├── ui_components.py              # 统一 UI 组件库（结论横幅 / KPI 网格 / 步骤条 / 证据条 / 评分条）
├── requirements.txt              # 前端运行依赖（streamlit / pandas / plotly）
├── adapters/                     # 只读适配层（自动对接上级仓库 src/ 与 config/）
│   ├── research_adapter.py       # 选品调研：意图识别 / Amazon / Trends / 类目树 BSR / FBA 利润 / 1688 缓存
│   ├── supply_adapter.py         # 供应链与补货：教学 ERP（只读）商品/库存/供应商/生效报价
│   ├── finance_adapter.py        # 利润与对账：教学 ERP（只读）销售/广告/汇率/应付/脱敏发票
│   ├── ads_adapter.py            # 广告运营：教学 ERP（只读）按同币种+同归因窗口分组加权
│   └── cs_adapter.py             # 客服与退货：knowledge_base.json 过滤 + sales-returns 探活
└── views/
    ├── home.py                   # 问题导向概览首页（五模块 + 审批中心入口）
    ├── research.py               # 选品调研（9 步调研目录 + 离线样例 / 在线采集）
    ├── supply_chain.py           # 供应链与补货（本地样例 6 步演示 + 提审）
    ├── supply_chain_erp.py       # 供应链与补货（教学 ERP 只读风险扫描与报价拦截）
    ├── profit.py                 # 利润与对账（月度损益滑块 + 6 步对账与复核提审）
    ├── ads.py                    # 广告运营（同币种同归因窗口加权 + 实验单草稿与提审）
    └── cs.py                     # 客服与退货（工单预警 + 三语气草稿 + 售后提审）
```

> 说明：本工作台全程**只读**，不会向教学 ERP 或外部电商平台写入订单、发信或修改广告出价；未接入的接口或缺失字段统一显示「待核实」，并区分「本地样例（推荐）」与「教学 ERP / 在线」。
