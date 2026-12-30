"""Local synthetic store; cents are integers, one unit per order."""
from datetime import date, timedelta
from math import ceil
from random import Random

import pandas as pd
import streamlit as st

import store_ledger as db
import store_records as records
import records_ui as reporting
import store_management as mgr
from store_controls import controls
from workbench_core import simulated_market_rows

# name, retail, purchase, fulfillment, on hand, inbound, production days, transit days, daily ad cap
CATALOG = {
    "SIM-PET01": ("宠物饮水机", 3000, 700, 550, 85, 45, 8, 14, 3500),
    "SIM-PET02": ("宠物慢食碗", 1999, 470, 395, 185, 20, 6, 12, 1800),
    "SIM-OFF01": ("笔记本支架", 3699, 1100, 620, 68, 30, 12, 18, 2500),
}


# Each product group has a typical retail price in cents and return reasons.
GROUPS = {
    "PET": ("宠物", 2599, "宠物饮水机 宠物慢食碗 猫抓板 宠物梳 猫砂垫 牵引绳", "宠物不适应 尺寸不合适"),
    "OFF": ("办公", 3299, "笔记本支架 桌面收纳架 无线鼠标 键盘托 手腕垫 文件架", "桌面不适配 做工瑕疵"),
    "KIT": ("厨房", 2199, "密封保鲜盒 电子厨房秤 硅胶烤垫 旋转调料架 切菜板 咖啡滤杯", "规格不符 清洗不便"),
    "HOM": ("家居", 2799, "床头灯 抱枕套 浴室置物架 遮光窗帘 脏衣篮 防滑地垫", "颜色偏差 尺寸偏大"),
    "OUT": ("户外", 3999, "露营灯 折叠椅 防水背包 野餐垫 登山杖 遮阳帽", "便携性差 材质不符"),
    "FIT": ("健身", 2399, "瑜伽垫 弹力带 跳绳 泡沫轴 护腕 健身水壶", "使用不适 耐用性不足"),
    "CAR": ("车品", 2899, "车载支架 后备箱收纳箱 遮阳挡 座椅挂钩 车载吸尘器 安全带护肩", "车型不适配 安装不便"),
    "DIG": ("数码", 3499, "蓝牙耳机 充电底座 手机壳 平板保护套 USB扩展坞 数据线", "兼容性问题 接口不匹配"),
    "BEA": ("个护", 1799, "化妆刷套装 折叠镜 洗漱包 卷发筒 美妆蛋收纳盒 指甲护理套装", "触感不佳 外观瑕疵"),
    "TRV": ("旅行", 2499, "旅行收纳袋 颈枕 行李牌 行李箱保护套 折叠旅行包 护照夹", "容量不足 尺寸偏小"),
}
PROFILES = ("热销缺货", "库存充裕", "高退货", "亏损", "低销量", "常规")
SCENES = dict.fromkeys(CATALOG, "常规")
for group, (_, base, names, _) in GROUPS.items():
    for idx, product in enumerate(names.split()):
        code = f"SIM-{group}{idx+1:02}"
        if code in CATALOG:
            continue
        rand = Random(code)
        price = base + rand.randint(-6, 12) * 100
        scene = SCENES[code] = PROFILES[idx]
        cost = price * (75 if scene == "亏损" else rand.randint(19, 36)) // 100
        stock = {"热销缺货": 0, "库存充裕": 800, "低销量": 280}.get(scene, rand.randint(30, 190))
        CATALOG[code] = (product, price, cost, price * rand.randint(13, 21) // 100,
                         stock, rand.randint(10, 60), rand.randint(4, 16), rand.randint(8, 26),
                         rand.randint(6, 42) * 100)


def group_of(sku):
    return GROUPS[sku[4:7]]


