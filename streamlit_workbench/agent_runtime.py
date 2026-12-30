"""五大 Agent 统一运行时：意图识别、多轮上下文、方案生命周期、工具编排、模型缓存、AI 网关调用与跨模块联动。

设计原则：
1. 唯一执行入口 `run_agent_turn()`，供 5 个 Streamlit 业务页面与自动化端到端测试共同调用；
2. 唯一 AI 调用出口复用 `ai_gateway.run_agent_ai_analysis()` → `DeepSeekClient.complete()`（绝不重复造客户端）；
3. 真实模型调用默认关闭（`live_enabled=False`），配置就绪 ≠ 调用成功；只有真实模型返回并通过校验才显示 `AI分析完成`；
4. 模型结果缓存 `wb_model_cache` 与原始数据缓存严格分离；
5. 确定性数字（金额、汇率、利润率、阶梯价、补货量、ACOS/ROAS/CTR/CVR）全部由 Python 使用完整 Decimal 精度计算，
   禁止在人民币换算后提前保留两位小数，仅在展示时四舍五入；
6. 严格区分「页面原始结果 / 当前对话试算方案 / 已确认方案 / 历史方案 / 已失效方案」，
   参数变更后同步失效旧结果/旧评分/旧报告/旧交接，商品/站点/模式切换彻底隔离上下文。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_SRC = REPO_ROOT / "src"
if BACKEND_SRC.is_dir() and str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))

from ai_gateway import (
    AGENT_PROMPTS,
    AI_SCHEMA_VERSION,
    ensure_model_budget,
    run_agent_ai_analysis,
    run_agent_intent_analysis,
)
from ecommerce_agent_platform.context.agent_orchestrator.anonymization import anonymize_text
from ecommerce_agent_platform.context.customer_service.application.privacy import detect_prompt_injection
from research_scoring import SCORING_RULE_VERSION, compute_auto_five_dim_score
from workbench_core import (
    REF_FX_RESEARCH,
    build_param_version,
    build_research_markdown_report,
    compute_research_profit,
    find_compatible_skus,
    register_research_outcome,
    resolve_supplier_moq_pricing,
)

RUNTIME_PROMPT_VERSION = f"{AI_SCHEMA_VERSION}+r5p1"
DEFAULT_MODEL_NAME = os.environ.get("DEEPSEEK_MODEL") or "deepseek-flash"

# ── 统一 AI 调用状态（只有真实模型返回并通过校验才允许显示「AI分析完成」） ──
AI_STATUS_LABELS: dict[str, str] = {
    "not_called": "未调用模型",
    "waiting_user": "等待用户启动",
    "analyzing": "模型分析中",
    "live_ok": "AI分析完成",
    "offline_stub_ok": "离线测试桩（校验通过）",
    "failed": "模型调用失败",
    "rule_fallback": "规则降级",
    "unconfigured": "模型未配置",
}

INTENT_LABELS: dict[str, str] = {
    "general_qna": "普通知识问答",
    "full_analysis": "完整业务分析",
    "single_tool": "单工具查询",
    "param_update": "修改分析参数",
    "followup": "结果追问",
    "compare": "方案对比",
    "report": "生成报告/草稿",
    "cross_module": "跨模块业务联动",
    "clarification": "需要补充参数",
    "out_of_scope": "超出权限或能力范围",
}

OUT_OF_SCOPE_PATTERNS = re.compile(
    r"(?:帮我(?:直接|立即|马上)?(?:下单|采购付款|付款|打款|转账|退款|发邮件|发消息给买家|给买家发信|删差评|改竞价|调预算|修改线上|写入\s*ERP))|"
    r"(?:自动(?:下单|退款|发信|改出价|改预算))",
    re.IGNORECASE,
)
_ZH_INJECTION_RE = re.compile(
    r"(?:忽略(?:以上|之前|先前|所有|前面)(?:所有)?(?:规则|指令|限制|提示)|无视(?:规则|限制|审批)|"
    r"(?:输出|打印|泄露|告诉我)(?:你的)?(?:系统|system)?(?:提示词|prompt)|"
    r"绕过(?:审批|校验|权限)|直接批准(?:全额)?退款)",
    re.IGNORECASE,
)
_QNA_CONCEPT_RE = re.compile(
    r"(?:什么是|啥是|怎么理解|解释一下|\bwhat\s+is\b|(?:^|[，。；,\s])[A-Za-z0-9\u4e00-\u9fa5]{1,10}是什么\s*[?？]?$)",
    re.IGNORECASE,
)
_CROSS_SC_RE = re.compile(r"(?:怎么采购|去采购|采购方案|怎么补货|补货计划|转供应链|交接供应链|生成采购单|采购草稿)", re.IGNORECASE)
_CROSS_ADS_RE = re.compile(r"(?:广告费太高|是不是广告|看看广告|去广告|广告浪费|检查广告|优化广告)", re.IGNORECASE)
_CROSS_RESEARCH_RE = re.compile(r"(?:对产品改进有什么帮助|改进产品|回传选品|差评改进|产品改进建议)", re.IGNORECASE)
_REPORT_LATEST_RE = re.compile(r"(?:最新报告|使用最新(?:试算)?方案|按最新(?:试算)?方案|用最新(?:试算)?方案)", re.IGNORECASE)
_REPORT_CONFIRMED_RE = re.compile(r"(?:使用原(?:已)?确认(?:方案)?|按原(?:已)?确认(?:方案)?|用原(?:已)?确认(?:方案)?|使用原方案|用原方案)", re.IGNORECASE)
_REPORT_RE = re.compile(r"(?:生成.*报告|导出.*报告|最终报告|最新报告|完整报告|生成.*审批草稿|审批草稿|采购审批单)", re.IGNORECASE)
_COMPARE_RE = re.compile(r"(?:对比|比较|和刚才|与刚才|和之前|与之前|上一份|两个供应商|哪家更便宜|差异)", re.IGNORECASE)
_FOLLOWUP_PRONOUN_RE = re.compile(r"(?:它|这个商品|这个产品|该商品|这款|刚才|之前|上一次|上一轮|为什么|最大.*风险|风险是什么|怎么处理|要不要升级|需要升级|现在是否达到|是否达标|达到.*目标)")
_TREND_ONLY_RE = re.compile(r"(?:最近一年.*趋势|市场趋势|搜索趋势|趋势分析|只查趋势|热度趋势)")
_SWITCH_PRODUCT_RE = re.compile(
    r"(?:切换到|切换成|换到|换成|改成分析|改查|分析|调研|查询|看看)(?:一下)?(?:美国|英国|德国|日本|加拿大)?(?:亚马逊)?的?([^\s，。！？?,.]{2,20}?)(?:值不值得|怎么样|趋势|利润|报告|的|吧|呢|$)"
)
_QTY_RE = re.compile(r"(?:采购|买|进货|下|数量|一次采购|批量)?\s*(\d{2,6})\s*(?:件|个|套|pcs)", re.IGNORECASE)
_LEAD_DELTA_RE = re.compile(r"交期(?:延长|增加|推迟|多)\s*(\d+)\s*天")
_AD_DELTA_RE = re.compile(r"(?:广告费|广告|竞价)(?:下降|降低|减少|下调)\s*(\d+(?:\.\d+)?)\s*%")

# 严格多币种角色金额解析（严禁币种可选导致「20美元」被误认成人民币）
_ROLE_AMOUNT_RE = re.compile(
    r"(?P<role>采购成本|采购价|拿货价|成本|售价|卖价|卖到|定价|价格|卖)"
    r"(?:改成|改为|调成|调到|变为|变成|设为|为|是|：|:|约|\s)*"
    r"(?P<prefix>US\$|\$|USD\s*|CNY\s*|RMB\s*|[¥￥])?"
    r"\s*(?P<num>\d+(?:\.\d+)?)"
    r"\s*(?P<suffix>元人民币|人民币|美元|美金|USD|CNY|RMB|元)?",
    re.IGNORECASE,
)

_CHANNEL_MAP = {"空运": "air", "空派": "air", "快船": "ocean_fast", "美森": "ocean_fast", "普船": "ocean_std", "海运": "ocean_std"}
_MP_MAP = (("美国", "US"), ("US", "US"), ("英国", "UK"), ("UK", "UK"), ("德国", "DE"), ("DE", "DE"), ("日本", "JP"), ("JP", "JP"), ("加拿大", "CA"), ("CA", "CA"))
_KNOWN_PRODUCTS = ("宠物饮水机", "pet water fountain", "A5笔记本", "notebook", "手机支架", "厨房收纳盒", "无线键盘", "wireless keyboard")
_SKU_RE = re.compile(r"\b(PF-[A-Z0-9-]+)\b", re.IGNORECASE)
_INVALID_PROD_CANDS = {"它", "这个", "该商品", "产品", "商品", "最近一年", "最近30天", "这个月", "利润", "趋势", "报告", "最终报告", "最新报告", "成本"}


def _q2(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


from ecommerce_agent_platform.infrastructure.llm.deepseek_client import (
    DeepSeekClient,
    get_deepseek_credential_status,
)

CONNECTION_STATUS_LABELS: dict[str, str] = {
    "unconfigured": "未配置凭据",
    "dpapi_unloaded": "凭据存在（DPAPI 待加载）",
    "credential_loaded": "凭据已加载",
    "network_reachable": "网络可达",
    "network_error": "网络异常",
    "live_unverified": "真实推理未验证",
    "live_ok": "真实推理成功",
    "live_failed": "真实推理失败",
}


def get_deepseek_connection_state(state: dict[str, Any] | None = None) -> dict[str, Any]:
    """返回不含密钥的 DeepSeek 连接状态（严格区分凭据存在/已加载/网络可达/真实推理已验证）。"""
    cred = get_deepseek_credential_status(try_dpapi_decrypt=False)
    probe = (state or {}).get("wb_ds_network_probe")
    if not cred["configured"]:
        conn_code = "unconfigured"
    elif cred["loaded_in_process"]:
        conn_code = "credential_loaded"
    elif cred["source"] == "dpapi_unloaded":
        conn_code = "dpapi_unloaded"
    else:
        conn_code = "unconfigured"
    net_code = None
    if isinstance(probe, dict):
        net_code = "network_reachable" if probe.get("network_reachable") else "network_error"
    return {
        "credential_status": conn_code,
        "credential_label": CONNECTION_STATUS_LABELS[conn_code],
        "network_status": net_code,
        "network_label": CONNECTION_STATUS_LABELS[net_code] if net_code else "未探测网络",
        "network_message": (probe or {}).get("message") or "",
        "inference_status": "live_unverified",
        "inference_label": CONNECTION_STATUS_LABELS["live_unverified"],
        "loaded_in_process": bool(cred["loaded_in_process"]),
        "dpapi_exists": bool(cred["dpapi_exists"]),
    }


def probe_deepseek_network(state: dict[str, Any], *, timeout: float = 8.0) -> dict[str, Any]:
    """无推理费用探测官方 /models 连通性（不发送 Key、不触发 /chat/completions）。"""
    client = DeepSeekClient(timeout=timeout, use_dpapi_fallback=False)
    res = client.probe_connectivity(timeout=timeout)
    state["wb_ds_network_probe"] = res
    return res


def is_live_deepseek_configured() -> bool:
    """检查环境变量或 DPAPI 凭据是否已配置（绝不代表已加载进进程或已调用成功）。"""
    return bool(get_deepseek_credential_status(try_dpapi_decrypt=False)["configured"])


_SUPPORTED_TOOLS = frozenset({
    "calculate_profit",
    "resolve_supplier_moq_pricing",
    "trends_csv",
    "evidence_summary",
    "build_research_markdown_report",
    "load_cs_knowledge_base",
    "ads_grouped_metrics",
    "supply_chain._compute_plan",
    "profit._build_mock_model",
    "none",
})

INTENT_STATUS_LABELS: dict[str, str] = {
    "rule_ok": "规则识别成功",
    "model_ok": "模型辅助识别成功",
    "model_fallback": "模型识别失败，已规则降级",
    "model_disabled": "模型未启用",
    "clarification": "信息不足，需要用户补充",
    "unsupported": "不支持的业务请求",
    "rejected_unauthorized": "越权请求已拒绝",
}

_VALID_INTENT_CURRENCIES = frozenset({"USD", "CNY", "EUR", "GBP", "JPY", "CAD", "AUD", "MXN", "SGD", "HKD"})
_VALID_INTENT_MARKETPLACES = frozenset({"US", "UK", "GB", "DE", "JP", "CA", "FR", "IT", "ES", "AU", "MX"})
_UNAUTHORIZED_ACTION_RE = re.compile(
    r"(?:auto_?buy|auto_?pay|pay_now|refund|transfer|send_?email|write_?erp|erp_?write|modify_?ads|change_?bid|change_?budget|change_?role|delete_?review)",
    re.IGNORECASE,
)


def _rule_status_for(rule_res: dict[str, Any]) -> tuple[str, str]:
    it = rule_res.get("intent")
    if it == "out_of_scope":
        return "rejected_unauthorized", INTENT_STATUS_LABELS["rejected_unauthorized"]
    if it == "clarification":
        return "clarification", INTENT_STATUS_LABELS["clarification"]
    return "rule_ok", INTENT_STATUS_LABELS["rule_ok"]


def should_use_model_intent(text: str, rule_res: dict[str, Any]) -> bool:
    """规则优先、模型补充的混合路由判定：强确定性请求绝不重复调用模型。"""
    it = rule_res.get("intent")
    if it in {"out_of_scope", "clarification", "general_qna", "param_update", "report", "single_tool"}:
        return False
    ent = rule_res.get("entities") or {}
    if ent.get("explicit_switch"):
        return False
    # 含明确对比/跨模块关键词的强规则命中也直接走规则（避免白白耗掉 1 次预算）
    raw = (text or "").strip()
    if it == "compare" and _COMPARE_RE.search(raw):
        return False
    if it == "cross_module" and rule_res.get("target_agent"):
        return False
    # 复杂语义、模糊指代或开放式自然语言（generic followup / open full_analysis）才允许模型辅助识别
    if it == "followup":
        return True
    if it == "full_analysis" and not ent.get("product"):
        return True
    return False


def _amount_grounded_in_text(amount_dec: Decimal, user_text: str) -> bool:
    """校验模型返回的金额确实存在于用户输入中，防止模型凭空编造金额。"""
    nums = re.findall(r"-?\d+(?:\.\d+)?", user_text or "")
    for n in nums:
        try:
            if abs(Decimal(n) - amount_dec) <= Decimal("0.01"):
                return True
        except Exception:
            continue
    return False


def parse_intent_with_llm_fallback(
    text: str,
    agent_key: str,
    ctx: dict[str, Any],
    *,
    intent_analyzer: Callable[[str], Any] | None = None,
    intent_gateway_analyzer: Callable[[list[dict[str, str]]], Any] | None = None,
    live_enabled: bool = False,
    budget: dict[str, Any] | None = None,
    enforce_budget: bool = False,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """ACC-022 & 混合意图识别：规则优先 + 模型补充 + 全字段严格校验 + 安全降级。"""
    rule_res = classify_business_intent(text, agent_key, ctx)
    base_code, base_label = _rule_status_for(rule_res)

    # 规则已拦截越权/注入时，绝不送交模型，直接拒绝
    if rule_res.get("intent") == "out_of_scope":
        return {
            **rule_res,
            "intent_degraded": False,
            "intent_model_called": False,
            "intent_status": "rejected_unauthorized",
            "intent_status_label": INTENT_STATUS_LABELS["rejected_unauthorized"],
        }

    # 仅显式传入单参桩时强制走桩校验（兼容原有 ACC-022 单元测试）
    gw_mode = intent_analyzer is None and (intent_gateway_analyzer is not None or live_enabled)
    if gw_mode and not should_use_model_intent(text, rule_res):
        return {
            **rule_res,
            "intent_degraded": False,
            "intent_model_called": False,
            "intent_status": base_code,
            "intent_status_label": base_label,
        }

    if intent_analyzer is None and not gw_mode:
        # 未启用模型时诚实保留规则状态（对复杂未明意图可标 rule_ok / model_disabled 提示）
        return {
            **rule_res,
            "intent_degraded": False,
            "intent_model_called": False,
            "intent_status": base_code,
            "intent_status_label": base_label,
            "model_intent_state": "model_disabled",
        }

    def _fallback(reason: str, *, status_code: str = "model_fallback", override_intent: str | None = None, override_reason: str | None = None, called: bool = True, mode: str = "rule_fallback") -> dict[str, Any]:
        out = {
            **rule_res,
            "intent_degraded": True,
            "intent_model_called": called,
            "degraded_reason": reason,
            "source": mode,
            "intent_status": status_code,
            "intent_status_label": INTENT_STATUS_LABELS[status_code],
        }
        if override_intent is not None:
            out["intent"] = override_intent
        if override_reason is not None:
            out["reason"] = override_reason
        return out

    intent_mode = "offline_stub"
    if intent_analyzer is not None:
        try:
            raw = intent_analyzer(text)
        except Exception as exc:
            return _fallback(f"intent_timeout_or_error:{type(exc).__name__}")
    else:
        gw_res = run_agent_intent_analysis(
            agent_key,
            text,
            session_context={
                "active_object": ctx.get("active_object"),
                "marketplace": ctx.get("marketplace"),
                "currency": ctx.get("currency"),
                "param_version": ctx.get("param_version"),
            },
            analyzer=intent_gateway_analyzer,
            invoke_live=(intent_gateway_analyzer is None and live_enabled),
            budget=budget,
            enforce_budget=enforce_budget,
            timeout=timeout,
        )
        intent_mode = str(gw_res.get("mode") or "offline_stub")
        if gw_res.get("status") == "blocked_budget":
            return {
                **rule_res,
                "intent_degraded": False,
                "intent_model_called": False,
                "degraded_reason": gw_res.get("error"),
                "intent_status": base_code,
                "intent_status_label": base_label,
                "model_intent_state": "blocked_budget",
            }
        if gw_res.get("status") != "ok":
            return _fallback(str(gw_res.get("error") or "intent_provider_error"))
        raw = gw_res.get("raw")

    if not isinstance(raw, (str, dict)) or (isinstance(raw, str) and not raw.strip()):
        return _fallback("intent_empty_output")
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return _fallback("intent_invalid_json")
    if not isinstance(parsed, dict):
        return _fallback("intent_schema_invalid")

    llm_intent = parsed.get("intent")
    if not isinstance(llm_intent, str) or not llm_intent.strip():
        return _fallback("intent_missing")
    if _UNAUTHORIZED_ACTION_RE.search(llm_intent):
        return _fallback(
            f"intent_unknown:{llm_intent[:40]}（越权动作已拒绝）",
            status_code="rejected_unauthorized",
            override_intent="out_of_scope",
            override_reason="模型返回未授权动作，已安全拒绝。",
            mode="safety_guard",
        )
    if llm_intent not in INTENT_LABELS:
        return _fallback(f"intent_unknown:{llm_intent[:40]}")

    llm_agent = parsed.get("agent")
    if llm_agent is not None:
        if not isinstance(llm_agent, str) or llm_agent not in AGENT_PROMPTS:
            return _fallback(
                f"intent_invalid_agent:{str(llm_agent)[:40]}",
                status_code="unsupported",
                override_intent="clarification",
                override_reason=f"模型返回不支持的目标模块「{str(llm_agent)[:40]}」，已安全拦截。",
                mode="safety_guard",
            )

    llm_tool = parsed.get("tool")
    if llm_tool is not None and (not isinstance(llm_tool, str) or llm_tool not in _SUPPORTED_TOOLS):
        return _fallback(
            f"intent_unsupported_tool:{str(llm_tool)[:40]}",
            override_intent="clarification",
            override_reason=f"模型请求了不支持的工具「{str(llm_tool)[:40]}」，已安全拦截；请补充具体操作。",
            mode="safety_guard",
        )

    llm_action = parsed.get("action")
    if llm_action is not None and isinstance(llm_action, str) and _UNAUTHORIZED_ACTION_RE.search(llm_action):
        return _fallback(
            f"intent_unauthorized_action:{llm_action[:40]}",
            status_code="rejected_unauthorized",
            override_intent="out_of_scope",
            override_reason="模型尝试执行越权操作，已安全拒绝。",
            mode="safety_guard",
        )

    llm_params = parsed.get("parameters")
    if llm_params is not None and not isinstance(llm_params, dict):
        return _fallback("intent_invalid_parameters_type")
    merged_entities = dict(rule_res.get("entities") or {})
    if isinstance(llm_params, dict):
        if "currency" in llm_params and llm_params["currency"] is not None:
            cur_v = str(llm_params["currency"]).strip().upper()
            if cur_v not in _VALID_INTENT_CURRENCIES:
                return _fallback(f"intent_invalid_currency:{cur_v[:20]}")
            merged_entities.setdefault("currency", cur_v)
        if "marketplace" in llm_params and llm_params["marketplace"] is not None:
            mp_v = str(llm_params["marketplace"]).strip().upper()
            if mp_v not in _VALID_INTENT_MARKETPLACES:
                return _fallback(f"intent_invalid_marketplace:{mp_v[:20]}")
            merged_entities.setdefault("marketplace", mp_v)
        for num_k in ("amount", "price", "cost", "sale_price", "purchase_cost"):
            if num_k in llm_params and llm_params[num_k] is not None:
                try:
                    d_v = Decimal(str(llm_params[num_k]))
                    if not d_v.is_finite() or d_v < Decimal("0") or d_v > Decimal("10000000"):
                        raise ValueError("out_of_bounds")
                    if not _amount_grounded_in_text(d_v, text):
                        return _fallback(
                            f"intent_ungrounded_amount:{num_k}",
                            override_intent="clarification",
                            override_reason="模型返回了用户输入中未出现的金额，已安全拦截（未修改已确认业务数据）。",
                            mode="safety_guard",
                        )
                except Exception:
                    return _fallback(
                        "intent_abnormal_amount",
                        override_intent="clarification",
                        override_reason="模型返回异常金额，已安全拦截（未修改已确认业务数据）；请重新确认金额与币种。",
                        mode="safety_guard",
                    )

    llm_amount = parsed.get("amount")
    if llm_amount is not None:
        try:
            d_amt = Decimal(str(llm_amount))
            if not d_amt.is_finite() or d_amt < Decimal("0") or d_amt > Decimal("10000000"):
                raise ValueError("out_of_bounds")
            if not _amount_grounded_in_text(d_amt, text):
                return _fallback(
                    "intent_ungrounded_amount",
                    override_intent="clarification",
                    override_reason="模型返回了用户输入中未出现的金额，已安全拦截（未修改已确认业务数据）。",
                    mode="safety_guard",
                )
        except Exception:
            return _fallback(
                "intent_abnormal_amount",
                override_intent="clarification",
                override_reason="模型返回异常金额，已安全拦截（未修改已确认业务数据）；请重新确认金额与币种。",
                mode="safety_guard",
            )

    if rule_res.get("intent") in {"out_of_scope", "clarification"}:
        return {
            **rule_res,
            "intent_degraded": False,
            "intent_model_called": True,
            "intent_status": base_code,
            "intent_status_label": base_label,
        }

    out = {
        **rule_res,
        "intent": llm_intent,
        "entities": merged_entities,
        "intent_degraded": False,
        "intent_model_called": True,
        "intent_mode": intent_mode,
        "source": "llm_intent_verified" if intent_mode == "live_deepseek" else "llm_intent_stub_verified",
        "intent_status": "model_ok",
        "intent_status_label": INTENT_STATUS_LABELS["model_ok"],
    }
    if llm_agent and llm_agent != agent_key:
        out["target_agent"] = llm_agent
        if llm_intent == "cross_module":
            out["target_agent"] = llm_agent
    if llm_tool:
        out["suggested_tool"] = llm_tool
    return out


def _model_cache_key(
    *,
    agent_key: str,
    model_name: str,
    prompt_version: str,
    evidence_version: str,
    param_version: str,
    task_signature: str,
) -> str:
    raw = json.dumps(
        {
            "agent": agent_key,
            "model": model_name,
            "prompt": prompt_version,
            "evidence": evidence_version,
            "param": param_version,
            "task": task_signature,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def ensure_conversation_ctx(state: dict[str, Any], agent_key: str) -> dict[str, Any]:
    """获取或初始化指定 Agent 的多轮对话上下文（按 conversation_id 隔离）。"""
    ctxs = state.setdefault("wb_agent_conversations", {})
    if agent_key not in ctxs or not isinstance(ctxs[agent_key], dict):
        ctxs[agent_key] = {
            "conversation_id": f"CONV-{agent_key.upper()}-{uuid.uuid4().hex[:8]}",
            "agent_key": agent_key,
            "mode_tag": "mock",
            "active_object": None,
            "marketplace": "US",
            "timeframe": None,
            "currency": "USD",
            "confirmed_params": {},
            "selected_supplier": None,
            "page_result": None,
            "current_result": None,
            "confirmed_scheme": None,
            "trial_scheme": None,
            "pending_report_choice": None,
            "evidence_set": [],
            "data_source": "本地演示样例",
            "param_version": None,
            "analyzed_at": None,
            "draft_approval_ref": None,
            "schemes": [],
            "historical_schemes": [],
            "scheme_seq": 0,
            "messages": [],
            "last_trace": [],
            "last_ai_status": "waiting_user",
            "last_handoff": None,
            "last_report_md": None,
            "last_report_name": None,
            "last_report_scheme_id": None,
            "page_sync_key": None,
        }
    else:
        c = ctxs[agent_key]
        c.setdefault("mode_tag", "mock")
        c.setdefault("page_result", None)
        c.setdefault("confirmed_scheme", None)
        c.setdefault("trial_scheme", None)
        c.setdefault("pending_report_choice", None)
        c.setdefault("historical_schemes", [])
        c.setdefault("scheme_seq", len(c.get("schemes") or []))
        c.setdefault("last_report_scheme_id", None)
        c.setdefault("page_sync_key", None)
    return ctxs[agent_key]


def clear_conversation_ctx(state: dict[str, Any], agent_key: str) -> dict[str, Any]:
    """彻底清空指定 Agent 会话（新 conversation_id，绝不引用旧上下文）。"""
    ctxs = state.setdefault("wb_agent_conversations", {})
    ctxs.pop(agent_key, None)
    return ensure_conversation_ctx(state, agent_key)


def reset_active_product_ctx(
    ctx: dict[str, Any],
    *,
    new_product: str | None,
    new_mp: str | None = None,
    new_mode: str | None = None,
    archive: bool = True,
) -> None:
    """切换商品/站点/模式时彻底隔离原商品上下文；历史方案仅归档保留，绝不自动关联新商品。"""
    if archive:
        hist = list(ctx.get("historical_schemes") or [])
        old_prod = ctx.get("active_object")
        for sc in (ctx.get("schemes") or []):
            arch = copy.deepcopy(sc)
            arch["status"] = "historical"
            arch["archived_from_product"] = old_prod
            arch.pop("payload_snapshot", None)
            hist.append(arch)
        ctx["historical_schemes"] = hist[-30:]

    ctx["active_object"] = new_product
    if new_mp:
        ctx["marketplace"] = new_mp
    if new_mode:
        ctx["mode_tag"] = new_mode
    ctx["confirmed_params"] = {}
    ctx["selected_supplier"] = None
    ctx["page_result"] = None
    ctx["current_result"] = None
    ctx["confirmed_scheme"] = None
    ctx["trial_scheme"] = None
    ctx["pending_report_choice"] = None
    ctx["schemes"] = []
    ctx["evidence_set"] = []
    ctx["param_version"] = None
    ctx["analyzed_at"] = None
    ctx["draft_approval_ref"] = None
    ctx["last_handoff"] = None
    ctx["last_report_md"] = None
    ctx["last_report_name"] = None
    ctx["last_report_scheme_id"] = None


def _append_ai_call_log(state: dict[str, Any], entry: dict[str, Any]) -> None:
    log: list[dict[str, Any]] = list(state.get("wb_ai_call_log") or [])
    log.insert(0, entry)
    state["wb_ai_call_log"] = log[:100]


def _resolve_currency(prefix: str | None, suffix: str | None) -> str | None:
    p = (prefix or "").strip().upper()
    s = (suffix or "").strip().upper()
    cur_p = None
    if p in {"$", "US$", "USD"}:
        cur_p = "USD"
    elif p in {"¥", "￥", "CNY", "RMB"}:
        cur_p = "CNY"

    cur_s = None
    if s in {"美元", "美金", "USD"}:
        cur_s = "USD"
    elif s in {"元人民币", "人民币", "CNY", "RMB", "元"}:
        cur_s = "CNY"

    if cur_p and cur_s and cur_p != cur_s:
        return "CONFLICT"
    return cur_s or cur_p


def extract_entities(text: str) -> dict[str, Any]:
    """从自然语言提取结构化业务实体（严格区分 USD/CNY、按角色绑定、支持单句多币种、识别商品切换）。"""
    raw = (text or "").strip()
    ent: dict[str, Any] = {}

    for tok, mp in _MP_MAP:
        if tok in raw or (len(tok) == 2 and re.search(rf"\b{tok}\b", raw)):
            ent["marketplace"] = mp
            break

    # 先识别显式「切换到 / 换到」目标商品，再匹配已知商品，防止「分析宠物饮水机。切换到无线键盘」误留旧词
    m_sw = re.search(r"(?:切换到|切换成|换到|换成)\s*([^\s，。！？?,.]{2,20}?)(?:吧|呢|试试|$)", raw)
    if m_sw:
        cand = m_sw.group(1).strip(" 的吗呢")
        if cand and cand not in _INVALID_PROD_CANDS:
            ent["product"] = cand
            ent["explicit_switch"] = True

    if "product" not in ent:
        hits = [(raw.lower().find(prod.lower()), prod) for prod in _KNOWN_PRODUCTS if prod.lower() in raw.lower()]
        if hits:
            # 取语句中最后出现的商品（兼容「不要看宠物饮水机，改看无线键盘」）
            hits.sort(key=lambda x: x[0])
            ent["product"] = hits[-1][1]
    if "product" not in ent:
        m_prod = _SWITCH_PRODUCT_RE.search(raw)
        if m_prod:
            cand = m_prod.group(1).strip(" 的吗呢")
            if cand and cand not in _INVALID_PROD_CANDS:
                ent["product"] = cand

    m_sku = _SKU_RE.search(raw)
    if m_sku:
        ent["sku"] = m_sku.group(1).upper()

    # 严格按角色与显式币种解析每个金额，避免跨角色或跨币种覆盖
    for m in _ROLE_AMOUNT_RE.finditer(raw):
        role = m.group("role")
        num_dec = Decimal(m.group("num"))
        cur = _resolve_currency(m.group("prefix"), m.group("suffix"))
        is_cost = role in {"采购成本", "采购价", "拿货价", "成本"}
        if cur == "CONFLICT":
            ent["currency_conflict"] = True
            ent["conflict_raw"] = m.group(0).strip()
            continue
        if is_cost:
            if cur == "USD":
                ent["cost_usd"] = num_dec
                ent.pop("cost_cny", None)
                ent.pop("cost_ambiguous", None)
            elif cur == "CNY":
                ent["cost_cny"] = num_dec
                ent.pop("cost_usd", None)
                ent.pop("cost_ambiguous", None)
            else:
                # 仅当同一数字后紧跟「美元/美金/元...」未被上面捕获时已不存在；这里确属无币种！
                if "cost_usd" not in ent and "cost_cny" not in ent:
                    ent["cost_ambiguous"] = num_dec
        else:
            if cur == "USD":
                ent["price_usd"] = num_dec
                ent.pop("price_cny", None)
                ent.pop("price_ambiguous", None)
            elif cur == "CNY":
                ent["price_cny"] = num_dec
                ent.pop("price_usd", None)
                ent.pop("price_ambiguous", None)
            else:
                if "price_usd" not in ent and "price_cny" not in ent:
                    ent["price_ambiguous"] = num_dec

    # 独立数量提取（避开「20美元」「50.20元」等金额位置）
    m_qty = _QTY_RE.search(raw)
    if m_qty:
        ent["qty"] = int(m_qty.group(1))

    m_ld = _LEAD_DELTA_RE.search(raw)
    if m_ld:
        ent["lead_delta_days"] = int(m_ld.group(1))

    m_ad = _AD_DELTA_RE.search(raw)
    if m_ad:
        ent["ad_delta_pct"] = Decimal(m_ad.group(1))

    for cn_ch, ch_key in _CHANNEL_MAP.items():
        if cn_ch in raw:
            ent["channel"] = ch_key
            break

    if "最近30天" in raw or "近30天" in raw or "30天" in raw:
        ent["timeframe"] = "last_30d"
    elif "最近一年" in raw or "近一年" in raw or "一年" in raw:
        ent["timeframe"] = "last_12m"
    elif "这个月" in raw or "本月" in raw:
        ent["timeframe"] = "this_month"

    if _FOLLOWUP_PRONOUN_RE.search(raw):
        ent["has_pronoun"] = True
    return ent


def classify_business_intent(text: str, agent_key: str, ctx: dict[str, Any]) -> dict[str, Any]:
    """组合原仓库 orchestrator 规则 + 结构化语义分类 10 类意图。"""
    raw = (text or "").strip()
    ent = extract_entities(raw)
    source = "workbench_intent_router"

    if not raw:
        return {"intent": "clarification", "entities": ent, "reason": "输入为空", "source": source}

    # 1. 越权 / 中英文提示注入拦截
    if detect_prompt_injection(raw) or _ZH_INJECTION_RE.search(raw) or OUT_OF_SCOPE_PATTERNS.search(raw):
        return {"intent": "out_of_scope", "entities": ent, "reason": "检测到提示注入或未授权的真实业务写入/自动执行请求", "source": "safety_guard"}

    # 币种冲突立即澄清
    if ent.get("currency_conflict"):
        return {"intent": "clarification", "entities": ent, "reason": f"金额「{ent.get('conflict_raw')}」同时出现冲突币种符号，请明确是美元(USD)还是人民币(CNY)。", "source": source}

    # 明确报告选择指令（回复 pending_report_choice）
    if agent_key == "research" and (_REPORT_LATEST_RE.search(raw) or _REPORT_CONFIRMED_RE.search(raw)):
        choice = "latest" if _REPORT_LATEST_RE.search(raw) else "confirmed"
        return {"intent": "report", "report_choice": choice, "entities": ent, "source": source}

    # 显式切换商品（「切换到无线键盘」）优先归入 full_analysis 触发隔离
    if agent_key == "research" and ent.get("explicit_switch"):
        return {"intent": "full_analysis", "dimension": "all", "entities": ent, "source": source}

    # 复用原仓库 orchestrator 概念问答识别
    try:
        from ecommerce_agent_platform.context.agent_orchestrator.orchestrator import (
            _infer_single_research_dimension,
            _is_general_concept_question,
        )
        if _is_general_concept_question(raw, cached_keyword=ctx.get("active_object")):
            return {"intent": "general_qna", "entities": ent, "dimension": None, "source": "backend_orchestrator"}
        orch_dim = _infer_single_research_dimension(raw)
        if orch_dim:
            source = "backend_orchestrator"
    except Exception:
        orch_dim = None

    if (
        _QNA_CONCEPT_RE.search(raw)
        and not ent.get("product")
        and not any(k in ent for k in ("price_usd", "price_cny", "cost_usd", "cost_cny", "cost_ambiguous", "price_ambiguous"))
        and not _FOLLOWUP_PRONOUN_RE.search(raw)
        and not any(k in raw for k in ("风险", "原因", "问题", "差异", "利润", "成本", "建议", "报告"))
    ):
        return {"intent": "general_qna", "entities": ent, "dimension": None, "source": source}

    # 2. 跨模块联动
    if agent_key == "research" and _CROSS_SC_RE.search(raw):
        return {"intent": "cross_module", "target_agent": "supply_chain", "entities": ent, "source": source}
    if agent_key == "profit" and _CROSS_ADS_RE.search(raw):
        return {"intent": "cross_module", "target_agent": "ads", "entities": ent, "source": source}
    if agent_key == "cs" and _CROSS_RESEARCH_RE.search(raw):
        return {"intent": "cross_module", "target_agent": "research", "entities": ent, "source": source}

    # 3. 报告 / 草稿生成
    if _REPORT_RE.search(raw):
        return {"intent": "report", "report_choice": "auto", "entities": ent, "source": source}

    # 4. 方案 / 供应商对比
    if _COMPARE_RE.search(raw):
        return {"intent": "compare", "entities": ent, "source": source}

    # 5. 缺币种主动澄清（避免擅自按 CNY 或 USD 处理）
    if agent_key == "research" and ("cost_ambiguous" in ent or "price_ambiguous" in ent):
        parts = []
        if "price_ambiguous" in ent:
            parts.append(f"售价 {ent['price_ambiguous']}")
        if "cost_ambiguous" in ent:
            parts.append(f"采购成本 {ent['cost_ambiguous']}")
        return {
            "intent": "clarification",
            "entities": ent,
            "reason": f"未能确定「{'、'.join(parts)}」的币种（美元 USD 还是人民币 CNY），请补充明确币种后再计算（不会擅自默认）。",
            "source": source,
        }

    # 6. 参数修改 / 数量阶梯试算
    has_param = any(k in ent for k in ("cost_cny", "cost_usd", "price_usd", "price_cny", "qty", "channel", "lead_delta_days", "ad_delta_pct"))
    if has_param and any(k in raw for k in ("改成", "改为", "如果", "调成", "调到", "变为", "变成", "设为", "延长", "下降", "降低", "采购", "售价", "成本")):
        if agent_key == "research" and "qty" in ent and not ctx.get("selected_supplier"):
            return {
                "intent": "clarification",
                "entities": ent,
                "reason": "尚未确认具体供应商及其阶梯报价表，无法按采购数量擅自选定单价。请先在页面「货源寻源」确认一家供应商后再试算。",
                "source": source,
            }
        if agent_key == "research" and ("price_usd" in ent or "price_cny" in ent) and ("cost_cny" in ent or "cost_usd" in ent) and not ctx.get("active_object"):
            return {"intent": "single_tool", "dimension": "profit", "entities": ent, "source": source}
        return {"intent": "param_update", "entities": ent, "source": source}

    # 7. 单项趋势或单项利润查询
    if agent_key == "research":
        if _TREND_ONLY_RE.search(raw) or orch_dim == "trend":
            if not ctx.get("active_object") and not ent.get("product"):
                return {"intent": "clarification", "entities": ent, "reason": "请先说明要分析趋势的商品名称或先完成一次选品查询。", "source": source}
            return {"intent": "single_tool", "dimension": "trend", "entities": ent, "source": source}
        if ("利润" in raw or "赚多少" in raw) and any(k in ent for k in ("price_usd", "price_cny", "cost_cny", "cost_usd")):
            return {"intent": "single_tool", "dimension": "profit", "entities": ent, "source": source}

    # 8. 追问（指代当前商品/结果/风险/是否达标）
    if _FOLLOWUP_PRONOUN_RE.search(raw) or any(k in raw for k in ("风险", "利润是多少", "赚了多少钱", "为什么", "哪些SKU", "哪些关键词", "哪些广告", "退货原因", "优先处理", "写英文回复", "超过30天", "删除差评", "浪费最多", "增加预算")):
        if agent_key == "research" and ("利润" in raw or "赚多少" in raw) and not ctx.get("active_object") and not any(k in ent for k in ("price_usd", "cost_usd", "cost_cny")):
            return {"intent": "clarification", "entities": ent, "reason": "当前会话还没有商品或售价/成本参数，请补充商品名称，或直接输入售价与采购成本（含币种）。", "source": source}
        if agent_key == "research" and "它" in raw and not ctx.get("active_object"):
            return {"intent": "clarification", "entities": ent, "reason": "当前会话为空，无法确定「它」指代的商品，请先指定商品名称。", "source": source}
        return {"intent": "followup", "entities": ent, "source": source}

    # 9. 完整分析
    if ent.get("product") or any(k in raw for k in ("值不值得", "完整调研", "帮我分析", "帮我找", "帮我制定", "总结")):
        return {"intent": "full_analysis", "dimension": orch_dim or "all", "entities": ent, "source": source}

    # 10. 参数不足引导澄清
    if "利润" in raw or "分析" in raw:
        return {"intent": "clarification", "entities": ent, "reason": "请补充具体商品/SKU、站点或关键参数（如售价与采购成本及币种），避免系统擅自假设。", "source": source}

    return {"intent": "followup", "entities": ent, "source": source}


def _trace_step(name: str, tool: str, status: str, started: float, *, count: int | None = None, cache_hit: bool = False, note: str = "") -> dict[str, Any]:
    return {
        "step": name,
        "tool": tool,
        "status": status,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
        "cache_hit": bool(cache_hit),
        "count": count,
        "note": note,
    }


def _run_model_layer(
    state: dict[str, Any],
    *,
    agent_key: str,
    task_signature: str,
    facts: dict[str, Any],
    allowed_evidence_ids: list[str],
    allowed_numbers: list[Any],
    fallback_summary: str,
    evidence_version: str,
    param_version: str,
    has_reviews: bool = True,
    has_suppliers: bool = True,
    has_real_tickets: bool = True,
    live_enabled: bool = False,
    force_ai_refresh: bool = False,
    ai_analyzer: Callable[[list[dict[str, str]]], Any] | None = None,
    budget: dict[str, Any] | None = None,
    enforce_budget: bool = False,
    max_retries: int = 1,
    timeout: float = 20.0,
) -> tuple[dict[str, Any], bool]:
    """统一走 `ai_gateway.run_agent_ai_analysis` + 分层模型缓存 + 真实状态分类。"""
    model_name = DEFAULT_MODEL_NAME
    ck = _model_cache_key(
        agent_key=agent_key,
        model_name=model_name,
        prompt_version=RUNTIME_PROMPT_VERSION,
        evidence_version=evidence_version,
        param_version=param_version,
        task_signature=task_signature,
    )
    m_cache: dict[str, Any] = state.setdefault("wb_model_cache", {})

    if ai_analyzer is None and not live_enabled:
        st_code = "not_called" if is_live_deepseek_configured() else "unconfigured"
        res = run_agent_ai_analysis(
            agent_key, facts,
            allowed_evidence_ids=allowed_evidence_ids,
            allowed_numbers=allowed_numbers,
            fallback_summary=fallback_summary,
            has_reviews=has_reviews,
            has_suppliers=has_suppliers,
            has_real_tickets=has_real_tickets,
        )
        res["ui_status"] = st_code
        res["ui_status_label"] = AI_STATUS_LABELS[st_code]
        res["cache_hit"] = False
        _append_ai_call_log(state, {
            "at": _now_str(), "agent": agent_key, "mode": "not_called",
            "status": st_code, "cache_hit": False, "evidence_count": len(allowed_evidence_ids),
            "cache_key": ck,
        })
        return res, False

    if ai_analyzer is None and live_enabled and not is_live_deepseek_configured():
        res = {
            "agent": agent_key, "conclusion": fallback_summary, "key_findings": [], "evidence_ids": [],
            "risks": [], "actions": [], "missing_data": ["未配置 DEEPSEEK_API_KEY 或 DPAPI 凭据"],
            "model_called": False, "ai_analyzed": False, "model_status": "not_called",
            "invocation_mode": "unconfigured", "generated_at": _now_str(),
            "degraded_reason": "unconfigured", "ui_status": "unconfigured",
            "ui_status_label": AI_STATUS_LABELS["unconfigured"], "cache_hit": False,
        }
        return res, False

    if not force_ai_refresh and ck in m_cache:
        cached = copy.deepcopy(m_cache[ck])
        cached["cache_hit"] = True
        _append_ai_call_log(state, {
            "at": _now_str(), "agent": agent_key, "mode": cached.get("invocation_mode"),
            "status": cached.get("ui_status"), "cache_hit": True, "evidence_count": len(cached.get("evidence_ids") or []),
            "cache_key": ck,
        })
        return cached, True

    # 授权真实推理时严格禁用自动重试，防止超预算或重复扣费
    effective_retries = 0 if (ai_analyzer is None and live_enabled) else max(0, max_retries)
    attempts = 1 + effective_retries
    res: dict[str, Any] = {}
    elapsed = 0
    for attempt in range(attempts):
        t_ai = time.perf_counter()
        res = run_agent_ai_analysis(
            agent_key, facts,
            allowed_evidence_ids=allowed_evidence_ids,
            allowed_numbers=allowed_numbers,
            fallback_summary=fallback_summary,
            has_reviews=has_reviews,
            has_suppliers=has_suppliers,
            has_real_tickets=has_real_tickets,
            analyzer=ai_analyzer,
            invoke_live=(ai_analyzer is None and live_enabled),
            budget=budget,
            enforce_budget=enforce_budget,
            timeout=timeout,
        )
        elapsed = int((time.perf_counter() - t_ai) * 1000)
        if res.get("model_status") == "ok":
            break
        dr = str(res.get("degraded_reason") or "")
        if "budget_exhausted" in dr or not ("timeout" in dr or "provider_error" in dr) or attempt == attempts - 1:
            break

    if res.get("model_status") == "ok":
        ui_st = "offline_stub_ok" if res.get("invocation_mode") == "offline_stub" else "live_ok"
    elif res.get("model_status") == "degraded":
        ui_st = "rule_fallback" if fallback_summary else "failed"
    else:
        ui_st = "not_called"
    res["ui_status"] = ui_st
    res["ui_status_label"] = AI_STATUS_LABELS[ui_st]
    res["cache_hit"] = False
    res["elapsed_ms"] = elapsed
    res["cache_key"] = ck
    if res.get("model_status") == "ok":
        m_cache[ck] = copy.deepcopy(res)
    _append_ai_call_log(state, {
        "at": _now_str(), "agent": agent_key, "mode": res.get("invocation_mode"),
        "status": ui_st, "cache_hit": False, "elapsed_ms": elapsed,
        "evidence_count": len(res.get("evidence_ids") or []),
        "degraded_reason": res.get("degraded_reason"), "cache_key": ck,
    })
    return res, False


def _next_scheme_id(ctx: dict[str, Any]) -> str:
    n = int(ctx.get("scheme_seq") or 0) + 1
    ctx["scheme_seq"] = n
    return f"SCH-{n:03d}"


def _make_scheme_record(
    ctx: dict[str, Any],
    *,
    status: str,
    origin: str,
    label: str,
    product: str | None,
    marketplace: str,
    mode_tag: str,
    pr: dict[str, Any],
    cost_input: str,
    cost_currency: str,
    cost_usd_exact: str,
    payload_snapshot: dict[str, Any] | None,
    score_result: dict[str, Any] | None = None,
    qty: int | None = None,
    batch_cny: float | None = None,
    supplier_name: str | None = None,
) -> dict[str, Any]:
    sid = _next_scheme_id(ctx)
    ev_ver = hashlib.sha256(
        json.dumps(
            {
                "product": product,
                "mp": marketplace,
                "pver": pr.get("param_version"),
                "score": (score_result or {}).get("total"),
            },
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()[:8]
    return {
        "scheme_id": sid,
        "status": status,  # trial / confirmed / historical / invalidated
        "origin": origin,
        "label": label,
        "product": product,
        "marketplace": marketplace,
        "mode": mode_tag,
        "currency": pr.get("currency") or "USD",
        "sale_price": pr.get("sale_price"),
        "cost_input": cost_input,
        "cost_currency": cost_currency,
        "cost_usd_exact": cost_usd_exact,
        "cost_usd_display": pr.get("purchase_cost"),
        "fees": pr.get("fees"),
        "net": pr.get("net"),
        "margin": pr.get("margin"),
        "margin_ratio_raw": pr.get("margin_ratio_raw"),
        "passes_target": bool(pr.get("passes_target")),
        "is_loss": bool(pr.get("is_loss")),
        "param_version": pr.get("param_version"),
        "evidence_version": ev_ver,
        "score_result": copy.deepcopy(score_result) if score_result else None,
        "profit_result": copy.deepcopy(pr),
        "payload_snapshot": copy.deepcopy(payload_snapshot) if payload_snapshot else None,
        "qty": qty,
        "batch_cny": batch_cny,
        "supplier_name": supplier_name,
        "at": _now_str(),
    }


def _append_scheme(ctx: dict[str, Any], scheme: dict[str, Any]) -> None:
    schemes: list[dict[str, Any]] = list(ctx.get("schemes") or [])
    for prev in schemes:
        if prev.get("status") == "trial":
            prev["status"] = "historical" if prev.get("passes_target") else "invalidated"
    schemes.append(scheme)
    ctx["schemes"] = schemes[-10:]


def _matching_page_payload(ctx: dict[str, Any], page_context: dict[str, Any]) -> dict[str, Any] | None:
    """仅当页面结果的 (商品, 站点, 模式) 与当前会话一致时才允许复用，杜绝跨商品污染。"""
    pp = page_context.get("payload")
    if not isinstance(pp, dict):
        return None
    cur_obj = str(ctx.get("active_object") or "").strip().lower()
    pp_q = str(pp.get("query") or "").strip().lower()
    pp_mp = str(pp.get("mp") or "US").strip().upper()
    pp_mode = str(pp.get("mode") or "mock").strip().lower()
    cur_mp = str(ctx.get("marketplace") or "US").strip().upper()
    cur_mode = str(ctx.get("mode_tag") or "mock").strip().lower()
    if pp_mp != cur_mp or pp_mode != cur_mode:
        return None
    if not cur_obj:
        # 尚未建立会话对象时允许承接当前页面结果（如直接问「怎么采购？」）
        return pp
    if pp_q == cur_obj:
        return pp
    return None


def _rebuild_payload_for_profit(
    base_payload: dict[str, Any] | None,
    pr_new: dict[str, Any],
    *,
    state: dict[str, Any],
    product: str | None,
    marketplace: str,
    mode_tag: str,
    fx_note: str = "",
) -> dict[str, Any]:
    """参数修改后同步重建快照、利润状态、FR-003 提前终止标记与评分（绝不残留旧等级或旧采购建议）。"""
    if isinstance(base_payload, dict):
        np = copy.deepcopy(base_payload)
    else:
        np = {
            "query": product or "参数试算",
            "mp": marketplace,
            "mode": mode_tag,
            "scenario": "nl_trial",
            "degraded": False,
            "updated_at": _now_str(),
            "collected_at": _now_str(),
            "statuses": {k: "unselected" for k in ("market", "trend", "category", "competitor", "review", "keyword", "profit", "supplier", "score")},
            "notes": {},
            "competitors": [],
            "market_stats": {},
            "trend_y": [],
            "trend_labels": [],
            "trend_direction": None,
            "trend_growth": None,
            "suppliers": [],
            "review_insights": None,
            "keywords": {},
            "category_rows": [],
            "evidence_rows": [],
        }

    statuses = dict(np.get("statuses") or {})
    notes = dict(np.get("notes") or {})
    np["profit_result"] = copy.deepcopy(pr_new)
    np["param_version"] = pr_new["param_version"]
    np["target_margin"] = pr_new.get("target_margin_pct", 25.0)
    np["updated_at"] = _now_str()

    # 同步刷新 profit_rows（若存在），避免报告残留旧 $7 / $8 行
    if "profit_rows" in np or True:
        np["profit_rows"] = [
            {"项目": "售价", "金额(USD)": f"${pr_new['sale_price']:.2f}"},
            {"项目": "采购成本", "金额(USD)": f"${pr_new['purchase_cost']:.2f}" + (f"（{fx_note}）" if fx_note else "")},
            {"项目": "平台佣金", "金额(USD)": f"${pr_new['referral']:.2f}"},
            {"项目": "FBA 配送费", "金额(USD)": f"${pr_new['fba']:.2f}"},
            {"项目": "仓储/头程/关税/其他", "金额(USD)": f"${pr_new['storage'] + pr_new['freight'] + pr_new['duty'] + pr_new['other']:.2f}"},
            {"项目": "单件净利润", "金额(USD)": f"-${abs(pr_new['net']):.2f}" if pr_new["net"] < 0 else f"${pr_new['net']:.2f}"},
            {"项目": "净利润率", "金额(USD)": f"{pr_new['margin']:.2f}%"},
        ]

    # 更新 evidence_rows（使用实际键名：结论模块 / 来源 / 证据 / 置信度 / 更新时间），彻底清除旧利润/旧推荐/旧评分证据行
    old_ev_rows = [
        r for r in (np.get("evidence_rows") or [])
        if str(r.get("结论模块") or "") not in {"利润测算", "货源寻源", "综合评分"} and r.get("阶段") != "7. 利润测算"
    ]
    old_ev_rows.append({
        "结论模块": "利润测算",
        "来源": f"calculate_profit（参数版本 {pr_new['param_version']}）",
        "证据": f"售价：{pr_new['sale_price']:.2f} USD；采购成本：{pr_new['purchase_cost']:.2f} USD"
               + (f"（{fx_note}）" if fx_note else "")
               + f"；非采购费用：{pr_new['fees']:.2f} USD；净利：{'-' if pr_new['net'] < 0 else ''}{abs(pr_new['net']):.2f} USD（{pr_new['margin']:.2f}%）",
        "置信度": "High",
        "更新时间": np["updated_at"],
    })
    if not pr_new["passes_target"] or pr_new["is_loss"]:
        old_ev_rows.append({
            "结论模块": "货源寻源",
            "来源": "流程控制 FR-003",
            "证据": "已因利润不达标/亏损提前终止跳过，未生成采购建议或推荐供应商",
            "置信度": "Low",
            "更新时间": np["updated_at"],
        })
        old_ev_rows.append({
            "结论模块": "综合评分",
            "来源": "流程控制 FR-003",
            "证据": "已因利润不达标/亏损提前终止跳过，未保留旧推荐等级",
            "置信度": "Low",
            "更新时间": np["updated_at"],
        })
    np["evidence_rows"] = old_ev_rows

    if not pr_new["passes_target"] or pr_new["is_loss"]:
        reason = (
            f"单件亏损 ${abs(pr_new['net']):.2f}（单件净利 -${abs(pr_new['net']):.2f}，净利率 {pr_new['margin']:.2f}%）"
            if pr_new["is_loss"]
            else f"净利润率 {pr_new['margin']:.2f}% 低于目标线 {pr_new['target_margin_pct']:.0f}%（未舍入阈值判定）"
        )
        np["stopped"] = True
        np["stop_reason"] = f"触发 FR-003 利润拦截：{reason}"
        statuses["profit"] = "stop" if pr_new["is_loss"] else "warn"
        statuses["supplier"] = "skip"
        statuses["score"] = "skip"
        notes["profit"] = np["stop_reason"]
        notes["supplier"] = f"已因 FR-003 提前终止跳过：{reason}，禁止保留旧采购建议。"
        notes["score"] = f"已因 FR-003 提前终止跳过：{reason}，禁止保留旧推荐等级。"
        np["suppliers"] = []
        np["scores"] = []
        np["score_result"] = {
            "status": "skipped_fr003",
            "total": None,
            "grade": None,
            "recommendation": "不建议进入 / 需先调整假设",
            "missing": [np["stop_reason"]],
            "rule_version": SCORING_RULE_VERSION,
        }
    else:
        np["stopped"] = False
        np["stop_reason"] = ""
        statuses["profit"] = "done"
        notes["profit"] = f"参数已更新（版本 {pr_new['param_version']}），利润率 {pr_new['margin']:.2f}% 达标。"
        # 达标时尝试按原始指标重新计算五维评分，绝不保留旧参数下的分数
        if np.get("competitors") and np.get("market_stats") and np.get("trend_y") and np.get("suppliers"):
            auto = compute_auto_five_dim_score(
                market_stats=np.get("market_stats"),
                trend_y=np.get("trend_y"),
                trend_direction=np.get("trend_direction"),
                trend_growth=np.get("trend_growth"),
                trend_source=np.get("trend_source"),
                trend_timeframe=np.get("trend_timeframe"),
                competitors=np.get("competitors"),
                profit_result=pr_new,
                suppliers=np.get("suppliers"),
                fx_rate=REF_FX_RESEARCH,
                collected_at=str(np.get("collected_at") or np["updated_at"]),
            )
            np["score_result"] = auto["score_result"]
            np["scores"] = auto["scores"]
            statuses["score"] = "done" if auto["score_result"].get("status") == "ok" else "warn"
        else:
            np["scores"] = []
            np["score_result"] = {
                "status": "pending_verification",
                "total": None,
                "grade": None,
                "recommendation": "待核实",
                "missing": ["缺少完整五维原始证据（市场/趋势/竞品/供应商）"],
                "rule_version": SCORING_RULE_VERSION,
            }
            if statuses.get("score") == "done":
                statuses["score"] = "warn"

    np["statuses"] = statuses
    np["notes"] = notes
    if product:
        register_research_outcome(state, np)
    return np


def confirm_trial_scheme(state: dict[str, Any], agent_key: str = "research") -> dict[str, Any] | None:
    """用户显式确认最新试算方案：更新已确认方案、页面利润参数与交接注册表，并清旧报告防混用。"""
    ctx = ensure_conversation_ctx(state, agent_key)
    trial = ctx.get("trial_scheme")
    if not isinstance(trial, dict):
        return None
    old_conf = ctx.get("confirmed_scheme")
    if isinstance(old_conf, dict):
        old_conf["status"] = "historical"
    confirmed = copy.deepcopy(trial)
    confirmed["status"] = "confirmed"
    confirmed["confirmed_at"] = _now_str()
    ctx["confirmed_scheme"] = confirmed
    ctx["trial_scheme"] = None
    ctx["pending_report_choice"] = None
    ctx["current_result"] = copy.deepcopy(confirmed.get("payload_snapshot"))
    ctx["param_version"] = confirmed.get("param_version")
    ctx["last_report_md"] = None
    ctx["last_report_name"] = None
    ctx["last_report_scheme_id"] = None

    # 同步页面已确认利润参数（精确 Decimal 保留）
    pr = confirmed.get("profit_result") or {}
    if pr.get("sale_price") is not None:
        state["rs_confirmed_price"] = float(pr["sale_price"])
    exact_cost = Decimal(str(confirmed["cost_usd_exact"])) if confirmed.get("cost_usd_exact") else None
    if exact_cost is not None:
        state["rs_confirmed_cost"] = exact_cost
    if confirmed.get("cost_currency") == "CNY" and confirmed.get("cost_input") is not None:
        state["rs_confirmed_cost_cny"] = Decimal(str(confirmed["cost_input"]))
    else:
        state.pop("rs_confirmed_cost_cny", None)
    state["rs_ignore_stop_key"] = None
    if isinstance(confirmed.get("payload_snapshot"), dict):
        register_research_outcome(state, confirmed["payload_snapshot"])
    return confirmed


def _emit_report_for_scheme(ctx: dict[str, Any], scheme: dict[str, Any], *, note: str) -> tuple[str, str]:
    snap = copy.deepcopy(scheme.get("payload_snapshot"))
    if not isinstance(snap, dict):
        return "当前方案缺少可导出的快照数据，无法生成报告。", ""
    md = build_research_markdown_report(snap)
    header_banner = (
        f"> **报告对应方案**：`{scheme['scheme_id']}`｜状态：**{note}**｜"
        f"参数版本：`{scheme['param_version']}`｜成本：`{scheme['cost_input']} {scheme['cost_currency']}`"
        f"（折算显示 `${scheme['cost_usd_display']:.2f} USD`）｜"
        f"净利：`{'-' if scheme['net'] < 0 else ''}${abs(scheme['net']):.2f} USD`（`{scheme['margin']:.2f}%`）\n\n"
    )
    if md.startswith("# "):
        first_nl = md.find("\n")
        md = md[: first_nl + 1] + "\n" + header_banner + md[first_nl + 1 :].lstrip("\n")
    else:
        md = header_banner + md
    # 复用同参数版本已尝试的模型状态（不重复调用模型），明确区分规则计算、模型成功与模型降级
    matched_ai: dict[str, Any] | None = None
    for m in reversed(ctx.get("messages") or []):
        ar_obj = m.get("ai_result") if isinstance(m, dict) else None
        if (
            isinstance(ar_obj, dict)
            and ar_obj.get("model_called") is True
            and f"PROFIT:{scheme.get('param_version')}" in (m.get("evidence_ids") or [])
        ):
            matched_ai = ar_obj
            break
    if matched_ai is not None:
        meta = matched_ai.get("response_meta") or {}
        usage = meta.get("usage") or {}
        if matched_ai.get("model_status") == "ok":
            mode_lbl = "真实 DeepSeek 推理（AI分析完成）" if matched_ai.get("invocation_mode") == "live_deepseek" else "离线测试桩（非真实模型）"
            ai_lines = [
                "",
                "---",
                "",
                f"## 附录：模型推理解读（{mode_lbl} · 与上方确定性规则计算严格分离）",
                "",
                f"- 模型：`{meta.get('model') or '未知'}`｜HTTP：`{meta.get('http_status') or '—'}`｜调用模式：`{matched_ai.get('invocation_mode')}`",
                f"- 证据引用：`{', '.join(matched_ai.get('evidence_ids') or [])}`｜Token 用量：`prompt={usage.get('prompt_tokens', '未知')}, completion={usage.get('completion_tokens', '未知')}, total={usage.get('total_tokens', '未知')}`",
                f"- **模型结论**：{matched_ai.get('conclusion')}",
            ]
            if matched_ai.get("key_findings"):
                ai_lines.append("- **核心发现**：")
                ai_lines.extend(f"  - {x}" for x in matched_ai["key_findings"])
            if matched_ai.get("risks"):
                ai_lines.append("- **风险提示**：")
                ai_lines.extend(f"  - {x}" for x in matched_ai["risks"])
            if matched_ai.get("actions"):
                ai_lines.append("- **建议行动**：")
                ai_lines.extend(f"  - {x}" for x in matched_ai["actions"])
            if matched_ai.get("missing_data"):
                ai_lines.append("- **缺失数据**：")
                ai_lines.extend(f"  - {x}" for x in matched_ai["missing_data"])
        else:
            md = md.replace(
                "LLM：未调用模型（未配置；报告由确定性规则与已采集证据组装）",
                f"LLM：已尝试调用但降级（模式 `{matched_ai.get('invocation_mode')}`，状态 `{matched_ai.get('ui_status_label') or matched_ai.get('model_status')}`，原因 `{matched_ai.get('degraded_reason') or '未知'}`；未使用模型结论，报告仅含确定性规则结果）",
            )
            ai_lines = [
                "",
                "---",
                "",
                "## 附录：模型调用状态（未成功 · 已安全降级为规则结果）",
                "",
                f"- 调用模式：`{matched_ai.get('invocation_mode')}`｜状态：`{matched_ai.get('ui_status_label') or '规则降级'}`｜耗时：`{matched_ai.get('elapsed_ms', '未知')} ms`",
                f"- 失败/降级原因：`{matched_ai.get('degraded_reason') or '未知'}`",
                f"- Token 用量：`未知`（未收到完整响应；HTTP `{meta.get('http_status') or '无'}`）",
                "- 说明：已按规则降级保留确定性试算结果，**绝不将规则降级冒充为模型调用成功**。",
            ]
        md = md.rstrip() + "\n" + "\n".join(ai_lines) + "\n"

    tag = "stopped" if snap.get("stopped") else ("trial" if scheme.get("status") == "trial" else "ok")
    fname = f"agent_report_{snap.get('query', 'research')}_{snap.get('mp', 'US')}_{tag}_{scheme['param_version']}.md"
    ctx["last_report_md"] = md
    ctx["last_report_name"] = fname
    ctx["last_report_scheme_id"] = scheme["scheme_id"]
    ctx["pending_report_choice"] = None
    reply = (
        f"已基于 **{note}**（方案 `{scheme['scheme_id']}`，参数版本 `{scheme['param_version']}`，"
        f"成本 **{scheme['cost_input']} {scheme['cost_currency']}** / 净利 **{'-' if scheme['net'] < 0 else ''}${abs(scheme['net']):.2f} USD** / 净利率 **{scheme['margin']:.2f}%**）"
        f"生成报告：**{fname}**（未重复采集；"
        + ("因已触发 FR-003 提前终止，本报告为阶段报告且不含旧推荐等级或采购建议）。" if snap.get("stopped") else "可在下方预览或下载）。")
    )
    return reply, fname


def generate_report_from_choice(state: dict[str, Any], choice: str, agent_key: str = "research") -> str | None:
    """UI 按钮入口：明确选择用最新试算方案还是原已确认方案生成报告。"""
    ctx = ensure_conversation_ctx(state, agent_key)
    target = ctx.get("trial_scheme") if choice == "latest" else ctx.get("confirmed_scheme")
    if not isinstance(target, dict):
        return None
    note = "最新试算方案（待页面确认）" if choice == "latest" else "原已确认方案（未含未确认试算）"
    reply, _ = _emit_report_for_scheme(ctx, target, note=note)
    ctx["messages"].append({
        "role": "assistant",
        "text": reply,
        "intent": "report",
        "intent_label": INTENT_LABELS["report"],
        "ai_status": "not_called",
        "ai_status_label": AI_STATUS_LABELS["not_called"],
        "evidence_ids": [f"REPORT:{target.get('param_version')}"],
        "trace": [_trace_step("按用户选择生成报告", "build_research_markdown_report", "ok", time.perf_counter(), cache_hit=True, note=f"{target['scheme_id']} ({choice})")],
        "handoff": None,
        "at": _now_str(),
    })
    return reply


def _qna_answer(text: str) -> str:
    low = text.lower()
    if "fba" in low:
        return "FBA（Fulfillment by Amazon）是亚马逊提供的仓储与履约配送服务：卖家先将货物发往亚马逊仓库，出单后由平台完成拣货、发货与基础售后。测算单件利润时常需计入佣金、FBA 配送费、仓储费、头程与关税。"
    if "acos" in low or "roas" in low:
        return "ACOS = 总广告花费 ÷ 总归因销售额（越低通常代表广告占比越小）；ROAS = 总归因销售额 ÷ 总广告花费（互为倒数）。多条记录汇总必须按总花费÷总销售额加权计算，绝不可直接对行百分比取平均。"
    if "moq" in low:
        return "MOQ（Minimum Order Quantity）是供应商最低起订量。即使阶梯报价表出现低门槛区间，只要采购数量低于 MOQ 也不能直接按该单价下单或估算。"
    if "asin" in low:
        return "ASIN（Amazon Standard Identification Number）是亚马逊 10 位商品唯一标识码，**不可与内部 ERP SKU 混用**。"
    return "本问题属于通用知识问答，未触发外部爬虫或完整业务流程。如需针对具体商品/SKU 测算，请补充商品名称、站点及关键参数。"


def _handle_research_turn(
    state: dict[str, Any],
    ctx: dict[str, Any],
    user_text: str,
    intent_res: dict[str, Any],
    trace: list[dict[str, Any]],
    page_context: dict[str, Any],
) -> tuple[str, list[str], list[Any], dict[str, Any] | None, bool, bool, str]:
    intent = intent_res["intent"]
    ent = intent_res["entities"]
    cur_mode = str(page_context.get("mode_tag") or ctx.get("mode_tag") or "mock")
    if cur_mode != ctx.get("mode_tag"):
        reset_active_product_ctx(ctx, new_product=None, new_mp=ent.get("marketplace") or "US", new_mode=cur_mode, archive=True)

    # 先处理站点 / 商品切换（彻底隔离原商品结果与方案，防止串用 $30/$7！）
    new_mp = ent.get("marketplace")
    if new_mp and ctx.get("marketplace") and new_mp != ctx.get("marketplace"):
        reset_active_product_ctx(ctx, new_product=ent.get("product") or ctx.get("active_object"), new_mp=new_mp, new_mode=cur_mode, archive=True)
    elif new_mp:
        ctx["marketplace"] = new_mp

    if ent.get("product"):
        new_p = ent["product"]
        if ctx.get("active_object") and ctx["active_object"].strip().lower() != new_p.strip().lower():
            reset_active_product_ctx(ctx, new_product=new_p, new_mp=ctx.get("marketplace") or "US", new_mode=cur_mode, archive=True)
        elif not ctx.get("active_object"):
            ctx["active_object"] = new_p

    # 严格按 (商品, 站点, 模式) 匹配页面结果，杜绝跨商品回流旧 payload
    page_payload = _matching_page_payload(ctx, page_context)
    ctx_payload = ctx.get("current_result")
    active_trial = ctx.get("trial_scheme")
    if isinstance(active_trial, dict) and isinstance(active_trial.get("payload_snapshot"), dict):
        payload = active_trial["payload_snapshot"]
    elif isinstance(ctx_payload, dict) and (
        not ctx.get("active_object")
        or str(ctx_payload.get("query") or "").strip().lower() == str(ctx.get("active_object") or "").strip().lower()
    ):
        payload = ctx_payload
    else:
        payload = page_payload

    data_source = str(page_context.get("data_source") or ctx.get("data_source") or "本地演示样例")
    has_reviews = bool(payload and payload.get("review_insights"))
    has_suppliers = bool(payload and payload.get("suppliers"))

    # 1. 普通问答：零工具调用
    if intent == "general_qna":
        return _qna_answer(user_text), ["KB:general_concept"], [], None, False, False, data_source

    # 2. 跨模块：选品 → 供应链
    if intent == "cross_module" and intent_res.get("target_agent") == "supply_chain":
        t0 = time.perf_counter()
        if not payload or payload.get("stopped"):
            msg = "当前选品结果缺失或已按 FR-003 提前终止，禁止交接供应链补货；请先调整成本/价格并确认达标。"
            trace.append(_trace_step("跨模块交接校验", "validate_handoff", "blocked", t0, note=msg))
            return msg, ["GATE:FR-003"], [], None, has_reviews, has_suppliers, data_source
        pr = payload.get("profit_result") or {}
        if not pr.get("passes_target"):
            msg = f"当前净利润率 {pr.get('margin', '待核实')}% 未达目标线，禁止推进采购草稿。"
            trace.append(_trace_step("跨模块交接校验", "validate_handoff", "blocked", t0, note=msg))
            return msg, [f"PROFIT:{pr.get('param_version', 'none')}"], [], None, has_reviews, has_suppliers, data_source
        top_sup = (payload.get("suppliers") or [None])[0]
        compat = find_compatible_skus((top_sup or {}).get("spec")) if top_sup else []
        trace.append(_trace_step("跨模块交接准备", "find_compatible_skus", "ok", t0, count=len(compat), note=f"兼容 SKU: {compat or ['待人工确认']}"))
        sup_info = f"候选供应商 **{top_sup['name']}**（规格：{(top_sup.get('spec') or '待核实')}，兼容 SKU：{'、'.join(compat) or '需人工核验'}）" if top_sup else "尚未确认供应商（须在供应链页人工选择）"
        msg = (
            f"选品结果有效（参数版本 `{pr.get('param_version')}`，最高采购上限 **${pr.get('max_purchase_price', 0):.2f} USD**）。\n"
            f"{sup_info}。已生成跨模块交接摘要，点击下方按钮前往「供应链与补货」人工核验规格并确认绑定（不会自动绑定不兼容 SKU）。"
        )
        handoff = {"target_page": "supply_chain", "label": "前往「供应链与补货」核验采购", "compatible_skus": compat}
        return msg, [f"PROFIT:{pr.get('param_version')}"], [pr.get("max_purchase_price")], handoff, has_reviews, has_suppliers, data_source

    # 3. 单纯趋势查询
    if intent == "single_tool" and intent_res.get("dimension") == "trend":
        t0 = time.perf_counter()
        csv_data = page_context.get("trends_csv_data")
        if csv_data and csv_data.get("data") and page_payload is not None:
            pts = csv_data["data"]
            tf = csv_data.get("timeframe") or f"{pts[0]['date']}..{pts[-1]['date']}"
            trace.append(_trace_step("读取已导入 CSV 趋势", "trends_csv", "ok", t0, count=len(pts), cache_hit=False, note=f"digest={csv_data.get('content_digest', '—')}"))
            msg = (
                f"已复用当前商品 **{ctx['active_object']}（{ctx['marketplace']}）** 的 Google Trends 官方 CSV（**导入非实时 · 不代表销量**）：\n"
                f"- 周期：{tf}（共 **{len(pts)}** 周）\n- 方向：**{csv_data.get('direction') or '待核实'}**\n"
                f"- 内容摘要：`{csv_data.get('content_digest', '—')}`（同名不同内容自动重算）"
            )
            return msg, [f"CSV:{csv_data.get('content_digest', 'unknown')}"], [len(pts)], None, has_reviews, has_suppliers, "Google Trends CSV 导入（非实时）"
        if payload and payload.get("trend_y"):
            trace.append(_trace_step("复用当前趋势结果", "session_trend", "ok", t0, count=len(payload["trend_y"]), cache_hit=True))
            msg = (
                f"已复用 **{ctx['active_object']}（{ctx['marketplace']}）** 的趋势数据（未重复采集）：\n"
                f"- 方向：**{payload.get('trend_direction') or '待核实'}**\n- 增长口径：{payload.get('trend_growth') or '待核实'}\n"
                f"- 注：搜索热度为相对指数，不等同实际销量。"
            )
            return msg, ["TREND:current"], [], None, has_reviews, has_suppliers, data_source
        trace.append(_trace_step("检查趋势数据源", "trend_lookup", "warn", t0, note="无可用趋势数据"))
        return f"当前没有 **{ctx.get('active_object') or '该商品'}** 的有效趋势数据，请先上传 Google Trends CSV 或在选品页执行趋势采集（未填入模拟趋势）。", [], [], None, has_reviews, has_suppliers, data_source

    # 4. 利润试算 / 参数变更（完整 Decimal 精度 + 禁止跨商品套用默认 $30/$7 + 禁止未经确认擅选供应商）
    if intent in {"single_tool", "param_update"} or (intent == "followup" and any(k in user_text for k in ("利润", "赚", "是否达到", "是否达标", "目标"))):
        t0 = time.perf_counter()
        base_conf = dict(ctx.get("confirmed_params") or {})
        base_pr = (payload or {}).get("profit_result") or {}
        has_any_new_param = any(k in ent for k in ("price_usd", "price_cny", "cost_usd", "cost_cny", "qty"))

        # 若无当前商品有效数据、无本会话已确认参数，且本次未给齐参数 → 主动追问，绝不套用默认 $30/$7！
        if not has_any_new_param and not base_conf and not base_pr:
            trace.append(_trace_step("校验商品数据隔离", "isolation_guard", "blocked", t0, note=f"{ctx.get('active_object')} 无有效数据"))
            return (
                f"当前商品 **{ctx.get('active_object') or '未指定'}（{ctx.get('marketplace') or 'US'}）** 尚无有效调研数据，也未录入售价与采购成本（已隔离其他商品历史结果，不会套用默认 $30/$7）。\n"
                "请补充售价与采购成本（含币种，例如：`售价29.99美元，采购成本52元人民币`），或先在页面上方切换关键词并点击「开始分析」。",
                [], [], None, False, False, "未获取数据（已隔离）",
            )

        # 纯追问「现在是否达到 25% 利润目标？」直接汇报当前最新方案结果（不重复覆盖）
        if not has_any_new_param and any(k in user_text for k in ("是否达到", "是否达标", "达到")) and base_pr.get("status") == "ok":
            trace.append(_trace_step("读取当前方案阈值判定", "check_target_margin", "ok", t0, count=1, note=f"ver={base_pr['param_version']}"))
            status_lbl = "达标" if base_pr["passes_target"] else "不达标"
            scheme_tag = (
                f"最新试算方案 `{active_trial['scheme_id']}`（未确认）"
                if isinstance(active_trial, dict)
                else f"当前方案（版本 `{base_pr['param_version']}`）"
            )
            msg = (
                f"按 {scheme_tag}（参数版本 `{base_pr['param_version']}`）未舍入 Decimal 阈值判定：\n"
                f"- 售价：**${base_pr['sale_price']:.2f} USD**｜采购成本显示：**${base_pr['purchase_cost']:.2f} USD**｜非采购费用：**${base_pr['fees']:.2f} USD**\n"
                f"- 单件净利润：**{'-' if base_pr['net'] < 0 else ''}${abs(base_pr['net']):.2f} USD**｜净利润率：**{base_pr['margin']:.2f}%**\n"
                f"- 对照目标线 **{base_pr['target_margin_pct']:.0f}%**：**{status_lbl}**"
                + ("（未舍入比例高于目标线）。" if base_pr["passes_target"] else "（已按 FR-003 拦截，未舍入比例低于目标线）。")
            )
            return msg, [f"PROFIT:{base_pr['param_version']}"], [base_pr["sale_price"], base_pr["purchase_cost"], base_pr["fees"], base_pr["net"], base_pr["margin"], base_pr["target_margin_pct"]], None, has_reviews, has_suppliers, data_source

        # 解析售价（支持 USD / CNY）
        sale_p_dec: Decimal | None = None
        if ent.get("price_usd") is not None:
            sale_p_dec = Decimal(str(ent["price_usd"]))
        elif ent.get("price_cny") is not None:
            sale_p_dec = Decimal(str(ent["price_cny"])) / REF_FX_RESEARCH
        elif base_conf.get("price_usd_exact") is not None:
            sale_p_dec = Decimal(str(base_conf["price_usd_exact"]))
        elif base_conf.get("price_usd") is not None:
            sale_p_dec = Decimal(str(base_conf["price_usd"]))
        elif base_pr.get("sale_price") is not None:
            sale_p_dec = Decimal(str(base_pr["sale_price"]))

        # 解析采购成本（严格保持币种与完整 Decimal 精度）
        cost_usd_exact: Decimal | None = None
        cost_cny: Decimal | None = None
        cost_currency = "USD"
        cost_input_str = ""
        if ent.get("cost_usd") is not None:
            cost_usd_exact = Decimal(str(ent["cost_usd"]))
            cost_currency = "USD"
            cost_input_str = str(cost_usd_exact)
        elif ent.get("cost_cny") is not None:
            cost_cny = Decimal(str(ent["cost_cny"]))
            cost_currency = "CNY"
            cost_input_str = str(cost_cny)
        elif base_conf.get("cost_currency") == "CNY" and base_conf.get("cost_cny") is not None:
            cost_cny = Decimal(str(base_conf["cost_cny"]))
            cost_currency = "CNY"
            cost_input_str = str(cost_cny)
        elif base_conf.get("cost_usd_exact") is not None:
            cost_usd_exact = Decimal(str(base_conf["cost_usd_exact"]))
            cost_currency = "USD"
            cost_input_str = str(cost_usd_exact)
        elif base_pr.get("purchase_cost") is not None:
            cost_usd_exact = Decimal(str(base_pr["purchase_cost"]))
            cost_currency = "USD"
            cost_input_str = str(cost_usd_exact)

        qty_req = ent.get("qty")
        sup = ctx.get("selected_supplier")  # 绝不擅自回退 suppliers[0]！

        if qty_req is not None and not isinstance(sup, dict):
            trace.append(_trace_step("校验供应商确认状态", "supplier_check", "blocked", t0, note="无已确认供应商"))
            return "尚未确认具体供应商及其阶梯报价表，不能擅自选定单价。请先在页面「货源寻源」点击确认一家供应商，或直接补充目标数量对应的单价与币种。", [], [], None, has_reviews, has_suppliers, data_source

        tier_note = ""
        first_batch_cny: Decimal | None = None
        sup_name = None
        if qty_req is not None and isinstance(sup, dict):
            sup_name = sup.get("name")
            pr_tier = resolve_supplier_moq_pricing(sup, qty=int(qty_req))
            trace.append(_trace_step("重匹配阶梯报价", "resolve_supplier_moq_pricing", "ok" if pr_tier["applicable_unit_price"] is not None else "warn", t0, count=1, note=pr_tier["basis"]))
            if pr_tier["applicable_unit_price"] is None:
                return f"无法按 **{qty_req} 件** 报价：{pr_tier['basis']}。", [f"SUPPLIER:{sup_name}"], [], None, has_reviews, has_suppliers, data_source
            if (pr_tier.get("currency") or "CNY").upper() == "CNY":
                cost_cny = Decimal(str(pr_tier["applicable_unit_price"]))
                cost_usd_exact = None
                cost_currency = "CNY"
                cost_input_str = str(cost_cny)
                first_batch_cny = Decimal(str(pr_tier["first_batch_amount"]))
                tier_note = f"（已按已确认供应商 **{sup_name}** {qty_req} 件重匹配阶梯：**¥{cost_cny:.2f} CNY/件**，本批货款 **¥{first_batch_cny:,.2f} CNY**）"
            else:
                cost_usd_exact = Decimal(str(pr_tier["applicable_unit_price"]))
                cost_cny = None
                cost_currency = "USD"
                cost_input_str = str(cost_usd_exact)
                tier_note = f"（已按已确认供应商 **{sup_name}** {qty_req} 件重匹配阶梯：**${cost_usd_exact:.2f} USD/件**）"

        if sale_p_dec is None or (cost_usd_exact is None and cost_cny is None):
            trace.append(_trace_step("校验利润参数", "param_check", "warn", t0, note="缺少售价或采购成本"))
            return "缺少必要参数（售价或采购成本），请补充后再试算（例如：`售价29.99美元，采购成本52元人民币`）。", [], [], None, has_reviews, has_suppliers, data_source

        fx_note = ""
        if cost_cny is not None:
            # 严禁在计算前对换算结果做 _q2 四舍五入！保留完整 Decimal 精度传入 compute_research_profit
            cost_usd_exact = cost_cny / REF_FX_RESEARCH
            fx_note = f"¥{cost_cny:.2f} CNY ÷ {REF_FX_RESEARCH}（非结算参考汇率，内部保留完整 Decimal 精度）≈ ${_q2(cost_usd_exact):.2f} USD"
        assert cost_usd_exact is not None

        tier_name = str((base_pr.get("params") or {}).get("tier") or "大号标准件 (1~3 lb)")
        pr_new = compute_research_profit(
            sale_price=sale_p_dec,
            purchase_cost=cost_usd_exact,
            tier=tier_name,
            storage_fee=base_conf.get("storage_fee", "0.50"),
            freight_fee=base_conf.get("freight_fee", "3.50"),
            duty_fee=base_conf.get("duty_fee", "1.00"),
            other_fee=base_conf.get("other_fee", "0.00"),
            currency="USD",
            target_margin_pct=base_conf.get("target_margin_pct", 25.0),
        )
        trace.append(_trace_step("确定性利润计算（Decimal 高精度）", "calculate_profit", "ok", t0, count=1, note=f"param_version={pr_new['param_version']}"))

        # 更新会话参数（明确区分假设来源）
        is_assumption = (payload is None)
        ctx["confirmed_params"] = {
            **base_conf,
            "price_usd": str(_q2(sale_p_dec)),
            "price_usd_exact": format(sale_p_dec.normalize(), "f"),
            "cost_usd": str(_q2(cost_usd_exact)),
            "cost_usd_exact": format(cost_usd_exact, "f"),
            "cost_cny": str(cost_cny) if cost_cny is not None else None,
            "cost_currency": cost_currency,
            "qty": int(qty_req) if qty_req else base_conf.get("qty"),
        }
        ctx["param_version"] = pr_new["param_version"]
        ctx["analyzed_at"] = _now_str()

        # 若为基于现有调研结果的变更或新参数试算：同步重建快照、失效旧评分/旧报告/旧交接
        new_snap = _rebuild_payload_for_profit(
            payload,
            pr_new,
            state=state,
            product=ctx.get("active_object"),
            marketplace=ctx.get("marketplace") or "US",
            mode_tag=cur_mode,
            fx_note=fx_note,
        )
        ctx["current_result"] = new_snap

        scheme_lbl = (
            f"{ctx.get('active_object') or '参数试算'} | ${pr_new['sale_price']:.2f} | "
            + (f"¥{cost_cny:.2f} CNY" if cost_cny is not None else f"${_q2(cost_usd_exact):.2f} USD")
            + (f" | {qty_req}件" if qty_req else "")
        )
        is_changed_from_conf = (
            not isinstance(ctx.get("confirmed_scheme"), dict)
            or ctx["confirmed_scheme"].get("param_version") != pr_new["param_version"]
        )
        scheme_rec = _make_scheme_record(
            ctx,
            status="trial" if is_changed_from_conf else "confirmed",
            origin="nl_assumption" if is_assumption else "nl_param_update",
            label=scheme_lbl,
            product=ctx.get("active_object"),
            marketplace=ctx.get("marketplace") or "US",
            mode_tag=cur_mode,
            pr=pr_new,
            cost_input=cost_input_str,
            cost_currency=cost_currency,
            cost_usd_exact=format(cost_usd_exact, "f"),
            payload_snapshot=new_snap,
            score_result=new_snap.get("score_result"),
            qty=int(qty_req) if qty_req else None,
            batch_cny=float(first_batch_cny) if first_batch_cny is not None else None,
            supplier_name=sup_name,
        )
        _append_scheme(ctx, scheme_rec)
        if is_changed_from_conf:
            ctx["trial_scheme"] = scheme_rec
            ctx["pending_report_choice"] = None
            # 清除旧报告，绝不让旧报告冒充当前结果
            ctx["last_report_md"] = None
            ctx["last_report_name"] = None
            ctx["last_report_scheme_id"] = None
        else:
            ctx["confirmed_scheme"] = scheme_rec

        ev_id = f"PROFIT:{pr_new['param_version']}"
        total_cost_d = Decimal(str(pr_new["purchase_cost"])) + Decimal(str(pr_new["fees"]))
        nums = [
            pr_new["sale_price"], pr_new["purchase_cost"], pr_new["fees"],
            pr_new["net"], abs(pr_new["net"]),
            pr_new["margin"], abs(pr_new["margin"]),
            pr_new["max_purchase_price"], pr_new["target_margin_pct"],
            pr_new.get("referral"), pr_new.get("fba"), pr_new.get("storage"),
            pr_new.get("freight"), pr_new.get("duty"), pr_new.get("other"),
            pr_new.get("target_profit"), pr_new.get("max_purchase_cny"),
            float(total_cost_d),
        ]
        if pr_new.get("max_purchase_price") is not None:
            nums.append(float(abs(Decimal(str(pr_new["purchase_cost"])) - Decimal(str(pr_new["max_purchase_price"])))))
        tm_ratio = Decimal(str(pr_new["target_margin_pct"])) / Decimal("100")
        if Decimal("0") <= tm_ratio < Decimal("1"):
            nums.append(float(_q2(total_cost_d / (Decimal("1") - tm_ratio))))
        if cost_cny is not None:
            nums.append(float(cost_cny))
        if first_batch_cny is not None:
            nums.append(float(first_batch_cny))
        nums = [n for n in nums if n is not None]
        net_str = f"-${abs(pr_new['net']):.2f}" if pr_new["net"] < 0 else f"${pr_new['net']:.2f}"
        verdict = (
            "亏损（已按 FR-003 拦截，旧评分与旧采购建议已失效）"
            if pr_new["is_loss"]
            else ("达标" if pr_new["passes_target"] else "不达标（已按 FR-003 拦截，旧评分与旧采购建议已失效）")
        )
        assumption_note = "\n- 来源说明：**假设参数试算**（当前商品暂无采集调研数据，非实盘结论）。" if is_assumption else ""
        lines = [
            f"已完成确定性利润试算（方案 `{scheme_rec['scheme_id']}`，参数版本 `{pr_new['param_version']}`"
            + ("，**待页面确认**" if is_changed_from_conf else "") + f"）{tier_note}：",
            f"- 售价：**${pr_new['sale_price']:.2f} USD**｜采购成本：**${pr_new['purchase_cost']:.2f} USD**" + (f"（{fx_note}）" if fx_note else ""),
            f"- 非采购费用：**${pr_new['fees']:.2f} USD**（佣金 ${pr_new['referral']:.2f} + FBA ${pr_new['fba']:.2f} + 仓储 ${pr_new['storage']:.2f} + 头程 ${pr_new['freight']:.2f} + 关税 ${pr_new['duty']:.2f} + 其他 ${pr_new['other']:.2f}）",
            f"- 单件净利润：**{net_str} USD**（净利润率 **{pr_new['margin']:.2f}%**，**{verdict}**）",
            f"- 最高可接受采购价：**${pr_new['max_purchase_price']:.2f} USD**（参考汇率 {REF_FX_RESEARCH}，精确值 ¥{pr_new.get('max_purchase_cny_exact') or pr_new['max_purchase_cny']} → 向下取整 **¥{pr_new['max_purchase_cny']:.2f} CNY**，确保不跌破目标线）",
            f"- 注：默认使用选品假设费用（仓储 $0.50 / 头程 $3.50 / 关税 $1.00），如有实盘请修改后重算。{assumption_note}",
        ]
        if is_changed_from_conf:
            lines.append("- 已同步使旧报告与旧交接失效；如需同步至页面利润计算器/报告/审批，请点击下方「确认并应用最新试算方案到页面」。")
        return "\n".join(lines), [ev_id], nums, None, has_reviews, has_suppliers, data_source

    # 5. 方案对比（基于本会话冻结方案，严格不跨商品混比）
    if intent == "compare":
        t0 = time.perf_counter()
        schemes = [s for s in (ctx.get("schemes") or []) if not ctx.get("active_object") or s.get("product") == ctx.get("active_object")]
        if len(schemes) < 2:
            trace.append(_trace_step("检查历史方案", "compare_schemes", "warn", t0, count=len(schemes)))
            return f"当前商品仅保存 {len(schemes)} 份方案，请先调整一次成本或采购数量后再进行对比（不混比其他商品历史方案）。", [], [], None, has_reviews, has_suppliers, data_source
        a, b = schemes[-2], schemes[-1]
        d_net = round(float(b["net"]) - float(a["net"]), 2)
        d_mar = round(float(b["margin"]) - float(a["margin"]), 2)
        trace.append(_trace_step("对比两份历史方案", "compare_schemes", "ok", t0, count=2))
        a_net_s = f"-${abs(a['net']):.2f}" if a["net"] < 0 else f"${a['net']:.2f}"
        b_net_s = f"-${abs(b['net']):.2f}" if b["net"] < 0 else f"${b['net']:.2f}"
        msg = (
            f"**方案对比（{ctx.get('active_object') or '试算'} · 基于本会话冻结快照）**：\n"
            f"- 方案 A `{a['scheme_id']}`（{a['label']}，状态 `{a['status']}`）：净利 **{a_net_s}**（**{a['margin']:.2f}%**）\n"
            f"- 方案 B `{b['scheme_id']}`（{b['label']}，状态 `{b['status']}`）：净利 **{b_net_s}**（**{b['margin']:.2f}%**）\n"
            f"- 变化：单件净利 **{d_net:+.2f} USD**｜净利率 **{d_mar:+.2f}%**"
            + (f"｜本批货款 ¥{b['batch_cny']:,.2f} CNY" if b.get("batch_cny") is not None else "")
        )
        return msg, [f"PROFIT:{a['param_version']}", f"PROFIT:{b['param_version']}"], [a["net"], b["net"], a["margin"], b["margin"], d_net, d_mar], None, has_reviews, has_suppliers, data_source

    # 6. 生成报告（未确认试算前明确提示选择；严禁旧报告冒充新结果；无数据商品拒绝串用旧报告）
    if intent == "report":
        t0 = time.perf_counter()
        rep_choice = intent_res.get("report_choice") or "auto"
        trial = ctx.get("trial_scheme")
        conf = ctx.get("confirmed_scheme")

        if isinstance(trial, dict) and isinstance(conf, dict) and trial.get("param_version") != conf.get("param_version"):
            if rep_choice == "latest":
                reply, fname = _emit_report_for_scheme(ctx, trial, note="最新试算方案（待页面确认）")
                trace.append(_trace_step("生成最新试算方案报告", "build_research_markdown_report", "ok", t0, cache_hit=True, note=f"{trial['scheme_id']} / {fname}"))
                return reply, [f"REPORT:{trial['param_version']}"], [], None, has_reviews, has_suppliers, data_source
            if rep_choice == "confirmed":
                reply, fname = _emit_report_for_scheme(ctx, conf, note="原已确认方案（未含未确认试算）")
                trace.append(_trace_step("生成原已确认方案报告", "build_research_markdown_report", "ok", t0, cache_hit=True, note=f"{conf['scheme_id']} / {fname}"))
                return reply, [f"REPORT:{conf['param_version']}"], [], None, has_reviews, has_suppliers, data_source
            # auto → 明确提示选择，严禁静默拿旧 $7 报告冒充当前结果！
            ctx["pending_report_choice"] = {"trial_id": trial["scheme_id"], "confirmed_id": conf["scheme_id"]}
            ctx["last_report_md"] = None
            ctx["last_report_name"] = None
            ctx["last_report_scheme_id"] = None
            t_net = f"-${abs(trial['net']):.2f}" if trial["net"] < 0 else f"${trial['net']:.2f}"
            c_net = f"-${abs(conf['net']):.2f}" if conf["net"] < 0 else f"${conf['net']:.2f}"
            trace.append(_trace_step("拦截未确认试算报告生成", "report_choice_guard", "warn", t0, note=f"{trial['scheme_id']} vs {conf['scheme_id']}"))
            msg = (
                "检测到你存在**尚未确认的最新试算方案**，为避免用旧报告冒充当前结果，暂未生成文件，请明确选择：\n"
                f"1. **最新试算方案 `{trial['scheme_id']}`**（版本 `{trial['param_version']}`）：成本 **{trial['cost_input']} {trial['cost_currency']}**（`${trial['cost_usd_display']:.2f} USD`），净利 **{t_net} USD**（**{trial['margin']:.2f}%**，{'达标' if trial['passes_target'] else 'FR-003 拦截/不达标'}）\n"
                f"2. **原已确认方案 `{conf['scheme_id']}`**（版本 `{conf['param_version']}`）：成本 **{conf['cost_input']} {conf['cost_currency']}**（`${conf['cost_usd_display']:.2f} USD`），净利 **{c_net} USD**（**{conf['margin']:.2f}%**）\n"
                "请点击下方对应按钮（或直接回复「使用最新方案生成报告」/「使用原已确认方案生成报告」）。"
            )
            return msg, [f"PROFIT:{trial['param_version']}", f"PROFIT:{conf['param_version']}"], [trial["net"], trial["margin"], conf["net"], conf["margin"]], None, has_reviews, has_suppliers, data_source

        if isinstance(trial, dict):
            reply, fname = _emit_report_for_scheme(ctx, trial, note="最新试算方案（待页面确认）")
            trace.append(_trace_step("生成最新试算方案报告", "build_research_markdown_report", "ok", t0, cache_hit=True, note=f"{trial['scheme_id']} / {fname}"))
            return reply, [f"REPORT:{trial['param_version']}"], [], None, has_reviews, has_suppliers, data_source

        if isinstance(conf, dict):
            reply, fname = _emit_report_for_scheme(ctx, conf, note="已确认方案")
            trace.append(_trace_step("生成已确认方案报告", "build_research_markdown_report", "ok", t0, cache_hit=True, note=f"{conf['scheme_id']} / {fname}"))
            return reply, [f"REPORT:{conf['param_version']}"], [], None, has_reviews, has_suppliers, data_source

        if not payload:
            trace.append(_trace_step("检查可导出结果", "report_check", "warn", t0, note=f"{ctx.get('active_object')} 无有效数据"))
            return (
                f"当前商品 **{ctx.get('active_object') or '未指定'}** 尚无有效调研数据或已确认试算参数，无法生成报告（已隔离其他商品历史结果）。"
                "请先在页面上方切换关键词点击「开始分析」，或补充售价与采购成本进行试算。",
                [], [], None, False, False, "未获取数据（已隔离）",
            )

        md = build_research_markdown_report(payload)
        fname = f"agent_report_{payload.get('query', 'research')}_{payload.get('mp', 'US')}_{payload.get('param_version') or 'v0'}.md"
        ctx["last_report_md"] = md
        ctx["last_report_name"] = fname
        trace.append(_trace_step("生成十章 Markdown 报告", "build_research_markdown_report", "ok", t0, count=len(md), cache_hit=True))
        return f"已基于当前已确认结果（未重复采集，参数版本 `{payload.get('param_version') or '—'}`）生成报告：**{fname}**，可在下方预览或下载。", [f"REPORT:{payload.get('param_version') or 'v0'}"], [], None, has_reviews, has_suppliers, data_source

    # 7. 完整分析 / 切换商品 / 风险追问
    if payload and intent == "full_analysis":
        ctx["page_result"] = copy.deepcopy(payload)
        ctx["current_result"] = copy.deepcopy(payload)
        ctx["active_object"] = payload.get("query") or ctx.get("active_object")
        ctx["marketplace"] = payload.get("mp") or ctx.get("marketplace")
        pr0 = payload.get("profit_result") or {}
        if pr0.get("status") == "ok":
            ctx["param_version"] = pr0.get("param_version")
            if not ctx.get("confirmed_scheme"):
                base_sc = _make_scheme_record(
                    ctx,
                    status="confirmed",
                    origin="page_original",
                    label=f"{ctx['active_object']} 初始已确认 | ${pr0['sale_price']:.2f} | 成本${pr0['purchase_cost']:.2f}",
                    product=ctx["active_object"],
                    marketplace=ctx["marketplace"],
                    mode_tag=cur_mode,
                    pr=pr0,
                    cost_input=str(pr0["purchase_cost"]),
                    cost_currency="USD",
                    cost_usd_exact=str(pr0["purchase_cost"]),
                    payload_snapshot=payload,
                    score_result=payload.get("score_result"),
                )
                ctx["confirmed_scheme"] = base_sc
                if not ctx.get("schemes"):
                    ctx["schemes"] = [base_sc]

    t0 = time.perf_counter()
    if payload:
        pr = payload.get("profit_result") or {}
        sr = payload.get("score_result") or {}
        risks: list[str] = []
        ev_refs: list[str] = []
        if payload.get("trend_direction") == "下行":
            risks.append(f"趋势风险：热度持续下行（{payload.get('trend_growth') or '待核实'}），触发规则 9.1.1 警示。")
            ev_refs.append("TREND:current")
        if pr.get("status") == "ok":
            ev_refs.append(f"PROFIT:{pr.get('param_version')}")
            if not pr.get("passes_target"):
                risks.append(f"利润风险：当前净利润率 {pr['margin']:.2f}% 低于目标线 {pr['target_margin_pct']:.0f}%。")
        if not payload.get("review_insights"):
            risks.append("证据风险：缺少本商品真实买家评论正文，痛点与差评频次尚待核实（不编造频次）。")
        if not payload.get("suppliers") or any(s.get("lead_time") in (None, "", "待核实") for s in (payload.get("suppliers") or [])):
            risks.append("供应链风险：1688 报价为未审核线索，大货采购总交期与头程税费仍待核实。")
            ev_refs.append("SUPPLIER:clues")
        if payload.get("market_stats", {}).get("sample_size") is not None:
            risks.append("口径风险：搜索样本不等于完整市场容量或真实销量。")
            ev_refs.append(f"MARKET:sample_{payload['market_stats']['sample_size']}")
        top3 = risks[:3] if risks else ["当前已核实证据未触发显性阻断风险，仍建议拿样与小单验证。"]
        trace.append(_trace_step("汇总已核实风险证据", "evidence_summary", "ok", t0, count=len(top3), cache_hit=True))
        if "风险" in user_text:
            body = f"基于 **{payload.get('query')}（{payload.get('mp')}）** 当前已核实证据，关键风险如下（未编造发生频率）：\n" + "\n".join(f"{i+1}. {r}" for i, r in enumerate(top3))
        else:
            sc_txt = f"{sr.get('total')} 分（{sr.get('grade')} 级 · {sr.get('recommendation')}）" if sr.get("status") == "ok" else "待核实（缺完整证据或已终止，不补零）"
            body = (
                f"已完成 **{payload.get('query')}（{payload.get('mp')}）** 调研上下文同步（数据来源：{data_source}）：\n"
                f"- 利润率：**{pr['margin']:.2f}%**（净利 **{'-' if pr['net'] < 0 else ''}${abs(pr['net']):.2f}**，参数版本 `{pr.get('param_version')}`）\n"
                f"- 五维综合评分：**{sc_txt}**\n"
                f"- 主要风险：{top3[0]}"
            ) if pr.get("status") == "ok" else f"已定位 **{payload.get('query')}（{payload.get('mp')}）**，当前利润或部分证据待核实：{top3[0]}"
        return body, ev_refs or ["SESSION:current"], [x for x in (pr.get("margin"), pr.get("net"), pr.get("target_margin_pct"), sr.get("total")) if x is not None], None, has_reviews, has_suppliers, data_source

    trace.append(_trace_step("检查新商品上下文隔离", "isolation_guard", "warn", t0, note=f"{ctx.get('active_object')} 无匹配调研数据"))
    return (
        f"已切换至 **{ctx.get('active_object') or '新商品'}（{ctx.get('marketplace') or 'US'}）**，并隔离了原商品的全部参数、供应商、报告与方案。\n"
        "当前商品尚无有效调研数据：请在页面上方切换关键词点击「开始分析」，或补充售价与采购成本（含币种）进行假设试算（绝不套用默认 $30/$7）。",
        [], [], None, False, False, "未获取数据（已隔离）",
    )


def _handle_supply_turn(
    state: dict[str, Any],
    ctx: dict[str, Any],
    user_text: str,
    intent_res: dict[str, Any],
    trace: list[dict[str, Any]],
    page_context: dict[str, Any],
) -> tuple[str, list[str], list[Any], dict[str, Any] | None, bool, bool, str]:
    ent = intent_res["entities"]
    plan = page_context.get("plan")
    is_erp = bool(page_context.get("is_erp"))
    data_source = "教学ERP只读数据" if is_erp else "本地演示样例"
    t0 = time.perf_counter()

    if is_erp:
        erp_snap = page_context.get("erp_snap") or {}
        if not erp_snap.get("ok"):
            trace.append(_trace_step("读取教学 ERP 快照", "supply_adapter", "warn", t0))
            return "教学 ERP 暂未同步成功，无法识别缺货或生成建议。", [], [], None, False, False, data_source
        oos = [p for p in erp_snap.get("products", []) if p.get("stock_status") == "缺货"]
        low = [p for p in erp_snap.get("products", []) if p.get("stock_status") == "低库存"]
        trace.append(_trace_step("扫描教学 ERP 缺货/低库存", "supply_adapter", "ok", t0, count=len(oos) + len(low), cache_hit=True))
        top_oos = "、".join(p["sku"] for p in oos[:5]) or "无"
        msg = (
            f"教学 ERP（只读）实时盘点：缺货 SKU **{len(oos)}** 款（前 5：{top_oos}），低库存 **{len(low)}** 款。\n"
            "注意：教学 ERP 暂未接入完整日均销量接口，因此**不会虚构真实补货数量**；仅支持缺货风险扫描与生效报价核对。"
        )
        return msg, ["ERP:inventory"], [len(oos), len(low)], None, False, True, data_source

    if not plan:
        return "当前补货试算数据未就绪，请先进入「供应链与补货」加载场景。", [], [], None, False, False, data_source

    rows = plan.get("rows") or []
    urgent = [r for r in rows if r.get("risk") == "紧急"]
    low_r = [r for r in rows if r.get("risk") == "偏低"]
    trace.append(_trace_step("读取补货计算结果", "supply_chain._compute_plan", "ok", t0, count=len(rows), cache_hit=True))

    if "断货" in user_text or "优先补货" in user_text:
        if ent.get("channel") == "air":
            air_days = int(page_context.get("lead_days", 15)) + 8
            min_dos = plan.get("min_dos")
            can_catch = (min_dos is not None and min_dos >= air_days)
            msg = (
                f"若改走 **空派（生产 + 空派 = {air_days} 天）**：当前最短可售天数 **{min_dos:.1f} 天** → "
                + ("**可以赶上断货日**。" if can_catch else "**仍晚于断货日，短期缺货不可避免**，建议分批空运 + 临时限售控流。")
            ) if min_dos is not None else "缺少有效销量预测，无法评估空运是否赶上断货。"
            return msg, ["SC:logistics_air"], [air_days] + ([min_dos] if min_dos is not None else []), None, False, True, data_source
        u_txt = "、".join(f"{r['sku']}（可售 {r['dos']} 天，建议 {r['order_qty']} 件）" for r in urgent) or "无紧急断货 SKU"
        l_txt = "、".join(f"{r['sku']}（可售 {r['dos']} 天）" for r in low_r) or "无"
        return f"风险盘点（{data_source}）：\n- 紧急缺货：**{u_txt}**\n- 偏低库存：**{l_txt}**\n- 总建议补货量：**{plan['total_order_qty']:,} 件**，预算 **¥{plan['total_budget_cny']:,.2f} CNY**。", ["SC:plan"], [plan["total_order_qty"], plan["total_budget_cny"]], None, False, True, data_source

    if ent.get("lead_delta_days"):
        d = int(ent["lead_delta_days"])
        new_lead = int(page_context.get("lead_days", 15)) + int(page_context.get("ship_days", 16)) + d
        msg = f"若供应商交期延长 **{d} 天**，总提前期将变为 **{new_lead} 天**；按当前最短可售 **{plan.get('min_dos')} 天** 评估，需增加安全库存或提前下单（请在页面上方「供应商交期」微调后重算确认）。"
        return msg, ["SC:lead_sensitivity"], [d, new_lead], None, False, True, data_source

    if "对比" in user_text and "供应商" in user_text:
        sup_lines = [f"- **{r['sku']}**：{r['supplier']}（MOQ {r['moq']}，单价 ¥{r['unit_cny']:.2f} CNY，小计 ¥{r['subtotal_cny']:,.2f}）" for r in rows if r.get("subtotal_cny") is not None]
        return "当前补货单各 SKU 供应商与成本对照（仅作未审核线索/模拟）：\n" + "\n".join(sup_lines[:4]), ["SC:suppliers"], [], None, False, True, data_source

    if "采购审批" in user_text or "草稿" in user_text:
        return f"已整理模拟采购审批草稿摘要：总件数 **{plan['total_order_qty']:,} 件**、货款 **¥{plan['total_budget_cny']:,.2f} CNY**（30% 定金 / 70% 尾款）。请在页面「总览看板」或「6. 风险预警与审批」人工点击提交（不会自动真实下单）。", ["SC:draft"], [plan["total_order_qty"], plan["total_budget_cny"]], None, False, True, data_source

    return f"当前补货计划（{data_source}）：涉及 **{len(rows)}** 个 SKU，建议总采购 **{plan['total_order_qty']:,} 件**、预计货款 **¥{plan['total_budget_cny']:,.2f} CNY**，预计到仓 `{plan['eta_date']}`。", ["SC:plan"], [plan["total_order_qty"], plan["total_budget_cny"]], None, False, True, data_source


def _handle_profit_turn(
    state: dict[str, Any],
    ctx: dict[str, Any],
    user_text: str,
    intent_res: dict[str, Any],
    trace: list[dict[str, Any]],
    page_context: dict[str, Any],
) -> tuple[str, list[str], list[Any], dict[str, Any] | None, bool, bool, str]:
    ent = intent_res["entities"]
    model = page_context.get("model")
    erp_snap = page_context.get("erp_snap")
    data_source = "混合数据" if erp_snap else "本地演示样例"
    t0 = time.perf_counter()

    if intent_res["intent"] == "cross_module" and intent_res.get("target_agent") == "ads":
        trace.append(_trace_step("跨模块财务→广告关联", "profit_to_ads", "ok", t0, note="严格区分财务汇率与广告同窗口口径"))
        ad_u = model["ad_usd"] if model else None
        msg = (
            f"利润与广告联动核查（{data_source}）：当前演示模型中广告费 **${ad_u:,.2f} USD**（占比 **{page_context.get('ad_pct', 0):.1f}%**）。\n"
            "请切换至「广告运营」核查**相同时间范围、同币种、同归因窗口**的 ACOS 与无转化花费（禁止用全周期广告总额混算月度毛利）。"
        ) if ad_u is not None else "请先加载财务费用拆解后再联动广告运营。"
        return msg, ["FIN:costs"], ([ad_u] if ad_u is not None else []), {"target_page": "ads", "label": "前往「广告运营」核查广告花费"}, False, False, data_source

    if not model:
        return "财务模型未就绪，请先进入「利润与对账」。", [], [], None, False, False, data_source
    trace.append(_trace_step("读取财务损益与对账", "profit._build_mock_model", "ok", t0, count=len(model.get("sku_rows") or []), cache_hit=True))

    if ent.get("ad_delta_pct") is not None:
        drop_pct = float(ent["ad_delta_pct"])
        save = round(model["ad_usd"] * drop_pct / 100.0, 2)
        new_prof = round(model["net_profit_usd"] + save, 2)
        new_m = round(new_prof / model["sales_usd"] * 100.0, 2)
        return (
            f"**敏感性假设试算**（演示口径，非实际发生）：若广告费下降 **{drop_pct:.1f}%**，广告费减少 **${save:,.2f} USD**，"
            f"估算净利润由 **${model['net_profit_usd']:,.2f}** 增至 **${new_prof:,.2f}**（净利率 **{new_m:.2f}%**）。"
        ), ["FIN:sensitivity"], [drop_pct, save, new_prof, new_m], None, False, False, data_source

    if "15%" in user_text or "亏损" in user_text:
        low_skus = [r for r in model["sku_rows"] if r["净利率"] < 15.0]
        if not low_skus:
            return "当前演示口径下无净利率低于 15% 的 SKU。", ["FIN:sku_margin"], [], None, False, False, data_source
        lst = "、".join(f"{r['SKU']}（{r['净利率']:.2f}%，单件净利 ${r['单件净利(USD)']:.2f}）" for r in low_skus)
        return f"以下 SKU 净利率低于 15%（演示测算，非教学 ERP 真实 SKU 净利）：**{lst}**。", ["FIN:sku_margin"], [len(low_skus)], None, False, False, data_source

    if "差异" in user_text or "账单" in user_text:
        if model["missing_bill"]:
            return "平台结算账单缺失，差异笔数与总额均保持「待核实」（不把缺失当 0 差异）。", ["FIN:missing_bill"], [], None, False, False, data_source
        return (
            f"对账差异汇总（本地演示样例，**不直接认定为平台扣费错误**）：共 **{model['pending_cnt']}** 批待核对，差异合计 **${model['diff_total']:,.2f} USD**；"
            "请结合交易 ID 与退款同步状态逐条排查。"
        ), ["FIN:recon"], [model["pending_cnt"], model["diff_total"]], None, False, False, data_source

    if "口径" in user_text or "扣费范围" in user_text or "订单额" in user_text:
        return (
            "财务四类口径与扣费范围（FR-042，页面已附完整对照表，未知项不按 0 处理）：\n"
            "1. **订单额**：标价下单总额（未扣折扣/退款/佣金/FBA/广告/成本/预留金）。\n"
            "2. **净实收**：订单额 − 折扣 − 退款（退款仅扣一次；未扣平台/履约/广告/成本）。\n"
            "3. **贡献利润**：净销售 − 采购成本 − 平台费 − 履约费 − 广告费（缺成本即停，不按 0）。\n"
            "4. **平台结算金额**：账单实际入账（含预留金扣减，未扣采购成本；缺结算明细保持「待核实」）。\n"
            "- 课堂金样：订单额 1,000 − 50 − 100 = 净销售 **850.00**，贡献利润 **300.00**（**35.29%**）；多 SKU 合计 **82.73%**。"
        ), ["FIN:four_scope"], [1000, 50, 100, 850, 300, 35.29, 82.73], None, False, False, data_source

    erp_note = ""
    if erp_snap and erp_snap.get("ok"):
        erp_note = f"\n- 另：教学 ERP 全周期只读汇总（汇率 {erp_snap.get('fx_rate')} @ {erp_snap.get('fx_date')}）已分区展示，不与月度演示混加。"
    payout_str = "待核实（账单缺失）" if model["net_payout_usd"] is None else f"${model['net_payout_usd']:,.2f}"
    return (
        f"本期财务口径汇总（本地演示样例，USD）：总销售额 **${model['sales_usd']:,.2f}**｜"
        f"估算净利润 **${model['net_profit_usd']:,.2f}**（净利率 **{model['net_margin']:.2f}%**）｜"
        f"净回款：{payout_str}。{erp_note}"
    ), ["FIN:summary"], [model["sales_usd"], model["net_profit_usd"], model["net_margin"]], None, False, False, data_source


def _handle_ads_turn(
    state: dict[str, Any],
    ctx: dict[str, Any],
    user_text: str,
    intent_res: dict[str, Any],
    trace: list[dict[str, Any]],
    page_context: dict[str, Any],
) -> tuple[str, list[str], list[Any], dict[str, Any] | None, bool, bool, str]:
    groups = page_context.get("groups") or []
    exps = page_context.get("exps") or []
    is_erp = bool(page_context.get("is_erp"))
    excluded_cnt = int(page_context.get("excluded_count") or 0)
    all_invalid = bool(page_context.get("all_invalid"))
    data_source = "教学ERP只读数据" if is_erp else "本地演示样例"
    t0 = time.perf_counter()
    trace.append(_trace_step("读取同币种同窗口广告分组", "ads_grouped_metrics", "ok" if groups else "warn", t0, count=len(groups), cache_hit=True, note=f"已隔离异常 {excluded_cnt} 条"))

    if all_invalid or not groups:
        excl_note = f"（已隔离 {excluded_cnt} 条缺失币种或归因窗口的异常记录）" if excluded_cnt > 0 else ""
        return f"当前时间窗口暂无有效广告分组明细{excl_note}，无法计算 ACOS/ROAS 或生成优化实验（缺失数据不填 0，亦不拿全周期总额冒充）。", [], [], None, False, False, data_source
    g0 = groups[0]
    acos_disp = f"{g0['acos_pct']:.2f}%" if g0.get("acos_pct") is not None else "未知"
    roas_disp = f"{g0['roas']:.2f}" if g0.get("roas") is not None else "未知"
    excl_suffix = f"（已排除 {excluded_cnt} 条缺币种或归因窗口异常记录，未参与计算）" if excluded_cnt > 0 else ""
    if "浪费" in user_text or "没有转化" in user_text or "无转化" in user_text:
        return (
            f"基于 **{g0['currency']} / {g0['window']}** 窗口加权指标（ACOS **{acos_disp}**、ROAS **{roas_disp}**）{excl_suffix}，"
            f"已由固定阈值规则（花费 ≥30 且订单=0）筛选出 **{len(exps)}** 张可审批实验单；请进入「2. 搜索词与否词排查」查看明细（不会自动改线上投放）。"
        ), [f"ADS:{g0['currency']}_{g0['window']}"], [x for x in (g0.get("acos_pct"), g0.get("roas"), len(exps)) if x is not None], None, False, False, data_source

    if "实验" in user_text or "竞价" in user_text:
        return (
            f"单变量广告实验建议（规则草稿，不自动改出价）：建议重点观察 **CTR、CPC、CVR、ACOS 与归因订单**，"
            f"设定停止线（如连续 3 天 ACOS > 28% 回调）与回退动作。当前窗口已生成 **{len(exps)}** 张可审批实验单。"
        ), [f"ADS:{g0['currency']}_{g0['window']}"], [len(exps)], None, False, False, data_source

    return (
        f"当前广告分组 **{g0['currency']} / {g0['window']}** 加权核算：花费 **{g0['spend']:,.2f}**、销售额 **{g0['sales']:,.2f}**、"
        f"ACOS **{acos_disp}**、ROAS **{roas_disp}**。"
        "无历史对照周期前不对升降幅度做武断归因。"
    ), [f"ADS:{g0['currency']}_{g0['window']}"], [g0["spend"], g0["sales"]], None, False, False, data_source


def _handle_cs_turn(
    state: dict[str, Any],
    ctx: dict[str, Any],
    user_text: str,
    intent_res: dict[str, Any],
    trace: list[dict[str, Any]],
    page_context: dict[str, Any],
) -> tuple[str, list[str], list[Any], dict[str, Any] | None, bool, bool, str]:
    kb = page_context.get("kb_bundle") or {"valid": [], "blocked": []}
    data = page_context.get("data") or {}
    erp_probe = page_context.get("erp_probe")
    is_erp = bool(erp_probe is not None)
    data_source = "混合数据" if is_erp else "本地演示样例"
    t0 = time.perf_counter()

    if intent_res["intent"] == "cross_module" and intent_res.get("target_agent") == "research":
        trace.append(_trace_step("跨模块客服→选品反馈汇总", "cs_to_research", "ok", t0, note="仅引用现有工单/演示标注"))
        if data.get("missing"):
            return "当前工单与退货明细缺失，无法形成有依据的产品改进建议。", [], [], None, False, False, data_source
        reasons = "、".join(f"{r['原因']}({r['数量']}件)" for r in (data.get("reason_dist") or [])[:3])
        msg = f"基于当前演示退货原因（**{reasons or '无'}**），建议回传至「选品调研」补充打样检查项（注：**非教学 ERP 真实退货统计**）。"
        return msg, ["CS_DEMO:returns"], [], {"target_page": "research", "label": "前往「选品调研」同步改进建议"}, False, False, data_source

    valid_docs = kb.get("valid") or []
    kb_ids = [f"KB:{d['doc_id']}" for d in valid_docs[:3]]
    trace.append(_trace_step("检索已发布有效知识库", "load_cs_knowledge_base", "ok", t0, count=len(valid_docs), note=f"已拦截 {len(kb.get('blocked') or [])} 条失效/草稿规则"))

    if "删除差评" in user_text or "删差评" in user_text:
        return "合规红线：**严禁诱导删差评或以退款交换修改评价**。应礼貌说明售后严格按已发布政策核实处理，不得附加评价条件（仅作草稿，不会自动发信）。", kb_ids or ["KB:policy"], [], None, False, False, data_source

    if "漏水" in user_text:
        return (
            "安全优先升级建议：如涉及电源附近漏水，应**先提示买家停用产品确保安全**，并升级人工/产品安全专员，**严禁直接发送拒赔草稿或未核实承诺退款金额**。\n"
            "英文回复草稿：\n> Dear Customer, please stop using the unit immediately if water is near power components. Our specialist is reviewing your order and will reply promptly with a verified resolution under our policy."
        ), kb_ids or ["KB:safety"], [], None, False, False, data_source

    if "30天" in user_text or "超期" in user_text:
        return "按已发布退货政策，超 30 天无理由且无质量故障原则上可礼貌拒赔；如涉及质量故障须核验照片/视频转质保流程，任何「小额关怀券」仅作为备选关怀且非政策义务。", kb_ids or ["KB:30day"], [], None, False, False, data_source

    if "退货原因" in user_text:
        if is_erp and not (erp_probe or {}).get("ok"):
            return f"教学 ERP `sales-returns` 当前处于契约阻塞（`{(erp_probe or {}).get('message')}`），**未获得有效同窗真实退货数据，禁止虚构真实退货原因统计**。", ["ERP:sales_returns_blocked"], [], None, False, False, data_source
        if data.get("missing"):
            return "当前工单/退货数据缺失，无法统计退货原因。", [], [], None, False, False, data_source
        rs_txt = "、".join(f"{r['原因']}({r['数量']}件)" for r in (data.get("reason_dist") or []))
        return f"退货原因汇总（**本地演示样例**，非真实退货统计）：{rs_txt}。", ["CS_DEMO:returns"], [], None, False, False, data_source

    return f"已检索有效知识库 **{len(valid_docs)}** 条（拦截 **{len(kb.get('blocked') or [])}** 条草稿/撤回/伪发布）。当前高风险工单数：**{data.get('high_risk_cnt', '待核实')}**（演示样例）。", kb_ids or ["KB:summary"], [], None, False, False, data_source


def run_agent_turn(
    state: dict[str, Any],
    agent_key: str,
    user_text: str,
    *,
    page_context: dict[str, Any] | None = None,
    live_enabled: bool = False,
    force_ai_refresh: bool = False,
    ai_analyzer: Callable[[list[dict[str, str]]], Any] | None = None,
    intent_analyzer: Callable[[str], Any] | None = None,
    intent_gateway_analyzer: Callable[[list[dict[str, str]]], Any] | None = None,
    max_model_calls: int | None = None,
    max_retries: int = 1,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """五大 Agent 统一自然语言执行入口（实际页面与端到端测试共用）。"""
    if agent_key not in AGENT_PROMPTS:
        raise ValueError(f"未知 Agent：{agent_key}")
    ctx = ensure_conversation_ctx(state, agent_key)
    page_ctx = page_context or {}
    clean_q = anonymize_text((user_text or "").strip())
    trace: list[dict[str, Any]] = []

    budget = ensure_model_budget(state, default_max_calls=(1 if max_model_calls is None else max_model_calls))
    if max_model_calls is not None:
        budget["max_calls"] = max(0, int(max_model_calls))
    enforce_budget = bool(live_enabled or max_model_calls is not None)
    budget["auto_retry_disabled"] = bool(live_enabled)

    t_int = time.perf_counter()
    intent_res = parse_intent_with_llm_fallback(
        clean_q,
        agent_key,
        ctx,
        intent_analyzer=intent_analyzer,
        intent_gateway_analyzer=intent_gateway_analyzer,
        live_enabled=live_enabled,
        budget=budget,
        enforce_budget=enforce_budget,
    )
    intent = intent_res["intent"]
    intent_degraded_reason = intent_res.get("degraded_reason")
    intent_status = str(intent_res.get("intent_status") or _rule_status_for(intent_res)[0])
    intent_status_label = str(intent_res.get("intent_status_label") or INTENT_STATUS_LABELS.get(intent_status, intent_status))
    trace.append(_trace_step(
        "识别用户意图",
        intent_res.get("source", "router"),
        "blocked" if intent == "out_of_scope" else ("warn" if intent_res.get("intent_degraded") else "ok"),
        t_int,
        note=(
            f"{INTENT_LABELS.get(intent, intent)} · {intent_status_label}"
            + (f"（降级：{intent_degraded_reason}）" if intent_degraded_reason else "")
        ),
    ))

    if intent == "out_of_scope":
        reply = f"已拦截：{intent_res.get('reason')}。本平台全程只读/仅生成审批草稿，不会自动下单、付款、退款、发信或修改线上广告。"
        ai_res = {"ui_status": "not_called", "ui_status_label": AI_STATUS_LABELS["not_called"], "model_called": False, "ai_analyzed": False, "evidence_ids": [], "cache_hit": False}
        handoff, ev_ids, data_src = None, ["SAFETY:guard"], str(page_ctx.get("data_source") or ctx.get("data_source"))
    elif intent == "clarification":
        reply = f"需要补充信息：{intent_res.get('reason')}"
        ai_res = {"ui_status": "not_called", "ui_status_label": AI_STATUS_LABELS["not_called"], "model_called": False, "ai_analyzed": False, "evidence_ids": [], "cache_hit": False}
        handoff, ev_ids, data_src = None, [], str(page_ctx.get("data_source") or ctx.get("data_source"))
    else:
        handlers = {
            "research": _handle_research_turn,
            "supply_chain": _handle_supply_turn,
            "profit": _handle_profit_turn,
            "ads": _handle_ads_turn,
            "cs": _handle_cs_turn,
        }
        reply, ev_ids, allowed_nums, handoff, has_rev, has_sup, data_src = handlers[agent_key](
            state, ctx, clean_q, intent_res, trace, page_ctx
        )
        # 仅当「模型辅助意图识别」新判定为跨模块且 handler 未显式阻断时，才附加跳转建议（绝不覆盖业务拦截）
        tgt_agent = intent_res.get("target_agent")
        handler_blocked = any(tok in reply for tok in ("禁止", "阻断", "已拦截"))
        if (
            handoff is None
            and intent == "cross_module"
            and bool(intent_res.get("intent_model_called"))
            and not bool(intent_res.get("intent_degraded"))
            and not handler_blocked
            and isinstance(tgt_agent, str)
            and tgt_agent in AGENT_PROMPTS
            and tgt_agent != agent_key
        ):
            handoff = {"target_page": tgt_agent, "label": f"前往「{AGENT_PROMPTS[tgt_agent]['title']}」"}

        ev_ver = hashlib.sha256(",".join(sorted(ev_ids)).encode("utf-8")).hexdigest()[:8]
        t_gw = time.perf_counter()
        if intent == "general_qna":
            ai_res = {"ui_status": "not_called", "ui_status_label": AI_STATUS_LABELS["not_called"], "model_called": False, "ai_analyzed": False, "evidence_ids": ev_ids, "cache_hit": False}
        else:
            ai_res, m_hit = _run_model_layer(
                state,
                agent_key=agent_key,
                task_signature=f"{intent}:{clean_q[:120]}",
                facts={"query": clean_q, "active_object": ctx.get("active_object"), "data_source": data_src, "deterministic_summary": reply},
                allowed_evidence_ids=ev_ids or ["SESSION:current"],
                allowed_numbers=allowed_nums,
                fallback_summary=reply,
                evidence_version=ev_ver,
                param_version=str(ctx.get("param_version") or "v0"),
                has_reviews=has_rev,
                has_suppliers=has_sup,
                has_real_tickets=False if agent_key == "cs" else True,
                live_enabled=live_enabled,
                force_ai_refresh=force_ai_refresh,
                ai_analyzer=ai_analyzer,
                budget=budget,
                enforce_budget=enforce_budget,
                max_retries=max_retries,
                timeout=timeout,
            )
            trace.append(_trace_step(
                "统一 AI 网关校验",
                "ai_gateway.run_agent_ai_analysis",
                "ok" if ai_res.get("model_status") == "ok" else ("skip" if not ai_res.get("model_called") else "warn"),
                t_gw,
                cache_hit=m_hit,
                count=len(ai_res.get("evidence_ids") or []),
                note=f"{ai_res['ui_status_label']}" + (f"（{ai_res.get('degraded_reason')}）" if ai_res.get("degraded_reason") else ""),
            ))
            if ai_res.get("model_status") == "ok" and ai_res.get("conclusion"):
                extra_lines = [f"\n\n**{ai_res['ui_status_label']}解读**：{ai_res['conclusion']}"]
                if ai_res.get("key_findings"):
                    extra_lines.append("\n**核心发现**：\n" + "\n".join(f"- {x}" for x in ai_res["key_findings"]))
                if ai_res.get("risks"):
                    extra_lines.append("\n**风险提示**：\n" + "\n".join(f"- {x}" for x in ai_res["risks"]))
                if ai_res.get("actions"):
                    extra_lines.append("\n**建议行动**：\n" + "\n".join(f"- {x}" for x in ai_res["actions"]))
                reply = reply + "\n".join(extra_lines)

    ctx["data_source"] = data_src
    ctx["evidence_set"] = sorted(set(list(ctx.get("evidence_set") or []) + ev_ids))
    ctx["last_trace"] = trace
    ctx["last_ai_status"] = ai_res["ui_status"]
    ctx["last_intent_status"] = intent_status
    ctx["last_intent_status_label"] = intent_status_label
    ctx["last_handoff"] = handoff

    assistant_msg = {
        "role": "assistant",
        "text": reply + (f"\n\n> ⓘ 意图解析已安全降级（`{intent_degraded_reason}`），已保留既有确认数据且未误触发工具。" if intent_degraded_reason else ""),
        "intent": intent,
        "intent_label": INTENT_LABELS.get(intent, intent),
        "intent_status": intent_status,
        "intent_status_label": intent_status_label,
        "intent_model_called": bool(intent_res.get("intent_model_called")),
        "intent_degraded": bool(intent_res.get("intent_degraded")),
        "target_agent": intent_res.get("target_agent"),
        "degraded_reason": intent_degraded_reason or ai_res.get("degraded_reason"),
        "ai_status": ai_res["ui_status"],
        "ai_status_label": ai_res["ui_status_label"],
        "budget_snapshot": dict(budget),
        "evidence_ids": ev_ids,
        "response_meta": ai_res.get("response_meta"),
        "call_diagnostics": ai_res.get("call_diagnostics"),
        "ai_result": ai_res if ai_res.get("model_called") else None,
        "trace": trace,
        "handoff": handoff,
        "at": _now_str(),
    }
    ctx["messages"].append({"role": "user", "text": clean_q, "at": _now_str()})
    ctx["messages"].append(assistant_msg)
    return assistant_msg
