"""Simulation rules shared by the ledger, date advance and store views."""
from datetime import date


SUPPLIERS = ("标准供货商", "加急供货商", "经济供货商")


def quote(d, name):
    lead = d["production"] + d["transit"]
    if name in d.get("vendors",{}):
        record=d["vendors"][name]
        if not record["active"]:
            raise ValueError("供应商已停用。")
        return record.copy()
    if name not in SUPPLIERS:
        raise ValueError("请选择有效供应商。")
    price_pct, delta = ((100, 0),(112,-6),(92,5))[SUPPLIERS.index(name)]
    return {"name": name, "price": (d["cost"] * price_pct + 50)//100, "lead": max(1, lead+delta)}


def supplier(d, ref):
    return d.get("suppliers", {}).get(ref) or quote(d,SUPPLIERS[0])


def stock_value(d):
    return sum(q*c for q,c,_ in d.get("lots", [[d["stock"],d["cost"],"期初"]]))


def prepare(d):
    if "lots" not in d:
        d["lots"] = [[d["stock"],d["cost"],"期初"]] if d["stock"] else []
    d.setdefault("sources", {})
    cases = d.setdefault("cases", {})
    for stamp, tid, order, reason, _ in d["tickets"]:
        if tid not in cases:
            cases[tid] = {"day":stamp, "reason":reason, "order":order,
                          "source":d["sources"].get(order,"期初"), "state":"待跟进","log":[]}


def receive(d, ref, qty, day):
    info = supplier(d,ref)
    d["stock"] += qty
    d["inbound"] -= qty
    d["lots"].append([qty, info["price"],ref])
    if ref != "期初在途":
        d["committed"] -= qty*info["price"]
        d.setdefault("suppliers",{})[ref] = dict(info,received=day)
    d["po"][ref][1] = "已入库"


def take(d, order):
    if not d["lots"]:
        raise ValueError("库存批次数量不足")
    lot = d["lots"][0]
    lot[0] -= 1
    d["sources"][order] = lot[2]
    if not lot[0]:
        d["lots"].pop(0)
    return lot[1]


def restock(d, row):
    d["lots"].append([1,row[7],d["sources"].get(row[1],"期初")])
    d["stock"] += 1
    row[7] = 0


def case_action(d, action, ref, note, day):
    c = d["cases"].get(ref)
    expected, target = {"claim":("待跟进","处理中"), "escalate":("处理中","已升级"),
                        "resolve":(("处理中","已升级"),"已解决"), "close":("已解决","已关闭")}[action]
    if not c or c["state"] not in ((expected,) if isinstance(expected,str) else expected):
        raise ValueError("工单状态已变化，请刷新。")
    if not note.strip() or len(note)>200:
        raise ValueError("请填写 1 至 200 字的处理说明。")
    c["state"] = target
    c["log"].append([day,target,note.strip()])


def campaign(d, day, budget):
    experiments = d.setdefault("experiments",[])
    if experiments and len(experiments[-1]["after"]) < 7:
        raise ValueError("上一次预算调整还在观察期。")
    if budget == d["cap"]:
        raise ValueError("请设置不同的预算。")
    experiments.append({"day":day,"new":budget,"old":d["cap"],"before":[], "after":[]})


def apply_budget(d, stamp):
    if not d.get("experiments"):
        return
    exp = d["experiments"][-1]
    if stamp > exp["day"] and not exp["before"]:
        exp["before"] = [a[:] for a in d["ads"][-7:]]
        d["cap"] = exp["new"]


def capture(d):
    prepare(d)
    if d.get("experiments"):
        exp = d["experiments"][-1]
        ad = d["ads"][-1]
        delta = (date.fromisoformat(ad[0])-date.fromisoformat(exp["day"])).days
        if 1 <= delta <= 7:
            exp["after"][delta-1:delta] = [ad[:]]
    if sum(x[0] for x in d["lots"]) != d["stock"]:
        raise ValueError("库存与批次不一致，操作已取消。")
