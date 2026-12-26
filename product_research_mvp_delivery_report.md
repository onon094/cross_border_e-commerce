# 选品调研 Agent MVP 交付报告（Dev B）

- 日期：2026-12-26；演示：2026-12-29 周二课程演示（断网依次选品/采购/对账，全程模拟不下真单）
- 交付形态：先以**独立模块包**开发（目录严格镜像独占路径），后经用户 2026-12-26 明确授权上传远程分支。
- **分支已创建并上传**：仓库 `onon094/cross_border_e-commerce`，`main` HEAD 核实为 `fddc340fca065554ec5149b1c99b09f73e2c9d94`（752 项测试通过）；分支 `feat/product-research-mvp` 已基于该基线创建，模块文件以单个快照提交上传至该分支（提交 SHA 见分支最新提交）。**未推 main、未强推、未合并。**
- **上传范围（仅独占路径）**：`src/ecommerce_agent_platform/context/product_research/` 全部文件、`src/ecommerce_agent_platform/interface/streamlit/pages/product_research_tab.py`、`tests/unit/` 与 `tests/integration/` 本模块 4 份测试、`tests/fixtures/product_research/` 3 份夹具、`config/product_research/config.json`、本报告。基线中 `context/product_research/` 仅有 `.gitkeep`，其余目标路径在基线均不存在，无覆盖既有文件。独立包根 `README.md` **未上传**（避免覆盖仓库根 README），venv/缓存未上传，无密钥/Cookie/代理凭据。
- **仍未做（如实）**：未在克隆仓库内运行代码，未跑原 752 项全量回归（仅本模块 20 项在独立包内实测全过）；未挂载公共导航 `render()`（按边界不改公共文件，待集成负责人处理）；在线采集未取得真实数据（Amazon 空结果、Trends 429，双源已正确降级 Mock）。请审核方（Codex）在真仓库跑 `python -X utf8 -m pytest -q` 全量（原 752 + 本模块 20）并做断网九步 + 8502 页面验收。

## 已读 / 未读资料（如实清单）
已读（经 Windows 配对同步口径 + 老师源码纯文本参考）：
1. 并行开发总规范要点（三线端口 8501/8502/8503、会话键 sc_/pr_/pf_、启动命令、交换契约）。
2. 九步业务说明要点（样本非市场容量、估算标注、评论词典置信度低、供应商未审核、宠物饮水机供应商样例）。
3. 老师爬虫源码纯文本参考 `amazon_crawler_app.py` / `google_trends_demo.py`：**只参考接口与解析逻辑，未运行老师代码，未照抄整文件**；接口签名保持兼容 `AmazonSearchCrawler.search(keyword, marketplace="US", limit=10)`、`GoogleTrendsProvider.fetch(keyword, marketplace="US", timeframe="12m")`。

未读（逐项）：
- 选品调研正式任务书原文（本地 Windows，仅经转述要点开发）、需求决策记录；
- 爬虫 zip 内需求规格说明书 md、两份指导 PDF（未细读，不声称读过）；
- 真仓库公共契约（`streamlit_app.py`、`share/`、`interface/streamlit/app.py`、公共组件、根依赖）、原 752 项测试；
- `control_plane/`、`context/supply_chain/`、`context/profit_reconciliation/` 其他模块文件。

## 实现概要
- 九步：1 市场概览（需求/样本量/价格带/品牌集中度估算标注）2 趋势分析（相对热度/方向/增长率/峰值月份/同比/季节性，下行先判季节性、证据不足标待核实不自动淘汰）3 类目穿透 4 竞品分析 5 评论分析（词典情感置信度低标注）6 关键词研究 7 利润测算 8 供应商寻源（线索未审核）9 综合评分。
- 评分：市场需求30/趋势15/竞争25/利润20/供应链10；A≥80、B65–<80、C50–<65、D<50；任一维证据不足 → 总分 null、等级/建议待核实，不补零硬打分。
- 利润：最高采购价=售价−目标利润−非采购费用（佣金/FBA/头程/广告/退货/其他）；净利润=售价−实际报价−非采购费用；利润率=净利润/售价。异币种无汇率待核实不硬算。验收样例精确通过：30/6/15→9.00 USD；报价8→净利7.00 USD、23.33%。
- 金额/标识：读取转 Decimal、禁 float、保留原始分币整数、交换十进制字符串、展示两位 ROUND_HALF_UP、币种显式 USD/CNY、中间不提前舍入；store_id/sku_key/order_id/record_id 字符串保留前导零；ASIN 不冒充 sku_key（代码强校验）；日期 YYYY-MM-DD、采集时间带时区 ISO8601；status 用 ok/pending_verification/stop/error。
- 可信度：缺失 null/待核实列缺项不补零；不拿排名/评论数/Trends 指数冒充销量（sales_volume 恒 null）；样本非完整市场容量；BSR/搜索量/CPC 估算标注、无证据待核实。
- 双源：真实入口 Amazon（urllib+超时+UA+data-asin 谨慎解析，captcha/robot check 立即停）与 Google Trends（pytrends 可选优先，缺失尝试公开 explore/widgetdata）；每源独立超时/异常隔离，网络失败/限流/验证码/空结果/解析失败切该源 Mock 并标注失败原因，绝不绕过限制、不用代理凭据。页面默认离线、一键在线；分源标实时/缓存/模拟+采集时间+失败原因；任一模拟整份标「含模拟」。
- 页面：中文商业看板，关键词→九步→趋势图→竞品表→利润→评分→建议→下载 Markdown 报告；`render()`+独立入口，端口 8502，会话键全 `pr_` 前缀，不建根 `pages/`。未改任何公共文件；依赖单列 `context/product_research/DEPENDENCIES.md`，未建根依赖文件；无密钥/Cookie/代理凭据/真实隐私数据。

