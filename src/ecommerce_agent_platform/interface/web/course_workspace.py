"""Loopback-only practice workspace. All writes here are local simulations."""
import errno
import json
import os
import sqlite3
import sys
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import date
from uuid import uuid4

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

from ecommerce_agent_platform.context.advertising_operations.funnel import calculate_funnel, read_funnel_records
from ecommerce_agent_platform.control_plane.infrastructure.memory_audit_ledger import InMemoryAuditLedger

from . import module_data, services
from .serialize import to_jsonable

ROLES = ("viewer", "planner", "buyer", "reviewer", "purchase_manager", "finance", "director", "advertising_owner")
RIGHTS = {r: {r} for r in ROLES}
RIGHTS["reviewer"] = {"purchase_manager", "advertising_owner", "run", "resume"}
RIGHTS["purchase_manager"] = {"purchase_manager", "run", "resume"}
RIGHTS["planner"] = {"planner", "run", "resume"}
RIGHTS["buyer"] = {"buyer", "run"}


class PermissionDenied(services.ApiError):
    def __init__(self):
        super().__init__("当前服务角色无权执行此操作，单据未变更。", 403, "PermissionDenied")


class ArchiveLedger(InMemoryAuditLedger):
    def __init__(self, workspace):
        super().__init__()
        self.workspace = workspace
        self.batch = uuid4().hex

    def append(self, **kwargs):
        with self._lock:
            entry = super().append(**kwargs)
            if self.workspace._replaying:
                return entry
            # Free text (including approval comments), SKU and raw identifiers stay in memory.
            event = {k: getattr(entry, k) for k in (
                "entry_id", "occurred_at", "action_type", "result", "risk_level", "policy_version",
            )}
            event["actor_role"] = entry.actor_role if entry.actor_role in (*ROLES, "planner", "system", "buyer") else "other"
            try:
                with closing(self.workspace.connect()) as db, db:
                    db.execute("INSERT INTO archive(batch,event) VALUES(?,?)", (self.batch, json.dumps(event)))
            except Exception:
                self._entries.pop()
                self._sequence -= 1
                raise
            return entry


def funnel_sample():
    record = dict(ad_id="ACC-033", currency="USD", attribution_window_days=7,
                  impressions=10000, clicks=200, conversions=20, spend="100", revenue="800",
                  source="mock", is_mock=True, collected_at="2026-12-26T00:00:00Z")
    g = calculate_funnel(read_funnel_records([record])).groups[0]
    return {k: format(getattr(g, k) * 100, ".2f") + "%" if k in ("ctr", "cvr", "acos")
            else format(getattr(g, k), ".2f") for k in ("ctr", "cpc", "cvr", "acos", "roas")}


