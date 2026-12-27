"""04-B-8 Muse 线：用户端卡片可读性与五场景回放契约测试（脱敏回放口径）。

五句：最近广告费用 / 近期销售利润 / 利润广告对比 / 单 SKU 库存 / 补货候选。
JS 纯函数用 node 实测（无 node 跳过并标注），其余源码契约断言。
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
HTML = (CHAT / "index.html").read_text(encoding="utf-8")


def _node(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("无 node，JS 逻辑未实测")
    out = subprocess.run(
        [node, "-e", script], capture_output=True, text=True, timeout=30,
        cwd=str(CHAT),
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_no_innerhtml_and_root_relative_assets():
    assert "innerHTML" not in JS and "insertAdjacentHTML" not in JS
    # /chat 与 /chat/ 均可加载：根相对静态路径
    assert 'href="/chat/chat.css"' in HTML
    assert 'src="/chat/chat.js"' in HTML


def test_heading_list_code_rendering_contract():
    assert "ac-rich-h" in JS and "ac-rich-list" in JS and "ac-rich-code" in JS
    assert "ac-rich-h" in CSS and "overflow-x: hidden" in CSS


def test_card_headline_contract():
    for text in ["查询期间", "期间未确认", "币种", "结论", "历史总额", "无法核实"]:
        assert text in JS, text
    assert "cardHeadline" in JS


def test_partial_narrow_hint_and_label_association():
    assert "收窄" in JS  # 部分分页提示收窄范围
    assert "htmlFor" in JS  # label 与控件关联
    assert "ac-sr-only" in JS or "ac-sr-only" in CSS


def test_rich_text_heading_list_code_node():
    result = _node(
        "const api=require('./chat.js');"
        "const blocks=api.parseRichText('# 结论\\n- 甲 **粗**\\n- 乙 `SKU-1`\\n1. 第一\\n正文<script>alert(1)</script>');"
        "console.log(JSON.stringify(blocks));"
    )
    types = [b["type"] for b in result]
    assert "heading" in types and "list" in types
    flat = json.dumps(result, ensure_ascii=False)
    assert "<script>alert(1)</script>" in flat  # 注入文本原样纯文本
    assert '"code":true' in flat.replace(" ", "") or '"code": true' in flat


def test_card_headline_recent_vs_history_node():
    result = _node(
        "const api=require('./chat.js');"
        "const empty=api.cardHeadline({title:'广告费用',reason_code:'ad_traffic_window_empty',"
        "fields:{history_total_ad_spend:'12345.67 USD'},meta:{currency:'USD',source:'erp:ad_traffic'}});"
        "const dated=api.cardHeadline({title:'利润',summary:'近期利润待核实',"
        "meta:{period:'2026-12-01 至 2026-12-27',currency:'USD',scope:'全部店铺',source:'erp:profit'},"
        "missing_fields:['settlements']});"
        "console.log(JSON.stringify({empty,dated}));"
    )
    # 窗口无明细：无法核实、期间未确认，历史总额单列不当近期主数字
    assert result["empty"]["period"] == "期间未确认"
    assert "无法核实" in result["empty"]["conclusion"]
    assert result["empty"]["history"], "历史总额应单列"
    assert "12345.67" not in result["empty"]["conclusion"]
    assert result["dated"]["period"].startswith("2026-12-01")
    assert result["dated"]["currency"] == "USD"
    assert result["dated"]["missing"]


def test_inventory_zero_vs_unknown_node():
    result = _node(
        "const api=require('./chat.js');"
        "const inv=api.cardHeadline({title:'库存',fields:{sku_key:'DEMO-SKU',warehouse_id:'322',"
        "total_quantity:0,available_quantity:0,reserved_quantity:0},missing_fields:['store_id']});"
        "console.log(JSON.stringify(inv));"
    )
    text = json.dumps(result, ensure_ascii=False)
    assert "322" in text and "store_id" in text
    # 0 是真实零库存，不显示成未知/未提供
    assert result["inventory"]["total"] == "0"
    assert result["inventory"]["available"] == "0"


def test_five_scenario_replay_labels():
    # 五场景展示文案契约（回放 fixture 同构，见 replay/replay.html）
    for text in ["已读取", "并非没有商品", "店铺缺失", "业务失败", "部分分页",
                 "原始 JSON", "配置状态", "实测连通", "尚未实测"]:
        assert text in JS, text
