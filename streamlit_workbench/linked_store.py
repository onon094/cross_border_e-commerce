"""Unified navigation for the local simulation. No teaching ERP writes."""
from contextlib import closing
from datetime import date, timedelta
import json
import sqlite3

import pandas as pd
import streamlit as st

import store_ledger as db
import store_records as records
import records_ui as reporting
import store_workflows as flow
import store_management as mgr
from demo_store import SCENES, CATALOG, render_demo_store, snapshot, usd

def book():
    end = db.initialize(CATALOG, snapshot, date.today())
    with closing(sqlite3.connect(db.path())) as con:
        data = {sku: (rev, json.loads(blob)) for sku, rev, blob in
                con.execute("SELECT sku,rev,data FROM goods ORDER BY sku")}
    return end, data


def orders(data):
    return [(sku, rev, ref, qty, status, flow.supplier(d,ref)["price"]*qty)
            for sku, (rev, d) in data.items()
            for ref, (qty,status) in d["po"].items() if ref != "期初在途"]


def metrics(items):
    for col, (label, value) in zip(st.columns(len(items)), items):
        with col.container(border=True):
            st.metric(label, value)


def overview(data, pending):
    rows = []
    for sku, (_, d) in data.items():
        n = len(d["orders"])
        flow.prepare(d)
        risk = []
        if not d.get("listed",True):
            risk.append("已下架")
        if any(c["state"]=="已升级" or ("质量" in c["reason"] and c["state"] in ("待跟进","处理中"))
               for c in d["cases"].values()):
            risk.append("售后复核")
        if d["profit"] < 0:
            risk.append("亏损")
        if n and len(d["tickets"])/n >= .15:
            risk.append("高退货")
        if not n:
            risk.append("近 30 天无订单")
        if records.available(d) < max(1,n*7/30):
            risk.append("库存不足七天")
        rows.append([sku,d["name"],records.order_count(d),n,d["gross"],d["profit"],d["stock"],d["inbound"],
                     d["committed"],d["spend"],len(d["tickets"]),records.held(d),records.available(d), "、".join(risk) or "正常"])
    df = pd.DataFrame(rows, columns=["SKU","商品","订单","销量（件）","销售额","净利","现货","在途",
                                     "采购承诺","广告费","退货单","锁定","可售","提醒"])
    metrics([("订单",int(df["订单"].sum())), ("销售额",reporting.display(df["销售额"].sum())),
             ("净利",reporting.display(df["净利"].sum())), ("广告费",reporting.display(df["广告费"].sum()))])
    metrics([("现货",int(df["现货"].sum())), ("在途",int(df["在途"].sum())),
             ("待审批",len(pending)), ("采购承诺",reporting.display(df["采购承诺"].sum()))])
    cur, rate=st.session_state.get("report_fx",("USD","1"))
    st.caption(f"全店近 30 天 · 售出 {df['销量（件）'].sum():,} 件 · {cur} · 1 USD = {rate} {cur} · 销售额为退款前金额，净利已扣退款、销售成本、佣金、履约与广告费。")
    reporting.currency_frame(df,["销售额","净利","采购承诺","广告费"])
    flt = st.radio("经营提醒", ["全部","亏损","高退货","库存不足七天","售后复核","已下架"], horizontal=True)
    if flt != "全部":
        df = df[df["提醒"].str.contains(flt)]
    st.dataframe(df, hide_index=True, width="stretch")
    export(df, "经营概览")
    st.markdown("#### 全店待处理")
    cases = []
    experiments = []
    for sku, (_, d) in data.items():
        for tid, case in d["cases"].items():
            if case["state"] != "已关闭":
                cases.append([sku,d["name"],case["day"],tid,case["state"],case["reason"]])
        for exp in d.get("experiments",[]):
            experiments.append([sku,d["name"],exp["day"],exp["old"]/100,exp["new"]/100,
                                f"{len(exp['after'])}/7 天"])
    with st.expander(f"未关闭工单 · {len(cases)}"):
        st.caption("含期初退货。按业务日倒序，进入客服与退货选择对应 SKU 可继续处理。")
        df = pd.DataFrame(cases, columns=["SKU","商品","业务日","工单","状态","原因"])
        st.dataframe(df.sort_values("业务日",ascending=False),hide_index=True,width="stretch")
    with st.expander(f"广告预算调整记录 · {len(experiments)}"):
        st.dataframe(pd.DataFrame(experiments,columns=["SKU","商品","调整日","原预算","新预算","观察进度"]),
                     hide_index=True,width="stretch")


