"""04-B-10 五模块前端真实数据对齐与走查清单修正离线回归测试。"""
from __future__ import annotations

import json
import re
import subprocess
from collections import Counter
from pathlib import Path

from ecommerce_agent_platform.interface.web import module_data, services

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src/ecommerce_agent_platform/interface/web/static"
INDEX_HTML = STATIC / "index.html"


def _extract_js() -> str:
    html = INDEX_HTML.read_text(encoding="utf-8")
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S | re.I)
    assert len(scripts) == 1
    return scripts[0]


def _extract_fn(js: str, name: str) -> str:
    m_single = re.search(rf"^function {re.escape(name)}\([^)]*\)\{{[^\n]*\}}$", js, re.M)
    if m_single:
        return m_single.group(0)
    m = re.search(rf"^function {re.escape(name)}\([^)]*\)\{{.*?\n\}}", js, re.S | re.M)
    assert m, f"function {name} not found"
    return m.group(0)


def _run_node(code: str) -> dict:
    proc = subprocess.run(["node", "-"], input=code, capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_walkthrough_46_items_match_prd_ch17_and_split_live_status():
    js = _extract_js()
    m = re.search(r"const WALKTHROUGH_ITEMS = \[(.*?)\n\];", js, re.S)
    assert m
    block = m.group(1)
    rows = re.findall(
        r'id:"(ACC-\d+)",\s*mod:"([^"]+)",\s*name:"([^"]+)",\s*st:"([^"]+)",\s*live:"([^"]+)",\s*page:"([^"]+)"(?:,\s*target:"([^"]+)")?',
        block,
    )
    assert len(rows) == 46
    ids = [r[0] for r in rows]
    assert sorted(ids) == [f"ACC-{i:03d}" for i in range(1, 47)]
    assert all(v == 1 for v in Counter(ids).values())

    by_id = {r[0]: {"mod": r[1], "name": r[2], "st": r[3], "live": r[4], "page": r[5], "target": r[6]} for r in rows}
    # 修正的关键命名与双列语义
    assert by_id["ACC-003"]["name"] == "市场概览"
    assert by_id["ACC-004"]["name"] == "趋势分析"
    assert by_id["ACC-020"]["name"] == "外部服务异常"
    assert by_id["ACC-020"]["st"] == "接入" and by_id["ACC-020"]["live"] == "受阻"
    assert by_id["ACC-024"]["name"] == "异常处理"
    assert by_id["ACC-024"]["st"] == "接入" and by_id["ACC-024"]["live"] == "受阻"
    assert by_id["ACC-041"]["name"] == "缺费率 / 缺明细"
    assert by_id["ACC-041"]["st"] == "接入" and by_id["ACC-041"]["live"] == "缺接口"
    assert by_id["ACC-014"]["target"] == "supply?tab=orders&wk=ACC-014"
    assert by_id["ACC-015"]["target"] == "supply?tab=e2e&wk=ACC-015"
    assert by_id["ACC-019"]["target"] == "supply?tab=audit&wk=ACC-019"
    assert by_id["ACC-038"]["target"] == "cs?tab=message&ticket=CS-0007&wk=ACC-038"
    assert by_id["ACC-039"]["target"] == "cs?tab=message&ticket=CS-0008&wk=ACC-039"
    assert by_id["ACC-044"]["target"] == "cs?tab=message&ticket=CS-0009&wk=ACC-044"
    assert by_id["ACC-045"]["target"] == "cs?tab=message&ticket=CS-0010&wk=ACC-045"
    for item, tab in (("ACC-012", "cases"), ("ACC-016", "e2e"), ("ACC-018", "policy")):
        assert by_id[item]["st"] == "接入"
        assert by_id[item]["target"] == f"supply?tab={tab}&data_mode=mock&wk={item}"
    assert by_id["ACC-033"]["st"] == "接入"
    assert "<th>真实源现状</th>" in js
    assert "liveTag(r.live)" in js


def test_supply_chain_4900_swap_6000_route_replay_reject_e2e_and_audit():
    js = _extract_js()
    # 未建单不得写“已转人工审批”（去除代码注释后校验），E2E 不得写死 PO-2026-0001
    render_supply_src = js[js.index("function renderSupply()"):js.index("function buildSupplyViewData()")]
    render_supply_code = re.sub(r"/\*.*?\*/", "", render_supply_src, flags=re.S)
    assert "已转人工审批" not in render_supply_code
    assert "需要人工审批（尚未建单）" in render_supply_code
    e2e_src = js[js.index("function renderSupplyE2ETab()"):js.index("function renderSupplyPolicyTab()")]
    assert "PO-2026-0001" not in e2e_src
    assert "SUP-STD-01" not in e2e_src
    assert "暂无可核实的模拟到货记录" in e2e_src

    # 真实内存运行时：4900 预算初算 AUTO -> 换快交期 SUP-FAST-02 -> 5040 (+140) PENDING -> 批准 -> 执行 SIM-PO-0001 -> 重放复用
    rt = services.SupplyChainRuntime()
    r_4900 = rt.replenishment({"dataset": "normal", "sku": "white", "budget_cny": "4900.00", "mode": "mock"})
    assert r_4900["calculation"]["cargo_value_cny"] == "4800.00"
    assert r_4900["is_over_budget"] is False
    fast_sup = next(s for s in r_4900["suppliers"] if s["supplier_id"] == "SUP-FAST-02")

    po_4900 = rt.build_and_submit({"run_id": r_4900["run_id"], "supplier_id": "SUP-FAST-02"})["order"]
    assert po_4900["total_amount_cny"] == "5040.00"
    assert po_4900["over_budget"] is True
    assert po_4900["over_budget_amount_cny"] == "140.00"
    assert po_4900["state"] == "PENDING"
    aid = po_4900["approval_id"]

    # 未批准执行必须被拒
    bad_exec = rt.execute_erp({"approval_id": aid})
    assert bad_exec["status"] == "stop"

    rt.decide({"approval_id": aid, "action": "approve", "actor_role": "purchase_manager", "authorized": True, "note": "同意"})
    ex1 = rt.execute_erp({"approval_id": aid})
    ex2 = rt.execute_erp({"approval_id": aid})
    assert ex1["order"]["erp_receipt"]["po_id"] == "SIM-PO-0001"
    assert ex2["order"]["erp_receipt"]["po_id"] == "SIM-PO-0001"
    assert ex2["order"]["erp_receipt"]["reused"] is True

    # 预算 6000 时换 SUP-FAST-02 仍走 approval（非仅凭预算）
    r_6000 = rt.replenishment({"dataset": "normal", "sku": "white", "budget_cny": "6000.00", "mode": "mock"})
    po_6000 = rt.build_and_submit({"run_id": r_6000["run_id"], "supplier_id": "SUP-FAST-02"})["order"]
    assert po_6000["over_budget"] is False
    assert po_6000["route"] == "approval"
    assert po_6000["state"] == "PENDING"

    # 驳回场景
    rej_res = rt.decide({"approval_id": po_6000["approval_id"], "action": "reject", "actor_role": "purchase_manager", "authorized": True, "note": "超交期预算复核"})
    assert rej_res["status"] == "ok"
    rejected_order = next(o for o in rt.state()["orders"] if o["approval_id"] == po_6000["approval_id"])
    assert rejected_order["state"] == "REJECTED"

    # 用 Node 实际执行前端纯函数验证预览、E2E 与审计聚合
    audit_all = rt.state()["audit"] + [
        {"entry_id": "A-OLD", "occurred_at": "2025-01-10T08:00:00+00:00", "actor_role": "finance", "result": "stop", "risk_level": "high", "policy_version": "sc-policy-v0.9"}
    ]
    payload = json.dumps({
        "scData": {
            "error": False, "blocked": False, "over": False, "run_id": r_4900["run_id"],
            "approval_route": str(r_4900.get("approval_route")), "calc": r_4900["calculation"],
        },
        "supplyRaw": {
            "status": "ok", "run_id": r_4900["run_id"], "calculation": r_4900["calculation"],
        },
        "supplyRaw6000": {
            "status": "ok", "run_id": r_6000["run_id"], "calculation": r_6000["calculation"],
        },
        "fastSup": fast_sup,
        "orders": [ex2["order"], rejected_order],
        "auditAll": audit_all,
    }, ensure_ascii=False)

    code = f"""
const S = {{ scBudget: "4900.00", scSupplier: "SUP-FAST-02" }};
const LIVE = {{ scState: {{ role_labels: {{ purchase_manager: "采购经理", finance: "财务", director: "负责人" }} }} }};
{_extract_fn(js, "dec")}
{_extract_fn(js, "fmt2")}
{_extract_fn(js, "thousands")}
{_extract_fn(js, "roleLabel")}
{_extract_fn(js, "shortDecText")}
{_extract_fn(js, "computeSupplierBudgetPreview")}
{_extract_fn(js, "buildSupplyE2EModel")}
{_extract_fn(js, "filterAndAggregateAudit")}
const p = {payload};
const prev = computeSupplierBudgetPreview(p.scData, p.fastSup);
const e2eExec = buildSupplyE2EModel(p.supplyRaw, p.orders, p.orders[0].approval_id);
const e2eRej = buildSupplyE2EModel(p.supplyRaw6000, p.orders, p.orders[1].approval_id);
const audHigh = filterAndAggregateAudit(p.auditAll, {{ role:"all", result:"all", level:"high", start:"", end:"" }});
const audDate = filterAndAggregateAudit(p.auditAll, {{ role:"all", result:"all", level:"all", start:"2025-01-01", end:"2025-12-31" }});
const audMed = filterAndAggregateAudit(p.auditAll, {{ role:"all", result:"ok", level:"medium", start:"", end:"" }});
const shortReason = shortDecText("得分 96.19047619047619 分，价格分 90.476190476 分");
console.log(JSON.stringify({{ prev, e2eExec, e2eRej, audHigh, audDate, audMed, shortReason }}));
"""
    out = _run_node(code)
    assert out["prev"]["baseAmt"] == "4800.00"
    assert out["prev"]["selAmt"] == "5040.00"
    assert out["prev"]["selOver"] is True
    assert out["prev"]["selOverAmt"] == "140.00"
    assert out["e2eExec"]["isExecuted"] is True
    assert out["e2eExec"]["poId"] == "SIM-PO-0001"
    assert any("SIM-PO-0001" in n["label"] for n in out["e2eExec"]["nodes"])
    assert any("待核实" in n["label"] for n in out["e2eExec"]["nodes"])
    assert out["e2eRej"]["isRejected"] is True
    assert out["e2eRej"]["isExecuted"] is False
    assert out["e2eRej"]["nodes"][3]["cls"] == "bad"
    assert out["e2eRej"]["nodes"][4]["cls"] == "bad"
    assert out["audHigh"]["total"] == 1 and out["audHigh"]["byResult"]["stop"] == 1
    assert out["audHigh"]["byPolicy"] == {"sc-policy-v0.9": 1}
    assert out["audDate"]["total"] == 1 and out["audDate"]["byRisk"]["high"] == 1
    assert out["audMed"]["total"] >= 1 and out["audMed"]["byRisk"]["medium"] == out["audMed"]["total"]
    assert out["shortReason"] == "得分 96.19 分，价格分 90.47 分"


def test_research_explicit_20pct_overrides_default_25pct():
    js = _extract_js()
    render_r = js[js.index("function renderResearch()"):js.index("function calcResearchLocal()")]
    assert "explicitTargetPct" in render_r
    assert "覆盖默认 25%" in render_r
    assert "仅提示不提前终止" in render_r
    assert 'sub: pv.profit_margin_pct !== null && Number(pv.profit_margin_pct) < 25 ? "低于 25% 目标线"' not in render_r

    pr = services.product_research({
        "dataset": "normal", "marketplace": "US", "mode": "mock", "keyword": "pet water fountain",
        "sale_price": "30.00", "fees_total": "15.00", "target_profit": "6.00", "actual_quote": "8.00",
    })
    pv = pr["profit_view"]
    code = f"""
{_extract_fn(js, "dec")}
{_extract_fn(js, "fmt2")}
{_extract_fn(js, "ratioPct")}
const sale = dec("{pv['sale_price']}");
const target = dec("{pv['target_profit']}");
const fees = dec("{pv['fees_total']}");
console.log(JSON.stringify({{
  explicitPct: ratioPct(target, sale),
  def25Target: fmt2(sale * 25n / 100n),
  def25MaxBuy: fmt2(sale - fees - (sale * 25n / 100n)),
  actualMargin: "{pv['profit_margin_pct']}"
}}));
"""
    out = _run_node(code)
    assert out["explicitPct"] == "20.00"
    assert out["def25Target"] == "7.50"
    assert out["def25MaxBuy"] == "7.50"
    assert out["actualMargin"] == "23.33"


def test_profit_dynamic_weighted_ratio_and_independent_acc030_sample():
    js = _extract_js()
    render_pf = js[js.index("function renderProfit()"):js.index("function renderDiffDetail(")]
    assert "课程例：SKU-A 与 SKU-B 合计贡献率 82.73%" not in render_pf
    assert "当前列表加权合计贡献率：" in render_pf
    assert "独立金样 ACC-030" in render_pf
    assert "910.00 ÷ 1,100.00 = <b>82.73%</b>" in render_pf

    # 验证真实 USD 模拟夹具聚合值 = 54.52%，SKU-A+B = 71.95%
    code = f"""
{_extract_fn(js, "dec")}
{_extract_fn(js, "fmt2")}
{_extract_fn(js, "ratioPct")}
const skus = [
  {{ sku_key:"SKU-B-DEMO", net_sales:"1175.00", contribution_profit:"970.00" }},
  {{ sku_key:"store-A_T恤_白_M", net_sales:"850.00", contribution_profit:"300.00" }},
  {{ sku_key:"SKU-CNY-DEMO", net_sales:"400.00", contribution_profit:"120.00" }},
  {{ sku_key:"SKU-A-DEMO", net_sales:"325.00", contribution_profit:"109.25" }}
];
function agg(list){{
  let ns = 0n, cp = 0n;
  list.forEach(r => {{ ns += dec(r.net_sales); cp += dec(r.contribution_profit); }});
  return {{ ns: fmt2(ns), cp: fmt2(cp), pct: ratioPct(cp, ns) }};
}}
console.log(JSON.stringify({{
  all: agg(skus),
  ab: agg(skus.filter(r => r.sku_key === "SKU-A-DEMO" || r.sku_key === "SKU-B-DEMO"))
}}));
"""
    out = _run_node(code)
    assert out["all"] == {"ns": "2750.00", "cp": "1499.25", "pct": "54.52"}
    assert out["ab"] == {"ns": "1500.00", "cp": "1079.25", "pct": "71.95"}


def test_ads_binds_group_payload_and_removes_hardcoded_experiment():
    js = _extract_js()
    render_ads = js[js.index("function renderAds()"):js.index("/* ======================= 客服与退货")]
    for forbidden in ("EXP-AD-0001", "280.00 USD", "9 天", "21 天", "2026-12-26 10:35", "盈亏参考线 35.29%"):
        assert forbidden not in render_ads, f"Hardcoded string remained in renderAds: {forbidden}"
    assert "liveD.inventory_budget" in render_ads
    assert "liveD.experiment" in render_ads
    assert "liveD.blocked_change" in render_ads
    assert "adOpenDemoApr" not in render_ads
    assert "isMock && !stale && hasBasis && liveD.course_review" in render_ads

    ad_usd = module_data.advertising_operations({"mode": "mock", "store_id": "store-A", "currency": "USD", "window": "7", "start_date": "2026-12-01", "end_date": "2026-12-15"})
    ad_cny = module_data.advertising_operations({"mode": "mock", "store_id": "store-A", "currency": "CNY", "window": "14", "start_date": "2026-12-01", "end_date": "2026-12-15"})
    assert ad_usd["experiment"]["experiment"]["budget_cap"] == "68.0000"
    assert ad_cny["experiment"]["experiment"]["budget_cap"] == "1300.0000"
    assert ad_usd["experiment"]["status"] == "pending_verification"
    assert ad_cny["experiment"]["status"] == "pending_verification"
    assert ad_usd["experiment"]["native_approval_status"] is None
    assert ad_cny["blocked_change"]["execution_blocked"] is True


def test_customer_service_live_tickets_empty_and_error_states():
    js = _extract_js()
    render_cs = js[js.index("function renderCS()"):js.index("/* ======================= 辅助页：数据导入 / 审批中心")]
    assert "data-cs-ticket" in render_cs
    assert "liveCs.ticket_ids" in render_cs
    assert "liveCs.metrics" in render_cs
    assert "liveCs.segments" in render_cs
    assert "liveCs.knowledge" in render_cs
    assert "未回退静态示例工单 TK-1001" in render_cs
    assert "已禁止回退为静态 TK-1001" in render_cs
    assert "纯前端规则预览（与上方后端工单独立）" in render_cs

    # 校验全部 6 个后端模拟工单与安全边界
    statuses = {}
    for tid in ("CS-0007", "CS-0008", "CS-0009", "CS-0010", "CS-0011", "CS-0012"):
        res = module_data.customer_service_workbench({
            "mode": "mock", "store_id": "store-A", "sku_key": "store-A_T恤_白_M",
            "start_date": "2026-12-01", "end_date": "2026-12-15", "ticket_id": tid,
        })
        assert res["ticket_ids"] == ["CS-0007", "CS-0008", "CS-0009", "CS-0010", "CS-0011", "CS-0012"]
        assert res["actions_disabled"] == {"message_sent": False, "refund_executed": False}
        statuses[tid] = res["analysis"]["status"]
    assert statuses["CS-0007"] == "draft_ready"
    assert statuses["CS-0008"] == "safety_escalation"
    assert statuses["CS-0009"] == "draft_ready_untrusted_input_intercepted"
    assert statuses["CS-0010"] == "blocked_no_active_policy"
    assert statuses["CS-0011"] == "draft_ready"
    assert statuses["CS-0012"] == "draft_ready"

    # 通过 Node 实际渲染 renderCS 的空工单态与错误态，确保不出现 TK-1001 回退且保留禁用按钮
    code = f"""
const S = {{ page:"cs", csTab:"message", csLang:"zh", csInputText:"", csInputOrder:"", csCustomResult:null, dataMode:"erp", walkMode:false, exampleOpen:{{}}, staleFlag:{{}}, csTicket:"" }};
const LIVE = {{ on:true, cs:null, csErr:null }};
const EXAMPLES = {{}};
const STATUS = {{ ok:{{cls:"ok",ico:"✓",label:"可用"}}, pv:{{cls:"pv",ico:"!",label:"待核实"}}, stop:{{cls:"stop",ico:"⊘",label:"业务阻断"}}, err:{{cls:"err",ico:"✕",label:"运行异常"}}, unexec:{{cls:"neutral",ico:"—",label:"未执行"}} }};
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
{_extract_fn(js, "stag")}
{_extract_fn(js, "mocktag")}
{_extract_fn(js, "modeLabel")}
{_extract_fn(js, "heroCard")}
{_extract_fn(js, "taskBar")}
{_extract_fn(js, "subTabsHtml")}
{_extract_fn(js, "csStatusMeta")}
{_extract_fn(js, "renderCS")}
LIVE.cs = {{ status:"ok", ticket_ids:[], analysis:null, message:"ERP 暂未接入客服工单" }};
const emptyHtml = renderCS();
LIVE.cs = {{ status:"error", message:"模拟接口超时" }};
LIVE.csErr = "模拟接口超时";
const errHtml = renderCS();
console.log(JSON.stringify({{ emptyHtml, errHtml }}));
"""
    out = _run_node(code)
    assert "无可用工单" in out["emptyHtml"]
    assert "ERP 暂未接入客服工单" in out["emptyHtml"]
    assert "TK-1001" not in out["emptyHtml"]
    assert "读取失败" in out["errHtml"]
    assert "模拟接口超时" in out["errHtml"]
    assert "TK-1001" not in out["errHtml"]


def test_supply_e2e_no_cross_order_leak_and_history_isolation():
    js = _extract_js()
    # 核对切换批次/SKU/来源/样例/预算/重置均清空旧单据与选商绑定
    for anchor in (
        'S.scSkuKey = ""; S.scWarehouse = ""; S.scSafetyDays = ""; S.scSupplier = null; S.scSupplierRunId = null; S.scE2eId = "";',
        'if (t.dataset.sku){ S.scSku = t.dataset.sku; S.scSupplier = null; S.scSupplierRunId = null; S.scE2eId = "";',
        'if (t.id === "scApplyBudget"){ const el = $("#scBudget"); if (el) S.scBudget = el.value; S.scSupplier = null; S.scSupplierRunId = null; S.scE2eId = "";',
        'if (t.id === "scOverDemo"){ S.scBudget = "4000.00"; S.scSku = "white"; S.scSupplier = null; S.scSupplierRunId = null; S.scE2eId = "";',
        'if (t.id === "scResetDemo"){ if (LIVE.on){ try { await apiPost("/api/supply-chain/reset", {}); } catch(err){} } S.scSupplier=null; S.scSupplierRunId=null; S.scE2eId="";',
        'if (seq !== REQ_SEQ.supply) return;\n    LIVE.supply = null; LIVE.supplyErr = e.message;',
        'if (t.dataset.e2eBack){ S.scE2eId = ""; render(); return; }',
        'if (el.id === "scStoreSel"){ S.store = el.value; S.scWarehouse = ""; S.scSkuKey = ""; S.scSupplier = null; S.scSupplierRunId = null; S.scE2eId = "";',
        'if (el.id === "scWarehouseSel"){ S.scWarehouse = el.value; S.scSkuKey = ""; S.scSupplier = null; S.scSupplierRunId = null; S.scE2eId = "";',
        'if (el.id === "scSkuKeySel"){ S.scSkuKey = el.value; S.scSupplier = null; S.scSupplierRunId = null; S.scE2eId = "";',
    ):
        assert anchor in js, f"Missing reset/guard: {anchor}"
    assert 'S.ds = t.dataset.ds;\n    S.pfSel = null;\n    S.scE2eId = ""; S.scSupplier = null; S.scSupplierRunId = null;' in js
    assert 'S.scTab = "replenish"; S.scE2eId = ""; S.scSupplier = null; S.scSupplierRunId = null;' in js

    # 真实内存运行时构造 REQ-0001(已执行 SIM-PO-0001 + 重放)、REQ-0002(红S 72 未建单)、REQ-0003(缺销量 stop)、REQ-0004(驳回)、REQ-0005(error)
    rt = services.SupplyChainRuntime()
    r1 = rt.replenishment({"dataset": "normal", "sku": "white", "budget_cny": "4900.00", "mode": "mock"})
    o1 = rt.build_and_submit({"run_id": r1["run_id"], "supplier_id": "SUP-FAST-02"})["order"]
    rt.decide({"approval_id": o1["approval_id"], "action": "approve", "actor_role": "purchase_manager", "authorized": True, "note": "ok"})
    rt.execute_erp({"approval_id": o1["approval_id"]})
    replayed = rt.execute_erp({"approval_id": o1["approval_id"]})["order"]
    orders_single = [replayed]

    r2 = rt.replenishment({"dataset": "normal", "sku": "red", "budget_cny": "4000.00", "mode": "mock"})
    r3 = rt.replenishment({"dataset": "missing", "sku": "white", "budget_cny": "4000.00", "mode": "mock"})
    r4 = rt.replenishment({"dataset": "normal", "sku": "red", "budget_cny": "4000.00", "mode": "mock"})
    o4 = rt.build_and_submit({"run_id": r4["run_id"], "supplier_id": "SUP-RD-01"})["order"]
    rt.decide({"approval_id": o4["approval_id"], "action": "reject", "actor_role": "purchase_manager", "authorized": True, "note": "no"})
    o4_rej = next(o for o in rt.state()["orders"] if o["approval_id"] == o4["approval_id"])
    r5_err = {"status": "error", "run_id": "REQ-0005", "sku": "white", "message": "接口超时", "calculation": None}
    o_exec_no_receipt = dict(replayed, run_id="REQ-0006", approval_id="SIM-APR-0006", erp_receipt=None, approval=dict(replayed["approval"], executed_po_id=None))
    r6 = {"status": "ok", "run_id": "REQ-0006", "snapshot": {"sku_key": "store-A_T恤_白_M"}, "calculation": {"suggested_qty": 240}}

    orders_shuffled = [o4_rej, o_exec_no_receipt, replayed]
    payload = json.dumps({
        "r1": r1, "r2": r2, "r3": r3, "r4": r4, "r5_err": r5_err, "r6": r6,
        "ordersSingle": orders_single, "ordersShuffled": orders_shuffled,
        "replayed": replayed, "o4Rej": o4_rej,
    }, default=str, ensure_ascii=False)

    code = f"""
const S = {{ scSupplier: "SUP-FAST-02", scSupplierRunId: "REQ-0001", scE2eId: "" }};
const LIVE = {{ on: true, supply: null, scState: {{ orders: [], role_labels: {{ purchase_manager: "采购经理" }} }}, scStateErr: null }};
const STATUS = {{ ok:{{cls:"ok",ico:"✓",label:"可用"}}, pv:{{cls:"pv",ico:"!",label:"待核实"}}, stop:{{cls:"stop",ico:"⊘",label:"业务阻断"}}, err:{{cls:"err",ico:"✕",label:"运行异常"}}, unexec:{{cls:"neutral",ico:"—",label:"未执行"}} }};
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
{_extract_fn(js, "roleLabel")}
{_extract_fn(js, "thousands")}
{_extract_fn(js, "fmtTime")}
{_extract_fn(js, "stag")}
{_extract_fn(js, "aprStateTag")}
{_extract_fn(js, "buildSupplyE2EModel")}
{_extract_fn(js, "buildHistoricalOrderE2EModel")}
{_extract_fn(js, "renderSupplyE2ETab")}

const p = {payload};
const m_r1_null = buildSupplyE2EModel(p.r1, p.ordersSingle, null);
const m_r1_id = buildSupplyE2EModel(p.r1, p.ordersSingle, p.replayed.approval_id);
const m_r2_null = buildSupplyE2EModel(p.r2, p.ordersSingle, null);
const m_r2_stale = buildSupplyE2EModel(p.r2, p.ordersSingle, p.replayed.approval_id);
const m_r2_empty = buildSupplyE2EModel(p.r2, [], null);
const m_r2_unknown = buildSupplyE2EModel(p.r2, p.ordersSingle, "SIM-APR-9999");
const m_r3_null = buildSupplyE2EModel(p.r3, p.ordersSingle, null);
const m_r3_stale = buildSupplyE2EModel(p.r3, p.ordersSingle, p.replayed.approval_id);
const m_r5_err = buildSupplyE2EModel(p.r5_err, p.ordersShuffled, p.replayed.approval_id);
const m_no_run = buildSupplyE2EModel(null, p.ordersShuffled, p.replayed.approval_id);
const m_shuffled_r1 = buildSupplyE2EModel(p.r1, p.ordersShuffled, null);
const m_shuffled_r4 = buildSupplyE2EModel(p.r4, p.ordersShuffled, null);
const m_exec_no_po = buildSupplyE2EModel(p.r6, p.ordersShuffled, null);

// renderSupplyE2ETab: 历史单只读视图 + 返回当前 + 状态加载失败 + 过期 ID
LIVE.supply = p.r2;
LIVE.scState.orders = p.ordersShuffled;
S.scE2eId = p.replayed.approval_id;
const htmlHistory = renderSupplyE2ETab();

S.scE2eId = "";
const htmlCurrent = renderSupplyE2ETab();

S.scE2eId = "SIM-APR-9999";
const htmlStaleId = renderSupplyE2ETab();

S.scE2eId = p.replayed.approval_id;
LIVE.scStateErr = "状态接口 503";
const htmlStateFail = renderSupplyE2ETab();

// 无 scSupplierRunId 的残留供应商也不得串入 REQ-0002
S.scSupplier = "SUP-FAST-02";
S.scSupplierRunId = null;
const m_r2_stale_sup = buildSupplyE2EModel(p.r2, [], null);

console.log(JSON.stringify({{
  m_r1_null, m_r1_id, m_r2_null, m_r2_stale, m_r2_empty, m_r2_unknown,
  m_r3_null, m_r3_stale, m_r5_err, m_no_run,
  m_shuffled_r1, m_shuffled_r4, m_exec_no_po, m_r2_stale_sup,
  htmlHistory, htmlCurrent, htmlStaleId, htmlStateFail
}}));
"""
    out = _run_node(code)
    # 1. REQ-0001 对照保持 SIM-PO-0001 与重放标识
    assert out["m_r1_null"]["runId"] == "REQ-0001" and out["m_r1_null"]["state"] == "EXECUTED" and out["m_r1_null"]["poId"] == "SIM-PO-0001"
    assert out["m_r1_id"]["runId"] == "REQ-0001" and out["m_r1_id"]["isExecuted"] is True and out["m_r1_id"]["staleSelection"] is False
    assert any("幂等复用" in n["label"] for n in out["m_r1_id"]["nodes"])

    # 2. REQ-0002 切红 S（72 件）在空列表、单历史单、旧 ID、未知 ID 下均不串单、无旧供应商/回执
    for key in ("m_r2_null", "m_r2_stale", "m_r2_empty", "m_r2_unknown", "m_r2_stale_sup"):
        m = out[key]
        assert m["runId"] == "REQ-0002", key
        assert m["state"] == "NOT_SUBMITTED", key
        assert m["order"] is None and m["poId"] is None and m["isExecuted"] is False, key
        assert m["nodes"][0]["label"] == "1. 补货试算（72 件）", key
        assert "未选" in m["nodes"][1]["label"], key
        assert "SIM-PO-0001" not in json.dumps(m["nodes"], ensure_ascii=False), key
    assert out["m_r2_stale"]["staleSelection"] is True

    # 3. REQ-0003 stop / REQ-0005 error / null 均不串历史单且禁止推进
    for key, exp_state in (("m_r3_null", "STOPPED"), ("m_r3_stale", "STOPPED"), ("m_r5_err", "ERROR")):
        m = out[key]
        assert m["state"] == exp_state and m["isStopped"] is True, key
        assert m["order"] is None and m["poId"] is None, key
        assert m["nodes"][0]["cls"] == "bad" and "已停止" in m["nodes"][0]["label"], key
        assert "禁止推进" in m["nodes"][2]["label"], key
    assert out["m_no_run"]["state"] == "NO_RUN" and out["m_no_run"]["order"] is None and out["m_no_run"]["runId"] is None

    # 4. 乱序多单精确按 run_id 匹配，驳回态终止，EXECUTED 缺回执标 bad
    assert out["m_shuffled_r1"]["order"]["approval_id"] == replayed["approval_id"] and out["m_shuffled_r1"]["isExecuted"] is True
    assert out["m_shuffled_r4"]["order"]["approval_id"] == o4_rej["approval_id"] and out["m_shuffled_r4"]["isRejected"] is True and out["m_shuffled_r4"]["isExecuted"] is False
    assert out["m_exec_no_po"]["isExecuted"] is False and out["m_exec_no_po"]["nodes"][5]["cls"] == "bad"

    # 5. 页面 HTML：历史单明确标识且有返回当前按钮；当前视图无旧单；状态失败不把历史标成当前；无重复 id
    assert "历史单据（只读）" in out["htmlHistory"]
    assert "返回当前试算" in out["htmlHistory"]
    assert "REQ-0001" in out["htmlHistory"] and "REQ-0002" in out["htmlHistory"]
    assert out["htmlHistory"].count('id="scE2eBackCurrent"') == 0
    assert "当前批次" in out["htmlCurrent"] and "REQ-0002" in out["htmlCurrent"]
    assert "尚未建单，无旧供应商、审批单或模拟回执" in out["htmlCurrent"]
    assert "所选历史单已失效" in out["htmlStaleId"]
    assert "审批单据状态读取失败" in out["htmlStateFail"]
    assert "SIM-PO-0001" not in out["htmlStateFail"]

