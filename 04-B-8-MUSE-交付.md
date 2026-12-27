# 04-B-8 · Muse 交付（用户端前端 /chat/）

- 基线：`integration/04b7-merged` @ `4e268f9390d3d53c3d709c04a0fd4e7c30f5add4`（GitHub 已核实；04-B-7 前端已合入，含 parseRichText/classifyChatFailure/ERP 状态/JSON 折叠与集成侧空窗/误报分页修复，本轮在基线版上增量修改，未丢失既有函数）
- 开发分支：`feat/04b8-chat-ui`（远端原不存在，云端 snapshot 推送创建；注意：推送工具以默认分支 main `fddc340` 为父，分支树不含集成基线其余文件，4 个改动文件本身均基于基线 `4e268f9` 原文增量修改，集成时请将这 4 个文件 cherry-pick/覆盖到基线，勿整分支 merge）
- 功能提交 SHA：`66f3c1585ea4cfa636e0aa2b969c81289f5ea309`（本报告修正为其后一提交，分支头以 GitHub 为准）
- 说明：Cue 退出本轮，成果保留；AGY 本轮后端未合入，本报告不宣称验证未合入后端；云端无 `04-B-8-AGY-响应样例.json`，未补测该样例，不阻塞。

## 改动文件（仅 chat 前端 + 自有测试 + 本报告）

| 文件 | 类型 |
|---|---|
| `src/ecommerce_agent_platform/interface/web/static/chat/chat.js` | 覆盖基线（基线 1033 行增量修改，保留 mount/renderCard/renderSources/renderTool 等全部既有函数） |
| `src/ecommerce_agent_platform/interface/web/static/chat/chat.css` | 覆盖基线（尾部追加样式，未改既有规则） |
| `tests/unit/test_04b8_MUSE_chat_ui.py` | 新增 |
| `04-B-8-MUSE-交付.md` | 新增（本报告） |

未改 Python 后端、ERP 参数、计算逻辑、共享契约；`index.html` 未动（根相对 `/chat/chat.css`、`/chat/chat.js` 已满足 /chat 与 /chat/ 加载，源码断言覆盖）；未推 main/demo/集成分支；未强推；全文件无 innerHTML。

## 实现内容

1. **卡片顶部结论先行**：新增纯函数 `cardHeadline`（已导出），卡片顶部依次展示结论、查询期间（未给日期显示「期间未确认」）、范围、币种、来源、缺项。窗口无明细（`ad_traffic_window_empty`/`overview_only_no_settlements`）结论明示「近期窗口无明细，无法核实近期金额（不显示为 0）」；历史总额字段单列折叠「历史总额（非近期，折叠）」并从主字段区移除，禁止当近期主数字；缺结算/分摊时结论待核实、不显示净利润对比；0 与未知严格区分（库存三量 0 显示 0，未知显示「未知」），前端不自行估算。
2. **库存与补货**：库存卡顶部一行展示 SKU/仓库/总量/可用/预留，店铺缺失经缺项与缺失字段提示展示；完整 1/1 不误报分页（沿用基线 singleComplete 判定）；部分分页显示已读/总数（如 100/1382）+「可收窄范围（店铺/类目/日期）后重试」；业务错误/部分成功/网络断开/配置未探测（ERP 尚未实测）继续区分；来源/工具/时间保留，重复来源摘要合并去重，长明细与脱敏 JSON 默认折叠。
3. **渲染完善**：在既有加粗/表格基础上补 `#` 标题、`-`/`1.` 列表、行内 `` `code` ``，全 createElement+textContent，注入文本原样纯文本；状态胶囊可换行不溢出；表单 label 与控件关联（数据模式 select、输入框 sr-only label，htmlFor/id）；桌面 1280/窄屏 390 无整页横向溢出（overflow-x hidden + 回放截图核看）。
4. **ERP 状态**：沿用 04-B-7 配置状态与实测连通分开，未实测明示不代表已联网。

## 五句回放实际结果（脱敏回放，非真实）

回放 fixture 同构假数据（无真实 SKU/店铺/凭据，未连真实 ERP/DeepSeek），云端 Chromium headless 截图桌面 1280 + 窄屏 390，人工核看首屏可区分近期无结果与历史金额：

