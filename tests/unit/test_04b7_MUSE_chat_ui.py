"""04-B-7 Muse 线：用户端对话工作台前端契约测试（脱敏回放口径）。

覆盖：正文加粗/表格安全渲染、防注入、原始 JSON 折叠、/api/erp/status
配置与实测连通分离、HTTP 200 业务失败/partial/缺字段/网络不可达区分，
以及零库存/店铺缺失/利润 400/广告分页回放 fixture 的展示文案契约。
JS 逻辑用 node 实测（无 node 时跳过该项并如实标注），其余为源码契约断言。
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHAT = ROOT / "src/ecommerce_agent_platform/interface/web/static/chat"
JS = (CHAT / "chat.js").read_text(encoding="utf-8")
CSS = (CHAT / "chat.css").read_text(encoding="utf-8")


def test_no_innerhtml_injection_surface():
    assert "innerHTML" not in JS
    assert "insertAdjacentHTML" not in JS
    assert "document.write" not in JS


def test_rich_text_rendering_present():
    assert "parseRichText" in JS
    assert "renderRichText" in JS
    assert 'el("strong"' in JS or "createElement(\"strong\")" in JS
    assert 'el("table"' in JS
    assert "ac-rich-table" in JS and "ac-rich-table" in CSS


def test_raw_json_folded_details():
    assert "ac-raw-json" in JS and "ac-raw-json" in CSS
    assert "原始 JSON" in JS
    assert 'el("details", "ac-raw-json")' in JS


def test_erp_status_config_vs_probe_separate():
    assert "/api/erp/status" in JS
    assert "配置状态" in JS
    assert "实测连通" in JS
    assert "configured" in JS and "last_probe" in JS
    assert "未代表已联网" in JS or "不代表已联网" in JS
    assert "ERP 状态接口不可达" in JS


def test_error_kinds_distinguished():
    assert "业务失败" in JS          # HTTP 200 + status=error/stop
    assert "部分分页" in JS or "分页未读完" in JS  # partial
    assert "缺失字段" in JS          # 缺字段（既有）
    assert "网络不可达" in JS or "当前不可达" in JS  # fetch 抛错
    # 既有来源/工具记录不得丢失
    assert "renderSources" in JS and "renderTool" in JS
    assert "工具调用过程" in JS


def test_replay_scenario_labels():
    # 零库存 / 店铺缺失 / 利润 400 / 广告分页 的展示契约
    assert "店铺缺失" in JS          # missingFieldLabel store_id
    assert "HTTP 400" in JS or "responseStatus" in JS  # 利润 400 走 HTTP 错误分支保留状态码
    assert "已读取" in JS            # 广告/目录分页已读范围


@pytest.mark.skipif(shutil.which("node") is None, reason="环境无 node，JS 逻辑单测未跑")
def test_rich_text_logic_with_node():
    script = r"""
const api = require(process.argv[1]);
const out = {};
out.bold = api.parseRichText("库存 **为零**，请补货");
out.table = api.parseRichText("| 指标 | 值 |\n|---|---|\n| 利润 | **400** |\n| 广告 | 12 |");
out.inject = api.parseRichText('<script>alert(1)</script> 与 <img src=x onerror=alert(2)>');
out.plain = api.parseRichText("第一行\n第二行");
console.log(JSON.stringify(out));
"""
    proc = subprocess.run(
        ["node", "-e", script, str(CHAT / "chat.js")],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    segs = out["bold"][0]["segments"]
    assert {"text": "为零", "bold": True} in segs
    table = [b for b in out["table"] if b["type"] == "table"][0]
    assert table["head"][0][0]["text"] == "指标"
    assert table["rows"][0][1][0] == {"text": "400", "bold": True}
    # 注入文本只作为纯文本段保留，不产生任何 HTML 结构
    inject_text = "".join(s["text"] for b in out["inject"] for s in b.get("segments", []))
    assert "<script>alert(1)</script>" in inject_text
    assert "onerror=alert(2)" in inject_text
    assert all(b["type"] == "p" for b in out["inject"])
    assert len(out["plain"]) == 1 and "\n" in "".join(
        s["text"] for s in out["plain"][0]["segments"])


def test_backend_network_wording_not_unreachable_source_contract():
    # 后端已返回 JSON 时，error_code/message 含 network/网络不得判不可达：
    # 分类必须是纯函数且只看「有无后端响应 / fetch 是否 reject / onLine」。
    assert "classifyChatFailure" in JS
    assert "payload.error_code" in JS  # 保留后端 error_code 展示


@pytest.mark.skipif(shutil.which("node") is None, reason="环境无 node，JS 逻辑单测未跑")
def test_classify_chat_failure_with_node():
    script = r"""
const api = require(process.argv[1]);
const out = {};
// 后端 JSON 业务错误：含 erp_network_error 与「网络」字样 → 业务错误，保留 code/message
out.backend = api.classifyChatFailure({
  payload: { status: "error", error_code: "erp_network_error",
             message: "ERP 网络连接失败，请稍后重试" },
  responseStatus: 502, online: true,
});
// HTTP 200 业务失败同样是业务错误
out.backend200 = api.classifyChatFailure({
  payload: { status: "error", error_code: "erp_network_error", message: "网络异常" },
  responseStatus: 200, online: true,
});
// fetch reject（TypeError）→ 不可达
out.fetchReject = api.classifyChatFailure({
  fetchError: { name: "TypeError", message: "Failed to fetch" }, online: true,
});
// navigator.onLine === false 且无后端响应 → 不可达
out.offline = api.classifyChatFailure({ online: false });
// fetch 超时 abort → 超时（与不可达区分）
out.timeout = api.classifyChatFailure({
  fetchError: { name: "AbortError" }, timedOut: true, online: true,
});
console.log(JSON.stringify(out));
"""
    proc = subprocess.run(
        ["node", "-e", script, str(CHAT / "chat.js")],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["backend"]["kind"] == "business"
    assert out["backend"]["code"] == "erp_network_error"
    assert "ERP 网络连接失败" in out["backend"]["message"]
    assert out["backend200"]["kind"] == "business"
    assert out["fetchReject"]["kind"] == "unreachable"
    assert out["offline"]["kind"] == "unreachable"
    assert out["timeout"]["kind"] == "timeout"
