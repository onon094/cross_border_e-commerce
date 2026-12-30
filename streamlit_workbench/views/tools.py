"""工作台三个实用工具页面：导入表格、46 项验收清单、操作审计记录。

严格原则：
- 导入表格复用仓库已有 ImportService（支持 CSV/XLSX），且严格运行在会话隔离实例中；
  先预校验再人工确认应用，错误行或空文件绝不污染已有数据；
- 46 项验收清单严格对应附录 A（ACC-001 ~ ACC-046），默认全部「未测」，不虚增数量；
- 操作审计记录复用仓库 InMemoryAuditLedger，展示脱敏后的提交/审批/驳回/越权/幂等日志。
"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from ecommerce_agent_platform.infrastructure.imports.service import ImportService
from ecommerce_agent_platform.infrastructure.imports.tabular import write_csv
from ui_components import (
    render_conclusion_banner,
    render_kpi_grid,
    render_page_header,
    render_section_header,
    render_source_strip,
    render_state_card,
)
from workbench_core import (
    ACC_REGISTRY,
    ensure_audit_ledger,
    list_audit_rows,
    mask_sensitive_text,
)

IMPORT_KIND_LABELS = {
    "orders": "订单明细 (orders)",
    "inventory": "库存快照 (inventory)",
    "advertising": "广告流量 (advertising)",
    "settlements": "平台结算 (settlements)",
    "customer_messages": "客服消息 (customer_messages)",
}
ACC_STATUSES = ["未测", "通过", "失败", "阻塞"]

_NAV_FLAG_BY_PAGE = {
    "research": "research_nav_expanded",
    "supply_chain": "supply_nav_expanded",
    "profit": "profit_nav_expanded",
    "ads": "ads_nav_expanded",
    "cs": "cs_nav_expanded",
}


def _get_isolated_import_service() -> ImportService:
    svc = st.session_state.get("wb_import_service")
    if not isinstance(svc, ImportService):
        svc = ImportService()
        st.session_state["wb_import_service"] = svc
    return svc


# ── 1. 导入表格 ──────────────────────────────────────────────────────────────

def render_imports() -> None:
    svc = _get_isolated_import_service()
    mode = st.session_state.get("data_mode", "本地样例（推荐）")
    role = st.session_state.get("user_role", "计划员")
    render_page_header(
        "导入表格",
        "选择支持的报表类型 → 下载模板 → 上传预校验 → 核对成功/重复/错误行 → 确认应用到会话隔离样例。",
        badges=[(mode, "info"), ("会话隔离存储", "neutral"), ("仅支持 CSV / XLSX", "neutral")],
    )
    st.caption("说明：仅复用仓库既有 `ImportService` 校验规则；错误文件或非法行不会污染已存隔离数据，也不会写入真实 ERP。")

    snap = svc.snapshot()
    render_kpi_grid(
        [
            {"label": "订单 (orders)", "value": f"{snap.get('orders', 0)} 行"},
            {"label": "库存 (inventory)", "value": f"{snap.get('inventory', 0)} 行"},
            {"label": "广告 (advertising)", "value": f"{snap.get('advertising', 0)} 行"},
            {"label": "结算 / 客服", "value": f"{snap.get('settlements', 0)} / {snap.get('customer_messages', 0)} 行"},
        ],
        cols=4,
    )

    with st.container(border=True):
        render_section_header("步骤 1 · 选择报表类型并下载模板")
        c1, c2, c3 = st.columns([2.2, 1.1, 1.1])
        kind = c1.selectbox(
            "报表类型",
            options=svc.kinds(),
            format_func=lambda k: IMPORT_KIND_LABELS.get(k, k),
            key="imp_kind",
        )
        csv_bytes, csv_name, csv_mime = svc.template(kind, "csv")
        xlsx_bytes, xlsx_name, xlsx_mime = svc.template(kind, "xlsx")
        c2.download_button("下载 CSV 模板", data=csv_bytes, file_name=csv_name, mime=csv_mime, width="stretch")
        c3.download_button("下载 XLSX 模板", data=xlsx_bytes, file_name=xlsx_name, mime=xlsx_mime, width="stretch")

    with st.container(border=True):
        render_section_header("步骤 2 · 上传文件并执行预校验（不污染原数据）")
        uploaded = st.file_uploader("上传 CSV 或 XLSX 文件", type=["csv", "xlsx"], key="imp_uploader")
        if uploaded is not None:
            raw_bytes = uploaded.getvalue()
            if not raw_bytes:
                render_conclusion_banner("error", "空文件拦截", "上传的文件为空（0 字节）", "已阻止导入，原隔离数据保持不变。")
            else:
                # 在临时隔离实例中做 dry-run 预校验，避免错误数据污染现有隔离库
                preview_svc = ImportService()
                preview_res = preview_svc.import_bytes(kind, uploaded.name, raw_bytes)
                data = preview_res.get("data") or {}
                meta = preview_res.get("meta") or {}
                err_rows = list(data.get("invalid_rows") or [])
                ok_cnt = int(data.get("imported", 0))
                dup_cnt = int(data.get("duplicates", 0))
                tot_cnt = int(data.get("total_rows", 0))
                bad_cnt = len(err_rows)

                if preview_res.get("status") == "error" and ok_cnt == 0 and bad_cnt == 0:
                    render_conclusion_banner(
                        "error",
                        "结构校验失败",
                        mask_sensitive_text(str(preview_res.get("message") or meta.get("message") or "无法解析文件或缺少必填列")),
                        "原隔离数据未被修改；请对照模板检查表头、文件格式与编码。",
                    )
                else:
                    lv = "success" if bad_cnt == 0 and ok_cnt > 0 else ("warning" if ok_cnt > 0 else "error")
                    render_conclusion_banner(
                        lv,
                        "预校验完成（尚未应用）",
                        f"总行数 {tot_cnt} ｜ 通过 {ok_cnt} ｜ 文件内重复 {dup_cnt} ｜ 错误 {bad_cnt}",
                        "存在错误行时不会写入原数据；点击下方按钮仅应用通过校验的记录至当前会话隔离样例。",
                    )
                    if err_rows:
                        st.markdown("**校验错误明细**")
                        err_df = pd.DataFrame(
                            [
                                {
                                    "行号": e.get("row", "—"),
                                    "字段": e.get("field", "—"),
                                    "错误原因": mask_sensitive_text(str(e.get("reason", "—"))),
                                }
                                for e in err_rows
                            ]
                        )
                        st.dataframe(err_df, width="stretch", hide_index=True)
                        err_csv = write_csv(
                            ["行号", "字段", "错误原因"],
                            [[str(e.get("row", "")), str(e.get("field", "")), mask_sensitive_text(str(e.get("reason", "")))] for e in err_rows],
                        )
                        st.download_button(
                            "下载错误明细 (.csv)",
                            data=err_csv,
                            file_name=f"{kind}_import_errors.csv",
                            mime="text/csv; charset=utf-8",
                        )

                    can_apply = ok_cnt > 0 and role != "查看者"
                    if role == "查看者":
                        st.caption("当前角色为「查看者」（只读），禁止应用导入数据。")
                    if st.button("确认应用通过行到隔离样例", key="imp_apply_btn", type="primary", disabled=not can_apply):
                        applied = svc.import_bytes(kind, uploaded.name, raw_bytes)
                        ap_data = applied.get("data") or {}
                        ledger = ensure_audit_ledger(st.session_state)
                        ledger.append(
                            run_id="WB-IMPORTS",
                            actor_role=role,
                            action_type=f"imports.apply.{kind}",
                            object_ref=uploaded.name,
                            result="ok" if ap_data.get("imported", 0) > 0 else "pending_verification",
                            reason=f"导入 {kind}：新增 {ap_data.get('imported', 0)}，重复跳过 {ap_data.get('duplicates', 0)}，错误 {len(ap_data.get('invalid_rows') or [])}",
                            idempotency_key=f"imp:{kind}:{uploaded.name}:{len(raw_bytes)}",
                            risk_level="low",
                            is_mock=True,
                        )
                        st.success(
                            f"已应用至会话隔离样例：新增 {ap_data.get('imported', 0)} 行，"
                            f"重复跳过 {ap_data.get('duplicates', 0)} 行，"
                            f"拦截错误 {len(ap_data.get('invalid_rows') or [])} 行。"
                        )
                        st.rerun()

    with st.container(border=True):
        c_h, c_clr = st.columns([4, 1])
        with c_h:
            render_section_header(f"当前隔离库明细：{IMPORT_KIND_LABELS.get(kind, kind)}")
        if c_clr.button("清空隔离导入数据", key="imp_reset_btn", width="stretch", disabled=(role == "查看者")):
            svc.reset()
            ensure_audit_ledger(st.session_state).append(
                run_id="WB-IMPORTS",
                actor_role=role,
                action_type="imports.reset",
                object_ref="isolated_store",
                result="ok",
                reason="手动清空当前会话隔离导入库",
                risk_level="low",
                is_mock=True,
            )
            st.rerun()
        stored_res = svc.read_dataset(kind, {"limit": 50, "offset": 0})
        rows = stored_res.get("data") or []
        if rows:
            st.dataframe(pd.DataFrame(rows).fillna("待核实"), width="stretch", hide_index=True)
        else:
            render_state_card("尚未导入数据", f"当前隔离库中暂无 {kind} 记录；可先下载模板并上传测试文件。")
        render_source_strip("ImportService（会话隔离内存实例）", "High", "实时")


# ── 2. 46 项验收清单 ─────────────────────────────────────────────────────────

def render_walkthrough() -> None:
    st.session_state.setdefault("wb_acc_records", {})
    records: dict[str, dict] = st.session_state["wb_acc_records"]
    render_page_header(
        "46 项验收清单（ACC-001 ~ ACC-046）",
        "严格对齐需求规格说明书第 17 章原始 46 条标准；默认全部「未测」，打开页面不会自动记为通过。",
        badges=[("原始口径 46 项", "info"), ("本轮工作台增补工具", "neutral")],
    )

    counts = {s: 0 for s in ACC_STATUSES}
    for item in ACC_REGISTRY:
        st_val = (records.get(item["id"]) or {}).get("status", "未测")
        counts[st_val if st_val in counts else "未测"] += 1

    render_kpi_grid(
        [
            {"label": "通过", "value": f"{counts['通过']} 项", "tone": "success" if counts["通过"] else "default"},
            {"label": "失败", "value": f"{counts['失败']} 项", "tone": "error" if counts["失败"] else "default"},
            {"label": "阻塞", "value": f"{counts['阻塞']} 项", "tone": "warning" if counts["阻塞"] else "default"},
            {"label": "未测（四类合计 = 46）", "value": f"{counts['未测']} 项", "sub": f"合计 {sum(counts.values())} 项"},
        ],
        cols=4,
    )

    modules = ["全部"] + sorted({it["module"] for it in ACC_REGISTRY})
    f1, f2, f3 = st.columns([1.4, 1.2, 2.0])
    mod_filter = f1.selectbox("按模块筛选", modules, key="acc_mod_filter")
    st_filter = f2.selectbox("按状态筛选", ["全部"] + ACC_STATUSES, key="acc_st_filter")
    kw_filter = f3.text_input("检索编号 / 标题 / 要求", placeholder="如：ACC-005 / 利润 / 幂等", key="acc_kw_filter").strip().lower()

    filtered = []
    for it in ACC_REGISTRY:
        rec = records.get(it["id"]) or {"status": "未测", "actual": "", "evidence": ""}
        if mod_filter != "全部" and it["module"] != mod_filter:
            continue
        if st_filter != "全部" and rec.get("status", "未测") != st_filter:
            continue
        hay = f"{it['id']} {it['module']} {it['title']} {it['req']}".lower()
        if kw_filter and kw_filter not in hay:
            continue
        filtered.append((it, rec))

    if not filtered:
        render_state_card("无匹配验收项", "请调整筛选条件。")
        return

    tbl_rows = [
        {
            "编号": it["id"],
            "模块": it["module"],
            "验收项目": it["title"],
            "状态": rec.get("status", "未测"),
            "原文要求": it["req"],
            "实际与证据": rec.get("actual") or "未记录",
        }
        for it, rec in filtered
    ]
    st.dataframe(pd.DataFrame(tbl_rows), width="stretch", hide_index=True)

    st.caption(f"共匹配 {len(filtered)} 项；展开单条可记录实际结果、复制复现命令或跳转对应模块（仅保存在当前会话）。")
    for it, rec in filtered:
        aid = it["id"]
        with st.expander(f"{aid} · {it['title']}（{it['module']}）— [{rec.get('status', '未测')}]", expanded=False):
            st.markdown(f"**原文要求**：{it['req']}")
            st.code(it["cmd"], language="powershell")
            c1, c2 = st.columns([1.2, 2.8])
            new_st = c1.selectbox(
                "验收状态",
                ACC_STATUSES,
                index=ACC_STATUSES.index(rec.get("status", "未测")) if rec.get("status", "未测") in ACC_STATUSES else 0,
                key=f"acc_sel_{aid}",
            )
            new_actual = c2.text_input("实际结果 / 证据路径", value=rec.get("actual", ""), key=f"acc_act_{aid}")
            b1, b2 = st.columns([1, 1])
            if b1.button("保存记录", key=f"acc_save_{aid}", type="primary", width="stretch"):
                records[aid] = {"status": new_st, "actual": mask_sensitive_text(new_actual.strip())}
                st.session_state["wb_acc_records"] = records
                st.rerun()
            if b2.button("跳转对应模块 →", key=f"acc_jump_{aid}", width="stretch"):
                target_pg = it["page"]
                st.session_state["current_page"] = target_pg
                for pg, flag in _NAV_FLAG_BY_PAGE.items():
                    st.session_state[flag] = pg == target_pg
                st.rerun()


# ── 3. 操作审计记录 ──────────────────────────────────────────────────────────

def render_audit() -> None:
    rows = list_audit_rows(st.session_state)
    render_page_header(
        "操作审计记录",
        "复用仓库 InMemoryAuditLedger 追加式账本；完整记录提交、审批、驳回、幂等拦截与越权拒绝（已脱敏）。",
        badges=[("只读追加账本", "info"), ("当前会话", "neutral")],
    )

    if not rows:
        render_state_card(
            "暂无审计记录",
            "在「供应链与补货 / 利润与对账 / 广告运营 / 客服与退货」提交或审批单据，或在「导入表格」应用数据后，此处将实时追加记录。",
        )
        return

    ok_cnt = sum(1 for r in rows if r["状态结果"] == "ok")
    err_cnt = sum(1 for r in rows if r["状态结果"] == "error")
    pend_cnt = sum(1 for r in rows if r["状态结果"] == "pending_verification")
    render_kpi_grid(
        [
            {"label": "总审计事件", "value": f"{len(rows)} 条"},
            {"label": "正常执行 (ok)", "value": f"{ok_cnt} 条", "tone": "success" if ok_cnt else "default"},
            {"label": "越权 / 异常 (error)", "value": f"{err_cnt} 条", "tone": "error" if err_cnt else "default"},
            {"label": "幂等拦截 / 待核实", "value": f"{pend_cnt} 条", "tone": "warning" if pend_cnt else "default"},
        ],
        cols=4,
    )

    f1, f2, f3, f4 = st.columns(4)
    mod_opts = ["全部"] + sorted({r["模块"] for r in rows})
    act_opts = ["全部"] + sorted({r["动作"] for r in rows})
    risk_opts = ["全部"] + sorted({r["风险档位"] for r in rows})
    st_opts = ["全部"] + sorted({r["状态结果"] for r in rows})
    f_mod = f1.selectbox("模块", mod_opts, key="aud_f_mod")
    f_act = f2.selectbox("动作", act_opts, key="aud_f_act")
    f_risk = f3.selectbox("风险档位", risk_opts, key="aud_f_risk")
    f_st = f4.selectbox("状态结果", st_opts, key="aud_f_st")
    f_kw = st.text_input("检索单号 / 幂等键 / 审批引用 / 脱敏原因", placeholder="如：SC-PO / 越权 / 幂等", key="aud_f_kw").strip().lower()

    filtered = []
    for r in rows:
        if f_mod != "全部" and r["模块"] != f_mod:
            continue
        if f_act != "全部" and r["动作"] != f_act:
            continue
        if f_risk != "全部" and r["风险档位"] != f_risk:
            continue
        if f_st != "全部" and r["状态结果"] != f_st:
            continue
        hay = f"{r['审计编号']} {r['对象单号']} {r['幂等键']} {r['审批引用']} {r['脱敏原因']}".lower()
        if f_kw and f_kw not in hay:
            continue
        filtered.append(r)

    if not filtered:
        render_state_card("筛选无结果", "当前过滤条件下没有匹配的审计记录，请放宽条件重试。")
        return

    st.dataframe(pd.DataFrame(filtered), width="stretch", hide_index=True)
    render_source_strip("InMemoryAuditLedger（不可变追加 · 已脱敏）", "High", rows[0]["发生时间"])