def export(df, name):
    st.download_button("下载"+name, df.to_csv(index=False).encode("utf-8-sig"),
                       file_name=f"{mgr.site()}_模拟{name}.csv", mime="text/csv")


def approvals(data, pos, pending):
    if "sim_notice" in st.session_state:
        st.success(st.session_state.pop("sim_notice"))
    st.caption("全店采购 · 审批仅影响本机账本。批准后转在途，到货时再转现货。")
    if pending:
        options = {r[2]:r for r in pending}
        def label(ref):
            sku, _, _, qty, _, amount = options[ref]
            return f"{data[sku][1]['name']} · {flow.supplier(data[sku][1],ref)['name']} · {ref} · {qty} 件 · {usd(amount)}"
        ref = st.selectbox("选择待审批单", list(options), format_func=label, key="linked_po")
        sku, rev, *_ = options[ref]
        for col, action, text in zip(st.columns(2), ("approve","cancel"), ("批准并转在途","撤销采购单")):
            if col.button(text, disabled=not mgr.can(action), key=f"center_{ref}_{rev}_{action}"):
                try:
                    db.transact(sku, rev, action, ref=ref)
                except ValueError as error:
                    st.error(str(error))
                else:
                    st.session_state["demo_store_sku"] = sku
                    st.session_state["sim_notice"] = f"{ref} 已处理 · {db.ACTIONS[action]}"
                    st.rerun()
    else:
        st.info("全店暂无待审批采购单。")
    df = pd.DataFrame([[sku, data[sku][1]["name"],ref,q,status,value/100,flow.supplier(data[sku][1],ref)["name"]]
                       for sku, _, ref,q,status,value in pos],
                      columns=["SKU","商品","采购单号","数量","状态","金额 USD","供货商"])
    st.dataframe(df,hide_index=True,width="stretch")
    export(df,"采购记录")


def audit():
    with closing(sqlite3.connect(db.path())) as con:
        df = pd.read_sql_query("""SELECT stamp AS '时间 UTC',sku AS SKU,rev AS 版本,
            action AS 操作,ref AS 编号或金额,qty AS 件数,stock AS 现货,inbound AS 在途,
            committed/100.0 AS 采购承诺,gross/100.0 AS 销售额,profit/100.0 AS 净利
            FROM journal ORDER BY rowid DESC""",con)
    st.caption("按操作时间倒序 · 库存和金额为操作后该商品的余额，单位为件和美元。")
    sku = st.selectbox("筛选商品", ["全店"]+list(df["SKU"].unique()))
    if sku != "全店":
        df = df[df["SKU"]==sku]
    st.dataframe(df,hide_index=True,width="stretch")
    export(df,"操作记录")


def timeline(end):
    from store_clock import advance
    st.caption("全店同步推进。只在点击确认后运行，关闭网页不会自动推进。")
    count = st.radio("推进天数", [1,7,30,90,365], horizontal=True)
    target = end + timedelta(days=count)
    st.info(f"{end} → {target}  ·  每天依次处理到货、昨日订单退货、广告和销售。")
    st.write("期初在途按首次推进起 5 天后到货。新采购按批准日加生产和运输天数入库。待审批单不会自动批准。")
    st.warning("推进前会自动备份，可在“备份与恢复”中回退。长时间不补货可能售罄。断货时停止投放，现货不足时限制销量。")
    key = f"{end}_{count}"
    ready = st.checkbox(f"确认推进全店至 {target}", key="ok_"+key)
    if st.button("推进并保存", type="primary", key="go_"+key, disabled=not ready or not mgr.can("advance")) and ready:
        try:
            with st.spinner("正在按天结算全店…"):
                advance(end,count,SCENES)
        except (ValueError, OSError, sqlite3.Error) as exc:
            st.error(f"未推进：{exc}")
        else:
            st.session_state["advance_result"] = (end,target)
            st.rerun()
    with closing(sqlite3.connect(db.path())) as con:
        df = pd.read_sql_query("""SELECT day AS 日期,sku AS SKU,received AS 到货,
            sold AS 销量,gross AS 销售额,spend AS 广告费,clicks AS 点击,
            attributed AS 广告订单,returns AS 退货,restocked AS 退货入库,
            stock AS 期末库存,arrivals AS 到货单号 FROM sim_days ORDER BY day DESC,sku""",con)
    if df.empty:
        st.caption("首次推进后会显示每天的经营结果。")
        return
    df[["销售额","广告费"]] /= 100
    last = st.session_state.get("advance_result")
    if last and last[1]==end:
        x = df[df["日期"]>str(last[0])]
        st.success(f"已推进 {(end-last[0]).days} 天，全店新增 {x['销量'].sum()} 笔订单、到货 {x['到货'].sum()} 件、退货 {x['退货'].sum()} 件。")
    catalog=records.names()
    sku = st.selectbox("查看商品", ["全店"]+list(catalog),
                       format_func=lambda k: k if k=="全店" else f"{catalog[k]} · {k}")
    if sku!="全店":
        df = df[df["SKU"]==sku]
    st.caption("日期推进期间的自动交易 · 美元 · 退货按发生日列出，财务利润按原订单日重算。手动操作见审计记录。")
    days = df.groupby("日期").sum(numeric_only=True)
    st.line_chart(days[["销量","到货","退货"]])
    st.dataframe(days.iloc[::-1].round(2),width="stretch")
    export(df,"每日经营明细")


