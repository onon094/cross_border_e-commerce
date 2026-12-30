"""Inventory, orders and purchasing views inside the existing sidebar."""
from decimal import Decimal
import pandas as pd
import streamlit as st

import store_management as mgr
import store_records as rec
import store_ledger as db


def money(label, cents, key):
    amount = st.number_input(label+"（USD）",0.01,999999.99,cents/100,step=0.01,key=key)
    return int(Decimal(str(amount)).quantize(Decimal("0.01"))*100)


def save(task, sku):
    try:
        task()
    except (ValueError,PermissionError) as exc:
        st.error(str(exc))
        return
    st.session_state["demo_store_sku"]=sku
    st.session_state.pop("store_select",None)
    st.session_state["record_notice"]="已保存 · "+sku
    st.rerun()


def fx_select():
    site=mgr.site()
    cur=st.selectbox("经营报表币种",list(rec.FX),key="currency_"+site)
    r=rec.FX[cur]
    if cur!="USD":
        r=st.number_input(f"1 USD 折合 {cur}",0.0001,10000.,float(r),step=.01,
                          format="%.4f",key=f"rate_{site}_{cur}")
        st.caption("参考汇率，可修改。账本仍以美元记账。")
    st.session_state["report_fx"]=(cur,str(r))


def display(cents):
    cur,r=st.session_state.get("report_fx",("USD","1"))
    symbol="$" if cur=="USD" else cur+" "
    return f"{symbol}{rec.convert(cents,r):,.2f}"


def currency_frame(df,cols):
    cur,r=st.session_state.get("report_fx",("USD","1"))
    for c in cols:
        df[c]=df[c].map(lambda x:float(rec.convert(x,r)))
    if cur!="USD":
        df.rename(columns={c:c+" "+cur for c in cols},inplace=True)
        df["参考汇率/美元"]=r


def choose(data):
    s=st.session_state
    if s.get("demo_store_sku") not in data:
        s["demo_store_sku"]=next(iter(data))
    if "store_select" not in s:
        s["store_select"]=s["demo_store_sku"]
    sku=st.selectbox("店铺商品 · "+mgr.SITES[mgr.site()], list(data),
                     format_func=lambda k:f"{data[k][1]['name']} · {k}",key="store_select")
    s["demo_store_sku"]=sku
    return sku


def products(data,end):
    rows=[]
    for sku,(_,d) in data.items():
        rows.append([sku,d["name"],"在售" if d.get("listed",True) else "已下架",d["price"]/100,
                     d["cost"]/100, d["stock"],rec.held(d), rec.available(d)])
    frame=pd.DataFrame(rows,columns=["SKU","商品","状态","售价 USD","基准采购 USD","现货","锁定","可售"])
    st.dataframe(frame,width="stretch",hide_index=True,height=250)
    new=st.radio("操作",["编辑商品","新增商品"],horizontal=True)=="新增商品"
    if new:
        sku=""
        rev=0
        d=dict(name="",price=2000,cost=500,fee=300)
    else:
        sku=choose(data)
        rev,d=data[sku]
    key=f"item_{mgr.site()}_{sku}_{rev}"
    with st.form(key):
        if new:
            code=st.text_input("SKU 后缀（自动添加 USR-）",max_chars=24)
            cat=st.text_input("品类",value="其他")
            opening=st.number_input("期初库存",0,100000,0)
        fields=dict(name=st.text_input("商品名称",value=d["name"],max_chars=60),
                    price=money("售价",d["price"],key+"p"),cost=money("基准采购价",d["cost"],key+"c"),
                    fee=money("单件履约费",d["fee"],key+"f"),
                    listed=st.checkbox("上架销售",value=d.get("listed",True)))
        st.caption("新价格只影响后续交易。下架后暂停新销售、自动投放与下单，已有订单仍可履约。")
        if st.form_submit_button("保存商品",disabled=not mgr.can("create" if new else "edit")):
            if new:
                sku="USR-"+code.strip().upper()
                fields["category"]=cat
                save(lambda: rec.create(sku,fields,opening,end),sku)
            else:
                save(lambda:db.transact(sku,rev,"edit",fields=fields),sku)