class Workspace:
    def __init__(self, path, role):
        if role not in ROLES:
            raise ValueError("未知本机课程角色")
        self.path, self.role = path, role
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS archive(id INTEGER PRIMARY KEY, batch TEXT, event TEXT);
                CREATE TABLE IF NOT EXISTS experiments(id INTEGER PRIMARY KEY, scope TEXT UNIQUE, status TEXT);
                CREATE TABLE IF NOT EXISTS snapshots(ticket TEXT, day TEXT, data TEXT, PRIMARY KEY(ticket,day));
                CREATE TABLE IF NOT EXISTS supply_journal(id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL, payload TEXT NOT NULL);
            """)
        self._replaying = False
        self._applied_journal_id = 0
        self._lock_path = f"{self.path}.supply.lock"
        self.supply = services.SupplyChainRuntime(ledger_factory=lambda: ArchiveLedger(self))
        self.sync_supply()

    @contextmanager
    def cross_process_lock(self, timeout: float = 30.0):
        """Serialize mutating supply-chain operations across OS processes sharing course-db."""
        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR)
        locked = False
        try:
            if sys.platform == "win32":
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError as exc:
                        if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or time.monotonic() >= deadline:
                            raise
                        time.sleep(0.01)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX)
                locked = True
            yield
        finally:
            if locked:
                try:
                    if sys.platform == "win32":
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(fd)

    def connect(self):
        return sqlite3.connect(self.path, timeout=15)

    def _apply_journal_action(self, action, body):
        if action == "replenishment":
            self.supply.replenishment(body)
        elif action == "build_and_submit":
            self.supply.build_and_submit(body)
        elif action == "decide":
            self.supply.decide(body)
        elif action == "execute_erp":
            orig_ts = body.get("_receipt_occurred_at")
            clean_body = {k: v for k, v in body.items() if not k.startswith("_receipt_")}
            res = self.supply.execute_erp(clean_body)
            if orig_ts and isinstance(res, dict) and isinstance(res.get("erp_receipt"), dict):
                receipt = res["erp_receipt"]
                idem_key = receipt.get("idempotency_key")
                writer = getattr(self.supply.workflow, "_erp_writer", None)
                by_key = getattr(writer, "_by_key", None)
                if isinstance(by_key, dict) and idem_key in by_key:
                    by_key[idem_key] = replace(by_key[idem_key], occurred_at=str(orig_ts))
                approval_id = clean_body.get("approval_id")
                order = next((o for o in self.supply.orders if o["approval_id"] == approval_id), None)
                if order is not None and isinstance(order.get("erp_receipt"), dict):
                    order["erp_receipt"]["occurred_at"] = str(orig_ts)
                    if order.get("lead_days") is not None:
                        from .supply_course import arrival as calc_arrival
                        order["arrival"] = calc_arrival(order["erp_receipt"], order["lead_days"])
        elif action == "arrival":
            self.supply.course("arrival", body)
        elif action == "reset":
            self.supply.reset()

    def sync_supply(self):
        with self.supply.lock:
            with closing(self.connect()) as db:
                rows = db.execute(
                    "SELECT id, action, payload FROM supply_journal WHERE id > ? ORDER BY id ASC",
                    (self._applied_journal_id,),
                ).fetchall()
            if not rows:
                return
            self._replaying = True
            try:
                for row_id, action, payload_raw in rows:
                    self._apply_journal_action(action, json.loads(payload_raw))
                    self._applied_journal_id = row_id
            finally:
                self._replaying = False

    def record_supply(self, action, body, *, result=None):
        stored = dict(body or {})
        if action == "decide":
            # Free-text approval comments stay in memory and are not persisted in SQLite.
            stored = {
                "approval_id": stored.get("approval_id"),
                "action": stored.get("action"),
                "actor_role": stored.get("actor_role"),
                "note": "已驳回" if stored.get("action") == "reject" and stored.get("note") else "",
            }
        elif action == "execute_erp":
            receipt = result.get("erp_receipt") if isinstance(result, dict) else None
            if isinstance(receipt, dict):
                if receipt.get("reused"):
                    return
                if receipt.get("occurred_at"):
                    stored["_receipt_occurred_at"] = str(receipt["occurred_at"])
        elif action == "reset":
            stored = {}
        with closing(self.connect()) as db, db:
            cur = db.execute(
                "INSERT INTO supply_journal(action, payload) VALUES(?, ?)",
                (action, json.dumps(stored, ensure_ascii=False)),
            )
            new_id = cur.lastrowid
        if new_id == self._applied_journal_id + 1:
            self._applied_journal_id = new_id
        else:
            # Concurrent cross-process write occurred: rebuild deterministically from journal.
            self._replaying = True
            try:
                self.supply.reset()
                self._applied_journal_id = 0
            finally:
                self._replaying = False
            self.sync_supply()

    def check(self, required, body):
        if (required not in RIGHTS[self.role] or body.get("authorized", True) is not True
                or body.get("actor_role") not in (None, required)):
            raise PermissionDenied()

    def authorize(self, path, body):
        if path == "/api/supply-chain/approvals/decide":
            if not isinstance(body.get("approval_id"), str):
                raise PermissionDenied()
            rec = self.supply.workflow._control_plane.get_approval_record(body.get("approval_id"))
            required = rec.next_required_role if rec else None
            self.check(required, body)
            body["actor_role"] = required
        elif path in ("/api/supply-chain/replenishment", "/api/supply-chain/purchase-orders", "/api/supply-chain/drafts"):
            self.check("run", body)
        elif path == "/api/supply-chain/erp/execute":
            self.check("resume", body)
        elif path in ("/api/supply-chain/arrival", "/api/supply-chain/reset"):
            self.check("purchase_manager", body)
        elif self.role == "viewer" and path not in (
            "/api/supply-chain/suppliers", "/api/supply-chain/cases"
        ):
            raise PermissionDenied()

    def history(self):
        with closing(self.connect()) as db:
            events = db.execute("SELECT id,batch,event FROM archive ORDER BY id DESC LIMIT 500").fetchall()
            total = db.execute("SELECT count(*) FROM archive").fetchone()[0]
            return dict(total=total, rows=[dict(json.loads(e), archive_id=i, batch=b[:10])
                                           for i, b, e in reversed(events)])

    def reviews(self):
        with closing(self.connect()) as db:
            result = []
            for key, scope, status in db.execute("SELECT id,scope,status FROM experiments ORDER BY id DESC"):
                store, currency, window, exp = json.loads(scope)
                result.append(dict(id=key, store=store, currency=currency, window=window,
                                   variable=exp["primary_variable"], status=status))
            return result

    def ads(self, data, params, action=None):
        if params.get("mode") != "mock" or not data.get("is_mock"):
            if action:
                raise services.ApiError("仅允许课程样例")
            return data
        data["course_sample"] = funnel_sample()
        g = data.get("selected_group") or {}
        exp = (data.get("experiment") or {}).get("experiment") or {}
        valid = (data.get("status") == "ok" and not data.get("recommendations_blocked")
                 and params.get("dataset", "normal") == "normal"
                 and params.get("store_id", "store-A") == "store-A"
                 and g.get("currency") == params.get("currency")
                 and str(g.get("attribution_window_days")) == str(params.get("window"))
                 and all(exp.get(k) for k in ("experiment_id", "primary_variable", "stop_line", "rollback", "budget_cap")))
        if not valid:
            if action:
                raise services.ApiError("实验依据缺失或分组不一致")
            return data
        scope = json.dumps(["store-A", g["currency"], g["attribution_window_days"], exp], sort_keys=True)
        with closing(self.connect()) as db, db:
            if action:
                self.check("advertising_owner", params)
                db.execute("BEGIN IMMEDIATE")
                if action == "submit":
                    db.execute("INSERT OR IGNORE INTO experiments(scope,status) VALUES(?, 'PENDING')", (scope,))
                elif action in ("approve", "reject"):
                    status = "APPROVED" if action == "approve" else "REJECTED"
                    if type(params.get("approval_id")) is not int:
                        raise services.ApiError("请输入有效的实验审批号")
                    count = db.execute("UPDATE experiments SET status=? WHERE scope=? AND id=? AND status='PENDING'",
                                       (status, scope, params.get("approval_id"))).rowcount
                    if not count:
                        raise services.ApiError("审批单已处理或与当前分组不符", 409)
                else:
                    raise services.ApiError("未知审批操作")
            row = db.execute("SELECT id,status FROM experiments WHERE scope=?", (scope,)).fetchone()
        data["course_review"] = dict(id=row[0] if row else None, status=row[1] if row else "DRAFT",
                                     executed=False, is_mock=True)
        return data

    def snapshot(self, body):
        ticket = body.get("ticket_id")
        if ticket not in [f"CS-{n:04d}" for n in range(7, 13)]:
            raise services.ApiError("请选择有效模拟工单")
        service = module_data.CustomerService(module_data.load_bundle())
        with closing(self.connect()) as db, db:
            if body.get("action") == "record":
                if self.role == "viewer":
                    raise PermissionDenied()
                for day in (None, date(2027, 1, 2)):
                    result = to_jsonable(service.record_conclusion(ticket, as_of=day))
                    saved = {k: result[k] for k in ("ticket_id", "concluded_at", "status", "citations", "conclusion_text")}
                    db.execute("INSERT OR IGNORE INTO snapshots VALUES(?,?,?)",
                               (ticket, saved["concluded_at"], json.dumps(saved)))
            elif body.get("action") != "read":
                raise services.ApiError("未知快照操作")
            rows = db.execute("SELECT data FROM snapshots WHERE ticket=? ORDER BY day", (ticket,)).fetchall()
        return dict(ticket_id=ticket, rows=[json.loads(r[0]) for r in rows], is_mock=True)