## 与旧流程差异（注明）
- 趋势下行：旧流程会提前终止；按任务书改为先判同比/季节性，证据不足标待核实并继续九步（断网完整演示优先）。
- 利润率低于 25% 目标线：旧流程提前终止；本实现只提示不终止（验收样例 23.33% 仍完整演示）。

## 假设清单
- 推荐映射：A=推荐、B/C=谨慎、D=放弃、证据不足=待核实（任务书未细化 B/C 区分）。
- 五维评分由页面证据分输入（演示默认 80/70/65/75/70 → 72.75 B 谨慎），非自动编造；取消「证据齐全」即待核实。
- Mock 夹具全部为演示假设（ASIN B0DEMOxxxx、供应商 40 元/MOQ500/首批 20000 元、试销多备占用 16000 元均标注演示假设）。
- 非 US 站币种暂统一 USD 标注待 Codex 核公共契约后修正（见交接清单）。

## 测试（实际命令与结果）
环境：包外 venv `~/pr-venv`（不提交），streamlit 1.69.0 / pytest 9.2.0（pip --no-cache-dir 安装成功；/tmp 空间不足已改放 home）。
```bash
cd ~/workspace/product-research-mvp
PYTHONPATH=src ~/pr-venv/bin/python -X utf8 -m pytest -q tests/
# 20 passed in 1.95s
```
覆盖：Decimal/分币/ROUND_HALF_UP/禁 float、利润验收样例精确值+费用拆分+负值不截断+异币种待核实/有汇率、评分权重与 A/B/C/D 边界+证据不足、ID 前导零/ASIN≠sku_key、Amazon HTML 解析、离线双 Mock、Amazon 单源失败、Trends 单源失败、双源失败兜底、接口签名兼容、断网九步完整演示、趋势下行待核实不淘汰、Streamlit AppTest 页面测试（无异常、含模拟、pr_ 会话键、九步、最高采购价 9.00 USD）。
- Streamlit 独立启动冒烟：8502 端口 HTTP 200（headless，验证后已停）。
- **在线采集实测（2026-12-26，云端）**：Amazon 返回空结果/页面结构变化未解析到候选 → 切 Mock 并标注；Google Trends HTTP 429 限流（pytrends 未安装）→ 切 Mock 并标注；整份「含模拟」，双源失败兜底真实生效。**未取得真实在线数据**，在线解析正确性未做真实联网验收，演示请默认离线；如需在线验收，须在可正常访问的网络下由 Codex/用户复测，不得绕验证码/限流。
- **未跑**：原仓库 752 项全量回归（未进克隆仓库，见上）。

## 交接清单（审核方 Codex 在真仓库做）
1. 拉取分支 `feat/product-research-mvp`（基线 `fddc340`），核对本报告「上传范围」文件清单与分支差异，确认未改公共文件、未推 main。
2. 核公共组件契约后挂载 `render()`（不改 `streamlit_app.py`/`share/`/公共组件，除非技术负责人批准）；核非 US 站币种映射、交换契约字段（store-A / store-A_T恤_白_M / US-FBA-01 演示值对齐）。
3. 跑离线全量 `python -X utf8 -m pytest -q`（原 752 + 本模块 20），确认无回归；断网九步演示 + 8502 页面人工验收。启动：`PYTHONPATH=src python -m streamlit run src/ecommerce_agent_platform/interface/streamlit/pages/product_research_tab.py --server.port 8502`。
4. 如需在线采集：评估是否引入 pytrends/httpx/bs4 到根依赖（本模块未改根依赖，见 DEPENDENCIES.md），并在合规网络下复测双源真实返回；不得绕验证码/限流。

