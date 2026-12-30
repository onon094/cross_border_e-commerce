"""Local simulation profiles. Roles are for teaching, not authenticated accounts."""
from contextlib import contextmanager, closing
from contextvars import ContextVar
from datetime import datetime
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

SITES = {"US":"美国站", "CA":"加拿大站", "UK":"英国站"}
ROLES = {
    "计划员": {"request"},
    "管理员": {"create","edit","vendor","reserve","dispatch","void","request","approve","cancel","receive","sell","return","scrap","ad","budget","claim","escalate","resolve","close","advance","backup","restore"},
    "采购员": {"vendor","dispatch","request","receive","cancel"},
    "审批主管": {"approve","cancel"},
    "财务": {"reserve","void","sell","backup"},
    "广告运营": {"ad","budget"},
    "客服": {"return","scrap","claim","escalate","resolve","close"},
    "查看者": set(),
}
_current = ContextVar("sim_profile",default=("US","管理员"))


@contextmanager
def profile(site, role):
    if site not in SITES or role not in ROLES:
        raise ValueError("未知店铺或角色")
    token = _current.set((site,role))
    try:
        yield
    finally:
        _current.reset(token)


def site():
    return _current.get()[0]


def can(action):
    return action in ROLES[_current.get()[1]]


def require(action):
    if not can(action):
        raise PermissionError("当前演示角色无此操作权限")


def path():
    name = "simulation_v1" if site()=="US" else "simulation_v1_"+site()
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "EcommerceWorkbench" / (name+".sqlite3")


def backups():
    folder = path().parent/"backups"/site()
    return sorted((p for p in folder.glob("*.sqlite3") if p.is_file() and not p.is_symlink()), reverse=True)


def backup(tag="手动"):
    require("backup")
    if not path().is_file():
        raise ValueError("店铺尚未初始化")
    folder = path().parent/"backups"/site()
    folder.mkdir(parents=True,exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    kind = tag if tag in ("恢复前","推进前") else "手动"
    target = folder/f"{stamp}_{site()}_{kind}_{uuid4().hex[:8]}.sqlite3"
    tmp = target.with_suffix(".partial")
    with closing(sqlite3.connect(path(), timeout=60)) as src, closing(sqlite3.connect(tmp)) as dst:
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchone()!=("ok",):
            raise ValueError("备份完整性校验失败")
        dst.execute("CREATE TABLE backup_info(site TEXT, version INTEGER)")
        dst.execute("INSERT INTO backup_info VALUES(?,1)",(site(),))
        dst.commit()
    tmp.rename(target)
    return target


TABLES = ("goods","journal","history","archived_days","sim_days")


def restore(target):
    require("restore")
    if target not in backups():
        raise ValueError("只能恢复当前店铺已有的本地备份")
    with closing(sqlite3.connect(path(), timeout=60)) as con, con:
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("ATTACH DATABASE ? AS saved",(str(target),))
        con.execute("BEGIN IMMEDIATE")
        if con.execute("PRAGMA saved.integrity_check").fetchone()!=("ok",):
            raise ValueError("备份损坏")
        if con.execute("SELECT site,version FROM saved.backup_info").fetchall()!=[(site(),1)]:
            raise ValueError("店铺或版本不匹配")
        current = dict(con.execute("SELECT sku,rev FROM main.goods"))
        saved = dict(con.execute("SELECT sku,rev FROM saved.goods"))
        if not saved or {k for k in current if not k.startswith("USR-")} != {k for k in saved if not k.startswith("USR-")}:
            raise ValueError("商品清单不匹配")
        for table in TABLES:
            if con.execute(f"PRAGMA main.table_info({table})").fetchall()!=con.execute(f"PRAGMA saved.table_info({table})").fetchall():
                raise ValueError("数据结构不匹配")
        guard = backup("恢复前")
        for table in TABLES:
            con.execute(f"DELETE FROM main.{table}")
            con.execute(f"INSERT INTO main.{table} SELECT * FROM saved.{table}")
        # Invalidate forms that were open before restoring.
        con.executemany("UPDATE main.goods SET rev=? WHERE sku=?",
                        [(max(current.get(k,0),saved[k])+1,k) for k in saved])
        con.execute("CREATE TABLE IF NOT EXISTS restore_log(stamp TEXT DEFAULT CURRENT_TIMESTAMP, source TEXT, guard TEXT)")
        con.execute("INSERT INTO restore_log(source,guard) VALUES(?,?)",(target.name,guard.name))
    return guard