def snapshot(sku, end):
    name, price, cost, fee, stock, inbound, production, transit, cap = CATALOG[sku]
    orders, ads, tickets = [], [], []
    reasons = {
        "SIM-PET01": ["水泵异响", "容量不合适", "包装损坏"],
        "SIM-PET02": ["尺寸偏小", "清洗不便", "包装损坏"],
        "SIM-OFF01": ["高度不合适", "支撑不稳", "包装损坏"],
    }
    scene = SCENES[sku]
    daily = {"热销缺货": (22, 48), "低销量": (2, 3)}.get(scene, (4, 11))
    causes = reasons.get(sku, group_of(sku)[3].split() + ["包装损坏"])
    for offset in range(29, -1, -1):
        day = (end - timedelta(days=offset)).isoformat()
        rng = Random(f"{sku}-{day}" + ("" if mgr.site()=="US" else mgr.site()))
        count = rng.randint(*daily)
        attributed = rng.randint(1, count // 2)
        spend = rng.randint(cap // 3, cap)
        ads.append((day, cap, spend, attributed * price))
        for i in range(count):
            oid = f"{sku}-{day}-{i+1:02}"
            refund = price if rng.randrange(4 if scene == "高退货" else 16) == 0 else 0
            commission = (price - refund) * 15 // 100
            payout = price - refund - commission - fee
            orders.append((day, oid, price, refund, commission, fee, payout, cost))
            if refund:
                tickets.append((day, f"T-{oid}", oid, rng.choice(causes), refund))
    gross, refunds, commissions, fees, payout, purchases = [
        sum(row[j] for row in orders) for j in range(2, 8)]
    spend = sum(a[2] for a in ads)
    attributed_sales = sum(a[3] for a in ads)
    lead = production + transit
    need = ceil(len(orders) * (lead + 7) / 30)
    return dict(name=name, orders=orders, ads=ads, tickets=tickets, gross=gross,
                refunds=refunds, commissions=commissions, fees=fees, payout=payout,
                purchases=purchases, spend=spend, attributed=attributed_sales,
                profit=payout-purchases-spend, stock=stock, inbound=inbound,
                production=production, transit=transit, cap=cap, need=need,
                restock=max(0, need-stock-inbound))


def pct(a,b):
    return f"{a/b:.1%}" if b else "待核实"


def usd(cents):
    return f"${cents/100:,.2f}"


def comparison(end):
    rows = []
    for code in records.names():
        _, d = db.read(code)
        rows.append({"品类": d.get("category") or group_of(code)[0], "商品": d["name"], "场景": SCENES.get(code,"自建"),
                     "订单": records.order_count(d), "销量（件）": len(d["orders"]), "销售额 USD": d["gross"]/100,
                     "净利 USD": d["profit"]/100, "退货率 %": round(100*len(d["tickets"])/len(d["orders"]), 1) if d["orders"] else None,
                     "现货": d["stock"], "补货缺口": d["restock"], "模拟SKU": code})
    return pd.DataFrame(rows)


def show_comparison(end):
    df = comparison(end)
    cur,rate=st.session_state.get("report_fx",("USD","1"))
    if cur != "USD":
        for name in ("销售额","净利"):
            cents=df.pop(name+" USD").mul(100).round().astype(int)
            df[name+" "+cur]=cents.map(lambda x:float(records.convert(x,rate)))
        df["参考汇率/美元"]=rate
    st.caption(f"近 30 天 · {df['品类'].nunique()} 个品类 · {len(df)} 款商品 · {df['订单'].sum():,} 笔订单")
    groups = st.multiselect("按品类筛选", list(df["品类"].unique()), key="demo_groups")
    if groups:
        df = df[df["品类"].isin(groups)]
    st.dataframe(df.rename(columns={"模拟SKU":"SKU"}), hide_index=True, width="stretch", height=250)
    st.download_button("下载商品对比表", df.to_csv(index=False).encode("utf-8-sig"),
                       file_name=f"{mgr.site()}_模拟店铺对比_{end}.csv", mime="text/csv", key="demo_compare_csv")
    st.caption("点击列名排序。下方可输入商品名或编号查看明细，筛选仅影响对比表。")


def render_demo_store(page="home", *, linked=False):
    end = db.initialize(CATALOG, snapshot, date.today())
    if page == "home":
        with st.expander("全店商品对比与下载"):
            show_comparison(end)
    s = st.session_state
    catalog = records.names()
    if s.get("demo_store_sku") not in catalog:
        s["demo_store_sku"]="SIM-PET01"
    if "store_select" not in s:
        s["store_select"] = s.get("demo_store_sku", "SIM-PET01")
    sku = st.selectbox(f"店铺商品 · {mgr.SITES[mgr.site()]}", list(catalog),
                       format_func=lambda k: f"{catalog[k]} · {k}", key="store_select")
    s["demo_store_sku"] = sku
    rev, d = db.read(sku)
    n = len(d["orders"])
    st.caption(f"{end-timedelta(days=29)} 至 {end} · 美元 · 同一商品跨页保留。仅写入本地账本。")
    if not d.get("listed", True):
        st.warning("商品已下架，暂停新增销售和自动投放。")
    cur,rate=st.session_state.get("report_fx",("USD","1"))
    if cur!="USD":
        st.caption(f"经营指标按 1 USD = {rate} {cur} 换算，交易录入和原始明细以美元计。")
    for col, title, value in zip(st.columns(5), ["订单", "销量（件）", "销售额", "净利", "按件退货率"],
                                 [records.order_count(d), n, reporting.display(d["gross"]), reporting.display(d["profit"]), pct(len(d["tickets"]),n)]):
        col.metric(title, value)

    controls(sku, d, rev, end, snapshot, page, linked=linked)

    def table(title, rows, columns, money, tag):
        df = pd.DataFrame(rows, columns=columns)
        for c in money:
            df[c] = df[c].map(lambda v: f"{v/100:.2f}")
        df.insert(0, "模拟SKU", sku)
        st.markdown(f"**{title}**")
        st.dataframe(df.rename(columns={"模拟SKU":"SKU"}), hide_index=True, width="stretch", height=220)
        st.download_button(f"下载{title}", df.to_csv(index=False).encode("utf-8-sig"),
                           file_name=f"{mgr.site()}_{sku}_{end}_{tag}_模拟.csv", mime="text/csv", key="store_dl_"+tag)

    if page in ("home", "research"):
        market = simulated_market_rows(d["name"], mgr.site())
        st.markdown("#### 选品 · 品类与店铺")
        st.write(f"品类共 {len(market)} 款，近 30 天售出 {sum(r[2] for r in market):,} 件。"
                 f"本店单件售价 {usd(d['price'])}，基准采购价 {usd(d['cost'])}，扣除退款和广告后的净利率 {pct(d['profit'],d['gross'])}。")
        st.caption("品类样本与市场概览使用同一生成规则。品类销量与店铺订单分开统计。")
    if page in ("home", "supply_chain", "supply"):
        st.markdown("#### 供应链 · 销量、排产与到仓")
        prod = end + timedelta(days=d["production"])
        eta = prod + timedelta(days=d["transit"])
        st.write(f"日均售出 {n/30:.2f} 件，可售 {records.available(d)} 件，已有在途 {d['inbound']} 件。")
        st.write(f"按标准供货商今天下单预计 {prod} 完工，运输 {d['transit']} 天，{eta} 到仓。按销量测算的补货缺口 **{d['restock']} 件**。")
        if d["profit"] < 0 or (n and len(d["tickets"])/n >= 0.15):
            st.warning("存在亏损或退货率达到 15%，请先复核。补货缺口仅用于测算。")
        st.caption(f"按每单一件、近 30 天日均销量不变估算。生产与运输期加 7 天安全库存共需 {d['need']} 件，再减可售库存和在途，最低为 0。")
    if page in ("home", "profit"):
        st.markdown("#### 财务 · 结算与扣费")
        if cur!="USD":
            st.write(f"结算折合 {reporting.display(d['payout'])} · 退款折合 {reporting.display(d['refunds'])} · 广告费折合 {reporting.display(d['spend'])}")
        st.write(f"销售额 {usd(d['gross'])} − 退款 {usd(d['refunds'])} − 佣金 {usd(d['commissions'])} − 履约费 {usd(d['fees'])} = 结算 {usd(d['payout'])}")
        st.write(f"结算 − 采购 {usd(d['purchases'])} − 广告 {usd(d['spend'])} = 净利 **{usd(d['profit'])}**")
        st.caption("退货全额退款、佣金退回。验收入库冲回采购成本，报损及期初退货不冲回，履约费保留。未计税费、仓储及头程。")
        cols = ["日期", "结算编号", "售价", "退款", "佣金", "履约费", "结算", "采购"]
        table("订单结算单", d["orders"], cols, cols[2:], "orders")
    if page in ("home", "ads"):
        st.markdown("#### 广告 · 每日预算与花费")
        st.write(f"每日上限 {usd(d['cap'])}，今天剩余 {usd(d['cap']-d['ads'][-1][2])}。近 30 天广告费 {usd(d['spend'])}，ACOS {pct(d['spend'],d['attributed'])}。")
        st.caption("广告销售额是订单销售额的一部分，按退款前统计，不重复计入收入。")
        cols = ["日期", "预算上限", "花费", "广告销售额"]
        table("广告日报", d["ads"], cols, cols[1:], "ads")
    if page in ("home", "cs"):
        st.markdown("#### 客服 · 退货与工单")
        st.write(f"同期售出 {n} 件，退回 {len(d['tickets'])} 件，退款合计 {usd(d['refunds'])}。可按结算编号与财务逐件核对。")
        table("退货工单", d["tickets"], ["日期", "工单号", "结算编号", "原因", "退款"], ["退款"], "returns")
