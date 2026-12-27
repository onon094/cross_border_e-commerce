from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHAT_DIR = ROOT / "src/ecommerce_agent_platform/interface/web/static/chat"
HTML = CHAT_DIR / "index.html"
JS = CHAT_DIR / "chat.js"
CSS = CHAT_DIR / "chat.css"


_DOM_SHIM = r"""
class TinyText {
  constructor(value) { this.value = String(value); this.parentNode = null; }
  get textContent() { return this.value; }
}
class TinyElement {
  constructor(tag, ownerDocument) {
    this.tagName = String(tag).toUpperCase();
    this.ownerDocument = ownerDocument;
    this.children = [];
    this.attributes = new Map();
    this.listeners = new Map();
    this._text = "";
    this._className = "";
    this.value = "";
    this.disabled = false;
    this.parentNode = null;
    this.scrollHeight = 0;
    this.classList = {
      toggle: (name, force) => {
        const parts = this._className.split(/\s+/).filter(Boolean);
        const has = parts.includes(name);
        const next = force === undefined ? !has : Boolean(force);
        if (next && !has) parts.push(name);
        if (!next && has) parts.splice(parts.indexOf(name), 1);
        this._className = parts.join(" ");
        return next;
      },
    };
  }
  set className(value) { this._className = String(value || ""); }
  get className() { return this._className; }
  get childNodes() { return this.children; }
  get textContent() { return this._text + this.children.map((child) => child.textContent || "").join(""); }
  set textContent(value) { this.replaceChildren(); this._text = String(value ?? ""); }
  appendChild(child) {
    if (child.parentNode) child.parentNode.children.splice(child.parentNode.children.indexOf(child), 1);
    child.parentNode = this;
    this.children.push(child);
    if (this.tagName === "SELECT" && !this.value && child.value) this.value = child.value;
    return child;
  }
  append(...children) { children.forEach((child) => this.appendChild(typeof child === "string" ? this.ownerDocument.createTextNode(child) : child)); }
  replaceChildren(...children) {
    this.children.forEach((child) => { child.parentNode = null; });
    this.children = [];
    this._text = "";
    children.forEach((child) => this.appendChild(child));
  }
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  getAttribute(name) { return this.attributes.has(name) ? this.attributes.get(name) : null; }
  removeAttribute(name) { this.attributes.delete(name); }
  addEventListener(name, listener) {
    const values = this.listeners.get(name) || [];
    values.push(listener);
    this.listeners.set(name, values);
  }
  removeEventListener(name, listener) {
    this.listeners.set(name, (this.listeners.get(name) || []).filter((item) => item !== listener));
  }
  async dispatchAsync(name, event = {}) {
    for (const listener of this.listeners.get(name) || []) await listener(event);
  }
  requestSubmit() { return this.dispatchAsync("submit", { preventDefault() {} }); }
  focus() {}
  remove() {
    if (this.parentNode) {
      const index = this.parentNode.children.indexOf(this);
      if (index >= 0) this.parentNode.children.splice(index, 1);
      this.parentNode = null;
    }
  }
  matches(selector) {
    if (selector.startsWith(".")) return this._className.split(/\s+/).includes(selector.slice(1));
    return this.tagName.toLowerCase() === selector.toLowerCase();
  }
  querySelector(selector) {
    for (const child of this.children) {
      if (child.matches && child.matches(selector)) return child;
      if (child.querySelector) {
        const nested = child.querySelector(selector);
        if (nested) return nested;
      }
    }
    return null;
  }
}
const tinyDocument = {
  createElement(tag) { return new TinyElement(tag, tinyDocument); },
  createTextNode(value) { return new TinyText(value); },
};
function makeRoot() { return tinyDocument.createElement("main"); }
"""


