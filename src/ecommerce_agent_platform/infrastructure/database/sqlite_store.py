"""SQLite 统一本地存储（缓存 / 导入记录 / 追加式审计记录）。

隔离与保真原则：
- dataset_cache 以 (dataset, mode, filter_hash) 为唯一键，不同 mode 绝不混存或覆盖；
- 缓存必须保留原始 source_updated_at，绝不把 cached_at 冒充为实时数据更新时间；
- import_records 以 (dataset, file_sha256) 去重，防止同一文件重复导入入账；
- audit_records 仅支持追加写入与读取，不提供覆盖或删除接口；
- 仅使用 Python 标准库 sqlite3，零第三方依赖；运行期数据库文件不提交 Git。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ecommerce_agent_platform.infrastructure.database.contracts import (
    compute_filter_hash,
    normalize_dataset_name,
    normalize_filters,
    validate_envelope,
    validate_mode,
)

_PII_FIELDS = frozenset({
    "buyer_name",
    "buyer_email",
    "buyer_phone",
    "receiver_name",
    "receiver_phone",
    "receiver_mobile",
    "receiver_address",
    "shipping_address",
    "recipient",
    "recipient_name",
    "address",
    "street",
    "phone",
    "mobile",
    "email",
    "contact_phone",
    "contact_email",
    "postal_code",
    "zip_code",
})


def sanitize_records_for_storage(value: Any) -> Any:
    """落库前移除买家个人身份与地址字段，避免敏感数据进入 SQLite 或模型。"""
    if isinstance(value, dict):
        return {
            str(k): sanitize_records_for_storage(v)
            for k, v in value.items()
            if str(k).lower() not in _PII_FIELDS
        }
    if isinstance(value, list):
        return [sanitize_records_for_storage(item) for item in value]
    return value


def _business_key_for_row(dataset: str, row: dict[str, Any]) -> str | None:
    """按数据集构造稳定业务去重键（严禁跨 SKU 拼接或合并）。"""
    ds = normalize_dataset_name(dataset)
    if ds == "products":
        sku = row.get("sku_key") or row.get("sku")
        return f"prod:{sku}" if sku not in (None, "") else None
    if ds == "inventory":
        sku = row.get("sku_key") or row.get("sku")
        wh = row.get("warehouse_id") if row.get("warehouse_id") not in (None, "") else row.get("wid", row.get("warehouse_name", ""))
        store = row.get("store_id") if row.get("store_id") not in (None, "") else row.get("store_name", "")
        batch = row.get("batch_no") or row.get("batch_id") or row.get("lot_no") or ""
        return f"inv:{store}|{wh}|{sku}|{batch}" if sku not in (None, "") else None
    if ds == "shipments":
        sid = row.get("shipment_id")
        sku = row.get("sku_key") or row.get("sku") or ""
        wh = row.get("warehouse_id") or row.get("warehouse_name") or ""
        st = row.get("store_id") or row.get("store_name") or ""
        return f"ship:{st}|{wh}|{sid}|{sku}" if sid not in (None, "") else None
    if ds == "supplier_quotes":
        sku = row.get("sku_key") or row.get("sku") or ""
        sup = row.get("supplier_code") or row.get("supplier_id") or ""
        ver = row.get("version")
        return f"sq:{sku}|{sup}|{ver}" if sup not in (None, "") else None
    if ds == "sales_orders":
        oid = row.get("order_sn") or row.get("order_id") or row.get("platform_order_sn")
        lid = row.get("line_id") or ""
        sku = row.get("sku_key") or row.get("sku") or ""
        return f"so:{oid}|{lid}|{sku}" if oid not in (None, "") else None
    if ds == "sales_returns":
        eid = row.get("event_id") or row.get("rma_id") or row.get("return_id") or row.get("id")
        return f"sr:{eid}" if eid not in (None, "") else None
    if ds == "exchange_rates":
        return f"fx:{row.get('from_currency')}|{row.get('to_currency')}|{row.get('effective_date') or row.get('fx_date') or ''}"
    return None


def dedupe_records_by_business_key(dataset: str, data: Any) -> tuple[Any, int]:
    """对列表记录按业务键去重（保留首次/最新顺序，不同 SKU 绝不合并）。"""
    if not isinstance(data, list):
        return data, 0
    seen: dict[str, int] = {}
    out: list[Any] = []
    removed = 0
    for row in data:
        if not isinstance(row, dict):
            out.append(row)
            continue
        bkey = _business_key_for_row(dataset, row)
        if bkey is None:
            out.append(row)
            continue
        if bkey in seen:
            out[seen[bkey]] = row
            removed += 1
        else:
            seen[bkey] = len(out)
            out.append(row)
    return out, removed


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SqliteDataStore:
    """线程安全的本地 SQLite 缓存、导入台账与审计存储。"""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS dataset_cache (
                dataset TEXT NOT NULL,
                mode TEXT NOT NULL,
                filter_hash TEXT NOT NULL,
                filters_json TEXT NOT NULL,
                status TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                source TEXT NOT NULL,
                source_updated_at TEXT,
                cached_at TEXT NOT NULL,
                completeness TEXT NOT NULL,
                is_mock INTEGER NOT NULL,
                missing_fields_json TEXT NOT NULL,
                reason_code TEXT,
                message TEXT,
                PRIMARY KEY (dataset, mode, filter_hash)
            );

            CREATE TABLE IF NOT EXISTS import_records (
                import_id INTEGER PRIMARY KEY AUTOINCREMENT,
                dataset TEXT NOT NULL,
                mode TEXT NOT NULL,
                file_name TEXT NOT NULL,
                file_sha256 TEXT NOT NULL,
                row_count INTEGER NOT NULL,
                source_updated_at TEXT,
                imported_at TEXT NOT NULL,
                status TEXT NOT NULL,
                note TEXT,
                UNIQUE (dataset, file_sha256)
            );

            CREATE TABLE IF NOT EXISTS audit_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                occurred_at TEXT NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                dataset TEXT,
                mode TEXT,
                source TEXT,
                status TEXT NOT NULL,
                completeness TEXT,
                is_mock INTEGER,
                reason_code TEXT,
                detail_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sync_snapshots (
                tenant_id TEXT NOT NULL,
                account_id TEXT NOT NULL,
                dataset TEXT NOT NULL,
                mode TEXT NOT NULL,
                filter_hash TEXT NOT NULL,
                filters_json TEXT NOT NULL,
                status TEXT NOT NULL,
                sync_state TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                returned_count INTEGER NOT NULL,
                dedup_removed INTEGER NOT NULL,
                total_declared INTEGER,
                source TEXT NOT NULL,
                source_updated_at TEXT,
                cached_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                completeness TEXT NOT NULL,
                is_mock INTEGER NOT NULL,
                missing_fields_json TEXT NOT NULL,
                reason_code TEXT,
                message TEXT,
                last_error_code TEXT,
                last_error_message TEXT,
                last_attempt_at TEXT,
                PRIMARY KEY (tenant_id, account_id, dataset, mode, filter_hash)
            );
            """
        )
        self._conn.commit()

    def upsert_snapshot(
        self,
        *,
        tenant_id: str,
        account_id: str,
        dataset: str,
        filters: Mapping[str, Any] | None,
        envelope: Mapping[str, Any],
        ttl_seconds: int = 300,
    ) -> dict[str, Any]:
        """事务性更新同步快照：脱敏 + 业务键去重；partial 绝不覆盖既有完整快照。"""
        norm_ds = normalize_dataset_name(dataset)
        norm_filters = normalize_filters(filters)
        valid_env = validate_envelope(envelope)
        meta = valid_env["meta"]
        mode = meta["mode"]
        f_hash = compute_filter_hash(norm_filters)
        tenant = (tenant_id or "default").strip() or "default"
        account = (account_id or "default").strip() or "default"
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        exp_iso = (now_dt + timedelta(seconds=max(1, int(ttl_seconds)))).isoformat()

        sanitized_data = sanitize_records_for_storage(valid_env["data"])
        deduped_data, dedup_removed = dedupe_records_by_business_key(norm_ds, sanitized_data)
        returned_count = len(deduped_data) if isinstance(deduped_data, list) else (1 if deduped_data else 0)
        total_declared = meta.get("total") if isinstance(meta.get("total"), int) else None
        is_complete_ok = valid_env["status"] == "ok" and meta["completeness"] == "complete"
        new_sync_state = "ok" if is_complete_ok else ("partial" if meta["completeness"] == "partial" else "error")

        with self._lock:
            existing = self._conn.execute(
                """
                SELECT status, completeness, sync_state FROM sync_snapshots
                WHERE tenant_id = ? AND account_id = ? AND dataset = ? AND mode = ? AND filter_hash = ?
                """,
                (tenant, account, norm_ds, mode, f_hash),
            ).fetchone()
            preserve_existing = (
                existing is not None
                and existing["completeness"] == "complete"
                and existing["status"] == "ok"
                and not is_complete_ok
            )
            if preserve_existing:
                self._conn.execute(
                    """
                    UPDATE sync_snapshots
                    SET sync_state = 'stale',
                        last_error_code = ?,
                        last_error_message = ?,
                        last_attempt_at = ?
                    WHERE tenant_id = ? AND account_id = ? AND dataset = ? AND mode = ? AND filter_hash = ?
                    """,
                    (
                        valid_env["reason_code"] or "partial_pagination",
                        valid_env["message"] or "本次刷新未完整完成，保留原完整快照并标记过期",
                        now_iso,
                        tenant,
                        account,
                        norm_ds,
                        mode,
                        f_hash,
                    ),
                )
                self._conn.commit()
                return {"preserved_previous_complete": True, "sync_state": "stale", "dedup_removed": dedup_removed}

            self._conn.execute(
                """
                INSERT INTO sync_snapshots (
                    tenant_id, account_id, dataset, mode, filter_hash, filters_json,
                    status, sync_state, payload_json, returned_count, dedup_removed, total_declared,
                    source, source_updated_at, cached_at, expires_at, completeness, is_mock,
                    missing_fields_json, reason_code, message, last_error_code, last_error_message, last_attempt_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, account_id, dataset, mode, filter_hash) DO UPDATE SET
                    status=excluded.status,
                    sync_state=excluded.sync_state,
                    payload_json=excluded.payload_json,
                    returned_count=excluded.returned_count,
                    dedup_removed=excluded.dedup_removed,
                    total_declared=excluded.total_declared,
                    source=excluded.source,
                    source_updated_at=excluded.source_updated_at,
                    cached_at=excluded.cached_at,
                    expires_at=excluded.expires_at,
                    completeness=excluded.completeness,
                    is_mock=excluded.is_mock,
                    missing_fields_json=excluded.missing_fields_json,
                    reason_code=excluded.reason_code,
                    message=excluded.message,
                    last_error_code=NULL,
                    last_error_message=NULL,
                    last_attempt_at=excluded.last_attempt_at
                """,
                (
                    tenant,
                    account,
                    norm_ds,
                    mode,
                    f_hash,
                    json.dumps(norm_filters, ensure_ascii=False, sort_keys=True),
                    valid_env["status"],
                    new_sync_state,
                    json.dumps(deduped_data, ensure_ascii=False),
                    returned_count,
                    dedup_removed,
                    total_declared,
                    meta["source"],
                    meta["updated_at"],
                    now_iso,
                    exp_iso,
                    meta["completeness"],
                    1 if meta["is_mock"] else 0,
                    json.dumps(meta["missing_fields"], ensure_ascii=False),
                    valid_env["reason_code"],
                    valid_env["message"],
                    None if is_complete_ok else valid_env["reason_code"],
                    None if is_complete_ok else valid_env["message"],
                    now_iso,
                ),
            )
            self._conn.commit()
            return {"preserved_previous_complete": False, "sync_state": new_sync_state, "dedup_removed": dedup_removed}

    def mark_snapshot_stale(
        self,
        *,
        tenant_id: str,
        account_id: str,
        dataset: str,
        mode: str,
        filters: Mapping[str, Any] | None,
        error_code: str,
        error_message: str,
    ) -> bool:
        """同步失败时绝不覆盖原完整快照，仅将其标记为 stale 并记录脱敏错误原因。"""
        norm_ds = normalize_dataset_name(dataset)
        valid_mode = validate_mode(mode)
        f_hash = compute_filter_hash(normalize_filters(filters))
        tenant = (tenant_id or "default").strip() or "default"
        account = (account_id or "default").strip() or "default"
        now_iso = _utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE sync_snapshots
                SET sync_state = 'stale', last_error_code = ?, last_error_message = ?, last_attempt_at = ?
                WHERE tenant_id = ? AND account_id = ? AND dataset = ? AND mode = ? AND filter_hash = ?
                """,
                (error_code, error_message, now_iso, tenant, account, norm_ds, valid_mode, f_hash),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def get_snapshot(
        self,
        *,
        tenant_id: str,
        account_id: str,
        dataset: str,
        mode: str,
        filters: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """按 (tenant_id, account_id, dataset, mode, filter_hash) 读取隔离快照并评估新鲜度。"""
        norm_ds = normalize_dataset_name(dataset)
        valid_mode = validate_mode(mode)
        f_hash = compute_filter_hash(normalize_filters(filters))
        tenant = (tenant_id or "").strip()
        account = (account_id or "").strip()
        if not tenant or not account:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM sync_snapshots
                WHERE tenant_id = ? AND account_id = ? AND dataset = ? AND mode = ? AND filter_hash = ?
                """,
                (tenant, account, norm_ds, valid_mode, f_hash),
            ).fetchone()
        if row is None:
            return None
        now_dt = datetime.now(timezone.utc)
        try:
            exp_dt = datetime.fromisoformat(row["expires_at"])
            is_fresh = now_dt < exp_dt and row["sync_state"] == "ok" and row["completeness"] == "complete"
        except Exception:
            is_fresh = False
        freshness = "fresh" if is_fresh else "stale"
        return {
            "status": row["status"],
            "data": json.loads(row["payload_json"]),
            "meta": {
                "mode": row["mode"],
                "source": row["source"],
                "updated_at": row["source_updated_at"],
                "cached_at": row["cached_at"],
                "expires_at": row["expires_at"],
                "from_cache": True,
                "freshness": freshness,
                "sync_state": "stale" if (not is_fresh and row["sync_state"] == "ok") else row["sync_state"],
                "completeness": row["completeness"],
                "is_mock": bool(row["is_mock"]),
                "missing_fields": json.loads(row["missing_fields_json"]),
                "returned_count": row["returned_count"],
                "dedup_removed": row["dedup_removed"],
                "total": row["total_declared"],
                "tenant_id": row["tenant_id"],
                "account_id": row["account_id"],
                "last_error_code": row["last_error_code"],
            },
            "reason_code": row["reason_code"],
            "message": row["message"],
        }

    def list_snapshots_summary(
        self,
        *,
        tenant_id: str | None = None,
        account_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if tenant_id is not None:
            clauses.append("tenant_id = ?")
            args.append(tenant_id)
        if account_id is not None:
            clauses.append("account_id = ?")
            args.append(account_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT tenant_id, account_id, dataset, mode, status, sync_state,
                       returned_count, dedup_removed, total_declared, completeness,
                       source_updated_at, cached_at, expires_at, last_error_code, last_attempt_at
                FROM sync_snapshots{where}
                ORDER BY cached_at DESC
                LIMIT 50
                """,
                tuple(args),
            ).fetchall()
        now_dt = datetime.now(timezone.utc)
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                is_fresh = now_dt < datetime.fromisoformat(row["expires_at"]) and row["sync_state"] == "ok" and row["completeness"] == "complete"
            except Exception:
                is_fresh = False
            out.append({
                "tenant_id": row["tenant_id"],
                "account_id": row["account_id"],
                "dataset": row["dataset"],
                "mode": row["mode"],
                "status": row["status"],
                "sync_state": "stale" if (not is_fresh and row["sync_state"] == "ok") else row["sync_state"],
                "freshness": "fresh" if is_fresh else "stale",
                "returned_count": row["returned_count"],
                "dedup_removed": row["dedup_removed"],
                "total": row["total_declared"],
                "completeness": row["completeness"],
                "source_updated_at": row["source_updated_at"],
                "cached_at": row["cached_at"],
                "expires_at": row["expires_at"],
                "last_error_code": row["last_error_code"],
                "last_attempt_at": row["last_attempt_at"],
            })
        return out

    def put_cached(
        self,
        dataset: str,
        filters: Mapping[str, Any] | None,
        envelope: Mapping[str, Any],
    ) -> None:
        """按 (dataset, mode, filter_hash) 写入缓存，严格保留原始 updated_at。"""
        norm_ds = normalize_dataset_name(dataset)
        norm_filters = normalize_filters(filters)
        valid_env = validate_envelope(envelope)
        meta = valid_env["meta"]
        mode = meta["mode"]
        f_hash = compute_filter_hash(norm_filters)

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO dataset_cache (
                    dataset, mode, filter_hash, filters_json, status, payload_json,
                    source, source_updated_at, cached_at, completeness, is_mock,
                    missing_fields_json, reason_code, message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(dataset, mode, filter_hash) DO UPDATE SET
                    status=excluded.status,
                    payload_json=excluded.payload_json,
                    source=excluded.source,
                    source_updated_at=excluded.source_updated_at,
                    cached_at=excluded.cached_at,
                    completeness=excluded.completeness,
                    is_mock=excluded.is_mock,
                    missing_fields_json=excluded.missing_fields_json,
                    reason_code=excluded.reason_code,
                    message=excluded.message
                """,
                (
                    norm_ds,
                    mode,
                    f_hash,
                    json.dumps(norm_filters, ensure_ascii=False, sort_keys=True),
                    valid_env["status"],
                    json.dumps(valid_env["data"], ensure_ascii=False),
                    meta["source"],
                    meta["updated_at"],
                    _utc_now_iso(),
                    meta["completeness"],
                    1 if meta["is_mock"] else 0,
                    json.dumps(meta["missing_fields"], ensure_ascii=False),
                    valid_env["reason_code"],
                    valid_env["message"],
                ),
            )
            self._conn.commit()

    def get_cached(
        self,
        dataset: str,
        mode: str,
        filters: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """仅按指定 mode 读取缓存，绝不跨 mode 混用；保留原始 source_updated_at。"""
        norm_ds = normalize_dataset_name(dataset)
        valid_mode = validate_mode(mode)
        norm_filters = normalize_filters(filters)
        f_hash = compute_filter_hash(norm_filters)

        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM dataset_cache
                WHERE dataset = ? AND mode = ? AND filter_hash = ?
                """,
                (norm_ds, valid_mode, f_hash),
            ).fetchone()

        if row is None:
            return None

        return {
            "status": row["status"],
            "data": json.loads(row["payload_json"]),
            "meta": {
                "mode": row["mode"],
                "source": row["source"],
                "updated_at": row["source_updated_at"],  # 严禁替换成 cached_at
                "cached_at": row["cached_at"],
                "from_cache": True,
                "completeness": row["completeness"],
                "is_mock": bool(row["is_mock"]),
                "missing_fields": json.loads(row["missing_fields_json"]),
            },
            "reason_code": row["reason_code"],
            "message": row["message"],
        }

    def record_import(
        self,
        *,
        dataset: str,
        file_name: str,
        file_sha256: str,
        row_count: int,
        source_updated_at: str | None = None,
        status: str = "ok",
        note: str | None = None,
    ) -> tuple[bool, int]:
        """登记一次导入记录；若 (dataset, file_sha256) 已存在则返回 (False, 原 import_id)。"""
        norm_ds = normalize_dataset_name(dataset)
        if type(row_count) is not int or row_count < 0:
            raise ValueError("row_count 必须为非负整数")
        if not file_sha256 or not file_sha256.strip():
            raise ValueError("file_sha256 不能为空")

        with self._lock:
            existing = self._conn.execute(
                "SELECT import_id FROM import_records WHERE dataset = ? AND file_sha256 = ?",
                (norm_ds, file_sha256.strip().lower()),
            ).fetchone()
            if existing is not None:
                return False, int(existing["import_id"])
            cursor = self._conn.execute(
                """
                INSERT INTO import_records (
                    dataset, mode, file_name, file_sha256, row_count,
                    source_updated_at, imported_at, status, note
                ) VALUES (?, 'import', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    norm_ds,
                    file_name,
                    file_sha256.strip().lower(),
                    row_count,
                    source_updated_at,
                    _utc_now_iso(),
                    status,
                    note,
                ),
            )
            self._conn.commit()
            return True, int(cursor.lastrowid)

    def list_imports(self, dataset: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if dataset is not None:
                rows = self._conn.execute(
                    "SELECT * FROM import_records WHERE dataset = ? ORDER BY import_id ASC",
                    (normalize_dataset_name(dataset),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM import_records ORDER BY import_id ASC"
                ).fetchall()
        return [dict(row) for row in rows]

    def append_audit(
        self,
        *,
        actor: str,
        action: str,
        status: str,
        dataset: str | None = None,
        mode: str | None = None,
        source: str | None = None,
        completeness: str | None = None,
        is_mock: bool | None = None,
        reason_code: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> int:
        """追加一条不可变审计记录（无更新或删除入口）。"""
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO audit_records (
                    occurred_at, actor, action, dataset, mode, source,
                    status, completeness, is_mock, reason_code, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _utc_now_iso(),
                    actor,
                    action,
                    normalize_dataset_name(dataset) if dataset else None,
                    mode,
                    source,
                    status,
                    completeness,
                    None if is_mock is None else (1 if is_mock else 0),
                    reason_code,
                    json.dumps(dict(detail or {}), ensure_ascii=False),
                ),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def list_audit(
        self,
        *,
        dataset: str | None = None,
        mode: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if dataset is not None:
            clauses.append("dataset = ?")
            args.append(normalize_dataset_name(dataset))
        if mode is not None:
            clauses.append("mode = ?")
            args.append(validate_mode(mode))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM audit_records{where} ORDER BY id ASC",
                tuple(args),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["detail"] = json.loads(item.pop("detail_json"))
            item["is_mock"] = None if item["is_mock"] is None else bool(item["is_mock"])
            out.append(item)
        return out

    def list_cached_sku_keys(
        self,
        *,
        tenant_id: str,
        account_id: str,
        mode: str = "erp",
    ) -> tuple[str, ...]:
        """仅按已确认 (tenant_id, account_id, mode) 读取缓存快照中的精确 SKU 列表。"""
        tenant = (tenant_id or "").strip()
        account = (account_id or "").strip()
        if not tenant or not account or account == "default":
            return ()
        valid_mode = validate_mode(mode)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT payload_json FROM sync_snapshots
                WHERE tenant_id = ? AND account_id = ? AND mode = ? AND dataset IN ('inventory', 'products')
                """,
                (tenant, account, valid_mode),
            ).fetchall()
        found: set[str] = set()
        for row in rows:
            try:
                items = json.loads(row["payload_json"])
            except Exception:
                continue
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                raw = item.get("sku_key") or item.get("sku")
                if isinstance(raw, str) and raw.strip():
                    found.add(raw.strip())
        return tuple(sorted(found))
