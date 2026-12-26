"""广告运营工作台：离线数据驱动的只读诊断、预算决策、实验和 L2 提案。"""
from __future__ import annotations

import csv
import io
import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import streamlit as st

from ecommerce_agent_platform.context.advertising_operations.decisions import (
    create_experiment,
    decide_inventory_budget,
    diagnose_advertising,
    propose_change,
)
from ecommerce_agent_platform.context.advertising_operations.funnel import (
    calculate_funnel,
    read_funnel_records,
)

ROOT = Path(__file__).resolve().parents[5]
FIXTURE_DIR = ROOT / "tests" / "fixtures" / "advertising_operations"
COLLECTED_AT = "2026-12-26T00:00:00Z"
Q = Decimal("0.01")
DATASETS = {"normal": "正常演示数据", "missing": "缺失/异常演示数据"}


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _fmt(value: Any, percent: bool = False, currency: str = "") -> str:
    if value is None:
        return "待核实"
    value = Decimal(str(value)).quantize(Q, rounding=ROUND_HALF_UP)
    return f"{value:.2f}{'%' if percent else ''}" if not currency else f"{currency} {value:,.2f}"


def _load(dataset: str) -> list[dict[str, Any]]:
    return json.loads((FIXTURE_DIR / f"{dataset}.json").read_text(encoding="utf-8"))


def _ensure_state() -> None:
    defaults = {
        "ad_dataset": "normal", "ad_store": "store-A", "ad_sku": "全部SKU",
        "ad_window": "7天", "ad_currency": "USD", "ad_brand": "全部",
        "ad_dimension": "keyword", "ad_experiment_status": "草稿",
        "ad_l2_reason": "", "ad_low_sample_cutoff": 30,
    }
    for key, value in defaults.items():
        st.session_state.setdefault(key, value)


def _rows_for_scope() -> list[dict[str, Any]]:
    rows = _load(st.session_state["ad_dataset"])
    rows = [r for r in rows if r.get("store") == st.session_state["ad_store"]]
    if st.session_state["ad_sku"] != "全部SKU":
        rows = [r for r in rows if r.get("sku") == st.session_state["ad_sku"]]
    return rows


def _report_date(rows: list[dict[str, Any]]) -> str | None:
    dates = sorted({str(row.get("report_date")).strip() for row in rows if row.get("report_date")})
    return dates[0] if len(dates) == 1 else ("、".join(dates) if dates else None)


def _brand_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    brand_filter = {"品牌词": "brand", "非品牌词": "non_brand"}.get(st.session_state["ad_brand"])
    return [row for row in rows if not brand_filter or row.get("brand_class", "unknown") == brand_filter]


def _funnel(rows: list[dict[str, Any]]):
    report_date = _report_date(rows)
    collected_at = f"{report_date}T00:00:00Z" if report_date and "、" not in report_date else COLLECTED_AT
    records = []
    for i, row in enumerate(rows):
        record = {
            "ad_id": str(row.get("ad_id", f"fixture-{i}")), "currency": row["currency"],
            "attribution_window_days": None if row.get("window") is None else int(str(row["window"]).replace("天", "")),
            "spend": row["spend"], "impressions": row["impressions"], "clicks": row["clicks"],
            "orders": row["conversions"], "revenue": row["revenue"],
            "window_matured": row.get("window_matured", True), "source": "offline_mock",
            "is_mock": True, "collected_at": collected_at,
        }
        records.append(record)
    records = read_funnel_records(records, source="offline_mock", is_mock=True, collected_at=collected_at)
    # 计算层约定计数为 int；读取层可能保留 Decimal，页面只做类型边界适配，不补缺失值。
    normalized = []
    for record in records:
        from dataclasses import replace
        normalized.append(replace(record,
                                  impressions=None if record.impressions is None else int(record.impressions),
                                  clicks=None if record.clicks is None else int(record.clicks),
                                  conversions=None if record.conversions is None else int(record.conversions)))
    return calculate_funnel(normalized, low_sample_cutoff=st.session_state["ad_low_sample_cutoff"], source="offline_mock", is_mock=True, collected_at=collected_at)


