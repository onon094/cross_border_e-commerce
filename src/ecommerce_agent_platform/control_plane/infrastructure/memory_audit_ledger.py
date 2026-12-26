"""内存追加式操作审计账本实现（FR-033）。

保证线程安全、单调编号、只追加不修改不删除；对外仅返回不可变 tuple 快照。
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone

from ecommerce_agent_platform.control_plane.domain.audit.ledger import AuditEntry
from ecommerce_agent_platform.control_plane.domain.policy.decision_engine import (
    POLICY_VERSION,
)


class InMemoryAuditLedger:
    """进程/会话内存追加式审计账本。"""

    def __init__(self) -> None:
        self._entries: list[AuditEntry] = []
        self._sequence: int = 0
        self._lock = threading.RLock()

    def append(
        self,
        *,
        run_id: str,
        actor_role: str,
        action_type: str,
        object_ref: str,
        result: str,
        reason: str,
        idempotency_key: str | None = None,
        risk_level: str | None = None,
        policy_version: str = POLICY_VERSION,
        before_state: str | None = None,
        after_state: str | None = None,
        budget_cny: str | None = None,
        cargo_value_cny: str | None = None,
        approval_id: str | None = None,
        po_id: str | None = None,
        is_mock: bool = True,
    ) -> AuditEntry:
        """原子追加一条审计记录并返回不可变实体。"""
        if not run_id or not run_id.strip():
            raise ValueError("审计记录 run_id 不能为空")
        if result not in ("ok", "pending_verification", "stop", "error"):
            raise ValueError(f"审计记录 result 非法：{result!r}")

        with self._lock:
            self._sequence += 1
            entry = AuditEntry(
                entry_id=f"AUD-{self._sequence:04d}",
                run_id=run_id.strip(),
                occurred_at=datetime.now(timezone.utc).isoformat(),
                actor_role=actor_role,
                action_type=action_type,
                object_ref=object_ref,
                result=result,
                reason=reason,
                idempotency_key=idempotency_key,
                risk_level=risk_level,
                policy_version=policy_version,
                before_state=before_state,
                after_state=after_state,
                budget_cny=budget_cny,
                cargo_value_cny=cargo_value_cny,
                approval_id=approval_id,
                po_id=po_id,
                is_mock=is_mock,
            )
            self._entries.append(entry)
            return entry

    def list_by_run_id(self, run_id: str) -> tuple[AuditEntry, ...]:
        with self._lock:
            return tuple(item for item in self._entries if item.run_id == run_id)

    def list_run_ids(self) -> tuple[str, ...]:
        with self._lock:
            seen: list[str] = []
            for item in self._entries:
                if item.run_id not in seen:
                    seen.append(item.run_id)
            return tuple(seen)

    def list_all(self) -> tuple[AuditEntry, ...]:
        with self._lock:
            return tuple(self._entries)

    def count(self) -> int:
        with self._lock:
            return len(self._entries)
