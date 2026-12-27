"""04-B-8 追加要求：整页视觉改版 + 信息精简契约测试（脱敏回放口径）。

默认主视图只给结论/关键数字(<=4)/来源一行/合并缺项/下一步；
白名单字段展示，嵌套对象不 JSON 入正文，展开入口保留证据。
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


def _node(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("无 node，JS 逻辑未实测")
    out = subprocess.run([node, "-e", script], capture_output=True, text=True,
                         timeout=30, cwd=str(CHAT))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_redesign_layout_contract():
    # 顶部一行：品牌/数据模式/连接态/新对话；安全提醒一句可展开
    assert "ac-safety-fold" in JS
    # 空态三条快捷问题，点击发送
    assert JS.count("ac-quick") >= 1
    for q in ["最近广告费用是多少？", "查询近期销售和利润情况", "最近有哪些商品需要补货？"]:
        assert q in JS, q
    # 展开入口清单
    for text in ["查看完整回答", "查看历史汇总", "查看诊断信息"]:
        assert text in JS, text
    # 白底单一强调色、粘性输入区、底部留白
    assert "position: sticky" in CSS
    assert "ac-summary" in CSS and "ac-metrics" in CSS


def test_no_field_dump_or_json_in_body_contract():
    # 不再遍历全部字段铺开、不再 JSON.stringify 嵌套对象到正文
    assert "Object.entries(fields)" not in JS
    assert "JSON.stringify(source)" not in JS
    assert "businessSummary" in JS


def test_business_summary_whitelist_max4_node():
    result = _node(
        "const api=require('./chat.js');"
        "const p={status:'pending_verification',mode:'erp',"
        "reply:'近期窗口无明细，无法核实。',"
        "result_cards:[{title:'广告费用',status:'pending_verification',"
        "reason_code:'ad_traffic_window_empty',"
        "fields:{history_total_ad_spend:'98,765.43 USD',internal_id:'X-1',"
        "debug:{a:{b:[1,2,3]}},ad_spend:null,note:'',empty_list:[],"
        "profit:'1,000 USD',ad_cost:'200 USD',roas:'5.0',acos:'20%',"
        "sales:'5,000 USD',orders:128},"
        "meta:{currency:'USD',source:'erp:ad_traffic'},"
        "missing_fields:['ad_traffic_window','store_id']}],"
        "sources:[{name:'erp:ad_traffic'}],tools:[{name:'t',status:'completed'}]};"
        "console.log(JSON.stringify(api.businessSummary(p)));"
    )
    assert len(result["metrics"]) <= 4
    flat = json.dumps(result, ensure_ascii=False)
    assert "internal_id" not in flat and "X-1" not in flat
    assert "{" not in result["conclusion"]
    assert "98,765.43" not in flat.split("history")[0]  # 历史不进主视图
    assert result["history"], "历史汇总应进折叠"
    assert "无法核实" in result["conclusion"]
    assert result["missingNote"]  # 合并缺项一条


def test_inventory_summary_node():
    result = _node(
        "const api=require('./chat.js');"
        "const p={status:'pending_verification',mode:'erp',reply:'零库存',"
        "result_cards:[{title:'单 SKU 库存',status:'pending_verification',"
        "fields:{sku_key:'MY-DEMO-R001-BL-S',warehouse_id:'322',warehouse_name:'华南仓',"
        "total_quantity:0,available_quantity:0,reserved_quantity:0},"
        "meta:{source:'erp:inventory',updated_at:'2026-12-27 16:00'},"
        "missing_fields:['store_id']}]};"
        "console.log(JSON.stringify(api.businessSummary(p)));"
    )
    flat = json.dumps(result, ensure_ascii=False)
    assert "MY-DEMO-R001-BL-S" in flat and "华南仓" in flat
    assert "可用 0 件" in flat and "总量 0 件" in flat and "预留 0 件" in flat
    assert "店铺未绑定" in flat
    assert "2026-12-27 16:00" in result["sourceLine"]


def test_long_reply_and_partial_and_tool_failure_node():
    result = _node(
        "const api=require('./chat.js');"
        "const long='结论先行。'+'细节。'.repeat(200);"
        "const a=api.businessSummary({status:'ok',reply:long,"
        "result_cards:[{title:'补货',summary:'目录未读完',"
        "fetched_range:{returned_count:100,total:1382,complete:false},"
        "meta:{source:'erp:inventory',completeness:'partial'}}]});"
        "const b=api.businessSummary({status:'error',error_code:'erp_network_error',"
        "message:'ERP 网络连接失败',reply:'业务失败，未自动切换数据模式。'});"
        "console.log(JSON.stringify({a,b}));"
    )
    assert result["a"]["hasFullReply"] is True
    assert len(result["a"]["conclusion"]) < 200  # 主视图不堆长文
    assert "100" in json.dumps(result["a"], ensure_ascii=False)
    assert "1382" in json.dumps(result["a"], ensure_ascii=False)
    assert "业务失败" in result["b"]["conclusion"] or "失败" in result["b"]["conclusion"]


def test_format_display_value_no_json_node():
    result = _node(
        "const api=require('./chat.js');"
        "console.log(JSON.stringify({obj:api.formatDisplayValue({a:1}),"
        "arr:api.formatDisplayValue([1,2]),zero:api.formatDisplayValue(0),"
        "nul:api.formatDisplayValue(null)}));"
    )
    assert "{" not in result["obj"] and "[" not in result["arr"]
    assert result["zero"] == "0"
    assert result["nul"] == ""
