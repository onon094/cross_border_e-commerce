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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ecommerce_agent_platform.infrastructure.database.contracts import (
    compute_filter_hash,
    normalize_dataset_name,
    normalize_filters,
    validate_envelope,
    validate_mode,
)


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
            """
        )
        self._conn.commit()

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
