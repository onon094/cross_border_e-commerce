"""04-B-9-1 商家工作台前端集中调整专项离线测试。"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src/ecommerce_agent_platform/interface/web/static"
INDEX_HTML = STATIC / "index.html"
MERCHANT_CSS = STATIC / "merchant.css"
SHELL_JS = STATIC / "chat/merchant-shell.js"
CHAT_JS = STATIC / "chat/chat.js"


def _extract_index_js() -> str:
    html = INDEX_HTML.read_text(encoding="utf-8")
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S | re.I)
    assert len(scripts) == 1
    return scripts[0]


def _run_node_json(script: str, args: list[str] | None = None) -> dict:
    cmd = ["node", "-e", script] + (args or [])
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert res.returncode == 0, res.stderr or res.stdout
    return json.loads(res.stdout)


def test_syntax_and_static_contracts():
    html = INDEX_HTML.read_text(encoding="utf-8")
    js = _extract_index_js()
    assert "appSecret" not in html
    assert "session_id=" not in html
    assert 'rKeyword: ""' in html
    assert "X-Research-Session" in html
    assert "loadProxyStatus();" in html
    assert "Python 后端已连接" in html
    assert "erpStatusBar" in html
    # 自由文本不进 URL
    assert 'p.set("q"' not in js
    assert "/chat/?q=" not in html

    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
        tf.write(js)
        tmp = Path(tf.name)
    try:
        for p in (tmp, SHELL_JS, CHAT_JS):
            r = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True, timeout=15)
            assert r.returncode == 0, f"{p}: {r.stderr}"
    finally:
        tmp.unlink(missing_ok=True)


def test_privacy_redaction_and_oneshot_draft_in_shell_js():
    script = r"""
const shell = require(process.argv[1]);
const mem = new Map();
const storage = {
  getItem: k => mem.has(k) ? mem.get(k) : null,
  setItem: (k, v) => mem.set(k, String(v)),
  removeItem: k => mem.delete(k)
};
const raw = "帮我核对买家 demo.buyer@example.com 电话 13800138000 和 SKU: 13800138000";
const redacted = shell.redactSensitiveText(raw).text;
storage.setItem(shell.PENDING_CHAT_KEY, JSON.stringify({ text: raw, mode: "mock", from: "home" }));
const first = shell.consumePendingDraft(storage);
const second = shell.consumePendingDraft(storage);
const histBefore = JSON.parse(storage.getItem(shell.HISTORY_KEY) || "[]");
shell.recordHistory(raw, "mock", "home", storage);
const histAfter = JSON.parse(storage.getItem(shell.HISTORY_KEY) || "[]");
console.log(JSON.stringify({ redacted, first, second, histBefore, histAfter, pendingLeft: storage.getItem(shell.PENDING_CHAT_KEY) }));
"""
    out = _run_node_json(script, [str(SHELL_JS)])
    assert "demo.buyer@example.com" not in out["redacted"]
    assert "13800138000" not in out["first"]["text"].split("SKU:")[0]
    assert "[邮箱已遮蔽]" in out["first"]["text"]
    assert "[电话已遮蔽]" in out["first"]["text"]
    assert "SKU: 13800138000" in out["first"]["text"]
    assert out["second"] is None
    assert out["pendingLeft"] is None
    assert out["histBefore"] == []
    assert len(out["histAfter"]) == 1
    assert "demo.buyer@example.com" not in out["histAfter"][0]["q"]
    assert "13800138000" not in out["histAfter"][0]["q"].split("SKU:")[0]


def test_index_privacy_helpers_and_no_presend_history():
    js = _extract_index_js()
    m_red = re.search(r"function redactSensitiveText\(value\)\{.*?\n\}", js, re.S)
    m_stash = re.search(r"function stashChatDraft\(text, mode, from\)\{.*?\n\}", js, re.S)
    m_url = re.search(r"function chatPageUrl\(from\)\{.*?\n\}", js, re.S)
    assert m_red and m_stash and m_url
    script = f"""