1. 「最近广告费用是多少？」→ 结论无法核实近期金额（不显示为 0）、期间未确认、历史总额折叠单列。
2. 「查询近期销售和利润情况」→ 期间/范围/币种/来源齐，缺 settlements，利润待核实不显示净利润。
3. 「对比近期利润与广告费用」→ 缺结算+分摊，不显示净利润对比。
4. 「查询 MY-DEMO-R001-BL-S 的库存」→ 仓库 322、总量/可用/预留均为 0、缺店铺提示、无误报分页。
5. 「最近有哪些商品需要补货？」→ 已读取 100/1382、分页未读完+收窄范围提示、停止补货建议。

截图与回放页在云端 `~/workspace/04b8-chat-ui/replay/`（desktop.png / narrow-390.png / replay.html），未提交仓库。

## 测试

- 先复现：新增 04b8 测试在基线代码上 **6 failed / 2 passed**（标题/列表/代码、卡片结论、收窄提示与 label、node 纯函数缺失）。
- 修复后：`node --check chat.js` 通过；04b8 测试 **8 passed**（含 node 实测 parseRichText 标题/列表/代码/注入纯文本、cardHeadline 近期 vs 历史、库存 0 vs 未知）；既有 04b7 聊天 UI 回归在云端副本复跑 **9 passed**，合计 17 passed（分开计数，未合并冒充全量）。
- 未跑项：全仓库全量回归云端无完整仓库无法运行；本机 127.0.0.1:8526 实机与真实 ERP/DeepSeek 联调云端无法运行，未声称跑过，待 Codex/本机验证；AGY 本轮后端响应形态待合入后以真实样例复核卡片字段映射。

## 本机验证步骤（8526，不动 8519）

```powershell
cd C:\Users\Windows\Desktop\跨境电商\ecommerce_agent_platform_04B8_MUSE
git fetch origin; git checkout feat/04b8-chat-ui; git merge --ff-only origin/feat/04b8-chat-ui
D:\Anaconda\Anaconda3\envs\ecommerce_agent\python.exe -X utf8 -m pytest -q tests/unit/test_04b8_MUSE_chat_ui.py tests/unit/test_04b7_MUSE_chat_ui.py
# 以独立临时 SQLite、127.0.0.1:8526 启动后打开 /chat 与 /chat/，逐句核五问：结论先行、期间/币种/来源/缺项、历史折叠、库存三量与缺店铺、补货已读/总数、桌面与窄屏无横向溢出
```

## 未通过项 / 阻塞

- 无前端阻塞项。待办：全量回归、8526 实机、AGY 后端合入后真实五句联调与字段形态复核（历史总额/期间字段名若与后端实际不一致，前端已做多键名兼容，仍需真实样例确认）。

## 追加改版（2026-12-27 整页视觉改版 + 信息精简）

- 首页与结果页一起改：白底单列（880px）、单一蓝紫强调色；顶部一行品牌/数据模式/连接态/新对话；安全提醒缩为一句可展开提示；ERP 配置与实测压成一行状态条；空态简洁提问引导 + 三条快捷问题（点击直接发送）；粘性输入区 + 底部留白，不遮挡最后一条结果；窄屏可换行无横向溢出。
- 展示逻辑重构（非只改 CSS）：新增纯函数 `businessSummary`，每轮只给一个业务摘要——首句结论/为什么不能回答、关键指标最多 4 个（白名单：利润/广告费/ROAS/ACOS/销售额/销售订单/价格/评分）、库存行（SKU·仓库。可用/总量/预留 件）、列表默认 3 行、合并缺项一条、下一步、来源/期间/币种/更新时间一行。`renderCard/renderTool/renderSources/renderResponse/formatDisplayValue` 已重构：去掉遍历全部字段铺开，嵌套对象/数组禁止 JSON 入正文，隐藏 null/空串/空数组/内部 ID/接口路径/英文状态码/调用参数/重复元数据，保留有效 0 与业务否定，未知结构只给安全说明。
- 展开入口清单：「查看完整回答」（长回复且有结构化摘要时）、「查看历史汇总（历史总额，非近期）」、「展开其余 N 项」、「查看诊断信息（工具过程与原始数据）」（内含工具名称/状态、去重来源、脱敏原始 JSON 折叠）。只改展示不删接口证据。
- 默认可见字段清单：结论、库存三量、上述白名单指标、列表前 3 项（商品/价格/评分或问题/建议/待确认动作）、已读/总数、合并缺项、下一步、来源一行、模拟/审批标记、业务失败与部分分页横幅。
- 保留上一轮正确行为：erp_network_error 不误判不可达、200 业务失败/partial/缺字段/断网区分、ERP 配置与实测分开、期间未确认、历史折叠、0 vs 未知、加粗/表格/标题/列表/代码安全渲染、五场景结论口径。
- 测试：新增 `tests/unit/test_04b8_MUSE_redesign.py` 6 项，先复现 6 failed，修复后与 04b8 原 8 项、04b7 回归 9 项合计 **23 passed**；`node --check` 通过。含超长嵌套结果、零库存、缺项、部分分页、工具失败、长回复场景断言。
- 改前/后截图（同五场景脱敏 fixture，未提交仓库）：改前 `replay/before-desktop.png`、`replay/before-narrow.png`；改后 `replay/after-desktop.png`（1280）、`replay/after-narrow.png`（390）；空态 `replay/empty-desktop.png`、`replay/empty-narrow.png`。人工核看：结论与限制首屏可见、无横向溢出、输入框不遮挡。
- 未跑项不变：全仓库全量、本机 8526 实机、真实 ERP/DeepSeek 联调云端未跑，未冒充；AGY 后端未合入字段形态待真实样例复核。

