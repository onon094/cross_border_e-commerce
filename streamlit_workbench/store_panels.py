from collections import Counter
from decimal import Decimal
import pandas as pd
import streamlit as st
import store_workflows as flow


def feedback(d):
    reasons = Counter(x[3].split(" · ")[0] for x in d["tickets"])
    if reasons:
        top, count = reasons.most_common(1)[0]
        st.caption(f"近 30 天订单的首要退货原因：{top}（{count} 单）")
    issues = [c for c in d["cases"].values() if c["state"] not in ("已解决","已关闭")
              and ("质量" in c["reason"] or c["state"]=="已升级")]
    if issues:
        st.warning(f"{len(issues)} 张质量或升级工单尚未解决，建议先复核商品和供货批次，再决定是否补货。")


def vendors(d, key):
    st.markdown("#### 供应商比价")
    st.caption("标准价为商品基准采购价。加急价上浮 12%，交期缩短 6 天；经济价优惠 8%，交期延长 5 天。")
    def label(name):
        q = flow.quote(d,name)
        return f"{name} · ${q['price']/100:.2f} · {q['lead']} 天"
    names = list(flow.SUPPLIERS)+[k for k,v in d.get("vendors",{}).items() if v["active"]]
    supplier = st.selectbox("本次采购供货商",names,format_func=label,key=key+"vendor")
    rows=[]
    for ref, (qty,status) in d["po"].items():
        if ref=="期初在途":
            continue
        info=flow.supplier(d,ref)
        due=d.get("eta",{}).get(ref)
        actual=info.get("received")
        issues=sum(1 for c in d["cases"].values() if c["source"]==ref and "质量" in c["reason"])
        rows.append([ref,info["name"],info.get("created","未知"),qty,info["price"]/100,status,
                     due or "—",actual or "—",("按期" if actual<=due else "延迟") if actual and due else "—",issues])
    if rows:
        with st.expander("历史采购价、交期与质量反馈"):
            st.dataframe(pd.DataFrame(rows,columns=["单号","供货商","提交日","件数","单价 USD","状态",
                "预计到货","实际到货","履约","质量投诉数"]),hide_index=True,width="stretch")
            for name in dict.fromkeys(row[1] for row in rows):
                delivered = [r for r in rows if r[1]==name and r[8] in ("按期","延迟")]
                if delivered:
                    ontime = sum(r[8]=="按期" for r in delivered)/len(delivered)
                    st.write(f"{name} · 已收 {len(delivered)} 单 · 按期率 {ontime:.1%} · 质量投诉 {sum(r[9] for r in delivered)} 起")
            st.caption("按先进先出追溯销售批次。质量投诉来自客服登记，不代表已确认的产品缺陷。")
    return flow.quote(d,supplier)


def follow_up(d, key, submit):
    st.markdown("#### 售后工单跟进")
    st.caption("工单跟进不会再次退款或重复入库。处理说明仅保存在本地账本，不向买家发送。")
    cases=d["cases"]
    if not cases:
        st.caption("暂无工单。")
        return
    counts=Counter(c["state"] for c in cases.values())
    st.caption(" · ".join(f"{k} {v}" for k,v in counts.items()))
    state=st.selectbox("筛选工单",["全部",*counts],key=key+"filter")
    options=[k for k in reversed(cases) if state=="全部" or cases[k]["state"]==state]
    tid=st.selectbox("售后工单",options,format_func=lambda t:f"{t} · {cases[t]['state']} · {cases[t]['reason']}",key=key+"ticket")
    c=cases[tid]
    st.write(f"订单 {c['order']} · 销售来源 {c['source']} · 登记日 {c['day']}")
    if c["log"]:
        st.dataframe(pd.DataFrame(c["log"],columns=["业务日","状态","说明"]),hide_index=True,width="stretch")
    actions={"待跟进":[("受理工单","claim")],"处理中":[("升级工单","escalate"),("标记已解决","resolve")],
             "已升级":[("标记已解决","resolve")],"已解决":[("关闭工单","close")]}
    if c["state"] in actions:
        note=st.text_input("处理说明（必填）",max_chars=200,key=key+tid+"note")
        for label,action in actions[c["state"]]:
            submit(label,action,ref=tid,reason=note)


def advertising(d, key, submit):
    st.markdown("#### 广告预算与效果追踪")
    experiments=d.get("experiments",[])
    if not experiments or len(experiments[-1]["after"])>=7:
        budget=st.number_input("下一业务日起每日预算（美元）",.01,100.,d["cap"]/100,step=.5,key=key+"cap")
        submit("保存新预算", "budget", int(Decimal(str(budget)).quantize(Decimal(".01"))*100))
    else:
        st.info("预算调整观察中。推进满 7 天后可再次调整。")
    if not experiments:
        st.caption("保存后推进 7 天，可查看调整前后广告花费和归因销售额。")
        return
    idx=st.selectbox("调整记录",list(reversed(range(len(experiments)))),
                     format_func=lambda i:f"{experiments[i]['day']} · 第 {i+1} 次",key=key+"exp")
    e=experiments[idx]
    st.write(f"日预算 ${e['old']/100:.2f} → ${e['new']/100:.2f} · 已观察 {len(e['after'])}/7 天")
    if not e["after"]:
        return
    def summarize(rows):
        spend=sum(r[2] for r in rows)
        sales=sum(r[3] for r in rows)
        return [rows[0][0],rows[-1][0],spend/100,sales/100,f"{spend/sales:.1%}" if sales else "待核实"]
    frame=pd.DataFrame([summarize(e["before"][-len(e["after"]):]),summarize(e["after"])],
                       index=["调整前","调整后"],columns=["开始","结束","花费 USD","归因销售 USD","ACOS"])
    st.dataframe(frame,width="stretch")
    st.caption("比较相同天数，按退款前的归因销售额统计。缺货和随机需求也会影响结果。")
