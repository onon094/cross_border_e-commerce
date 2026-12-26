"""FR-024 供应商合规过滤（领域层纯函数）。

依据：
- 《00_跨境电商 Agent 平台需求规格说明书》§8.2.6.4：
  - 仅保留 compliance 严格等于字符串 "ok" 的候选供应商；
  - 其他状态、字段缺失、null、空串、空白、大小写不同或带首尾空格均直接剔除，不进入后续评分；
- 工程约定：
  - 保持合规供应商原有相对顺序、原始对象及重复记录，返回新列表，不修改输入；
  - 全部不合规或输入为空时返回空列表，禁止兜底选择供应商；
  - 不添加价格、交期、MOQ 等任何额外淘汰条件，不包含评分或推荐逻辑。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

COMPLIANT_STATUS = "ok"

_CandidateT = TypeVar("_CandidateT")


@dataclass(frozen=True)
class SupplierCandidate:
    """最小候选供应商结构（仅承载 FR-024 合规过滤所需的标识与状态）。"""

    supplier_id: str
    compliance: str | None = None


def _get_compliance_value(candidate: Any) -> Any:
    """从字典映射或对象属性读取 compliance 字段；缺失时返回 None。"""
    if isinstance(candidate, Mapping):
        return candidate.get("compliance")
    return getattr(candidate, "compliance", None)


def filter_compliant_suppliers(candidates: Sequence[_CandidateT]) -> list[_CandidateT]:
    """剔除不合规候选供应商，仅返回 compliance 严格等于字符串 'ok' 的新列表。"""
    compliant: list[_CandidateT] = []
    for candidate in candidates:
        status = _get_compliance_value(candidate)
        if type(status) is str and status == COMPLIANT_STATUS:
            compliant.append(candidate)
    return compliant