const PENDING_CHAT_KEY = "merchant_pending_chat_v1";
const S = {{ dataMode: "mock", walkMode: false }};
const mem = new Map();
const sessionStorage = {{ setItem: (k,v)=>mem.set(k,v), getItem: k=>mem.get(k)||null }};
{m_red.group(0)}
{m_stash.group(0)}
{m_url.group(0)}
const stored = stashChatDraft("联系邮箱 buyer@test.invalid 手机 13912345678", "mock", "home");
const url = chatPageUrl("home");
console.log(JSON.stringify({{ stored, url, keys: [...mem.keys()], raw: mem.get(PENDING_CHAT_KEY) }}));
"""
    out = _run_node_json(script)
    assert "buyer@test.invalid" not in out["stored"]
    assert "13912345678" not in out["stored"]
    assert "buyer@test.invalid" not in out["raw"]
    assert "13912345678" not in out["raw"]
    assert "q=" not in out["url"]
    assert out["keys"] == ["merchant_pending_chat_v1"]
    assert "merchant_history_v1" not in out["keys"]


def test_date_range_validation():
    js = _extract_index_js()
    m = re.search(r"function validateDateRange\(start, end\)\{.*?\n\}", js, re.S)
    assert m
    script = f"""
{m.group(0)}
console.log(JSON.stringify({{
  emptyStart: validateDateRange("", "2026-12-15"),
  emptyEnd: validateDateRange("2026-12-01", ""),
  invalidCal: validateDateRange("2026-02-30", "2026-03-01"),
  reversed: validateDateRange("2027-01-01", "2026-12-15"),
  sameDay: validateDateRange("2026-12-15", "2026-12-15"),
  valid: validateDateRange("2026-12-01", "2026-12-15")
}}));
"""
    out = _run_node_json(script)
    assert out["emptyStart"]["ok"] is False
    assert out["emptyEnd"]["ok"] is False
    assert out["invalidCal"]["ok"] is False
    assert out["reversed"]["ok"] is False
    assert out["sameDay"]["ok"] is True
    assert out["valid"]["ok"] is True


def test_ads_display_no_fake_fallback_and_keeps_legal_zero():
    js = _extract_index_js()
    m_fin = re.search(r"function isFiniteScalar\(v\)\{.*?\n\}", js, re.S)
    m_ads = re.search(r"function buildAdsDisplay\(liveD, opts\)\{.*?\n\}", js, re.S)
    assert m_fin and m_ads
    # 确保渲染函数中不再残留 100/800/12.50%/8.00 兜底值
    render_ads_src = js[js.index("function renderAds()"):js.index("/* ======================= 客服与退货")]
    assert ': "100.00"' not in render_ads_src
    assert ': "800.00"' not in render_ads_src
    assert ': "12.50%"' not in render_ads_src
    assert ': "8.00"' not in render_ads_src

    script = f"""
{m_fin.group(0)}
{m_ads.group(0)}
console.log(JSON.stringify({{
  noPayload: buildAdsDisplay(null, {{ cur:"USD" }}),
  noGroup: buildAdsDisplay({{ status:"ok", selected_group:null }}, {{ cur:"USD" }}),
  nullRoas: buildAdsDisplay({{ status:"ok", selected_group:{{ currency:"USD", attribution_window_days:7, spend:"50.00", revenue:"0.00", acos:null, roas:null }} }}, {{ cur:"USD" }}),
  legalZero: buildAdsDisplay({{ status:"ok", selected_group:{{ currency:"USD", attribution_window_days:7, spend:0, revenue:"0.00", acos:0, roas:"0" }} }}, {{ cur:"USD" }})
}}));
"""
    out = _run_node_json(script)
    assert out["noPayload"]["blocked"] is True
    assert out["noGroup"]["blocked"] is True
    assert out["noGroup"]["acos"] is None and out["noGroup"]["roas"] is None
    assert out["nullRoas"]["incomplete"] is True
    assert out["nullRoas"]["spend"] == "50.00"
    assert out["nullRoas"]["revenue"] == "0.00"
    assert out["nullRoas"]["acos"] is None
    assert out["nullRoas"]["roas"] is None
    assert out["legalZero"]["incomplete"] is False
    assert out["legalZero"]["spend"] == "0.00"
    assert out["legalZero"]["revenue"] == "0.00"
    assert out["legalZero"]["acos"] == "0.00%"
    assert out["legalZero"]["roas"] == "0.00"


def test_home_walkthrough_modes_site_and_race_guards():
    js = _extract_index_js()
    css = MERCHANT_CSS.read_text(encoding="utf-8")

    # 首页文案与按钮
    assert ">带到对话</button>" in js
    assert "到对话页确认后发送" in js
    assert ">填入示例</button>" in js
    assert ">发送</button>" not in js[js.index("function renderHome()"):js.index("/* ======================= 选品调研")]

    # 普通模式隐藏系统走查导航，手机端将次要工具收入菜单
    assert 'showSys = S.walkMode || S.page === "walkthrough" || S.page === "diagnostics"' in js
    assert "S.walkMode ? '<span>正在走查课程验收？" in js
    assert ".top .walk-toggle, .top .btn-approve { display: none; }" in css
    assert ".side-mob-actions { display: flex; }" in css

    # 选品站点保护与竞态序号保护
    assert 'siteCode !== "US"' in js
    assert "REQ_SEQ" in js
    assert "seq !== REQ_SEQ.research" in js
    assert "seq !== REQ_SEQ.profit" in js
    assert "seq !== REQ_SEQ.ads" in js

    # 走查清单 46 项唯一且 ACC-028/033/034 直达且诚实
    m = re.search(r"const WALKTHROUGH_ITEMS = \[(.*?)\n\];", js, re.S)
    assert m
    items = re.findall(r'id:"(ACC-\d+)".*?st:"([^"]+)"(?:.*?target:"([^"]+)")?', m.group(1))
    ids = [x[0] for x in items]
    assert len(ids) == 46
    assert sorted(ids) == [f"ACC-{i:03d}" for i in range(1, 47)]
    assert all(v == 1 for v in Counter(ids).values())
    by_id = {x[0]: (x[1], x[2]) for x in items}
    assert by_id["ACC-028"][1] == "profit?tab=profit&sku=store-A_T恤_白_M&wk=ACC-028"
    assert by_id["ACC-033"][0] == "接入"
    assert by_id["ACC-033"][1] == "ads?tab=funnel&data_mode=mock&wk=ACC-033"
    assert by_id["ACC-034"][0] == "接入"
    assert by_id["ACC-034"][1] == "ads?tab=overview&wk=ACC-034"
