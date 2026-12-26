"""选品调研 Agent 看板（Dev B，端口 8502）。
独立启动：
  PYTHONPATH=src python -m streamlit run src/ecommerce_agent_platform/interface/streamlit/pages/product_research_tab.py --server.port 8502
也可由主应用挂载 render()。会话键统一 pr_ 前缀。不创建根 pages/。
三期口径：在线采集失败只显示错误、不填模拟数据；模拟仅用户主动选择，整份标「含模拟」。
"""
from __future__ import annotations
import sys
from decimal import Decimal
from pathlib import Path

# 独立运行时把 src 加入路径（主应用挂载时已有 PYTHONPATH，不重复添加）
_src = Path(__file__).resolve().parents[4]
if str(_src) not in sys.path:
    sys.path.insert(0, str(_src))

from ecommerce_agent_platform.context.product_research import (  # noqa: E402
    Money, ResearchInput, export_markdown, run_research,
)
from ecommerce_agent_platform.context.product_research.money import format_percent  # noqa: E402


def _display_text(value) -> str:
    """竞品表展示列统一为字符串，避免 Arrow 混类型自动修复告警。"""
    if value is None or value == "":
        return "待核实"
    return str(value)


def competitor_display_rows(candidates) -> list[dict[str, str]]:
    """将竞品候选转为全字符串展示行；不改变业务计算字段。"""
    rows: list[dict[str, str]] = []
    for c in candidates:
        rows.append({
            "ASIN": _display_text(c.asin),
            "标题": _display_text(c.title),
            "品牌": _display_text(c.brand),
            "价格": c.price.display() if c.price else "待核实",
            "评分": _display_text(c.rating),
            "评论数": _display_text(c.review_count),
            "链接": _display_text(c.url),
            "采集时间": _display_text(c.collected_at),
        })
    return rows


def _money_input(st, label, key, default):
    text = st.text_input(label, value=default, key=key)
    try:
        return Money.from_string(text.strip(), "USD") if text.strip() else None
    except Exception:
        # PR-01：非法文本与空白同为缺失阻断（不按 0 兜底），但页面提示区分非法
        st.error(f"{label} 金额格式无效（须十进制字符串，如 30.00；非法/空白将阻断利润计算标待核实，不按 0 计算，确为零请填 0）")
        return None


def render() -> None:
    import streamlit as st

    st.title("选品调研 Agent")
    st.caption("跨境电商 Agent 平台 · 美国站演示案例 pet water fountain · 全程模拟不下真单")

    with st.sidebar:
        st.header("调研输入")
        keyword = st.text_input("关键词", value="pet water fountain", key="pr_keyword")
        marketplace = st.selectbox("站点", ["US", "UK", "DE", "JP", "CA", "AU"], key="pr_marketplace")
        online = st.toggle("在线采集（关=用户主动离线模拟）", value=False, key="pr_online")
        st.caption("在线时每源独立超时/异常隔离；失败只显示错误原因、不填模拟数据、不给经营建议，模拟须用户主动关闭在线开关选择；不绕过验证码/限流。Amazon 在线本轮仅支持 US 站。")
        sale = _money_input(st, "售价 USD", "pr_sale_price", "30.00")
        target = _money_input(st, "目标利润 USD", "pr_target_profit", "6.00")
        fees_total = _money_input(st, "非采购费用合计 USD（佣金/FBA/头程/广告/退货等）", "pr_fees_total", "15.00")
        quote = _money_input(st, "实际报价 USD（可空）", "pr_actual_quote", "8.00")
        st.subheader("五维评分证据（0–100）")
        evidence_ok = st.checkbox("五维证据齐全（取消则待核实不硬打分）", value=True, key="pr_evidence_ok")
        dims = {}
        for name, default in [("市场需求", 80), ("趋势", 70), ("竞争", 65), ("利润", 75), ("供应链", 70)]:
            dims[name] = st.slider(f"{name}", 0, 100, default, key=f"pr_score_{name}")
        run = st.button("运行九步调研", key="pr_run", type="primary")

    if run or "pr_result" not in st.session_state:
        inp = ResearchInput(
            keyword=(keyword or "").strip(), marketplace=marketplace,
            currency="USD", mode="online" if online else "mock",
            sale_price=sale, target_profit=target,
            # PR-01：恒传费用（含 None 缺失/非法），由 profit 阻断待核实，绝不按 0 兜底；明确填 0 合法
            fees={"其他费用": fees_total},
            actual_quote=quote,
            dimension_scores={k: Decimal(v) for k, v in dims.items()} if evidence_ok else None,
        )
        st.session_state["pr_result"] = run_research(inp)
    result = st.session_state["pr_result"]

    if any(s.status == "error" for s in result.statuses):
        st.error("在线采集失败：已显示失败原因，未填入模拟数据、不给出经营建议。"
                 "如需离线演示，请主动关闭在线开关选择模拟模式。")
    elif result.contains_simulated:
        st.warning("含模拟：本结果包含模拟来源（用户主动选择模拟模式），绝不把模拟数据当真实数据。")
    elif any(s.mode == "未命中" for s in result.statuses):
        st.error("未命中演示样例：当前关键词/站点无对应模拟数据，已禁止串用其他商品数据，"
                 "相关步骤标待核实。请切回演示商品 pet water fountain（US 站）查看完整演示，"
                 "或开启在线采集获取真实数据。")
    else:
        st.success("实时：双源均为实时采集。")
    for s in result.statuses:
        st.caption(s.label())

    st.header("九步过程")
    for step in result.steps:
        icon = {"ok": "✅", "pending_verification": "⚠️", "stop": "⛔", "error": "❌"}.get(step.status, "•")
        with st.expander(f"{icon} {step.index}. {step.name}（{step.status}）", expanded=step.index in (2, 7, 9)):
            st.write(step.summary)
            for m in step.missing:
                st.write(f"- 待核实/注意：{m}")

    st.header("趋势图表（相对热度指数，非销量）")
    points = [{"date": p.date, "相对热度": p.value} for p in result.trend.points if p.value is not None]
    if points:
        st.line_chart(points, x="date", y="相对热度")
    else:
        st.write("趋势数据待核实")

    st.header("竞品对比（排名不推销量）")
    if not result.candidates:
        st.write("竞品数据待核实（无对应数据，未串用其他商品竞品）。")
    st.dataframe(competitor_display_rows(result.candidates), width="stretch")

    st.header("利润测算")
    for line in result.profit.summary_lines():
        st.write(f"- {line}")

    st.header("综合评分与选品建议")
    if result.score.total is not None:
        st.metric("总分（需求30/趋势15/竞争25/利润20/供应链10）",
                  f"{result.score.total} · {result.score.grade} 级")
    else:
        st.metric("总分", "待核实（证据不足不硬打分）")
    st.write(f"**选品建议：{result.recommendation}**（评分是筛选起点；供应商只是线索未审核）")

    if result.missing_all:
        st.header("缺项清单（null/待核实，不补零）")
        for m in result.missing_all:
            st.write(f"- {m}")

    st.download_button("下载选品报告（Markdown）", data=export_markdown(result),
                       file_name="product_research_report.md", mime="text/markdown",
                       key="pr_download")


if __name__ == "__main__":
    render()