def _same_group_rejections(report: Any, currency: str, window: int) -> list[dict[str, Any]]:
    return [row for row in report.rejected_records
            if row.get("currency") == currency and row.get("attribution_window_days") == window]


def _diagnosis(rows: list[dict[str, Any]]) -> dict[str, Any]:
    records = []
    for i, row in enumerate(rows):
        records.append({
            "id": str(row.get("ad_id", f"fixture-{i}")), "keyword": row.get("keyword"),
            "search_term": row.get("search_term"), "placement": row.get("placement"),
            "brand_class": row.get("brand_class", "unknown"),
            "currency": row.get("currency"),
            "attribution_window_days": None if row.get("window") is None else int(str(row["window"]).replace("天", "")),
            "impressions": None if row.get("impressions") is None else int(row["impressions"]),
            "clicks": None if row.get("clicks") is None else int(row["clicks"]),
            "conversions": None if row.get("conversions") is None else int(row["conversions"]),
            "spend": _dec(row.get("spend")), "attributed_sales": _dec(row.get("revenue")),
        })
    selected_window = int(st.session_state["ad_window"].replace("天", ""))
    filters = {"currency": st.session_state["ad_currency"], "attribution_window_days": selected_window}
    return diagnose_advertising(records, filters=filters, low_sample_cutoff=st.session_state["ad_low_sample_cutoff"], source="offline_mock")


def _blocked_rows(rows: list[dict[str, Any]], selected_window: int, currency: str) -> list[dict[str, Any]]:
    """列出缺少窗口/币种的记录，不让页面筛选把阻断证据隐藏。"""
    blocked = []
    for row in rows:
        if row.get("currency") is None or row.get("window") is None:
            blocked.append({**row, "status": "stop", "blocked_reason": "缺少币种或归因窗口，无法匹配当前筛选并阻断结论", "source": "offline_mock", "is_mock": True})
    return blocked


_DEFAULT_MODE_ADVICE = {
    "铺货": "优先分散风险并将预算保留给库存充足的 SKU",
    "精品": "围绕少量核心 SKU 控制 ACOS，并先验证库存覆盖",
    "品牌": "优先保护品牌词和长期转化，按归因成熟度分阶段观察",
}


def _inventory_mode_advice(inventory: dict[str, Any], mode: str) -> str:
    """读取离线库存的模式建议，兼容字符串、action 对象和旧 action 字段。"""
    recommendations = inventory.get("mode_recommendations")
    value: Any = recommendations.get(mode) if isinstance(recommendations, dict) else None
    if value is None:
        value = inventory.get("action")
        if isinstance(value, dict):
            value = value.get(mode)
    if isinstance(value, dict):
        value = value.get("action")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return _DEFAULT_MODE_ADVICE[mode]


def _csv_bytes(headers: list[str], rows: list[list[Any]]) -> bytes:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(headers)
    writer.writerows(rows)
    return output.getvalue().encode("utf-8-sig")


