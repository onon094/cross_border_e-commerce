"""广告运营决策层。

本层只做纯计算、诊断和提案，不执行任何广告平台动作。

边界约定：``read_decimal`` 是外部数据读取/适配层，可把数字字符串解析为
Decimal；``as_decimal`` 是计算层，只接受 Decimal 或 int，永不隐式接受字符串
或 float。调用方可在页面/API 适配层先调用 read_decimal，再把规范化数据传入本层。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

_MISSING = object()
_CHANGE_TYPES = {"bid", "budget", "negative_keyword"}
_MODES = {"铺货", "精品", "品牌", "listing", "精品模式", "品牌模式"}
_STATUSES = {"ok", "pending_verification", "stop", "error"}


class ContractError(ValueError):
    """输入不符合广告运营数据合同。"""


class ExecutionBlockedError(PermissionError):
    """所有外部广告平台执行均被策略阻断。"""


def read_decimal(value: Any, *, field: str) -> Decimal:
    """读取层：将外部数字（含数字字符串）规范化为 Decimal。"""
    if isinstance(value, bool) or isinstance(value, float):
        raise ContractError(f"{field} 必须为 Decimal/int/数字字符串，禁止 float")
    if isinstance(value, Decimal):
        return value
    if type(value) is int:
        return Decimal(value)
    if isinstance(value, str):
        try:
            return Decimal(value.strip())
        except InvalidOperation as exc:
            raise ContractError(f"{field} 不是有效数字") from exc
    raise ContractError(f"{field} 必须为 Decimal/int/数字字符串")


def as_decimal(value: Any, *, field: str) -> Decimal:
    """计算层严格数值接口：只接受 Decimal/int，拒绝字符串和 float。"""
    if isinstance(value, bool) or isinstance(value, float) or not (isinstance(value, Decimal) or type(value) is int):
        raise ContractError(f"{field} 必须已由读入层规范化为 Decimal/int；禁止字符串和 float")
    return value if isinstance(value, Decimal) else Decimal(value)


def nonnegative_int(value: Any, *, field: str) -> int:
    if isinstance(value, bool) or type(value) is not int or value < 0:
        raise ContractError(f"{field} 必须是非负整数")
    return value


def string_id(value: Any, *, field: str) -> str:
    if type(value) is not str or not value:
        raise ContractError(f"{field} 必须是非空字符串 ID（保留前导零）")
    return value


def _source_fields(source: str, missing: list[dict[str, str]], *, is_mock: bool | None = None) -> dict[str, Any]:
    if type(source) is not str or not source.strip():
        raise ContractError("source 必须是非空字符串")
    if is_mock is None:
        is_mock = source.strip().lower() in {"mock", "offline_mock"}
    if type(is_mock) is not bool:
        raise ContractError("is_mock 必须是 bool")
    return {"source": source, "is_mock": is_mock, "missing_data": missing}


def _classify(row: Mapping[str, Any], exposure_cutoff: int) -> str:
    values = (row.get("impressions"), row.get("clicks"), row.get("conversions"))
    if any(value is None for value in values):
        return "insufficient_data"
    i, c, v = (nonnegative_int(value, field=field) for value, field in zip(values, ("impressions", "clicks", "conversions")))
    if i < exposure_cutoff:
        return "low_exposure_low_sample"
    if c == 0:
        return "shown_no_click"
    if v == 0:
        return "clicked_no_conversion"
    return "measured"


def diagnose_advertising(records: Sequence[Mapping[str, Any]], *, filters: Mapping[str, Any] | None = None, low_sample_cutoff: int = 30, low_exposure_cutoff: int = 30, source: str = "mock", is_mock: bool | None = None) -> dict[str, Any]:
    """按 keyword/search_term/placement 钻取漏斗；不跨币种或归因窗口混合。"""
    if type(low_sample_cutoff) is not int or low_sample_cutoff < 0:
        raise ContractError("low_sample_cutoff 必须是非负整数（点击数）")
    if type(low_exposure_cutoff) is not int or low_exposure_cutoff < 0:
        raise ContractError("low_exposure_cutoff 必须是非负整数（曝光数）")
    if not isinstance(records, Sequence) or isinstance(records, (str, bytes)):
        raise ContractError("records 必须是记录序列")
    filters = dict(filters or {})
    missing: list[dict[str, str]] = []
    dimensions = {"keyword": [], "search_term": [], "placement": []}
    for index, raw in enumerate(records):
        if not isinstance(raw, Mapping):
            raise ContractError(f"records[{index}] 必须是对象")
        row = dict(raw)
        # 先筛选原始记录，再校验和累积缺失状态；无关记录不得污染结果。
        if filters and any(row.get(k) != v for k, v in filters.items()):
            continue
        row_missing: list[dict[str, str]] = []
        for field in ("id", "keyword", "search_term", "placement"):
            if field in row and row[field] is not None:
                row[field] = string_id(row[field], field=f"records[{index}].{field}")
        if not row.get("id"):
            row["id"] = None
            reason = "缺少记录 ID"
            row_missing.append({"field": "id", "reason": reason})
            missing.append({"field": f"records[{index}].id", "reason": reason})
        for field in ("impressions", "clicks", "conversions"):
            if field not in row or row[field] is None:
                row[field] = None
                reason = "缺少漏斗计数，无法计算该阶段"
                row_missing.append({"field": field, "reason": reason})
                missing.append({"field": f"records[{index}].{field}", "reason": reason})
            else:
                row[field] = nonnegative_int(row[field], field=f"records[{index}].{field}")
        for field in ("spend", "attributed_sales", "acos"):
            if field in row and row[field] is not None:
                row[field] = as_decimal(row[field], field=f"records[{index}].{field}")
        row["brand_class"] = row.get("brand_class", "unknown")
        if row["brand_class"] not in {"brand", "non_brand", "unknown"}:
            raise ContractError("brand_class 只能是 brand/non_brand/unknown")
        row["funnel_status"] = _classify(row, low_exposure_cutoff)
        clicks = row.get("clicks")
        row["low_sample_warning"] = {"triggered": clicks is not None and clicks < low_sample_cutoff, "metric": "clicks", "threshold": low_sample_cutoff}
        row["missing_data"] = row_missing
        row["diagnostic"] = {"actionable": row["funnel_status"] == "measured", "conclusion": (
            "数据不足，仅标注观察，不判定无效或浪费" if row["funnel_status"] == "low_exposure_low_sample" else
            "有展示无点击，建议继续分层检查相关性与素材" if row["funnel_status"] == "shown_no_click" else
            "有点击无转化，建议检查详情页、价格与归因窗口" if row["funnel_status"] == "clicked_no_conversion" else
            "可在主指标与护栏满足时提出后续实验" if row["funnel_status"] == "measured" else
            "缺失数据，不做效能结论")}
        for dimension in dimensions:
            if row.get(dimension) is not None:
                dimensions[dimension].append(row)
    result = {"status": "pending_verification" if missing else "ok", "ok": True, "native_approval_status": None, "approval_status_note": "ok 不等于 approved；诊断结果不改变原生审批状态", "dimensions": dimensions, "filters": filters, "low_sample_cutoff": {"value": low_sample_cutoff, "metric": "clicks", "reason": "与漏斗一致的低样本提示阈值"}, "low_exposure_cutoff": {"value": low_exposure_cutoff, "metric": "impressions", "reason": "独立低曝光分类阈值，不代表无效"}}
    result.update(_source_fields(source, missing, is_mock=is_mock))
    return result


def decide_inventory_budget(*, attributed_sales: Any, advertising_contribution_rate: Any, acos: Any | None = None, sellable_days: Any | None = None, replenishment_eta_days: Any | None = None, mode: str = "铺货", mode_advice: str | None = None, owner: str = "advertising_owner", currency: str = "", attribution_window: str | None = None, sales_currency: str | None = None, sales_window: str | None = None, source: str = "mock", is_mock: bool | None = None) -> dict[str, Any]:
    """同一币种/归因窗口计算预算；库存信息不完整时禁止增加预算。"""
    sales, rate = as_decimal(attributed_sales, field="attributed_sales"), as_decimal(advertising_contribution_rate, field="advertising_contribution_rate")
    if sales < 0 or rate < 0:
        raise ContractError("销售额与贡献率必须非负")
    if not isinstance(mode, str) or mode not in _MODES:
        raise ContractError("mode 必须区分铺货/精品/品牌模式")
    if mode_advice is not None and (not isinstance(mode_advice, str) or not mode_advice.strip()):
        raise ContractError("mode_advice 必须是非空字符串")
    basis_errors: list[str] = []
    if currency not in {"USD", "CNY"}:
        basis_errors.append("缺失或无效币种（仅支持 USD/CNY）")
    if attribution_window not in {"7", "14", 7, 14}:
        basis_errors.append("缺失或无效归因窗口（仅支持 7/14 天）")
    if sales_currency is not None and currency and sales_currency != currency:
        basis_errors.append("销售额与预算必须使用同一币种")
    if sales_window is not None and attribution_window is not None and str(sales_window) != str(attribution_window):
        basis_errors.append("销售额与指标必须使用同一归因窗口")
    missing: list[dict[str, str]] = [{"field": "basis", "reason": reason} for reason in basis_errors]
    if sellable_days is None or replenishment_eta_days is None:
        if sellable_days is None: missing.append({"field": "sellable_days", "reason": "缺少库存可售天数，无法判断缺货风险"})
        if replenishment_eta_days is None: missing.append({"field": "replenishment_eta_days", "reason": "缺少补货 ETA，无法判断缺货风险"})
    else:
        days, eta = nonnegative_int(sellable_days, field="sellable_days"), nonnegative_int(replenishment_eta_days, field="replenishment_eta_days")
    if acos is not None:
        acos = as_decimal(acos, field="acos")
        if acos < 0: raise ContractError("acos 必须非负")
    stock_risk = None if missing else days < eta
    low_acos = acos is not None and acos < rate
    blocked = bool(missing or (low_acos and stock_risk))
    default_mode_advice = {"铺货": "优先分散风险并将预算保留给库存充足的 SKU", "listing": "优先分散风险并将预算保留给库存充足的 SKU", "精品": "围绕少量核心 SKU 控制 ACOS，并先验证库存覆盖", "精品模式": "围绕少量核心 SKU 控制 ACOS，并先验证库存覆盖", "品牌": "优先保护品牌词和长期转化，按归因成熟度分阶段观察", "品牌模式": "优先保护品牌词和长期转化，按归因成熟度分阶段观察"}
    selected_mode_advice = mode_advice if mode_advice is not None else default_mode_advice[mode]
    budget_cap = None if basis_errors else (rate * sales if not missing else None)
    status = "stop" if basis_errors else ("pending_verification" if missing else "ok")
    rationale = "；".join(basis_errors) if basis_errors else ("库存数据不完整，禁止无依据增加预算" if missing else ("低 ACOS 但可售天数不足以覆盖补货 ETA，禁止盲增预算" if blocked else "未同时满足低 ACOS 与库存风险条件"))
    result = {"status": status, "ok": status == "ok", "currency": currency or None, "attribution_window": attribution_window, "owner": string_id(owner, field="owner"), "mode": mode, "budget_cap": budget_cap, "assumption": "预算上限 = 广告前贡献率 × 归因销售额，二者必须同一归因窗口、币种及口径；仅为简化上限，不是平台预算建议", "blind_budget_increase": False if blocked else True, "stockout_risk": None if missing or basis_errors else stock_risk, "alternatives": [selected_mode_advice, "补齐库存可售天数与补货 ETA后复核", "先补货/确认 ETA", "维持预算并转移至可售库存 SKU", "降低出价或设置保守日预算"], "rationale": rationale, "missing_data": missing}
    result.update(_source_fields(source, missing, is_mock=is_mock))
    return result


def create_experiment(*, experiment_id: str, primary_variable: str, primary_metric: str, guardrail_metric: str, budget_cap: Any | None, stop_line: str, owner: str, rollback: str, confounders: Sequence[str], observation_period: str, limitations: str) -> dict[str, Any]:
    """生成单主变量实验单；无有效预算时返回 stop 而非放行。"""
    if not isinstance(primary_variable, str) or not primary_variable.strip(): raise ContractError("实验必须且只能有一个主变量")
    if not isinstance(confounders, Sequence) or isinstance(confounders, (str, bytes)): raise ContractError("confounders 必须是序列")
    if any(not isinstance(x, str) or not x.strip() for x in confounders): raise ContractError("confounders 必须为非空字符串")
    fields = {"primary_metric": primary_metric, "guardrail_metric": guardrail_metric, "stop_line": stop_line, "rollback": rollback, "observation_period": observation_period, "limitations": limitations}
    if any(not isinstance(v, str) or not v.strip() for v in fields.values()): raise ContractError("实验字段不可为空")
    budget = None if budget_cap is None else as_decimal(budget_cap, field="budget_cap")
    if budget is not None and budget < 0: raise ContractError("预算上限必须非负")
    experiment = {"experiment_id": string_id(experiment_id, field="experiment_id"), "primary_variable": primary_variable.strip(), **fields, "budget_cap": budget, "owner": string_id(owner, field="owner"), "rollback": rollback, "confounders": list(confounders)}
    blocked = budget is None or budget == 0
    return {"status": "stop" if blocked else "pending_verification", "ok": not blocked, "experiment": experiment, "reason": "无有效预算上限，实验阻断" if blocked else "需审批后开始，尚未执行", "source": "mock", "is_mock": True, "native_approval_status": None}


def propose_change(*, change_type: str, target_id: str, proposed_value: Any, rationale: str, owner: str, authorized: bool = False, native_approval_status: Any = None) -> dict[str, Any]:
    """竞价/预算/否定词永远只生成提案，绝不执行。"""
    if change_type not in _CHANGE_TYPES: raise ContractError("change_type 只能是 bid/budget/negative_keyword")
    string_id(target_id, field="target_id")
    if not isinstance(authorized, bool): raise ContractError("authorized 必须是 bool")
    return {"status": "stop", "ok": False, "proposal": {"change_type": change_type, "target_id": target_id, "proposed_value": proposed_value, "rationale": rationale, "owner": string_id(owner, field="owner")}, "executed": False, "execution_blocked": True, "blocked_reason": "广告运营模块禁止真实外部操作；授权也只能生成提案", "interception_log": {"event": "external_execution_blocked", "authorized": authorized, "native_approval_status": native_approval_status, "recorded": True}, "native_approval_status": native_approval_status, "approval_status_note": "ok 不等于 approved", "source": "proposal", "is_mock": False}


diagnose = diagnose_advertising
budget_inventory_decision = decide_inventory_budget
create_single_variable_experiment = create_experiment
submit_change_proposal = propose_change
