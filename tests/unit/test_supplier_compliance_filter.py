"""02-C｜FR-024 供应商合规过滤单元测试（依据需求书 §8.2.6.4）。"""

from __future__ import annotations

import copy

from ecommerce_agent_platform.context.supply_chain.domain.supplier_selection.compliance_filter import (
    SupplierCandidate,
    filter_compliant_suppliers,
)


def test_all_suppliers_compliant_returns_new_list_same_order() -> None:
    """全部合规时按原顺序返回新列表，不修改原输入。"""
    candidates = [
        SupplierCandidate(supplier_id="S-01", compliance="ok"),
        SupplierCandidate(supplier_id="S-02", compliance="ok"),
        SupplierCandidate(supplier_id="S-03", compliance="ok"),
    ]
    snapshot = list(candidates)

    result = filter_compliant_suppliers(candidates)

    assert result == candidates
    assert result is not candidates
    assert candidates == snapshot


def test_all_suppliers_non_compliant_returns_empty_without_fallback() -> None:
    """全部不合规时返回空列表，禁止兜底选中任何供应商。"""
    candidates = [
        SupplierCandidate(supplier_id="S-01", compliance="blocked"),
        SupplierCandidate(supplier_id="S-02", compliance="pending"),
        SupplierCandidate(supplier_id="S-03", compliance="expired"),
    ]

    result = filter_compliant_suppliers(candidates)

    assert result == []
    assert len(candidates) == 3


def test_mixed_compliant_and_non_compliant_preserves_order() -> None:
    """合规与不合规混合时仅保留 compliance == 'ok' 并保持原有相对顺序。"""
    s1 = SupplierCandidate(supplier_id="S-C", compliance="ok")
    s2 = SupplierCandidate(supplier_id="S-X", compliance="fail")
    s3 = SupplierCandidate(supplier_id="S-A", compliance="ok")
    s4 = SupplierCandidate(supplier_id="S-Y", compliance="warn")
    s5 = SupplierCandidate(supplier_id="S-B", compliance="ok")
    candidates = [s1, s2, s3, s4, s5]

    result = filter_compliant_suppliers(candidates)

    assert result == [s1, s3, s5]
    assert [item.supplier_id for item in result] == ["S-C", "S-A", "S-B"]
    assert candidates == [s1, s2, s3, s4, s5]


def test_empty_supplier_list_returns_empty_list() -> None:
    """空列表返回空新列表。"""
    candidates: list[SupplierCandidate] = []
    result = filter_compliant_suppliers(candidates)
    assert result == []
    assert result is not candidates


def test_missing_or_null_compliance_rejected_for_model_and_mapping() -> None:
    """compliance 字段缺失或为 null（含模型默认 None 与字典缺键/None）均不得放行。"""
    model_candidates = [
        SupplierCandidate(supplier_id="S-DEFAULT"),
        SupplierCandidate(supplier_id="S-NONE", compliance=None),
        SupplierCandidate(supplier_id="S-OK", compliance="ok"),
    ]
    assert [s.supplier_id for s in filter_compliant_suppliers(model_candidates)] == ["S-OK"]

    dict_candidates = [
        {"supplier_id": "D-MISSING"},
        {"supplier_id": "D-NULL", "compliance": None},
        {"supplier_id": "D-OK", "compliance": "ok"},
    ]
    snapshot = copy.deepcopy(dict_candidates)
    result_dicts = filter_compliant_suppliers(dict_candidates)
    assert result_dicts == [{"supplier_id": "D-OK", "compliance": "ok"}]
    assert dict_candidates == snapshot

    class _NoComplianceAttr:
        def __init__(self, supplier_id: str) -> None:
            self.supplier_id = supplier_id

    obj_candidates = [_NoComplianceAttr("O-MISSING"), SupplierCandidate("O-OK", compliance="ok")]
    assert [item.supplier_id for item in filter_compliant_suppliers(obj_candidates)] == ["O-OK"]


def test_strict_exact_ok_no_case_fold_no_strip() -> None:
    """严格匹配字符串 'ok'：空串、纯空格、OK、Ok、带首尾空格的 ok 及非字符串均剔除。"""
    candidates = [
        {"supplier_id": "EMPTY", "compliance": ""},
        {"supplier_id": "SPACES", "compliance": "   "},
        {"supplier_id": "UPPER", "compliance": "OK"},
        {"supplier_id": "TITLE", "compliance": "Ok"},
        {"supplier_id": "LEAD_SPACE", "compliance": " ok"},
        {"supplier_id": "TRAIL_SPACE", "compliance": "ok "},
        {"supplier_id": "BOTH_SPACE", "compliance": " ok "},
        {"supplier_id": "TAB", "compliance": "ok\t"},
        {"supplier_id": "BOOL_TRUE", "compliance": True},
        {"supplier_id": "INT_ONE", "compliance": 1},
        {"supplier_id": "EXACT_OK", "compliance": "ok"},
    ]
    original = copy.deepcopy(candidates)

    result = filter_compliant_suppliers(candidates)

    assert [item["supplier_id"] for item in result] == ["EXACT_OK"]
    assert candidates == original


def test_duplicate_compliant_records_not_deduplicated() -> None:
    """重复的合规记录不得擅自去重，保持原数量与顺序。"""
    dup_a = SupplierCandidate(supplier_id="S-DUP", compliance="ok")
    dup_b = SupplierCandidate(supplier_id="S-DUP", compliance="ok")
    other = SupplierCandidate(supplier_id="S-OTHER", compliance="ok")
    bad = SupplierCandidate(supplier_id="S-BAD", compliance="blocked")
    candidates = [dup_a, bad, other, dup_b]

    result = filter_compliant_suppliers(candidates)

    assert len(result) == 3
    assert result == [dup_a, other, dup_b]
    assert result[0] is dup_a and result[2] is dup_b


def test_original_input_not_mutated_and_no_extra_filters_applied() -> None:
    """不修改原始输入字典；即使价格高/交期长/MOQ 大，只要 compliance == 'ok' 均须保留。"""
    raw = [
        {
            "supplier_id": "S-EXPENSIVE-SLOW",
            "compliance": "ok",
            "unit_price": 999999,
            "lead_time_days": 365,
            "moq": 100000,
        },
        {
            "supplier_id": "S-CHEAP-FAST-BAD",
            "compliance": "rejected",
            "unit_price": 1,
            "lead_time_days": 1,
            "moq": 1,
        },
    ]
    before = copy.deepcopy(raw)

    result = filter_compliant_suppliers(raw)

    assert [item["supplier_id"] for item in result] == ["S-EXPENSIVE-SLOW"]
    assert result[0] is raw[0]
    assert raw == before