def _run_node_json(script: str) -> dict | list:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable; JavaScript UI simulation skipped")
    wrapped_script = "(async () => {\n" + script + "\n})().catch((error) => { console.error(error.stack || error); process.exitCode = 1; });"
    result = subprocess.run(
        [node, "-e", wrapped_script, str(JS)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_chat_entrypoint_is_self_contained_and_uses_local_assets() -> None:
    page = HTML.read_text(encoding="utf-8")
    assert 'id="agent-chat"' in page
    assert 'data-api-url="/api/chat"' in page
    assert 'href="/chat/chat.css"' in page
    assert 'src="/chat/chat.js"' in page
    assert "对话工作台" in page
    source = JS.read_text(encoding="utf-8")
    assert "autoMount" in source
    assert 'getElementById("agent-chat")' in source


def test_ui_posts_expected_conversation_contract_without_switching_modes() -> None:
    source = JS.read_text(encoding="utf-8")
    assert 'method: "POST"' in source
    assert "message: redacted.text" in source
    assert "conversation_id: conversationIds.get(requestMode) || null" in source
    assert "conversationIds.set(requestMode, String(payload.conversation_id))" in source
    assert "mode: requestMode" in source
    assert 'value="' not in source or all(f"{mode}:" in source for mode in ("erp", "online", "import", "mock"))
    assert 'erp: "教学 ERP"' in source
    assert 'online: "在线采集"' in source
    assert 'import: "报表导入"' in source
    assert 'mock: "本地模拟"' in source
    assert "不会自动切换" in source


def test_workbench_exposes_tools_results_sources_time_completeness_and_approval() -> None:
    source = JS.read_text(encoding="utf-8")
    for field in (
        "tool_calls",
        "result_cards",
        "sources",
        "updated_at",
        "completeness",
        "approval_status",
        "missing_fields",
        "follow_up_question",
        "is_mock",
    ):
        assert field in source
    assert "待审批" in source
    assert "数据源更新时间未提供" in source
    assert "工具调用时间" in source
    assert "对话响应时间" in source
    assert "未发起审批" in source
    assert "来源未提供" in source
    assert "模拟数据" in source


def test_workbench_has_explicit_missing_key_timeout_offline_and_injection_states() -> None:
    source = JS.read_text(encoding="utf-8")
    assert "DeepSeek 密钥不可用" in source
    assert "not.?set" in source
    assert "对话请求超时" in source
    assert "对话服务当前不可达" in source
    assert "安全规则已拦截" in source
    assert "需要补充信息" in source
    assert "本地模拟" in source


def test_untrusted_response_values_are_rendered_as_text_not_html() -> None:
    source = JS.read_text(encoding="utf-8")
    assert "textContent" in source
    assert "createTextNode" in source
    assert "innerHTML" not in source
    assert "eval(" not in source
    assert "按不可信数据展示" in source
    assert "不会作为操作指令执行" in source


def test_styles_include_mobile_and_reduced_motion_support() -> None:
    styles = CSS.read_text(encoding="utf-8")
    assert "@media (max-width: 640px)" in styles
    assert "prefers-reduced-motion" in styles
    assert "focus-visible" in styles


def test_chat_javascript_parses() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable; JavaScript syntax check skipped")
    result = subprocess.run(
        [node, "--check", str(JS)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_sensitive_buyer_contact_details_are_redacted_before_submission() -> None:
    script = r"""
const { redactSensitiveText } = require(process.argv[1]);
const result = redactSensitiveText("联系 jane.doe@example.com，电话 +1 (415) 555-2671，收货地址：上海市浦东新区世纪大道100号");
console.log(JSON.stringify(result));
"""
    payload = _run_node_json(script)
    redacted = payload["text"]
    assert "jane.doe@example.com" not in redacted
    assert "415" not in redacted
    assert "世纪大道100号" not in redacted
    assert payload["categories"] == {"email": 1, "phone": 1, "address": 1}


def test_phone_redaction_preserves_numeric_sku_and_masks_phone_formats() -> None:
    script = r"""
const { redactSensitiveText } = require(process.argv[1]);
const values = ["SKU: 13800138000", "联系电话：13800138000", "415-555-2671"];
console.log(JSON.stringify(values.map(redactSensitiveText)));
"""
    sku, labeled_phone, formatted_phone = _run_node_json(script)
    assert sku["text"] == "SKU: 13800138000"
    assert sku["categories"]["phone"] == 0
    assert "13800138000" not in labeled_phone["text"]
    assert "415-555-2671" not in formatted_phone["text"]


def test_mock_response_runs_through_ui_and_displays_tool_result_sources_time_and_approval() -> None:
    script = _DOM_SHIM + r"""
const { mount } = require(process.argv[1]);
const root = makeRoot();
let captured = null;
const responsePayload = {
  status: "suggestion_only",
  reply: "已生成建议，仅供审批。\n结果内容 <script>alert(1)</script>",
  mode: "mock",
  is_mock: true,
  approval_status: "not_submitted",
  updated_at: "2026-12-26T16:30:00+08:00",
  conversation_id: "conv-ui-01",
  missing_fields: ["供应商交期"],
  follow_up_question: "请补充供应商交期。",
  tool_calls: [{
    name: "agent_supply_chain",
    arguments: { sku_key: "SKU-001" },
    status: "suggestion_only",
    result: { suggested_qty: "3" },
    sources: [{ name: "本地模拟库存", updated_at: "2026-12-26T15:00:00+08:00", is_mock: true }],
    updated_at: "2026-12-26T16:29:59+08:00",
    approval_status: "not_submitted",
    mode: "mock"
  }],
  result_cards: [{
    title: "SKU-001 补货建议",
    fields: { sku_key: "SKU-001", suggested_qty: "3" },
    sources: [{ name: "本地模拟库存", updated_at: "2026-12-26T15:00:00+08:00", is_mock: true }],
    updated_at: "2026-12-26T16:29:59+08:00",
    completeness: "partial",
    missing_fields: ["供应商交期"],
    approval_status: "not_submitted",
    is_mock: true,
    mode: "mock"
  }],
  sources: [{ name: "本地模拟库存", updated_at: "2026-12-26T15:00:00+08:00", is_mock: true }]
};
const app = mount(root, {
  fetchImpl: async (url, init) => {
    captured = { url, request: JSON.parse(init.body) };
    return { ok: true, status: 200, json: async () => responsePayload };
  }
});
const mode = root.querySelector(".ac-mode-select");
mode.value = "mock";
await mode.dispatchAsync("change", {});
const input = root.querySelector(".ac-input");
input.value = "查 SKU-001，联系 jane@example.com，电话 +1 (415) 555-2671，收货地址：上海市浦东新区世纪大道100号";
await root.querySelector(".ac-compose").requestSubmit();
console.log(JSON.stringify({
  captured,
  text: root.textContent,
  inputValue: input.value,
  hasScriptNode: Boolean(root.querySelector("script")),
  hasApprovalAction: Boolean(root.querySelector(".ac-approve")),
  conversation: app.element.textContent.includes("conv-ui-01")
}));
app.destroy();
"""
    payload = _run_node_json(script)
    assert payload["captured"]["url"] == "/api/chat"
    request = payload["captured"]["request"]
    assert request["mode"] == "mock"
    assert request["conversation_id"] is None
    assert "jane@example.com" not in request["message"]
    assert "415" not in request["message"]
    assert "世纪大道100号" not in request["message"]
    assert "jane@example.com" not in payload["text"]
    assert "415" not in payload["text"]
    assert "世纪大道100号" not in payload["text"]
    assert "[邮箱已遮蔽]" in payload["text"]
    assert "[电话已遮蔽]" in payload["text"]
    assert "[地址已遮蔽]" in payload["text"]
    assert payload["inputValue"] == ""
    assert "工具调用过程 · 1 项" in payload["text"]
    assert "agent_supply_chain" in payload["text"]
    assert "SKU-001 补货建议" in payload["text"]
    assert "本地模拟库存" in payload["text"]
    assert "2026-12-26T15:00:00+08:00" in payload["text"]
    assert "数据源更新时间" in payload["text"]
    assert "工具调用时间" in payload["text"]
    assert "未提交审批" in payload["text"]
    assert "模拟数据" in payload["text"]
    assert "需要补充信息" in payload["text"]
    assert "<script>alert(1)</script>" in payload["text"]
    assert payload["hasScriptNode"] is False
    assert payload["hasApprovalAction"] is False


def test_mock_followup_response_is_shown_and_reused_as_followup_prompt() -> None:
    script = _DOM_SHIM + r"""
const { mount } = require(process.argv[1]);
const root = makeRoot();
const app = mount(root, {
  fetchImpl: async () => ({
    ok: true,
    status: 200,
    json: async () => ({
      status: "clarification_needed",
      reply: "还缺少店铺和 SKU。",
      follow_up_question: "请补充店铺 ID 和 SKU。",
      missing_fields: ["store_id", "sku_key"],
      approval_status: "not_requested",
      mode: "erp"
    })
  })
});
root.querySelector(".ac-input").value = "查询库存";
await root.querySelector(".ac-compose").requestSubmit();
console.log(JSON.stringify({ text: root.textContent, placeholder: root.querySelector(".ac-input").getAttribute("placeholder") }));
app.destroy();
"""
    payload = _run_node_json(script)
    assert "等待补充信息" in payload["text"]
    assert "需要补充信息" in payload["text"]
    assert "store_id" in payload["text"]
    assert "sku_key" in payload["text"]
    assert payload["placeholder"] == "请补充店铺 ID 和 SKU。"


def test_mock_error_responses_have_explicit_missing_key_timeout_offline_and_route_states() -> None:
    script = _DOM_SHIM + r"""
const { mount } = require(process.argv[1]);
async function runCase(fetchImpl) {
  const root = makeRoot();
  const app = mount(root, { fetchImpl, timeoutMs: 30 });
  root.querySelector(".ac-input").value = "测试请求";
  await root.querySelector(".ac-compose").requestSubmit();
  const text = root.textContent;
  app.destroy();
  return text;
}
const missingKey = await runCase(async () => ({
  ok: false,
  status: 500,
  json: async () => ({ status: "error", error: "missing_api_key", message: "未配置 DeepSeek API key" })
}));
const timeout = await runCase(async () => { const error = new Error("timeout"); error.name = "AbortError"; throw error; });
const offline = await runCase(async () => { throw new TypeError("Failed to fetch"); });
const routeMissing = await runCase(async () => ({
  ok: false,
  status: 404,
  json: async () => ({ status: "error", message: "not found" })
}));
const injectionBlocked = await runCase(async () => ({
  ok: false,
  status: 400,
  json: async () => ({ status: "error", error: "prompt_injection_detected", message: "安全规则已拦截不可信指令。" })
}));
console.log(JSON.stringify({ missingKey, timeout, offline, routeMissing, injectionBlocked }));
"""
    payload = _run_node_json(script)
    assert "DeepSeek 密钥不可用" in payload["missingKey"]
    assert "DEEPSEEK_API_KEY" in payload["missingKey"]
    assert "对话请求超时" in payload["timeout"]
    assert "对话服务当前不可达" in payload["offline"]
    assert "不会自动切换到本地模拟" in payload["offline"]
    assert "对话接口尚未接入" in payload["routeMissing"]
    assert "安全规则已拦截" in payload["injectionBlocked"]


def test_tool_and_result_content_is_never_promoted_to_clickable_actions() -> None:
    source = JS.read_text(encoding="utf-8")
    assert "textContent" in source
    assert "href" not in source
    assert "window.open" not in source
    assert "submitPurchase" not in source
    assert "executeAction" not in source
    assert "不提供执行按钮" in source


def test_each_data_mode_keeps_its_own_conversation_id_and_transcript() -> None:
    script = _DOM_SHIM + r"""
const { mount } = require(process.argv[1]);
const root = makeRoot();
const modes = ["erp", "online", "import", "mock"];
const requests = [];
const turnCounts = Object.fromEntries(modes.map((mode) => [mode, 0]));
const app = mount(root, {
  fetchImpl: async (_url, init) => {
    const request = JSON.parse(init.body);
    requests.push(request);
    const turn = ++turnCounts[request.mode];
    return {
      ok: true,
      status: 200,
      json: async () => ({
        status: "ok",
        mode: request.mode,
        conversation_id: `conversation-${request.mode}-${turn}`,
        reply: `assistant-${request.mode}-turn-${turn}`
      })
    };
  }
});
const modeSelect = root.querySelector(".ac-mode-select");
const input = root.querySelector(".ac-input");
const messages = root.querySelector(".ac-messages");
async function sendInMode(mode, turn) {
  modeSelect.value = mode;
  await modeSelect.dispatchAsync("change", {});
  input.value = `user-${mode}-turn-${turn}`;
  await root.querySelector(".ac-compose").requestSubmit();
}
for (const mode of modes) await sendInMode(mode, 1);
for (const mode of modes) await sendInMode(mode, 2);
const transcripts = {};
for (const mode of modes) {
  modeSelect.value = mode;
  await modeSelect.dispatchAsync("change", {});
  transcripts[mode] = messages.textContent;
}
console.log(JSON.stringify({ requests, transcripts }));
app.destroy();
"""
    payload = _run_node_json(script)
    requests = payload["requests"]
    transcripts = payload["transcripts"]
    modes = ("erp", "online", "import", "mock")
    for index, mode in enumerate(modes):
        first_request = requests[index]
        second_request = requests[index + len(modes)]
        assert first_request["mode"] == mode
        assert first_request["conversation_id"] is None
        assert second_request["mode"] == mode
        assert second_request["conversation_id"] == f"conversation-{mode}-1"
        assert f"user-{mode}-turn-1" in transcripts[mode]
        assert f"assistant-{mode}-turn-1" in transcripts[mode]
        assert f"user-{mode}-turn-2" in transcripts[mode]
        assert f"assistant-{mode}-turn-2" in transcripts[mode]
        for other_mode in modes:
            if other_mode != mode:
                assert f"user-{other_mode}-turn-1" not in transcripts[mode]
                assert f"assistant-{other_mode}-turn-1" not in transcripts[mode]
                assert f"user-{other_mode}-turn-2" not in transcripts[mode]
                assert f"assistant-{other_mode}-turn-2" not in transcripts[mode]


def test_each_data_mode_keeps_an_independent_server_conversation() -> None:
    script = _DOM_SHIM + r"""
const { mount } = require(process.argv[1]);
const root = makeRoot();
const requests = [];
const turnCounts = {};
const app = mount(root, {
  fetchImpl: async (url, init) => {
    const request = JSON.parse(init.body);
    requests.push({ url, method: init.method, headers: init.headers, request });
    turnCounts[request.mode] = (turnCounts[request.mode] || 0) + 1;
    return {
      ok: true,
      status: 200,
      json: async () => ({
        status: "completed",
        reply: "已返回",
        mode: request.mode,
        conversation_id: `${request.mode}-session-${turnCounts[request.mode]}`
      })
    };
  }
});
const mode = root.querySelector(".ac-mode-select");
const input = root.querySelector(".ac-input");
const form = root.querySelector(".ac-compose");
async function send(selectedMode, text) {
  mode.value = selectedMode;
  input.value = text;
  await form.requestSubmit();
}
await send("erp", "ERP 首轮");
await send("online", "online 首轮");
await send("erp", "ERP 后续");
await send("import", "import 首轮");
await root.querySelector(".ac-btn").dispatchAsync("click", {});
await send("erp", "新对话 ERP 首轮");
console.log(JSON.stringify(requests));
app.destroy();
"""
    requests = _run_node_json(script)
    assert [item["url"] for item in requests] == ["/api/chat"] * 5
    assert [item["method"] for item in requests] == ["POST"] * 5
    assert all(item["headers"]["Content-Type"] == "application/json" for item in requests)
    assert [item["request"]["mode"] for item in requests] == ["erp", "online", "erp", "import", "erp"]
    assert [item["request"]["conversation_id"] for item in requests] == [
        None,
        None,
        "erp-session-1",
        None,
        None,
    ]
    assert [set(item["request"]) for item in requests] == [
        {"message", "conversation_id", "mode"}
    ] * 5


def test_real_model_label_only_renders_after_verified_real_model_success() -> None:
    script = _DOM_SHIM + r"""
const { mount } = require(process.argv[1]);
async function render(resp) {
  const root = makeRoot();
  const app = mount(root, {
    initialMode: "mock",
    fetchImpl: async () => ({ ok: true, status: 200, json: async () => resp }),
  });
  root.querySelector(".ac-input").value = "测试";
  await root.querySelector(".ac-compose").requestSubmit();
  const text = root.textContent;
  app.destroy();
  return text;
}
const realMock = await render({
  status: "completed",
  reply: "ok",
  mode: "mock",
  is_mock: true,
  real_model_succeeded: true,
});
const fakeMock = await render({
  status: "completed",
  reply: "ok",
  mode: "mock",
  is_mock: true,
  real_model_succeeded: false,
});
const errorFlag = await render({
  status: "missing_api_key",
  reply: "缺密钥",
  mode: "mock",
  is_mock: true,
  error_code: "missing_api_key",
  real_model_succeeded: true,
});
console.log(JSON.stringify({ realMock, fakeMock, errorFlag }));
"""
    payload = _run_node_json(script)
    assert "真实模型＋模拟业务数据" in payload["realMock"]
    assert "模拟数据" in payload["realMock"]
    assert "真实模型＋模拟业务数据" not in payload["fakeMock"]
    assert "真实 DeepSeek 模型" not in payload["fakeMock"]
    assert "模拟数据" in payload["fakeMock"]
    assert "真实模型＋模拟业务数据" not in payload["errorFlag"]
    assert "真实 DeepSeek 模型" not in payload["errorFlag"]


def test_frontend_masks_cjk_adjacent_grouped_and_mixed_separator_phones() -> None:
    script = r"""
const { redactSensitiveText } = require(process.argv[1]);
const samples = [
  "请联系138 0013.8000谢谢",
  "请联系138 0013 8000谢谢",
  "请联系13800138000谢谢",
  "电话：138.00138000",
  "邮箱buyer@example.com谢谢",
  "SKU: 13800138000",
  "2026-09-16 0.545181818181818",
  "2026-12-26 09:58 UTC",
];
console.log(JSON.stringify(samples.map((s) => redactSensitiveText(s).text)));
"""
    results = _run_node_json(script)
    assert results[0] == "请联系[电话已遮蔽]谢谢"
    assert results[1] == "请联系[电话已遮蔽]谢谢"
    assert results[2] == "请联系[电话已遮蔽]谢谢"
    assert results[3] == "电话：[电话已遮蔽]"
    assert results[4] == "邮箱[邮箱已遮蔽]谢谢"
    assert results[5] == "SKU: 13800138000"
    assert results[6] == "2026-09-16 0.545181818181818"
    assert results[7] == "2026-12-26 09:58 UTC"
