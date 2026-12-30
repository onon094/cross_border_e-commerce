"""Site-local product records, draft fulfilment and reporting conversions."""
from contextlib import closing
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
import json
import sqlite3
import re
import store_management as mgr
import store_workflows as flow

ACTIONS = {"edit":"维护商品","vendor":"维护供应商","reserve":"创建销售单",
           "dispatch":"发货","void":"取消销售单"}
FX = {"USD":"1","CAD":"1.35","GBP":"0.78","CNY":"6.69"}


def convert(cents, rate):
    r = Decimal(str(rate))
    if not r.is_finite() or r <= 0:
        raise ValueError("请填写有效汇率")
    return (Decimal(int(cents))*r/100).quantize(Decimal(".01"),rounding=ROUND_HALF_UP)


def names():
    with closing(sqlite3.connect(mgr.path())) as con:
        return dict(con.execute("SELECT sku,json_extract(data,'$.name') FROM goods ORDER BY rowid"))


def text(s):
    s = str(s).strip()
    if not s or len(s)>60 or s.startswith(("=","+","-","@")) or not s.isprintable():
        raise ValueError("请填写有效名称，最多 60 字。")
    return s


def positive(n):
    if type(n) is not int or not 1 <= n <= 99999999:
        raise ValueError("金额或天数超出范围。")
    return n


def product_fields(fields):
    return dict(name=text(fields["name"]), price=positive(fields["price"]),
                cost=positive(fields["cost"]), fee=positive(fields["fee"]),
                listed=bool(fields["listed"]))


def create(sku, fields, opening, end):
    mgr.require("create")
    if not re.fullmatch(r"USR-[A-Z0-9-]{1,24}",sku):
        raise ValueError("编号请使用大写英文字母、数字或短横线。")
    if type(opening) is not int or not 0<=opening<=100000:
        raise ValueError("期初库存应在 0 至 100000 件之间。")
    d=product_fields(fields)
    d.update(category=text(fields["category"]),custom=True,created=str(end),stock=opening,
             inbound=0,committed=0,po={},production=8,transit=14,cap=1000,
             orders=[],tickets=[],ads=[[(end-timedelta(days=i)).isoformat(),1000,0,0] for i in range(29,-1,-1)])
    import store_ledger as db
    db.totals(d)
    with closing(sqlite3.connect(mgr.path(),timeout=15)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT day FROM goods LIMIT 1").fetchone()[0]!=str(end):
            raise ValueError("日期已更新，请刷新。")
        if con.execute("SELECT 1 FROM goods WHERE sku=?",(sku,)).fetchone():
            raise ValueError("当前店铺已有这个 SKU。")
        con.execute("INSERT INTO goods VALUES(?,?,1,?)",(sku,str(end),json.dumps(d)))
        con.execute("""INSERT INTO journal(sku,rev,action,ref,qty,stock,inbound,committed,gross,profit)
                       VALUES(?,1,'新增商品',?,?,?,0,0,0,0)""",(sku,d["name"],opening,opening))


def order_id(d, oid):
    parent, _, suffix = oid.rpartition("-")
    if suffix.isdigit() and d.get("fulfillment", {}).get(parent, {}).get("status") == "已发货":
        return parent
    return oid


def order_count(d):
    return len({order_id(d, row[1]) for row in d["orders"]})


def search_sales(sku, d, query="", status="全部"):
    archived = []
    if query:
        with closing(sqlite3.connect(mgr.path())) as con:
            for blob, in con.execute(
                "SELECT details FROM archived_days WHERE sku=? AND instr(details,?)>0",
                (sku, query),
            ):
                archived.extend(json.loads(blob)[0])
    return sales_rows(d, query, status, archived)


def sales_rows(d, query="", status="全部", archived=()):
    groups = {}
    for row in [*d["orders"], *archived]:
        groups.setdefault(order_id(d, row[1]), []).append(row)
    for ref, order in d.get("fulfillment", {}).items():
        if order["status"] != "已发货":
            groups.setdefault(ref, [])
    exact = order_id(d, query)
    if exact in groups and (query == exact or any(r[1] == query for r in groups[exact])):
        groups = {exact: groups[exact]}
    summary, details = [], []
    for ref, lines in groups.items():
        if query not in ref and not any(query in row[1] for row in lines):
            continue
        gross = sum(row[2] for row in lines)
        refund = sum(row[3] for row in lines)
        if lines:
            day, qty, amount = lines[0][0], len(lines), gross
            state = "已发货" if ref in d.get("fulfillment", {}) else "已结算"
            if refund:
                state = "全额退款" if refund == gross else "部分退款"
        else:
            order = d["fulfillment"][ref]
            day, qty, state = order["day"], order["qty"], order["status"]
            amount = qty * order["price"]
        if status in ("全部", state):
            summary.append([day, ref, state, qty, amount, gross, refund, gross-refund])
            details.extend([[row[0], ref, *row[1:]] for row in lines])
    return summary, details


def held(d):
    return sum(v["qty"] for v in d.get("fulfillment",{}).values() if v["status"]=="待发货")


def available(d):
    return d["stock"]-held(d)


def apply(d, sku, rev, day, action, qty, ref, fields):
    if action=="edit":
        d.update(product_fields(fields))
        return d["name"]+(" · 上架" if d["listed"] else " · 下架"),0
    if action=="vendor":
        name=text(fields["name"])
        if name in flow.SUPPLIERS:
            raise ValueError("请使用不同于内置供货商的名称。")
        lead=positive(fields["lead"])
        if lead>365:
            raise ValueError("交期不能超过 365 天。")
        v=d.setdefault("vendors",{})
        if name in v and not fields.get("update"):
            raise ValueError("供货商已存在，请选择原档案修改。")
        v[name]=dict(name=name,price=positive(fields["price"]),lead=lead,
                     active=bool(fields["active"]),day=day)
        d.setdefault("quotes",[]).append(v[name].copy())
        return name,0
    sales=d.setdefault("fulfillment",{})
    if action=="reserve":
        if not d.get("listed",True) or qty>available(d):
            raise ValueError("已下架或可售库存不足。")
        ref=f"{sku}-D{rev}"
        sales[ref]=dict(day=day,qty=qty,price=d["price"],fee=d["fee"],status="待发货")
        return ref,qty
    order=sales.get(ref)
    if not order or order["status"]!="待发货":
        raise ValueError("订单已处理或不存在。")
    qty=order["qty"]
    order["processed"]=day
    if action=="void":
        order["status"]="已取消"
        return ref,qty
    if action!="dispatch" or qty>d["stock"]:
        raise ValueError("无法发货。")
    order["status"]="已发货"
    price,fee=order["price"],order["fee"]
    commission=price*15//100
    for i in range(qty):
        oid=f"{ref}-{i+1:03}"
        d["orders"].append([day,oid,price,0,commission,fee,price-commission-fee,flow.take(d,oid)])
    d["stock"]-=qty
    return ref,qty
