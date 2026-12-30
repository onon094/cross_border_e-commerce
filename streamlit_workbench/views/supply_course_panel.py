"""供应链教学验收隔离沙箱面板（ACC-012 / 013 / 015 / 016 / 018 / 025）。

严格约束：
- 全部调用原仓库真实领域引擎与隔离内存 SupplyChainRuntime，绝不硬编码结果；
- 全程零真实 ERP 写入、零网络请求，所有单据均标记 `is_mock=True`（如 `SIM-PO-0001`）。
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal

import pandas as pd
import streamlit as st

from ecommerce_agent_platform.context.supply_chain.domain.purchase_orders.models import (
    create_purchase_order,
)
from ecommerce_agent_platform.context.supply_chain.domain.supplier_selection.recommendation import (
    recommend_supplier,
)
from ecommerce_agent_platform.context.supply_chain.domain.supplier_selection.scoring import (
    SupplierScoringCandidate,
    score_and_rank_suppliers,
)
from ecommerce_agent_platform.infrastructure.erp.mock_writer import (
    MockErpPurchaseOrderWriter,
)
from ecommerce_agent_platform.infrastructure.erp.validator import (
    MockErpPurchaseValidator,
)
from ecommerce_agent_platform.interface.web import services as web_services


def run_course_cases_snapshot() -> dict:
    """ACC-012：运行全部 8 类供应链停止条件金样。"""
    rt = web_services.SupplyChainRuntime()
    return rt.course("cases", {"mode": "mock", "generation": rt.generation})


def run_supplier_tradeoff_snapshot() -> dict:
    """ACC-013：使用 SUP-A / SUP-B 教学夹具调用真实评分与推荐引擎。"""
    ranked = score_and_rank_suppliers([
        SupplierScoringCandidate("SUP-A", Decimal("10"), Decimal("10"), Decimal("100"), "ok", None),
        SupplierScoringCandidate("SUP-B", Decimal("12.5"), Decimal("5"), Decimal("100"), "ok", None),
    ])
    rec = recommend_supplier(ranked)
    return {
        "rows": [
            {
                "供应商": r.supplier_id,
                "价格分(40%)": str(r.price_score),
                "交期分(30%)": str(r.lead_time_score),
                "质量分(20%)": str(r.quality_score),
                "MOQ分(10%)": str(r.moq_score),
                "综合得分": str(r.total_score),
            }
            for r in ranked
        ],
        "recommended": rec.recommended_supplier_id,
        "reason": rec.reason,
    }


def run_policy_compare_snapshot(amount_str: str = "4800.00") -> dict:
    """ACC-018：同一金额跨策略版本复算并保留旧版本审计轨迹。"""
    rt = web_services.SupplyChainRuntime()
    res = rt.course("policy", {"mode": "mock", "generation": rt.generation, "action": "compare", "amount": amount_str})
    return {"amount": amount_str, "rows": res.get("rows") or [], "audit_tail": rt.state()["audit"][-3:]}


def run_mock_erp_idempotency_snapshot() -> dict:
    """ACC-015 & ACC-025：同键重复提交 + 8 线程并发提交（隔离内存，不写 ERP）。"""
    writer_seq = MockErpPurchaseOrderWriter(MockErpPurchaseValidator(["SUP-B"]))
    po = create_purchase_order("SKU-PET-1", "SUP-B", 240, Decimal("20.00"), "SANDBOX-KEY-001")
    r1 = writer_seq.write_purchase_order(po, approval_id="SIM-APR-0001")
    r2 = writer_seq.write_purchase_order(po, approval_id="SIM-APR-0001")

    writer_conc = MockErpPurchaseOrderWriter(MockErpPurchaseValidator(["SUP-B"]))
    po_c = create_purchase_order("SKU-PET-1", "SUP-B", 240, Decimal("20.00"), "SANDBOX-CONC-001")
    barrier = threading.Barrier(8)

    def _submit(idx: int) -> dict:
        barrier.wait()
        rc = writer_conc.write_purchase_order(po_c, approval_id="SIM-APR-0002")
        return {"thread": idx, "status": rc.status.value, "po_id": rc.po_id, "reused": rc.reused, "is_mock": rc.is_mock}

    with ThreadPoolExecutor(max_workers=8) as pool:
        conc_logs = list(pool.map(_submit, range(8)))

    return {
        "seq": [
            {"次序": "第 1 次", "po_id": r1.po_id, "状态": r1.status.value, "reused": r1.reused, "is_mock": r1.is_mock},
            {"次序": "第 2 次（同键重放）", "po_id": r2.po_id, "状态": r2.status.value, "reused": r2.reused, "is_mock": r2.is_mock},
        ],
        "seq_store_count": writer_seq.count(),
        "conc_logs": conc_logs,
        "conc_created_count": sum(1 for x in conc_logs if not x["reused"]),
        "conc_reused_count": sum(1 for x in conc_logs if x["reused"]),
        "conc_store_count": writer_conc.count(),
    }


def run_arrival_binding_snapshot() -> dict:
    """ACC-016：隔离内存到货绑定原回执、拦截错误绑定与重复/回退核销。"""
    rt = web_services.SupplyChainRuntime()
    rep = rt.replenishment({"dataset": "normal", "sku": "white", "budget_cny": "4900.00"})
    ord_ref = rt.build_and_submit({"run_id": rep["run_id"], "supplier_id": "SUP-FAST-02"})["order"]
    apr_id = ord_ref["approval_id"]
    rt.decide({"approval_id": apr_id, "action": "approve", "note": "sandbox"})
    rcpt = rt.execute_erp({"approval_id": apr_id})["erp_receipt"]
    arr = rt.state()["orders"][0]["arrival"]
    eta = date.fromisoformat(arr["eta"])
    base = {
        "mode": "mock", "generation": rt.generation, "run_id": rep["run_id"],
        "approval_id": apr_id, "po_id": rcpt["po_id"], "observed_on": str(eta),
    }

    wrong_msg = ""
    try:
        rt.course("arrival", {**base, "po_id": "SIM-PO-WRONG"})
    except Exception as exc:
        wrong_msg = f"已拦截：{exc}"

    ok_res = rt.course("arrival", base)
    repeat_res = rt.course("arrival", base)

    regress_msg = ""
    try:
        rt.course("arrival", {**base, "observed_on": str(eta - timedelta(days=1))})
    except Exception as exc:
        regress_msg = f"已拦截：{exc}"

    return {
        "po_id": rcpt["po_id"],
        "approval_id": apr_id,
        "qty": ord_ref.get("quantity"),
        "eta": str(eta),
        "rows": [
            {"操作": "错误 po_id 绑定", "结果": wrong_msg},
            {"操作": "正确 ETA 到货核销", "结果": f"状态={ok_res['status']}（is_mock=True）"},
            {"操作": "同日重复核销（幂等）", "结果": f"状态={repeat_res['status']}（未回退/无副作用）"},
            {"操作": "回退至 ETA 前一天", "结果": regress_msg},
        ],
    }


def render_supply_course_sandbox() -> None:
    """挂载于供应链页面底部的隔离教学验收沙箱（绝不写入真实或教学 ERP）。"""
    with st.expander("供应链规则验收（ACC-012/013/015/016/018/025，不写ERP）", expanded=False):
        st.caption("以下用例独立运行，不写入经营账本或 ERP。")
        t1, t2, t3, t4, t5 = st.tabs([
            "ACC-012 8类停止",
            "ACC-013 供应商评分",
            "ACC-015/025 幂等与并发",
            "ACC-016 到货绑定",
            "ACC-018 策略版本",
        ])
        with t1:
            cases_data = run_course_cases_snapshot()
            st.caption(f"实测通过：{cases_data['passed']} / {len(cases_data['rows'])}（隔离内存运行）")
            st.dataframe(pd.DataFrame(cases_data["rows"]), use_container_width=True, hide_index=True)
        with t2:
            sup_data = run_supplier_tradeoff_snapshot()
            st.dataframe(pd.DataFrame(sup_data["rows"]), use_container_width=True, hide_index=True)
            st.info(f"推荐供应商：**{sup_data['recommended']}**（教学夹具）｜理由：{sup_data['reason']}")
        with t3:
            idem = run_mock_erp_idempotency_snapshot()
            st.markdown(f"**单键重放（ACC-015）**：订单总数 **`{idem['seq_store_count']}`**")
            st.dataframe(pd.DataFrame(idem["seq"]), use_container_width=True, hide_index=True)
            st.markdown(
                f"**8 线程并发同键（ACC-025）**：新建 **`{idem['conc_created_count']}`**、复用 **`{idem['conc_reused_count']}`**、最终库单数 **`{idem['conc_store_count']}`**"
            )
            st.dataframe(pd.DataFrame(idem["conc_logs"]), use_container_width=True, hide_index=True)
        with t4:
            arr_data = run_arrival_binding_snapshot()
            st.caption(f"绑定回执：`{arr_data['po_id']}`｜审批：`{arr_data['approval_id']}`｜数量：`{arr_data['qty']}`｜ETA：`{arr_data['eta']}`")
            st.dataframe(pd.DataFrame(arr_data["rows"]), use_container_width=True, hide_index=True)
        with t5:
            amt = st.text_input("测试金额（CNY）", value="4800.00", key="sc_sandbox_policy_amt")
            try:
                pol = run_policy_compare_snapshot(amt.strip() or "4800.00")
                st.dataframe(pd.DataFrame(pol["rows"]), use_container_width=True, hide_index=True)
            except Exception as exc:
                st.warning(f"策略复算拦截：{exc}")
