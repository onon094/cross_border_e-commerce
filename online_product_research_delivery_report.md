# 在线选品交付报告（三期 Muse 线）

- 日期：2026-12-26；演示：2026-12-29 周二课程演示；截止：2026-12-28 前推分支+报告。
- 基线：`feat/mvp-integration-demo @ 96dab7b0ffc041b1f15aac85a7b06699f01c94a5`
  （已核含 PR-01/PR-02 修复；`interface/web/services.py` 约第 173 行
  `online=False` 写死；现有路由 POST/GET `/api/product-research`）。
- 本线分支：`feat/online-product-research`（由主 agent 基于上述基线推送；
  本报告随分支提交，提交 SHA 以分支最新提交为准）。
- 边界：只改 `context/product_research/`、
  `interface/streamlit/pages/product_research_tab.py`、新增
  `interface/web/research_online.py`、本线测试与本报告；
  未改 `server.py`/`services.py`/`static/`/`run_web_demo.py`/根依赖/他线模块。
  金额 Decimal 禁 float；无密钥/Cookie/代理凭据入代码。

## 口径变更（重要）
上一轮「在线失败切该源 Mock」**已废止**。三期契约：在线采集失败返回失败
原因，不填模拟数据、不继续经营建议；模拟只能用户主动选择（mode="mock"）。
`collect_sources` 新增 `mode` 语义，旧参数 `online=True/False` 兼容映射到
online/mock；受影响的旧测试断言已更新（单/双源失败由「模拟/含模拟」改为
「失败/error、无模拟填充」），见测试节。

## 改动文件
- `src/ecommerce_agent_platform/context/product_research/providers.py`
  - `collect_sources(mode="online"|"mock")`：online 失败候选/趋势为空、
    SourceStatus 标「失败」error、contains_simulated=False、整体标
    「在线采集失败」/「实时（部分源失败）」；mock 保留 PR-02 演示样例匹配。
  - Google Trends 英国站修正：`trends_geo("UK")="GB"`、`trends_hl("UK")="en-GB"`，
    pytrends 与 explore/widgetdata 两条路径均使用 GB/en-GB。
  - Amazon 在线非 US 站守卫：明确提示「本轮仅支持美国站（US）演示」，
    不按 USD 解析其他站点价格。
- `src/ecommerce_agent_platform/context/product_research/pipeline.py`
  - `ResearchInput.mode`；在线不加载演示 extras；在线售价缺失不取竞品/
    演示默认值；第 9 步三重守卫（利润未核实 / 在线采集失败 / 无市场证据）
    任一触发建议强制「待核实」，未命中演示关键词不得按默认评分给「谨慎」。
- `src/ecommerce_agent_platform/interface/web/research_online.py`（新增）
  - `handle_online_research(payload)`（别名 `handle_product_research`）；
    keyword 缺失报错不默认演示词；金额/评分十进制字符串解析，float/非法
    按缺失待核实不按 0；缺评论正文、1688/Alibaba 供应商数据 warnings 明示。
- `src/ecommerce_agent_platform/interface/streamlit/pages/product_research_tab.py`
  - 文案同步三期口径：在线失败显示错误不切模拟，离线为用户主动模拟。
- `src/ecommerce_agent_platform/context/product_research/DEPENDENCIES.md`
  - 依赖清单更新（见下）。
- 测试：新增 `tests/unit/test_online_research_providers.py`（5 项）、
  `tests/integration/test_online_research_handler.py`（8 项）；
  更新旧断言 `tests/unit/test_product_research_providers.py`（3 项）、
  `tests/integration/test_product_research_pr01_pr02_regression.py`（1 项）。

## SWE 接入说明
- 建议新增路由 `POST /api/product-research/online`，处理函数
  `ecommerce_agent_platform.interface.web.research_online.handle_online_research(body)`，
  直接以 JSON 返回其结果。请求体除 `keyword` 外均可选：
  `marketplace`（缺省 US）、`mode`（online/mock，用户主动选择）、
  `sale_price`/`target_profit`/`fees_total`/`actual_quote`（十进制字符串）、
  `dimension_scores`（五维十进制字符串）。缺失不填演示默认值。
- `services.py` 约第 173 行写死 `online=False` 请改为透传前端 mode 开关
  到本函数，不要在服务层写死模式、不要失败自动切 mock。
- 前端开关：数据模式单选「在线采集 / 模拟演示（用户主动）」，默认在线；
  在线失败展示 `meta.warnings` 失败原因并提示可手动切换模拟，
  禁止前端静默改用模拟结果冒充在线结果。
- 统一返回契约：
  `{"status": ok/pending_verification/stop/error, "data": {...}|None,
    "meta": {"mode": online/mock, "source": str, "updated_at": ISO8601,
             "completeness": complete/partial/missing, "warnings": [str]}}`
  在线双源失败 status=error/completeness=missing；单源失败
  status=error/completeness=partial（保留另一源真实数据，建议待核实）；
  非 US 在线 status=stop；模拟未命中 pending_verification/missing。

