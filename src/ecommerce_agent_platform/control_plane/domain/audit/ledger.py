"""FR-033 追加式操作审计账本领域模型。

契约说明：
- 每条记录不可变，仅支持追加，不支持覆盖或删除；
- 金额字段以十进制字符串保存（如 "4800.00"），禁止 float；
- 时间使用带时区的 ISO 8601 字符串；
- 交换状态统一使用 ok / pending_verification / stop / error；
- 每条记录显式携带 is_mock=True 与策略版本号，确保模拟操作可全链路追溯。
"""

from __future__ import annotations

from dataclasses import dataclass

from ecommerce_agent_platform.control_plane.domain.policy.decision_engine import (
    POLICY_VERSION,
)


@dataclass(frozen=True)
class AuditEntry:
    """单条不可变追加式审计账本记录。"""

    entry_id: str
    run_id: str
    occurred_at: str
    actor_role: str
    action_type: str
    object_ref: str
    result: str
    reason: str
    idempotency_key: str | None = None
    risk_level: str | None = None
    policy_version: str = POLICY_VERSION
    before_state: str | None = None
    after_state: str | None = None
    budget_cny: str | None = None
    cargo_value_cny: str | None = None
    approval_id: str | None = None
    po_id: str | None = None
    is_mock: bool = True
