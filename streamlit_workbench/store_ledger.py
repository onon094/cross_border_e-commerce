"""Local simulation only. Frozen business date, integer USD cents, one unit per order."""
import json
import store_records as records
import store_workflows as flow
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from math import ceil
from store_management import path, require

ACTIONS = {**records.ACTIONS,"budget":"调整预算","claim":"受理工单","escalate":"升级工单","resolve":"解决工单","close":"关闭工单","request": "提交采购", "approve": "批准采购", "cancel": "撤销采购",
           "receive": "到货入库", "sell": "销售", "return": "退款并入库",
           "scrap": "退款不入库", "ad": "广告支出"}


def initialize(catalog, generate, today):
    db = path()
    db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db, timeout=30)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("CREATE TABLE IF NOT EXISTS goods(sku TEXT PRIMARY KEY, day TEXT, rev INTEGER, data TEXT)")
        con.execute("""CREATE TABLE IF NOT EXISTS journal(
            sku TEXT, rev INTEGER, stamp TEXT DEFAULT CURRENT_TIMESTAMP, action TEXT,
            ref TEXT, qty INTEGER, stock INTEGER, inbound INTEGER, committed INTEGER,
            gross INTEGER, profit INTEGER, PRIMARY KEY(sku,rev))""")
        con.execute("CREATE TABLE IF NOT EXISTS history(sku TEXT PRIMARY KEY, days TEXT)")
        con.execute("""CREATE TABLE IF NOT EXISTS archived_days(
            sku TEXT,day TEXT,summary TEXT,details TEXT,PRIMARY KEY(sku,day))""")
        con.execute("""CREATE TABLE IF NOT EXISTS sim_days(
            day TEXT,sku TEXT,received INTEGER,sold INTEGER,gross INTEGER,spend INTEGER,
            clicks INTEGER,attributed INTEGER,returns INTEGER,restocked INTEGER,
            stock INTEGER,arrivals TEXT,PRIMARY KEY(day,sku))""")
        row = con.execute("SELECT day FROM goods LIMIT 1").fetchone()
        end = date.fromisoformat(row[0]) if row else today
        existing = {r[0] for r in con.execute("SELECT sku FROM goods")}
        for sku, item in catalog.items():
            if sku in existing:
                continue
            d = generate(sku, end)
            d.update(price=item[1], cost=item[2], fee=item[3], committed=0, po={})
            if d["inbound"]:
                d["po"]["期初在途"] = [d["inbound"], "在途"]
            con.execute("INSERT INTO goods VALUES(?,?,0,?)", (sku, end.isoformat(), json.dumps(d)))
    return end


def read(sku):
    with closing(sqlite3.connect(path())) as con:
        rev, blob = con.execute("SELECT rev,data FROM goods WHERE sku=?", (sku,)).fetchone()
    return rev, json.loads(blob)


def recent(sku):
    with closing(sqlite3.connect(path())) as con:
        return con.execute("""SELECT stamp,rev,action,ref,qty,stock,inbound,committed,gross,profit
            FROM journal WHERE sku=? ORDER BY rev DESC LIMIT 30""", (sku,)).fetchall()


def totals(d):
    for i, field in enumerate(("gross","refunds","commissions","fees","payout","purchases"), 2):
        d[field] = sum(r[i] for r in d["orders"])
    d["attributed"] = sum(r[3] for r in d["ads"])
    d["spend"] = sum(r[2] for r in d["ads"])
    d["profit"] = d["payout"] - d["purchases"] - d["spend"]
    d["need"] = ceil(len(d["orders"]) * (d["production"] + d["transit"] + 7) / 30)
    d["restock"] = max(0, d["need"] - records.available(d) - d["inbound"])