## 测试（实际命令与结果）
```bash
cd ~/workspace/product-research-mvp   # 独立包镜像
PYTHONPATH=src ~/pr-venv/bin/python -X utf8 -m pytest -q tests/
# 47 passed（原 34 + 新增 13），0 失败，复跑确认
```
新增覆盖：UK→GB 映射、非 US 在线不支持、mode 语义（在线失败不自动切
模拟/模拟为用户主动选/非法 mode 拒绝）、在线成功统一契约无模拟标注、
单源失败 partial 无建议、双源失败 error/missing、站点不支持 stop、
模式切换 mock 含模拟、在线无演示默认值（利润/评分待核实）、keyword 缺失
报错、未命中关键词第 9 步不给「谨慎」。全部离线 fake 注入，不依赖外网。

## 美国站实际采集记录（2026-12-26，一次真实尝试）
经 `handle_online_research({"keyword":"pet water fountain","marketplace":"US",
"mode":"online"})` 真实入口采集，耗时约 1.9 秒，结果如实记录：
- Amazon：HTTP 503（可能限流/拦截），已停止该源，不绕过限制；候选 0。
- Google Trends：HTTP 429（可能限流），pytrends 未安装走 explore 接口
  同样被限流；趋势点 0。
- 整体 status=error、completeness=missing、contains_simulated=False、
  建议「待核实」，未填任何模拟数据。**未取得真实在线数据**；失败原因与
  新口径行为（报错停建议、不切模拟）符合预期。在线成功路径由离线 fake
  测试覆盖，真实联网成功仍待在可正常访问的网络下复测，不得绕验证码/限流。

## 依赖清单（请 SWE 统一更新根依赖）
- pytrends：建议加入根依赖（Google Trends 优先路径；传递引入
  pandas/requests 等，版本由 SWE 锁定）。缺失时走 explore 接口并标注。
- streamlit / pytest：页面与测试既有依赖。
- httpx / beautifulsoup4：本实现未硬依赖，无需因本模块新增。
- 核心业务仅标准库（urllib/decimal/json/re）。

## 未完成项（如实）
- 未跑全仓库全量测试（云端独立包镜像环境），待 SWE 合并集成分支后跑
  `PYTHONPATH=src python -X utf8 -m pytest -q` 全量并由 Codex 独立验收。
- 公共入口（路由注册、services.py mode 透传、前端开关）待 SWE 接入，
  本模块已提供处理函数与接入说明，未改公共文件。
- 真实在线采集成功未取得（见上 503/429 记录）；Amazon 非 US 站在线
  本轮明确不支持，后续如需支持须补对应币种与价格解析再开放。
- 评论正文、1688/Alibaba 供应商在线数据无来源，当前标缺失待核实。

## Codex 复验回归返修（2026-12-26）

- 问题：本线提交 c939f46 的 product_research_tab.py 覆盖了集成基线 96dab7b 页面，丢失 `_display_text` 与 `competitor_display_rows`，导致 tests/integration/test_mvp_three_line_integration.py 第 14 行导入 ImportError、该文件 10 项无法执行（Codex 三期三线独立复验）。
- 修复：按基线原文恢复 `_display_text`、`competitor_display_rows` 及竞品表 `st.dataframe(competitor_display_rows(result.candidates), width="stretch")` 调用；保留本轮在线失败提示与 mode 逻辑；未删除或放宽任何原有测试。
- 新增回归测试 tests/integration/test_online_research_competitor_rows_regression.py（3 项，复刻原集成测试竞品表全字符串/待核实/源码调用断言）。
- 测试：本包全量 `PYTHONPATH=src python -X utf8 -m pytest -q tests/` → 50 passed，0 失败。原集成文件 test_mvp_three_line_integration.py 依赖其他两线模块，云端独立包无法整文件复跑，待 Codex/SWE 在集成环境复跑（Codex 诊断副本此前全量 1035 passed、1 failed，失败为 SWE/AGY 错误码 erp_client_unconfigured vs erp_client_missing，非选品线）。
- 实际采集状态复核（2026-12-26 返修时再次真实尝试）：Amazon HTTP 503、Google Trends HTTP 429（pytrends 未安装），status=error、completeness=missing、未填模拟、建议待核实。**尚无在线采集成功证据**，不绕过限流/拦截，真实成功待合规网络与 pytrends 依赖入根依赖后复测。
- 通知 SWE 集成：本分支新提交即修复版，请 SWE 按报告上文接入 POST /api/product-research/online 并以 mode 分发、禁止携带演示默认价格/评分（Codex 复验 SWE 项 1）。
