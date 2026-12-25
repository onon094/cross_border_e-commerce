"""补货子域仓储端口定义（DDD 依赖倒置接口）。

领域层和应用层仅依赖此处的抽象协议，具体模拟数据读取和内存草稿存储由基础设施层实现。
"""

from __future__ import annotations

from typing import Protocol

from ecommerce_agent_platform.context.supply_chain.domain.replenishment.models import (
    ReplenishmentDraft,
    SkuReplenishmentSnapshot,
)


class ReplenishmentSnapshotRepository(Protocol):
    """补货数据快照读取端口。"""

    def list_snapshots(self) -> list[SkuReplenishmentSnapshot]:
        """列出全部可用于试算的商品数据快照。"""
        ...

    def get_by_id(self, snapshot_id: str) -> SkuReplenishmentSnapshot:
        """按快照标识获取单个商品数据快照。"""
        ...


class ReplenishmentDraftRepository(Protocol):
    """模拟补货草稿存储与幂等查重端口。"""

    def get_by_idempotency_key(self, idempotency_key: str) -> ReplenishmentDraft | None:
        """按请求幂等键查找已有模拟草稿。"""
        ...

    def save(self, draft: ReplenishmentDraft) -> None:
        """保存一条新的模拟草稿（不得覆盖已有同键草稿）。"""
        ...

    def list_all(self) -> list[ReplenishmentDraft]:
        """按创建时间顺序返回全部模拟草稿。"""
        ...

    def count(self) -> int:
        """返回当前已保存的模拟草稿数量。"""
        ...

    def next_draft_id(self) -> str:
        """生成当前会话内唯一的模拟草稿编号。"""
        ...