- 改版提交 SHA：`2f5baf9c637f805f9dc7fe28e620e855a4b69197`（本报告补 SHA 为其后一提交，分支头以 GitHub 为准）。

## Codex 验收返修（真实结构适配，新分支 feat/04b8-chat-ui-fix）

- 背景：后端 dc60e71、前端 fa530ea、共同祖先 fddc340，禁止整分支覆盖；组合全量 1238 通过、5 失败、1 跳过。本返修另建干净分支 `feat/04b8-chat-ui-fix`，仅 chat.js/chat.css/04b8 测试（含新增真实结构测试）/本报告，基于 4e268f9 文件增量；云端 push-files 以 main 为父限制不变，集成 cherry-pick 这几个文件、勿整分支 merge、勿覆盖后端。远端无 feat/04b8-erp-backend 分支（后端 dc60e71 为本机提交），真实结构按基线 contracts.py/tools.py/module_data.py 构造代码提取。
- 修复 1 真实响应适配：businessSummary/cardHeadline 改读 result_cards[].result.items 与 tool_calls[].result；库存 0/0/0、仓库 322、店铺未绑定可见；结论不再是工具名；无有效摘要时正文首句可见、不只显示标题折叠答案。
- 修复 2 [object Object]：period.start_date/end_date 对象正确解析；缺项码/工具名/接口路径只放诊断折叠；期间无记录明说、不算 0；历史全量（ad_report_summary/sales_report_summary）只进「查看历史汇总」折叠。
- 修复 3 无卡片路径：长回复摘要+「查看完整回答」折叠，历史金额不进主视图；目录不完整读取范围只显示一次（已读取范围（非完整目录）：1000/1382，限定店仓），去掉重复 partial 横幅。
- 修复 4 五项回归：诊断折叠恢复来源/数据源更新时间/工具调用时间/对话响应时间/完整性/审批/卡片标题/缺项原始码（含 store_id（店铺缺失/未绑定）卡片与顶层两处）；真实模型标识（真实 DeepSeek 模型/真实模型＋模拟业务数据，仅 real_model_succeeded 且非错误时）；追问等待补充信息状态保留；错误溯源保留。未删未放宽任何测试。
- 验证：新增 tests/unit/test_04b8_MUSE_real_structure.py 用真实结构五句+无卡片样例先复现 4 failed/2 passed，修复后 6 passed；04b8 原 8 + 改版 6 + 真实结构 6 = 20 passed；04b7 回归 9 passed；node --check 通过。基线 test_agent_chat_ui.py 在云端 DOM shim 复刻 16 passed（1 项需后端集成未跑）；test_chat_demo_fixes_04b6.py 的 JS 断言脚本复刻全过（整文件需后端模块，待 Codex 组合复跑）。全量组合、本机 8526、真实 ERP 联调云端未跑，未冒充。
- 截图：replay/fix-desktop.png（1280）、replay/fix-narrow.png（390），真实结构脱敏样例回放，人工核看库存数字可见、无 [object Object]、主视图无英文技术字段、回复简洁（未提交仓库）。

## 二次返修（2026-12-27，Codex 二次复验后）