def suppliers(data):
    sku=choose(data)
    rev,d=data[sku]
    key=f"supplier_{mgr.site()}_{sku}_{rev}"
    vendors=d.get("vendors",{})
    st.caption("每个商品单独维护供货报价，停用后不能新订或批准。原采购单保留提交时的报价。")
    selected=st.selectbox("供应商档案",["＋ 新增",*vendors],key=key+"sel")
    existing=selected in vendors
    info=vendors.get(selected,{})
    with st.form(key+selected):
        fields=dict(name=st.text_input("供应商名称",value=info.get("name",""),disabled=existing),
                    price=money("单件报价",info.get("price",d["cost"]),key+selected+"price"),
                    lead=st.number_input("交期（天）",1,365,info.get("lead",22)),
                    active=st.checkbox("启用",value=info.get("active",True)),update=existing)
        if st.form_submit_button("保存供应商",disabled=not mgr.can("vendor")):
            save(lambda:db.transact(sku,rev,"vendor",fields=fields),sku)
    if d.get("quotes"):
        st.markdown("#### 历史报价")
        st.dataframe(pd.DataFrame([[q["day"],q["name"],q["price"]/100,q["lead"],q["active"]]
            for q in reversed(d["quotes"])],columns=["日期","供应商","单价 USD","交期","启用"]),hide_index=True,width="stretch")


def sales(data):
    sku=choose(data)
    rev,d=data[sku]
    key=f"sales_{mgr.site()}_{sku}_{rev}_"
    st.write(f"现货 {d['stock']} 件 · 已锁定 {rec.held(d)} 件 · 可售 {rec.available(d)} 件")
    st.caption("创建后锁定库存。发货按每件一条结算明细记账。待发货订单可取消，已发货商品到客服与退货处理。")
    qty=st.number_input("下单数量",1,10000,1,key=key+"qty")
    if st.button("创建待发货订单",key=key+"reserve",disabled=not mgr.can("reserve")):
        save(lambda:db.transact(sku,rev,"reserve",qty),sku)
    sales=d.get("fulfillment",{})
    pending=[r for r,v in sales.items() if v["status"]=="待发货"]
    if pending:
        ref=st.selectbox("待发货订单",pending,key=key+"pick")
        st.caption(f"{sales[ref]['qty']} 件 · 锁定单价 USD {sales[ref]['price']/100:.2f}")
        for col,action,label in zip(st.columns(2),("dispatch","void"),("确认发货","取消订单")):
            if col.button(label,key=key+action,disabled=not mgr.can(action)):
                save(lambda:db.transact(sku,rev,action,ref=ref),sku)
    query=st.text_input("按订单号搜索",key="query_"+sku).strip()
    status=st.selectbox("订单状态",["全部","待发货","已发货","已取消","部分退款","全额退款","已结算"])
    rows,lines=rec.search_sales(sku,d,query,status)
    cur,_=st.session_state.get("report_fx",("USD","1"))
    scope="含匹配的历史归档" if query else "近 30 天结算及全部待发货、已取消订单"
    st.caption(f"{cur} · {scope} · 待发货及取消按下单日列示，销售按结算日列示。")
    tabs=st.tabs(["订单汇总","逐件结算"])
    for tab,label,data,columns,money_start in [
        (tabs[0],"订单",rows,["日期","订单号","状态","件数","订单金额","销售额","退款","退款后销售额"],4),
        (tabs[1],"逐件结算",lines,["日期","订单号","结算编号","售价","退款","佣金","履约费","结算","采购"],3),
    ]:
        with tab:
            frame=pd.DataFrame(data,columns=columns).sort_values("日期",ascending=False,kind="stable")
            currency_frame(frame,columns[money_start:])
            st.dataframe(frame,width="stretch",hide_index=True)
            st.download_button("导出"+label,frame.to_csv(index=False).encode("utf-8-sig"),
                               file_name=f"{mgr.site()}_{sku}_{cur}_模拟{label}.csv",mime="text/csv")
