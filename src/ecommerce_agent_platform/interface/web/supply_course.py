"""Offline course cases, policy replay and simulated shipment tracking."""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

from ecommerce_agent_platform.control_plane.domain.policy.decision_engine import (
    LOW_MAX_EXCLUSIVE_CNY, MEDIUM_MAX_INCLUSIVE_CNY, POLICY_VERSION, purchase_risk,
)


def money(value):
    text = str(value)
    if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,2})?", text) or Decimal(text) <= 0:
        raise ValueError("请输入大于零的人民币金额，最多两位小数")
    return Decimal(text)


class PolicyReplay:
    """独立复算空间，不能替换实际采购审批策略。由 SupplyChainRuntime.lock 保护。"""

    def __init__(self, ledger):
        self.ledger = ledger
        self.versions = {
            POLICY_VERSION: (LOW_MAX_EXCLUSIVE_CNY, MEDIUM_MAX_INCLUSIVE_CNY),
            "demo-v1": (Decimal("5000"), MEDIUM_MAX_INCLUSIVE_CNY),
            "demo-v2": (Decimal("1000"), MEDIUM_MAX_INCLUSIVE_CNY),
        }
        self.active = "demo-v1"
        self.seq = 0

    def view(self):
        return {"active": self.active, "versions": [
            {"version": key, "low": str(low), "high": str(high)}
            for key, (low, high) in self.versions.items()
        ]}

    def run(self, body):
        op = body.get("action")
        amount = money(body.get("amount"))
        version = str(body.get("version", ""))
        if op == "register":
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}", version):
                raise ValueError("版本号限 1–32 位英文、数字、点、短横线与下划线，首位为字母或数字")
            if version in self.versions or len(self.versions) >= 32:
                raise ValueError("版本已登记或已达模拟版本上限")
            low, high = money(body.get("low")), money(body.get("high"))
            if low >= high:
                raise ValueError("人工审批起点必须小于多级审批上限")
            self.versions[version] = (low, high)
        elif op == "switch":
            if version not in self.versions:
                raise ValueError("未知策略版本")
        elif op != "compare":
            raise ValueError("请选择复算、登记或切换")
        self.seq += 1
        batch = f"POL-{self.seq:04d}"
        if op != "compare":
            previous = self.active
            self.active = version
            low, high = self.versions[version]
            self.ledger.append(run_id=batch, actor_role="planner", action_type="policy_" + op,
                               object_ref=version, policy_version=version, result="ok",
                               before_state=previous, after_state=version,
                               reason=f"仅模拟复算，人工审批起点 {low}，高风险超过 {high} CNY")
        rows = []
        for key, (low, high) in self.versions.items():
            risk = purchase_risk(amount, low, high, over_budget=False).value
            route = {"low": "auto", "medium": "approval", "high": "multi_approval"}[risk]
            self.ledger.append(run_id=batch, actor_role="planner", action_type="policy_compare",
                               object_ref=key, policy_version=key, risk_level=risk, result="ok",
                               cargo_value_cny=str(amount), reason=f"模拟复算 {amount} CNY → {route}")
            rows.append({"version": key, "risk": risk, "route": route})
        return dict(self.view(), rows=rows, amount=str(amount), run_id=batch, is_mock=True)


def arrival(receipt, lead_days, observed=None):
    """Use the original mock receipt date, not the date of a later replay."""
    ordered = date.fromisoformat(receipt["occurred_at"][:10])
    eta = ordered + timedelta(days=lead_days)
    day = date.fromisoformat(observed) if observed else ordered
    if day < ordered:
        raise ValueError("观察日不能早于下单日")
    return {"ordered_on": ordered.isoformat(), "eta": eta.isoformat(),
            "observed_on": day.isoformat(), "lead_days": lead_days,
            "status": "arrived" if day >= eta else "scheduled", "is_mock": True}


def golden_cases(runtime):
    """Execute real calculators in a fresh memory runtime. Never mutate the merchant's orders."""
    base = runtime._snapshot("white", "normal")
    shipment = base.in_transit_shipments[0]
    late = date(2026, 10, 10)
    delayed = replace(shipment, estimated_arrival_date=late, available_date=late)
    rows = []

    def add(key, name, expected, actual):
        rows.append(dict(id=key, name=name, expected=expected, actual=actual, passed=actual == expected))

    def calc(snapshot):
        return runtime.simulate_snapshot(snapshot, "normal", "white", None)["calculation"]

    for key, name, snap, expected in (
        ("normal_tx_base", "正常补货", base, "20 / 230 / 240"),
        ("duplicate_shipment", "重复在途", replace(base, in_transit_shipments=base.in_transit_shipments + (shipment,)), "20 / 230 / 240"),
        ("late_shipment", "迟到货件", replace(base, in_transit_shipments=(delayed,)), "0 / 250 / 252"),
    ):
        c = calc(snap)
        add(key, name + "（有效在途 / 缺口 / 建议）", expected,
            f"{c['effective_in_transit']} / {c['net_gap']} / {c['suggested_qty']}")
    for key, name, snap, code in (
        ("missing_sales", "缺销量", runtime._snapshot("white", "missing"), "missing_sales"),
        ("negative_inventory", "库存为负", replace(base, inventory=replace(base.inventory, on_hand_available=-20)), "negative_inventory"),
        ("zero_carton", "箱规为零", replace(base, rule=replace(base.rule, carton_qty=0)), "invalid_carton"),
    ):
        c = calc(snap)
        stopped = c["status"] == "stop" and c["suggested_qty"] is None
        add(key, name, "停止 · " + code, ("停止 · " if stopped else "异常 · ") + (c["stop_reason"] or "无原因"))
    result = runtime.replenishment({"sku": "white", "budget_cny": "4000.00"})
    req = {"run_id": result["run_id"], "supplier_id": "SUP-STD-01"}
    order = runtime.build_and_submit(req)["order"]
    add("budget_conflict", "超预算保量转审", "240 件 · 待审批",
        f"{order['qty']} 件 · " + ("待审批" if order["over_budget"] and order["state"] == "PENDING" else order["state"]))
    repeated = runtime.build_and_submit(req)["order"]
    conflict = runtime.build_and_submit(dict(req, supplier_id="SUP-FAST-02"))
    ref = {"approval_id": order["approval_id"]}
    runtime.decide(dict(ref, action="approve", note="隔离金样"))
    first = runtime.execute_erp(ref)["erp_receipt"]
    second = runtime.execute_erp(ref)["erp_receipt"]
    once = (len(runtime.orders) == 1 and repeated["approval_id"] == order["approval_id"]
            and conflict["status"] == "stop" and first["po_id"] == second["po_id"] and second["reused"])
    add("idempotency_conflict", "重复采购与冲突", "单号复用，冲突拒绝", "单号复用，冲突拒绝" if once else "未通过")
    return {"rows": rows, "is_mock": True, "passed": sum(row["passed"] for row in rows)}
