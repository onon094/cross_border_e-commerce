import pandas as pd
import streamlit as st
import store_ledger as db
import store_records as records
import store_workflows as flow
import store_panels as panels
import store_management as mgr
from decimal import Decimal


def money(n):
    return f"${n/100:,.2f}"


def controls(sku, d, rev, end, generate, page, linked=False):
    flow.prepare(d)
    n = len(d["orders"])
    risk = not n or len(d["tickets"])/n >= .15 or d["profit"] < 0
    shortage = records.available(d) < n/30*7
    st.caption(f"店铺账本 · 业务日 {end} · 第 {rev} 次变更 · 数据自动保存，不会发送到 ERP")
    for c, name, value in zip(st.columns(4), ["现货", "在途", "本次经营采购承诺", "库存成本"],
                              [d["stock"], d["inbound"], money(d["committed"]), money(flow.stock_value(d))]):
        c.metric(name, value)
    if records.held(d):
        st.caption(f"待发货锁定 {records.held(d)} 件 · 可售 {records.available(d)} 件")
    if not d.get("listed",True):
        st.caption("已下架，现有订单仍可履约。")
    elif not n:
        st.warning('近 30 天无订单，销量和利润率不足以判断补货需求。')
    elif risk:
        st.warning("亏损或退货率达到 15%。选品需复核，建议暂停追加采购和广告。")
    elif shortage:
        st.warning("现货不足 7 天销量，建议核实到货时间并减少投放。")
    else:
        st.info("库存可覆盖至少 7 天。选品继续观察，广告按预算投放。")
    if page in ("home","research","supply_chain","cs"):
        panels.feedback(d)
    if page != "home" and not linked:
        return
    key = f"sim_{sku}_{rev}_"
    def submit(label, action, qty=1, ref="", reason="其他"):
        if st.button(label, key=key+action, disabled=not mgr.can(action)):
            try:
                result = db.transact(sku, rev, action, qty, ref, reason)
            except ValueError as exc:
                st.error(str(exc))
            else:
                st.session_state["sim_notice"] = f"已保存 · {db.ACTIONS[action]} · {result}"
                st.rerun()

    if "sim_notice" in st.session_state:
        st.success(st.session_state.pop("sim_notice"))
    if page == "home":
        st.markdown("#### 经营操作")
        stage = st.radio("选择操作", ["采购与到货", "销售", "退货", "广告支出", "操作记录", "两年趋势"],
                         horizontal=True, key="sim_stage")
    elif page == "profit":
        stage = st.radio("财务与经营", ["销售", "两年趋势", "操作记录"], horizontal=True, key="sim_fin")
    elif page == "research":
        st.caption("切换到供应链与补货会保留当前商品，采购前请核对下方品类指标。")
        return
    else:
        stage = {"supply_chain":"采购与到货","ads":"广告支出","cs":"退货"}[page]
    if stage == "采购与到货":
        quote = panels.vendors(d,key)
        q = st.number_input("采购数量（件）", 1, 10000, min(10000,max(1,d["restock"])), key=key+"buy")
        st.caption(f"单价 {money(quote['price'])} · 合计 {money(q*quote['price'])} · 仅本地审批，不扣款。")
        submit("提交采购申请", "request", q,ref=quote["name"])
        pending = [k for k,v in d["po"].items() if v[1]=="待审批"]
        fmt = lambda k: f"{k} · {d['po'][k][0]} 件"
        if pending and page != "home":
            st.info(f"当前商品有 {len(pending)} 张待审批单。请到左侧审批中心处理。")
        elif pending:
            ref = st.selectbox("待审批采购单", pending, format_func=fmt, key=key+"pending")
            submit("批准并转在途", "approve", ref=ref)
            submit("撤销待审批采购", "cancel", ref=ref)
        shipping = [k for k,v in d["po"].items() if v[1]=="在途"]
        if shipping:
            ref = st.selectbox("在途采购单", shipping[::-1], format_func=fmt, key=key+"shipping")
            if d.get("eta", {}).get(ref):
                st.caption("预计自动入库日 " + d["eta"][ref])
            submit("确认整单到货", "receive", ref=ref)
        st.caption("期初在途视为已支付，不计入新增承诺。批准后增加承诺，到货转库存，销售后才计入成本。")
    elif stage == "销售":
        q = st.number_input("销售数量（每件一单）",1,10000,1,key=key+"quantity")
        st.caption(f"单价 {money(d['price'])} · 销售收入 {money(q*d['price'])}")
        submit("确认销售", "sell", q)
    elif stage == "退货":
        options = [o[1] for o in reversed(d["orders"]) if not o[3]]
        if options:
            ref = st.selectbox("未退款结算编号（每件一条，最新在前）", options, key=key+"order")
            reason = st.selectbox("退货原因", ["尺寸不合适","质量问题","运输损坏","不再需要"], key=key+"reason")
            submit("全额退款并验收入库", "return", ref=ref, reason=reason)
            submit("全额退款并报损", "scrap", ref=ref, reason=reason)
        else:
            st.caption("暂无可退订单。")
        panels.follow_up(d,key,submit)
    elif stage == "广告支出":
        left = d["cap"] - d["ads"][-1][2]
        st.caption(f"剩余预算 {money(left)}。追加花费会减少利润，不会自动虚构新销量。")
        if left:
            value = st.number_input("新增广告费（美元）",0.01,left/100,min(1.,left/100),step=.01,key=key+"usd")
            submit("登记广告费", "ad", int(Decimal(str(value)).quantize(Decimal(".01"))*100))
        panels.advertising(d,key,submit)
    elif stage == "操作记录":
        df = pd.DataFrame(db.recent(sku), columns=["时间 UTC","版本","动作","编号或金额","件数","现货","在途","承诺 USD","销售额 USD","净利 USD"])
        for col in df.columns[-3:]:
            df[col] = df[col]/100
        st.caption("最近 30 次操作，金额为操作后的余额。")
        st.dataframe(df, hide_index=True, width="stretch")
    else:
        frame = pd.DataFrame.from_dict(db.history(sku,end,d,generate), orient="index",
                                      columns=["销量（件）","销售额 USD","净利 USD","退款单"]).sort_index()
        frame[["销售额 USD","净利 USD"]] /= 100
        days = st.selectbox("统计周期（天）",[30,90,365],key="sim_period")
        st.caption("近 730 天经营记录。退货按原销售日重算，去年同期按前移 365 天计算。")
        summary = pd.DataFrame([frame.tail(days).sum(min_count=1), frame.iloc[-2*days:-days].sum(min_count=1),
                                frame.iloc[-365-days:-365].sum(min_count=1)],index=["本期","上期","去年同期"])
        st.dataframe(summary.round(2),width="stretch")
        frame.index = pd.to_datetime(frame.index)
        monthly = frame.resample("MS").sum().round(2)
        st.line_chart(monthly[["销售额 USD","净利 USD"]])
        st.dataframe(monthly,width="stretch")
    st.divider()
