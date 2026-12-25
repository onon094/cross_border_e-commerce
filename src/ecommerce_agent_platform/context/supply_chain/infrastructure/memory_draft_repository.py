"""内存模拟补货草稿仓储实现。

限制说明：
- 仅在当前 Python 进程（及对应 Streamlit 会话对象）内有效；
- 重启服务或开启新会话后数据不会跨进程持久化；
- 仅用于本地模拟试算与幂等演示，不写入数据库或外部 ERP。
"""

from __future__ import annotations

import threading

from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    ReplenishmentDraft,
)


class DuplicateIdempotencyKeyError(ValueError):
    """同幂等键已存在草稿时的受控并发冲突异常（继承 ValueError 以保持向后兼容）。"""

    def __init__(self, message: str, existing_draft: ReplenishmentDraft) -> None:
        super().__init__(message)
        self.existing_draft = existing_draft


class InMemoryReplenishmentDraftRepository:
    """基于内存字典的模拟草稿仓储（按会话实例化以实现不同会话隔离，内部加锁保证线程安全）。"""

    def __init__(self) -> None:
        self._by_key: dict[str, ReplenishmentDraft] = {}
        self._sequence: int = 0
        self._lock = threading.RLock()

    def get_by_idempotency_key(self, idempotency_key: str) -> ReplenishmentDraft | None:
        with self._lock:
            return self._by_key.get(idempotency_key)

    def save(self, draft: ReplenishmentDraft) -> None:
        with self._lock:
            existing = self._by_key.get(draft.idempotency_key)
            if existing is not None:
                raise DuplicateIdempotencyKeyError(
                    f"幂等键 {draft.idempotency_key} 已存在草稿，禁止直接覆盖",
                    existing_draft=existing,
                )
            self._by_key[draft.idempotency_key] = draft

    def list_all(self) -> list[ReplenishmentDraft]:
        with self._lock:
            return list(self._by_key.values())

    def count(self) -> int:
        with self._lock:
            return len(self._by_key)

    def next_draft_id(self) -> str:
        with self._lock:
            self._sequence += 1
            return f"SIM-DRAFT-{self._sequence:04d}"