def management(end):
    st.caption("备份包含当前站点的订单、库存、采购、履约、广告、工单、历史和操作记录。文件保存在本机。")
    site = mgr.site()
    st.write(f"当前店铺：{mgr.SITES[site]} · 业务日 {end}")
    if "backup_result" in st.session_state:
        st.success(st.session_state.pop("backup_result"))
    if st.button("创建本地备份", key="backup_"+site, disabled=not mgr.can("backup")):
        try:
            out = mgr.backup()
            st.success(f"已校验并保存 {out.name}")
        except (OSError, sqlite3.Error, ValueError) as exc:
            st.error(f"备份失败：{exc}")
    files = mgr.backups()
    st.code(str(mgr.path().parent/"backups"/site), language=None)
    with closing(sqlite3.connect(mgr.path())) as con:
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='restore_log'").fetchone():
            with st.expander("恢复记录 · UTC"):
                st.dataframe(pd.read_sql_query("SELECT stamp AS 时间,source AS 已恢复备份,guard AS 恢复前副本 FROM restore_log ORDER BY rowid DESC",con), hide_index=True)
    if not files:
        st.info("当前店铺还没有备份。建议首次推进日期前先保存一份。")
        return
    selected = st.selectbox("选择本店备份", files, format_func=lambda p:p.name, key="file_"+site)
    st.caption(f"{selected.stat().st_size/1024:,.0f} KB · 文件名为本机备份时间。")
    if not mgr.can("restore"):
        st.info("仅管理员可执行恢复。")
        return
    st.warning("恢复将替换本站全部经营数据和业务日期。系统会先自动保存恢复前的账本，其他站点不受影响。")
    key = selected.stem
    checked = st.checkbox("确认用所选备份替换当前店铺账本",key="confirm_"+key)
    if st.button("恢复所选备份", key="restore_"+key, disabled=not checked) and checked:
        try:
            guard = mgr.restore(selected)
        except (OSError, sqlite3.Error, ValueError) as exc:
            st.error(f"未恢复：{exc}")
        else:
            clear_context()
            st.session_state["backup_result"] = f"已恢复 {selected.name}，恢复前副本为 {guard.name}"
            st.rerun()


def clear_context():
    for key in list(st.session_state):
        if key in {"advance_result","sim_notice","linked_po","backup_result","store_select","demo_store_sku"} or key.startswith(("sim_","ok_","confirm_","go_","center_")):
            del st.session_state[key]



def module_panel(page):
    """Local simulation operations inside the original module, isolated from ERP."""
    if "在线" in st.session_state.get("data_mode", ""):
        return
    labels = {"research":"商品与市场对比", "supply_chain":"供应商比价、采购与到货",
              "profit":"销售入账、结算与趋势", "ads":"投放预算与效果追踪", "cs":"退款与工单跟进"}
    with st.expander(f"店铺经营 · {mgr.SITES[mgr.site()]} · {labels[page]}"):
        st.caption("此处读取当前店铺账本。下方独立业务案例仅供试算，不写入本店。")
        render_demo_store(page, linked=True)
    st.caption("以下为独立分析案例，试算参数不影响上方店铺账本。")
