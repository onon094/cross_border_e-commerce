from contextlib import closing
from datetime import timedelta
from random import Random
import json
import sqlite3

import store_ledger as db
import store_records as records
import store_workflows as flow
import store_management as mgr


def _expire(con, sku, d):
    day, _, spend, _ = d["ads"][0]
    old = [r for r in d["orders"] if r[0] == day]
    ids = {r[1] for r in old}
    tickets = [t for t in d["tickets"] if t[2] in ids]
    summary = [len(old), sum(r[2] for r in old),
               sum(r[6]-r[7] for r in old)-spend, len(tickets)]
    con.execute("INSERT INTO archived_days VALUES(?,?,?,?)",
                (sku, day, json.dumps(summary), json.dumps([old,tickets,d["ads"].pop(0)])))
    for oid in ids:
        d["sources"].pop(oid,None)
    d["orders"] = [r for r in d["orders"] if r[0] != day]
    d["tickets"] = [t for t in d["tickets"] if t[2] not in ids]


def step(con, sku, d, day, scene):
    flow.apply_budget(d,day.isoformat())
    _expire(con, sku, d)
    stamp = day.isoformat()
    rng = Random(f"sim-v1:{sku}:{stamp}" + ("" if mgr.site()=="US" else mgr.site()))
    received = 0
    arrivals = []
    for ref, (qty, status) in d["po"].items():
        if status == "在途" and d["eta"][ref] <= stamp:
            flow.receive(d,ref,qty,stamp)
            received += qty
            arrivals.append(ref)

    previous = (day-timedelta(days=1)).isoformat()
    returned = restocked = 0
    for r in d["orders"]:
        if r[0] != previous or r[3] or rng.randrange(4 if scene=="高退货" else 16):
            continue
        returned += 1
        r[3], r[4], r[6] = r[2], 0, -r[5]
        ok = rng.random() < .75
        if ok:
            restocked += 1
            flow.restock(d,r)
        reason = "不合适 · 已入库" if ok else "运输损坏 · 报损"
        d["tickets"].append([stamp, "T-"+r[1], r[1], reason, r[3]])

    cap = d["cap"]
    available = records.available(d) if d.get("listed",True) else 0
    spend = rng.randint(cap//3,cap) if available else 0
    organic = rng.randint(*{"热销缺货":(18,33),"低销量":(1,2)}.get(scene,(3,8)))
    clicks = spend // rng.randint(55,110)
    conversions = sum(rng.random() < .09 for _ in range(clicks))
    sold = min(available, organic + conversions)
    attributed = min(sold,conversions)
    price, fee = d["price"], d["fee"]
    commission = price*15//100
    for i in range(sold):
        d["orders"].append([stamp, f"{sku}-{stamp}-{i+1:03}", price,0,commission,
                            fee,price-commission-fee,flow.take(d,f"{sku}-{stamp}-{i+1:03}")])
    d["stock"] -= sold
    d["ads"].append([stamp, cap, spend, attributed*price])
    flow.capture(d)
    db.totals(d)
    con.execute("INSERT INTO sim_days VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (stamp,sku,received,sold,sold*price,spend,clicks,attributed,returned,
                 restocked,d["stock"],",".join(arrivals)))


def advance(start, count, scenes):
    mgr.require("advance")
    if type(count) is not int or not 1 <= count <= 365:
        raise ValueError("一次可推进 1 至 365 天。")
    with closing(sqlite3.connect(db.path(),timeout=45)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        rows = con.execute("SELECT sku,day,rev,data FROM goods").fetchall()
        if not rows or any(day != start.isoformat() for _,day,_,_ in rows):
            raise ValueError("业务日已改变，本次未重复推进。请刷新。")
        mgr.backup("推进前")
        end = start + timedelta(days=count)
        for sku, _, rev, blob in rows:
            d = json.loads(blob)
            flow.prepare(d)
            d.setdefault("eta", {})
            for ref, (_,status) in d["po"].items():
                if status=="在途" and ref not in d["eta"]:
                    lead = 5 if ref=="期初在途" else d["production"]+d["transit"]
                    d["eta"][ref] = (start+timedelta(days=lead)).isoformat()
            for i in range(1,count+1):
                step(con, sku,d,start+timedelta(days=i),"常规" if d.get("custom") else scenes[sku])
            con.execute("UPDATE goods SET day=?, rev=?, data=? WHERE sku=?",
                        (end.isoformat(), rev+1, json.dumps(d), sku))
            con.execute("""INSERT INTO journal(sku,rev,action,ref,qty,stock,inbound,committed,gross,profit)
                           VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (sku,rev+1,f"模拟经营 {count} 天",str(end),0,d["stock"],d["inbound"],
                         d["committed"],d["gross"],d["profit"]))
    return end
