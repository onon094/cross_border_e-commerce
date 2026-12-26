# 供应链 Agent MVP 交付报告（含 SC-01 返修）

> **分支**：`feat/supply-chain-mvp`（基于 `main @ fddc340`，此前 MVP 收尾提交 `6151fce`，本次叠加 `SC-01` 阻断问题返修；未合并 `main`，未强制推送）。

## 1. 功能范围与闭环能力

1. **自然销量与动态窗口**：复用逐日读取、清洗、最长合格自然窗口（90/60/30/14/7 天及新品不足 7 天兜底）、在途四元组隔离去重与双日期（预计到达日判定抵扣，预计可售日仅展示）、`Fraction` / `Decimal` 精确计算。
2. **超预算强制升级审批（`D-2026-1226-01`）**：整箱货值严格超预算时保留建议数量并标记 `budget_conflict`，显示「超预算，待审批」与精确超支金额；小额超预算强制至少 `approval`，大额 `> 50` 万保持 `multi_approval`；硬停止（负库存/缺销量等）优先；双向预算变更同键冲突。
3. **风险分级与自治矩阵（FR-030 / FR-031）**：`control_plane/domain/policy/decision_engine.py`（`sc-policy-v1.0`），付款始终 `deny`，只读始终 `auto`，多级顺序 `purchase_manager → finance → director`。
4. **选商与采购单衔接（FR-024～027）**：独立模拟供应商配置 `config/supply_chain/demo_suppliers.json`（含合规/不合规/ERP 未建档）；未选供应商禁止虚构并提示补齐。
5. **多级审批与真实状态重放（FR-029 / FR-032）**：独立 `PolicyIntakeStatus` 保留 `03-C` 原枚举契约；重放如实返回 `PENDING` / `APPROVED` / `REJECTED` / `EXECUTED`，驳回终态不可重开或执行；禁止越权跳级。
6. **模拟 ERP 写入与 PO 幂等（FR-028）**：`infrastructure/erp/mock_writer.py` 复用 `03-G` `MockErpPurchaseValidator`；同键并发仅生成一次 `SIM-PO-xxxx`；未建档供应商被权威拒绝。
7. **追加式审计账本（FR-033）**：线程安全 `InMemoryAuditLedger`，按 `run_id` 记录带时区时间戳、角色、动作、前后状态、预算/货值、策略版本、审批号、PO 号、结果、原因与 `is_mock=True`。
8. **完整 Streamlit 演示页面**：`replenishment_tab.py`（零 `st.selectbox`，离线可跑）。

## 2. 本轮 SC-01 阻断问题返修说明

- **问题描述**：在 `6151fce`（及集成版 `3e9a9c0`）中，白色 M 码生成 `REQ-0001` 草稿后，若切到红色 T 恤、切缺销量停算或改预算为 `4799` 并重新试算（`REQ-0002`），界面仍允许点击「提交模拟审批」把旧的 `REQ-0001` 白色 240 件、预算 10000 草稿送审，且账本 `po_submitted` 误记到 `REQ-0002`；服务层 `submit_purchase_order()` 也未核验传入 `budget_cny` 是否与原草稿一致。
- **修复内容（双层强校验）**：
  1. **服务层** [service.py](src/ecommerce_agent_platform/context/supply_chain/application/mvp_workflow/service.py)：新增 `_PurchaseOrderDraftBinding`，在 `build_purchase_order_draft()` 记录权威绑定（`run_id`、`idempotency_key`、`sku_key`、`supplier_id`、`qty`、`unit_price_cny`、`total_amount_cny`、`budget_cny`）；已登记或提交后的同幂等键禁止覆写；`submit_purchase_order()` 提交前逐项校验（若跳过 `build` 则同步核对补货草稿），错配立即拒绝（`status="stop"`、`PolicyIntakeStatus.CONFLICT`、`approval_id=None`），不新建审批，审计事件 `po_submit_context_mismatch` 归属原 `run_id`。
  2. **页面层** [replenishment_tab.py](src/ecommerce_agent_platform/interface/streamlit/pages/replenishment_tab.py)：新增 `_build_po_draft_context()`、`_invalidate_active_po_draft()` 与历史草稿字典 `sc_po_drafts_by_key`；在切换商品、切换场景、修改参数、恢复默认及新试算（含停止态/上下文变化）时立即清空活动草稿并禁用 `sc_submit_approval_btn`；送审严格以草稿自身 `idempotency_key` 与 `budget_cny` 调用服务层；提供「按原请求恢复历史草稿」回调（`sc_restore_draft_radio` + `sc_restore_po_btn`），显式恢复原参数、原结果与原草稿后方可继续提交。
  3. **回归测试** [test_sc01_stale_po_draft_guard.py](tests/integration/test_sc01_stale_po_draft_guard.py)：覆盖 UI 三种复现场景（切红 / 缺销量 / 改预算 4799）、显式按原请求恢复送审与审计一致性、服务层预算/run_id/SKU/供应商/数量/单价错配拦截、合法重放及提交后禁止覆写。

## 3. 验证结果（`ecommerce_agent`，断网离线）

| 检查项 | 结果 |
|---|---|
| 修复前 `test_sc01_stale_po_draft_guard.py` | `5 failed in 4.84s`（完整复现 SC-01 UI 与服务层缺陷） |
| Codex 复验逻辑探针（`ui.py` 三场景 + `probe.py` `4799 vs 4800`，带 `sys.addaudithook` 禁外连） | **`SC01_CODEX_REPRO_CHECK=PASS`**（三场景 `submit_enabled=False, apr_id=None, apr_count=0, po_submitted_entries=[]`；`probe` 中 `4799->4799` 通过、`4799->4800` 拦截） |
| 全量断网 UTF-8 回归（`socket` 拦截全部非回环连接） | **`789 passed in 33.21s`（`0` 失败、`0` 跳过、`EXTERNAL_NETWORK_ATTEMPTS=0`）** |

## 4. 启动命令

```powershell
cd "C:\Users\Windows\Desktop\跨境电商\ecommerce_agent_platform"
D:\Anaconda\Anaconda3\shell\condabin\conda-hook.ps1
conda activate ecommerce_agent
python -X utf8 -m streamlit run streamlit_app.py --server.port 8501
```

## 5. 工程边界与已知限制

- 本轮仅修改：`src/ecommerce_agent_platform/context/supply_chain/application/mvp_workflow/service.py`、`src/ecommerce_agent_platform/interface/streamlit/pages/replenishment_tab.py`，新增 `tests/integration/test_sc01_stale_po_draft_guard.py` 与本报告 `supply_chain_mvp_delivery_report.md`。
- 未修改 `streamlit_app.py`、`share/`、`interface/streamlit/app.py`、`metric_cards.py`、`pyproject.toml` 及选品/利润模块。
- 全程内存模拟（`is_mock=True`），无真实 ERP 写入、无真实下单、无付款；跨进程持久化与真实 ERP 只读证书联调按原规划另排。
