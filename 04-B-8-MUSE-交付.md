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