## 文件清单
见包内目录；核心：money.py / models.py / profit.py / scoring.py / providers.py / pipeline.py / __init__.py / DEPENDENCIES.md、product_research_tab.py、3 份 fixtures JSON、config.json、4 份测试文件、README.md、本报告。

## 返修 PR-01/PR-02（2026-12-26）

依据 Codex 独立功能测试（集成提交 3e9a9c0，837 项全过但异常场景未过）一次性返修两项，只改 product_research 独占目录与本模块测试，金额继续 Decimal 禁 float，未改公共文件与他线模块。

### PR-01（阻断）：费用空白/非法按 0 兜底高估利润
- 问题：默认售价 30、采购价 8、非采购费用 15 改为空或 `bad` 运行，状态 ok、利润 7→22。
- 根因：页面 `fees={"其他费用": fees_total} if fees_total else {}`，空白/非法时 `_money_input` 返回 None → `fees={}`；`profit.calculate_profit` 空 fees 按 0 合计。
- 修复：`profit.py` 中 fees 为 None/空 dict/任一值为 None → missing 记「非采购费用缺失，利润待核实（不按 0 兜底）」，fees_total/最高采购价/净利润/利润率全 None，status=pending_verification；明确填 Money(0) 合法正常计算。页面恒传 `{"其他费用": fees_total}`（含 None），非法文本保留 st.error 且与空白同为缺失阻断。流水线第 9 步：profit.status != ok 时建议强制「待核实」、step9 pending（总分可保留展示），修正费用后恢复确定建议。
- 验证：空白/非法 → 利润步 pending、无 22 利润、建议待核实；费用明确 0 → 净利 22.00 USD 合法；改回 15 → 净利 7.00 USD、利润率 23.33%、建议恢复谨慎。

### PR-02（高）：换关键词仍串用演示商品数据
- 问题：输入 `wireless keyboard` 仍返回 pet water fountain 趋势与饮水机竞品，报告沿用新关键词。
- 根因：`providers.collect_sources` 无条件加载 Mock、`pipeline` 无条件加载 extras，均不校验关键词/站点与夹具匹配。
- 修复：定义演示样例匹配（`pet water fountain` + `US`，规范化 strip/小写/多空格折叠）。需要 Mock 时（离线或在线失败降级）先校验，未命中 → 该源不返回演示数据（candidates 空、trend 空序列），SourceStatus mode=「未命中」、status=pending_verification、simulated=False，原因明确「无对应模拟样例…请切回演示词或待核实，禁止串用其他商品数据」；在线真实成功数据不受影响，单源失败降级同样校验、另一源真实数据保留。extras 仅命中演示样例才加载，未命中类目/评论/关键词/供应商各步待核实（显式传入 extras 尊重调用方）。页面未命中明确报错提示并引导切回 pet water fountain/US，竞品为空显示待核实文案。跨站点（pet water fountain + UK）离线同样未命中。
- 验证：wireless keyboard 离线 → 候选/趋势/extras 全待核实、报告不含 B0DEMO/DemoPaws 演示竞品；在线单源失败+未命中不串用、双源失败+未命中双源均不串用；演示词+US 离线原行为不变（九步、72.75、净利 7）。

### 改动文件
- `src/ecommerce_agent_platform/context/product_research/profit.py`
- `src/ecommerce_agent_platform/context/product_research/providers.py`
- `src/ecommerce_agent_platform/context/product_research/pipeline.py`
- `src/ecommerce_agent_platform/interface/streamlit/pages/product_research_tab.py`
- 新增回归测试 `tests/integration/test_product_research_pr01_pr02_regression.py`（14 项：PR-01 单元/页面、PR-02 单元/集成/页面、跨站点、单源/双源失败）
- 本报告

### 测试结果（如实）
```bash
cd ~/workspace/product-research-mvp
PYTHONPATH=src ~/pr-venv/bin/python -X utf8 -m pytest -q tests/
# 34 passed（原 20 + 新增 14），0 失败
```
全仓库 837 项全量在云端独立包无法运行，**未声称已跑 837**；请 Codex 在集成分支复验全量 `python -X utf8 -m pytest -q` 并按 PR-01/PR-02 复现步骤回归异常场景。