- 验证数据：AGY 真实 /api/chat 完整 result_cards 响应样例（q1-q10，本地回放，未提交仓库）。先复现：q6 广告费误显分组 36516.74、ROAS/ACOS 长小数；q7/q8 有数据误报「期间无记录」；q3-q5 首句仅日期。
- 修复 1 广告总额：汇总只认同期间同店同币种 `ad_report_summary.metrics`（[标签,值,备注] 数组），移除 selected_group/funnel 作为指标来源，禁止跨层取首个同名字段；q6 显示广告费 USD 101,081.93（待核验）、广告销售额 USD 421,174.48（待核验）、ACOS 24.00%、ROAS 4.17。分组金额不再冒充总额。
- 修复 2 有数据误报：`overview_only_no_settlements` 仅代表缺结算；`period_status=has_data` 或汇总 source_count>0 优先判有数据。q7 首句「净销售额 USD 518,575.27，广告费 USD 140,985.01（待核验），ROAS 4.17，ACOS 24.00%。缺结算与广告分摊依据，无法给出净利润对比。」q8 混币明示不可直接比较。真实空窗（empty_window）才显示无记录，q3-q5 首句直接回答（无记录/无法给出，不代表为 0）。
- 修复 3 格式：金额千分位+两位小数+币种；ACOS 后端给 24.00% 不重复换算、给 0.24 换算为 24.00%、给 24 按百分点；ROAS 两位小数；指标最多 4 个。
- 新增测试 tests/unit/test_04b8_MUSE_q6_q8_real_sample.py（6 项，结构与关键值提取自真实样例最小 fixture，样例原文件不提交）；既有历史金额断言按千分位格式化等价更新 1 处，未放宽。全部 04b8 测试 26 passed，node --check 通过。
- 截图：q6/q7 真实样例回放 replay/fix2-desktop.png（1280）、replay/fix2-narrow.png（390），已核看首屏直接回答、总额与 ROAS/ACOS 正确、无横向溢出；回放页含真实样例数据不提交仓库。
- 未跑项：组合全量、本机 8526、真实 ERP 联调云端无法运行，待 Codex 复跑；集成仍 cherry-pick 改动文件勿整分支 merge。

## 整合前优化（2026-12-27，Codex 三次复验通过后）

- 背景：前端 b17911c、后端 92eb13d 三次复验通过（独立前端相关测试 56 项通过），可进入整合；共同祖先 fddc340，**整合只取 chat.js、chat.css 和四份 Muse 测试**（test_04b8_MUSE_chat_ui.py、test_04b8_MUSE_redesign.py、test_04b8_MUSE_real_structure.py、test_04b8_MUSE_q6_q8_real_sample.py；本轮新增第五份 test_04b8_MUSE_preintegration_polish.py 一并取），勿整分支 merge。
- 优化 1 首句与指标卡去重：首句保留金额直答（含待核验/否定/币种），指标卡过滤首句已含的同金额/数值；q6 主视图 101,081.93 只出现一次，指标卡只留广告销售额。既有 q6 断言等价更新 1 处（总额在首句且只出现一次），未放宽。
- 优化 2 分页与下一步合并：分页范围与下一步合并为一条提示，nextStep 不再单独重复；目录缺项不再在缺项行重复。q2/q6/q7 主视图「下一步」只出现一次。
- 优化 3 来源店铺与币种：来源行显示店铺（q6 MIMI Apparel US；聚合口径显示全店铺汇总）与实际币种集合（q8 显示币种：CNY/USD，不再只写 USD）；来源友好名补连字符路径映射（ad-traffic/ad-report/sales-report）。
- 优化 4 接口路径：仓库/库存查询主视图与诊断来源行均不出现接口路径（友好名称替代，q10 首句中的 erp:/api/v1/inventory 已换为 ERP 库存数据）；原始路径仅保留在折叠诊断的脱敏 JSON 证据中。
- 优化 5 明细分页标注：广告卡分页文案改为「广告明细已读 500 / 790 条（共 5 页），明细分页未读完，上方汇总金额不受明细分页影响；下一步：…」，与汇总完整性分开表述，不再误读为汇总未读完或非完整目录；库存目录仍为已读取范围（非完整目录）1000/1382。
- 验证：真实完整 result_cards 样例 q1-q10 先复现（首句/指标同金额重复、下一步重复、来源缺店铺与币种集合、500/790 未标注、q10 首句露路径），新增 test_04b8_MUSE_preintegration_polish.py 5 项先 4 failed/1 passed，修复后全部 04b8 测试 31 passed，node --check 通过；q1-q10 主视图无接口路径、下一步至多一次。
- 截图：q6/q7/q8 真实样例回放 replay/fix3-desktop.png（1280）、replay/fix3-narrow.png（390），人工核看金额不重复、来源含店铺与币种集合、广告明细标注清楚、无横向溢出（未提交仓库）。
- 未跑项：组合全量、本机 8526、真实 ERP 联调云端未跑，待 Codex 整合复跑；未合并、未切换 8519。