def render() -> None:
    _ensure_state()
    st.markdown("<style>.ad-hero{padding:1rem 1.3rem;border-radius:14px;background:linear-gradient(135deg,#172554,#0369a1);color:white}.ad-card{border:1px solid #dbeafe;border-radius:12px;padding:.8rem;background:#f8fbff;min-height:95px}.ad-note{color:#475569;font-size:.82rem}</style>", unsafe_allow_html=True)
    st.markdown('<div class="ad-hero"><h1>广告运营工作台</h1><p>匿名离线诊断与提案；不连接广告平台，不执行真实投放或授权变更；不执行投放。</p></div>', unsafe_allow_html=True)
    with st.sidebar:
        st.header("筛选与数据模式")
        selected = st.radio("数据集", list(DATASETS.values()), index=list(DATASETS.values()).index(DATASETS[st.session_state["ad_dataset"]]), key="ad_dataset_radio")
        st.session_state["ad_dataset"] = "normal" if selected == DATASETS["normal"] else "missing"
        st.session_state["ad_window"] = st.selectbox("观察窗口", ["7天", "14天"], key="ad_window_select")
        st.session_state["ad_currency"] = st.selectbox("币种分组", ["USD", "CNY"], key="ad_currency_select")
        st.session_state["ad_store"] = st.selectbox("店铺", ["store-A"], key="ad_store_select")
        st.session_state["ad_sku"] = st.selectbox("SKU", ["全部SKU", "store-A_T恤_白_M"], key="ad_sku_select")
        st.session_state["ad_brand"] = st.selectbox("品牌词过滤", ["全部", "品牌词", "非品牌词"], key="ad_brand_select")
        st.session_state["ad_dimension"] = st.selectbox("诊断维度", ["keyword", "search_term", "placement"], key="ad_dimension_select")
        st.session_state["ad_low_sample_cutoff"] = st.number_input("低样本提示阈值（点击数）", min_value=0, value=30, step=1, key="ad_low_sample_cutoff_input")
    all_rows = _rows_for_scope()
    rows = _brand_rows(all_rows)
    report = _funnel(rows)
    selected_window = int(st.session_state["ad_window"].replace("天", ""))
    selected_group = next((g for g in report.groups if g.currency == st.session_state["ad_currency"] and g.attribution_window_days == selected_window), None)
    same_group_rejections = _same_group_rejections(report, st.session_state["ad_currency"], selected_window)
    group_blocked = (selected_group is None or selected_group.status == "stop" or bool(same_group_rejections))
    report_date = _report_date(all_rows)
    st.caption(f"来源：`offline_mock` ｜ mock=true ｜ 店铺 `store-A` ｜ SKU `{st.session_state['ad_sku']}` ｜ 当前筛选 {st.session_state['ad_window']} / {st.session_state['ad_currency']}")
    st.caption("当前匿名 SKU：store-A_T恤_白_M；所有 7/14 天与 USD/CNY 分组均保留，缺少窗口/币种行不隐藏。")
    if st.session_state["ad_dataset"] == "missing":
        st.warning("检测到缺失/异常数据：缺失值不补 0；零分母、未成熟归因和缺少币种/窗口的行均显示‘待核实’并阻断结论。")
    if selected_group and not group_blocked:
        cards = [("CTR", _fmt(selected_group.ctr * 100 if selected_group.ctr is not None else None, True), "点击 ÷ 展示"), ("CPC", _fmt(selected_group.cpc, currency=selected_group.currency), "花费 ÷ 点击"), ("CVR", _fmt(selected_group.cvr * 100 if selected_group.cvr is not None else None, True), "转化 ÷ 点击"), ("ACOS", _fmt(selected_group.acos * 100 if selected_group.acos is not None else None, True), "花费 ÷ 归因收入"), ("ROAS", _fmt(selected_group.roas), "归因收入 ÷ 花费")]
    else:
        cards = [(x, "待核实", "status=stop：同组数据不完整，阻断汇总") for x in ("CTR", "CPC", "CVR", "ACOS", "ROAS")]
    cols = st.columns(5)
    for col, (label, value, hint) in zip(cols, cards):
        col.markdown(f'<div class="ad-card"><span>{label}</span><br><b>{value}</b><br><span class="ad-note">{hint}</span></div>', unsafe_allow_html=True)
    st.info("指标由后端 funnel.read_funnel_records + calculate_funnel 按币种/窗口隔离，先加总原始量再求比率；Decimal 展示使用 ROUND_HALF_UP。零分母为待核实，不是 0。")
    st.subheader("漏斗分组与 ACC-034 对照")
    st.dataframe([g.to_dict() for g in report.groups], hide_index=True, width="stretch")
    if selected_group and not group_blocked and selected_group.acos is not None and selected_group.row_average_acos is not None:
        st.write(f"ACC-034 加权 ACOS：{_fmt(selected_group.acos * 100, True)}（组花费 ÷ 组归因销售），行平均 ACOS：{_fmt(selected_group.row_average_acos * 100, True)}；页面使用当前 {selected_window}天/{st.session_state['ad_currency']} 组的后端实际聚合。")
    else:
        st.write("ACC-034 加权 ACOS 与行平均 ACOS：待核实；当前组 status=stop 或缺少有效销售/ACOS，阻断对比。")
    incomplete = _blocked_rows(all_rows, selected_window, st.session_state["ad_currency"])
    st.caption("低样本默认阈值 30 的含义：点击数（不是展示次数）；阈值仅作提示，不是放行条件。")
    if selected_group and not group_blocked and not selected_group.window_matured:
        st.warning(f"归因期未成熟：当前结果仅供阶段性观察；观察截止点为 {report_date or '待核实'}（report_date）。")
    if group_blocked:
        reason = "；".join(str(item.get("missing_reasons", "同组后端返回 stop")) for item in same_group_rejections) or "后端返回 status=stop，组内存在未完整数据"
        st.warning(f"当前 {selected_window}天/{st.session_state['ad_currency']} 组被阻断：{reason}。金额、计数、库存与预算均不作汇总或放行依据。")
    if report.rejected_records or incomplete:
        st.subheader("阻断/缺失行（不会静默丢弃）")
        blocked = list(report.rejected_records) + incomplete
        st.dataframe(blocked, hide_index=True, width="stretch")
    st.subheader("指标明细与数据证据")
    st.dataframe([{**r, "source": "offline_mock", "is_mock": True} for r in rows], hide_index=True, width="stretch")

    st.subheader("广告诊断")
    diagnosis = _diagnosis(rows)
    filtered = diagnosis["dimensions"][st.session_state["ad_dimension"]]
    st.dataframe(filtered, hide_index=True, width="stretch")
    diagnostic_blocked = _blocked_rows(all_rows, selected_window, st.session_state["ad_currency"])
    if diagnostic_blocked:
        st.caption("诊断阻断行（缺币种/窗口）独立保留，不受品牌词过滤隐藏")
        st.dataframe(diagnostic_blocked, hide_index=True, width="stretch")
    diagnostic_rows = [[r.get("id"), r.get("keyword"), r.get("search_term"), r.get("placement"), r.get("brand_class"), r.get("funnel_status"), r.get("diagnostic", {}).get("conclusion"), json.dumps(r.get("missing_data", []), ensure_ascii=False), "offline_mock", True] for r in filtered]
    st.download_button("导出诊断 CSV", _csv_bytes(["id", "keyword", "search_term", "placement", "brand_class", "funnel_status", "conclusion", "missing_data", "source", "is_mock"], diagnostic_rows), "advertising_diagnostics.csv", "text/csv", key="ad_diagnostic_download")

    st.subheader("品牌分类与库存预算风险卡")
    inventory_cards = []
    sample = next((r for r in rows if r.get("currency") == st.session_state["ad_currency"] and r.get("window") == st.session_state["ad_window"] and r.get("inventory")), None)
    if selected_group and sample and not group_blocked and selected_group.status == "ok" and selected_group.revenue > 0 and selected_group.acos is not None:
        inv = sample["inventory"]
        for mode in ("铺货", "精品", "品牌"):
            mode_advice = _inventory_mode_advice(inv, mode)
            decision = decide_inventory_budget(attributed_sales=selected_group.revenue, advertising_contribution_rate=_dec(inv.get("advertising_contribution_rate")), acos=selected_group.acos, sellable_days=inv.get("sellable_days"), replenishment_eta_days=inv.get("replenishment_eta_days"), mode=mode, mode_advice=mode_advice, owner=inv.get("owner", "advertising_owner"), currency=selected_group.currency, attribution_window=str(selected_group.attribution_window_days), sales_currency=selected_group.currency, sales_window=str(selected_group.attribution_window_days), source="offline_mock")
            alternatives = [str(item) for item in (decision.get("alternatives") or [])]
            # 新版决策层会把 mode_advice 放在首项；旧版仍返回固定通用首项时，
            # 页面保留兼容并将离线只读建议置于首项，避免被通用动作覆盖。
            if not alternatives or alternatives[0] != mode_advice:
                alternatives.insert(0, mode_advice)
            inventory_cards.append({"经营模式": mode, "预算上限": _fmt(decision["budget_cap"], currency=decision["currency"] or ""), "库存风险": decision["stockout_risk"], "盲增预算": decision["blind_budget_increase"], "可售天数": _fmt(inv.get("sellable_days")), "补货ETA": _fmt(inv.get("replenishment_eta_days")), "仓库": inv.get("warehouse", "待核实"), "同口径假设": decision["assumption"], "负责人": decision["owner"], "备选动作": "；".join(alternatives), "结论": decision["rationale"], "status": decision["status"], "source": "offline_mock", "is_mock": True})
    else:
        st.warning("库存决策阻断（status=stop）：当前币种/归因窗口没有成熟有效分组或匹配离线库存样例；不伪造销售额、ACOS、可售天数或预算。")
    st.dataframe(inventory_cards, hide_index=True, width="stretch")

    st.subheader("单变量实验（仅建议，不执行）")
    experiment = create_experiment(experiment_id="ACC-EXP-0007", primary_variable="素材首图对比度", primary_metric="CTR", guardrail_metric="ACOS/CVR", budget_cap=Decimal("100"), stop_line="ACOS > 35% 或 CVR 下降超过 20%", owner="advertising_owner", rollback="恢复对照素材并回退预算", confounders=["季节性", "价格变化", "库存覆盖"], observation_period="14天且归因窗口成熟", limitations="相关性不代表因果；低样本与未成熟归因不得下结论")
    exp = experiment["experiment"]
    st.json({**exp, "budget_cap": str(exp["budget_cap"]), "source": experiment["source"], "is_mock": experiment["is_mock"], "status": st.session_state["ad_experiment_status"]})
    st.selectbox("实验状态", ["草稿", "待审批"], key="ad_experiment_status")
    st.download_button("导出实验 CSV", _csv_bytes(list(exp.keys()) + ["status", "source", "is_mock"], [[str(exp[k]) if k == "budget_cap" else exp[k] for k in exp] + [st.session_state["ad_experiment_status"], experiment["source"], experiment["is_mock"]]]), "advertising_experiment.csv", "text/csv", key="ad_experiment_download")

    st.subheader("L2 变更控制（真实拦截记录）")
    st.caption("L2 变更无授权：仅生成提案并模拟拦截，绝不执行外部动作。")
    change_type = st.selectbox("提案类型", ["bid", "budget", "negative_keyword"], key="ad_change_type")
    authorized = st.checkbox("模拟已授权（仍不执行外部动作）", value=False, key="ad_authorized")
    proposal = propose_change(change_type=change_type, target_id="ACC-034", proposed_value="模拟值", rationale="仅测试授权拦截链路", owner="advertising_owner", authorized=authorized, native_approval_status="pending")
    st.warning(f"L2 变更无授权/不可执行：{proposal['blocked_reason']}")
    st.dataframe([proposal["interception_log"] | {"executed": proposal["executed"], "execution_blocked": proposal["execution_blocked"], "change_type": change_type}], hide_index=True, width="stretch")
    st.text_input("L2 申请说明（不会提交）", key="ad_l2_reason")


def main() -> None:
    st.set_page_config(page_title="广告运营工作台", page_icon="📣", layout="wide")
    render()


if __name__ == "__main__":
    main()