def transact(sku, revision, action, qty=1, ref="", reason="其他", *, fields=None):
    if action not in ACTIONS or type(qty) is not int or not 1 <= qty <= 10000:
        raise ValueError("请检查操作类型、数量或金额。")
    require(action)
    with closing(sqlite3.connect(path(), timeout=15)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        rev, day, blob = con.execute("SELECT rev,day,data FROM goods WHERE sku=?", (sku,)).fetchone()
        if rev != revision:
            raise ValueError("该商品已更新，本次没有重复入账。请刷新后核对。")
        d = json.loads(blob)
        flow.prepare(d)
        rev += 1
        if action in records.ACTIONS:
            ref, qty = records.apply(d,sku,rev,day,action,qty,ref,fields or {})
        elif action == "request":
            info = flow.quote(d, ref or flow.SUPPLIERS[0])
            ref = f"{sku}-PO{rev}"
            d.setdefault("suppliers",{})[ref] = dict(info,created=day)
            d["po"][ref] = [qty, "待审批"]
        elif action in ("approve","cancel","receive"):
            if ref not in d["po"]:
                raise ValueError("采购单不存在。")
            qty, status = d["po"][ref]
            if status != ("在途" if action == "receive" else "待审批"):
                raise ValueError("采购单状态已变化，不能重复操作。")
            if action == "approve":
                if not d.get("vendors",{}).get(flow.supplier(d,ref)["name"],{}).get("active",True):
                    raise ValueError("供应商已停用，请撤销后重新申请。")
                lead = flow.supplier(d,ref)["lead"]
                d.setdefault("eta",{})[ref] = (date.fromisoformat(day)+timedelta(days=lead)).isoformat()
                d["inbound"] += qty
                d["committed"] += qty*flow.supplier(d,ref)["price"]
                status = "在途"
            elif action == "receive":
                flow.receive(d,ref,qty,day)
                status = "已入库"
            else:
                status = "已撤销"
            d["po"][ref][1] = status
        elif action == "sell":
            if not d.get("listed",True):
                raise ValueError("商品已下架。")
            if qty > records.available(d):
                raise ValueError("现货不足，不能超卖。")
            d["stock"] -= qty
            price, fee = d["price"], d["fee"]
            commission = price * 15 // 100
            ref = f"{sku}-S{rev}"
            for i in range(qty):
                d["orders"].append([day, f"{ref}-{i+1:03}", price, 0, commission, fee,
                                    price-commission-fee, flow.take(d,f"{ref}-{i+1:03}")])
        elif action in ("return","scrap"):
            r = next((o for o in d["orders"] if o[1] == ref), None)
            if not r or r[3]:
                raise ValueError("订单不存在或已退款。")
            qty = 1
            r[3], r[4], r[6] = r[2], 0, -r[5]
            if action == "return":
                flow.restock(d,r)
            d["tickets"].append([day, f"T-{ref}", ref, reason, r[3]])
        elif action in ("claim","escalate","resolve","close"):
            flow.case_action(d,action,ref,reason,day)
            qty = 0
        elif action == "budget":
            flow.campaign(d,day,qty)
            ref,qty = f"USD {qty/100:.2f}/天",0
        elif action == "ad":
            if qty + d["ads"][-1][2] > d["cap"]:
                raise ValueError("超出模拟当日剩余预算。")
            d["ads"][-1][2] += qty
            ref, qty = f"USD {qty/100:.2f}", 0
        flow.capture(d)
        totals(d)
        con.execute("UPDATE goods SET rev=?,data=? WHERE sku=?", (rev,json.dumps(d),sku))
        con.execute("""INSERT INTO journal(sku,rev,action,ref,qty,stock,inbound,committed,gross,profit)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (sku, rev, ACTIONS[action], ref, qty, d["stock"], d["inbound"],
                     d["committed"], d["gross"], d["profit"]))
    return ref


def daily(d):
    days = {a[0]: [0,0,-a[2],0] for a in d["ads"]}
    for day, _, price, refund, _, _, payout, cost in d["orders"]:
        x = days[day]
        x[0] += 1
        x[1] += price
        x[2] += payout - cost
        x[3] += int(bool(refund))
    return days


def history(sku, end, current, generate):
    # Older days are immutable summaries. Recent orders reflect returns on the original sale date.
    with closing(sqlite3.connect(path())) as con, con:
        row = con.execute("SELECT days FROM history WHERE sku=?", (sku,)).fetchone()
        if current.get("custom"):
            result = {}
        elif row:
            result = json.loads(row[0])
        else:
            result = {}
            for offset in range(30, 730, 30):
                result.update(daily(generate(sku, end-timedelta(days=offset))))
            result = {k:v for k,v in result.items() if k >= (end-timedelta(days=729)).isoformat()}
            con.execute("INSERT OR IGNORE INTO history VALUES(?,?)", (sku,json.dumps(result)))
        lower = (end-timedelta(days=729)).isoformat()
        result.update({day:json.loads(summary) for day,summary in con.execute(
            "SELECT day,summary FROM archived_days WHERE sku=? AND day>=? AND day<=?",
            (sku, lower, end.isoformat()))})
        result = {k:v for k,v in result.items() if lower <= k <= end.isoformat()}
    result.update(daily(current))
    if current.get("custom"):
        result={day:v for day,v in result.items() if day>=current["created"]}
    return result
