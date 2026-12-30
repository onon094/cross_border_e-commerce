# ACC-015 模拟 ERP 幂等写入与回执验收

- **需求条款**：SRS §8.2.10 `FR-028 ERP 写入（权威校验 + 幂等）`；§17.1 `ACC-015`
- **本轮分级判定**：**A（课程模拟 ERP 范围全部 7 项通过；不涉及真实 ERP 生产写入）**
- **脱敏证据**：[`evidence/acc003_acc013_acc015_goldens.json`](evidence/acc003_acc013_acc015_goldens.json)

## 一、PO 编号与示例口径说明

- SRS §8.2.10 `FR-028` 规定输出为：**ERP 回执（PO 号、`confirmed`/`rejected`、消息）**，并未强制指定前缀。
- SRS §17.1 括号中的 `PO-2026-0001` 为**示例编号**；既有测试 `tests/unit/test_04b10_alignment.py:86` 明确禁止在 E2E 中写死 `PO-2026-0001`。
- 平台模拟 ERP 写入器输出 **`SIM-PO-0001`** 且明确标记 `is_mock=True`，避免将模拟单据误认为真实 ERP 单据。

## 二、7 项生命周期检查实测

| # | 检查项 | 实测结果 |
|---|---|---|
| 1 | 未审批禁止写入/执行 | `intake.mark_executed()` 抛出 `InvalidApprovalTransitionError` ✅ |
| 2 | 审批通过后允许写入 | `purchase_manager` 审批通过后写入返回 `confirmed` ✅ |
| 3 | 生成唯一模拟 PO 号 | `po_id="SIM-PO-0001"`, `is_mock=True`, `reused=False` ✅ |
| 4 | 同键重复提交幂等 | 返回同一 `SIM-PO-0001`, `reused=True`, `writer.count() == 1` ✅ |
| 5 | 同键异载荷冲突拦截 | 数量 240→300 返回 `rejected` (`idempotency_conflict`), `po_id=None`, `writer.count() == 1` ✅ |
| 6 | 回执可追溯审批单号 | `r1.approval_id == apr_id` 且 `ex.executed_po_id == "SIM-PO-0001"` ✅ |
| 7 | 到货跟踪绑定同一回执 | `web_services.SupplyChainRuntime` 沙箱执行后绑定 `SIM-PO-0001` 与 ETA，核销返回 `arrived` ✅ |

## 三、自动化回归

- `tests/workbench/test_round6_acceptance.py::test_acc015_mock_erp_7_checks_and_arrival_binding` → **PASS**
- 既有测试 `tests/unit/test_control_plane_policy_and_erp_writer.py`、`tests/integration/test_supply_course_04b11.py` → **PASS**
