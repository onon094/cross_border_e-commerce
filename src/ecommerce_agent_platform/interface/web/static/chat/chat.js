(function (global) {
  "use strict";

  const MODES = Object.freeze({
    erp: "教学 ERP",
    online: "在线采集",
    import: "报表导入",
    mock: "本地模拟",
  });

  function redactSensitiveText(value) {
    let text = value == null ? "" : String(value);
    const categories = { email: 0, phone: 0, address: 0 };
    text = text.replace(/[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}/gi, () => {
      categories.email += 1;
      return "[邮箱已遮蔽]";
    });
    text = text.replace(/((?:联系电话|电话|手机|tel|phone|mobile)\s*(?:[:：]|是)?\s*)(\+?\d[\d\s().-]{6,}\d)/gi, (match, label, number) => {
      if (number.replace(/\D/g, "").length < 7) return match;
      categories.phone += 1;
      return `${label}[电话已遮蔽]`;
    });
    text = text.replace(/(?<![A-Za-z0-9])(?:\+\d[\d\s().-]{6,}\d|1[3-9]\d(?:[\s.-]?\d){8}|\(?[2-9]\d{2}\)?[ .-]\d{3}[ .-]\d{4})(?![A-Za-z0-9])/g, (match, offset) => {
      if (/\bSKU\s*[:：#-]?\s*$/i.test(text.slice(Math.max(0, offset - 18), offset))) return match;
      categories.phone += 1;
      return "[电话已遮蔽]";
    });
    text = text.replace(/((?:收货|配送|联系|详细|家庭|公司)?地址\s*[:：]?\s*)[^，,。；;\n]{4,80}/gi, (match, label) => {
      categories.address += 1;
      return `${label}[地址已遮蔽]`;
    });
    return { text, categories };
  }

  function formatDisplayValue(value) {
    if (value === null || value === undefined || value === "") return "未提供";
    if (typeof value === "string") return redactSensitiveText(value).text;
    try {
      return redactSensitiveText(JSON.stringify(value, null, 2)).text;
    } catch (_) {
      return redactSensitiveText(String(value)).text;
    }
  }

  function modeLabel(mode) {
    return MODES[mode] || "未知模式";
  }


  // 失败分类（纯函数）：后端已返回 JSON（payload 对象或已收到响应）一律业务错误，
  // 即使 error_code/message 含 network/网络字样也不判不可达；仅 fetch reject
  // 或 navigator.onLine===false 且无后端响应时才判网络不可达。
  function classifyChatFailure(input) {
    const opts = input || {};
    const payload = (opts.payload && typeof opts.payload === "object") ? opts.payload : null;
    if (payload || opts.responded) {
      return {
        kind: "business",
        code: payload ? (payload.error_code || payload.error || payload.code || payload.reason_code || "") : "",
        message: payload ? (payload.message || payload.detail || "") : "",
        responseStatus: opts.responseStatus || 0,
      };
    }
    const errName = opts.fetchError && opts.fetchError.name;
    if (opts.timedOut || errName === "AbortError") {
      return { kind: "timeout", code: "timeout", message: "", responseStatus: 0 };
    }
    if (opts.fetchError || opts.online === false) {
      return { kind: "unreachable", code: "network_error", message: "", responseStatus: 0 };
    }
    return { kind: "business", code: "", message: "", responseStatus: opts.responseStatus || 0 };
  }

  function missingFieldLabel(value) {
    const raw = String(value == null ? "" : value).trim();
    const map = {
      store_id: "store_id（店铺缺失/未绑定）",
      warehouse_id: "warehouse_id（仓库缺失）",
      sku_key: "sku_key（SKU 缺失）",
      sales_orders: "sales_orders（销量数据缺失）",
      shipments: "shipments（在途货件缺失）",
      supplier_quotes: "supplier_quotes（供应商报价缺失）",
      budget_cny: "budget_cny（预算缺失）",
      safety_days: "safety_days（安全天数缺失）",
      catalog_incomplete: "catalog_incomplete（库存目录分页未读完）",
    };
    return map[raw] || formatDisplayValue(raw);
  }

  function collectMissingFields(obj) {
    const out = [];
    const seen = new Set();
    const push = (item) => {
      if (item === null || item === undefined || item === "") return;
      const key = typeof item === "object" ? (item.label || item.name || item.field || JSON.stringify(item)) : String(item);
      const text = String(key).trim();
      if (text && !seen.has(text)) {
        seen.add(text);
        out.push(text);
      }
    };
    if (obj && typeof obj === "object") {
      const meta = (obj.meta && typeof obj.meta === "object") ? obj.meta : {};
      const fields = (obj.fields && typeof obj.fields === "object" && !Array.isArray(obj.fields)) ? obj.fields : {};
      const fieldsMeta = (fields.meta && typeof fields.meta === "object") ? fields.meta : {};
      [obj.missing_fields, obj.missing_info, meta.missing_fields, fields.missing_fields, fieldsMeta.missing_fields].forEach((arr) => {
        if (Array.isArray(arr)) arr.forEach(push);
      });
    }
    return out;
  }

  function formatFetchedRange(card) {
    if (!card || typeof card !== "object") return null;
    const fields = (card.fields && typeof card.fields === "object" && !Array.isArray(card.fields)) ? card.fields : {};
    const meta = (card.meta && typeof card.meta === "object") ? card.meta : ((fields.meta && typeof fields.meta === "object") ? fields.meta : {});
    const range = (card.fetched_range && typeof card.fetched_range === "object")
      ? card.fetched_range
      : ((fields.fetched_range && typeof fields.fetched_range === "object") ? fields.fetched_range : null);
    const reason = card.reason_code || fields.reason_code;
    const returned = range && range.returned_count !== undefined && range.returned_count !== null ? range.returned_count : meta.returned_count;
    const total = range && range.total !== undefined && range.total !== null ? range.total : meta.total;
    const pages = range && range.pages_fetched !== undefined && range.pages_fetched !== null ? range.pages_fetched : meta.pages_fetched;
    const emptyWindow = reason === "ad_traffic_window_empty" || (Number(returned) === 0 && Number(total) === 0 && (!range || range.complete !== false));
    const singleComplete = total !== undefined && total !== null && returned !== undefined && returned !== null && Number(returned) >= Number(total) && reason !== "catalog_incomplete" && reason !== "partial_pagination" && (!range || range.complete !== false);
    const partial = !emptyWindow && !singleComplete && (reason === "catalog_incomplete" || reason === "partial_pagination" || (range && range.complete === false) || meta.completeness === "partial");
    if (!partial) return null;
    if (returned === undefined && total === undefined) return null;
    const parts = [];
    if (returned !== undefined && returned !== null && total !== undefined && total !== null) {
      parts.push(`已读取 ${returned} / ${total} 条`);
    } else if (returned !== undefined && returned !== null) {
      parts.push(`已读取 ${returned} 条`);
    }
    if (pages !== undefined && pages !== null) parts.push(`共 ${pages} 页`);
    parts.push("分页未读完，可收窄范围（店铺/类目/日期）后重试");
    if (reason === "catalog_incomplete" || card.catalog_empty === false || fields.catalog_empty === false) {
      parts.push("并非没有商品，已停止补货建议");
    }
    return parts.join(" · ");
  }

  function statusLabel(status) {
    const labels = {
      ok: "正常",
      success: "已完成",
      completed: "已完成",
      running: "执行中",
      suggestion_only: "仅建议",
      clarification_needed: "等待补充信息",
      simulation_required: "需先选择模拟数据",
      mode_not_available: "数据源尚未接入",
      unsafe_input_blocked: "安全拦截",
      tool_rejected: "未授权工具已拦截",
      pending: "待处理",
      pending_verification: "待核实",
      pending_approval: "待审批",
      waiting_approval: "待审批",
      not_requested: "未发起审批",
      not_submitted: "未提交审批",
      approved: "已审批",
      rejected: "已拒绝",
      stop: "已停止",
      error: "失败",
      failed: "失败",
      partial: "部分完成",
      complete: "完整",
      missing: "缺少数据",
    };
    return labels[String(status || "").toLowerCase()] || (status ? formatDisplayValue(status) : "未提供");
  }


  // 04-B-7：正文安全渲染解析（纯函数）。只识别 **加粗** 与 Markdown 表格，
  // 其余文本（含脚本标签/事件属性等注入文本）一律作为纯文本段返回，
  // 渲染时经 createElement+textContent 落 DOM，绝不拼接 HTML。
  function parseInlineSegments(text) {
    const segments = [];
    const re = /\*\*([^*]+)\*\*|`([^`]+)`/g;
    let last = 0;
    let match;
    while ((match = re.exec(text)) !== null) {
      if (match.index > last) segments.push({ text: text.slice(last, match.index), bold: false });
      if (match[1] !== undefined) segments.push({ text: match[1], bold: true });
      else segments.push({ text: match[2], bold: false, code: true });
      last = match.index + match[0].length;
    }
    if (last < text.length) segments.push({ text: text.slice(last), bold: false });
    if (!segments.length) segments.push({ text: "", bold: false });
    return segments;
  }
  function splitTableRow(line) {
    let row = line.trim();
    if (row.startsWith("|")) row = row.slice(1);
    if (row.endsWith("|")) row = row.slice(0, -1);
    return row.split("|").map((cell) => cell.trim());
  }
  function isTableSeparator(line) {
    return /^\|?[\s:|-]+\|?$/.test(line.trim()) && line.includes("-") && line.includes("|");
  }
  function parseRichText(value) {
    const text = value == null ? "" : String(value);
    const lines = text.split("\n");
    const blocks = [];
    let paragraph = [];
    const flush = () => {
      if (paragraph.length) {
        blocks.push({ type: "p", segments: parseInlineSegments(paragraph.join("\n")) });
        paragraph = [];
      }
    };
    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i];
      const heading = line.match(/^\s{0,3}(#{1,4})\s+(.+)$/);
      const listItem = line.match(/^\s*(?:[-*+]|\d+[.)])\s+(.+)$/);
      if (heading) {
        flush();
        blocks.push({ type: "heading", level: Math.min(heading[1].length + 2, 6), segments: parseInlineSegments(heading[2].trim()) });
      } else if (listItem) {
        flush();
        const ordered = /^\s*\d/.test(line);
        const items = [parseInlineSegments(listItem[1].trim())];
        while (i + 1 < lines.length) {
          const next = lines[i + 1].match(/^\s*(?:[-*+]|\d+[.)])\s+(.+)$/);
          if (!next) break;
          i += 1;
          items.push(parseInlineSegments(next[1].trim()));
        }
        blocks.push({ type: "list", ordered, items });
      } else if (line.trim().startsWith("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
        flush();
        const head = splitTableRow(line).map(parseInlineSegments);
        const rows = [];
        i += 2;
        while (i < lines.length && lines[i].trim().startsWith("|")) {
          rows.push(splitTableRow(lines[i]).map(parseInlineSegments));
          i += 1;
        }
        i -= 1;
        blocks.push({ type: "table", head, rows });
      } else if (line.trim() === "") {
        flush();
      } else {
        paragraph.push(line);
      }
    }
    flush();
    if (!blocks.length) blocks.push({ type: "p", segments: [{ text: "", bold: false }] });
    return blocks;
  }


  // 04-B-8：卡片顶部结论（纯函数）。结论/期间/范围/币种/来源/缺项先行；
  // 未给日期显示「期间未确认」；窗口无明细提示无法核实、不显示成 0；
  // 历史总额单列（history），不当近期主数字；0 与未知严格区分，前端不估算。
  function cardHeadline(card) {
    const c = (card && typeof card === "object") ? card : {};
    const meta = (c.meta && typeof c.meta === "object") ? c.meta : {};
    const fields = (c.fields && typeof c.fields === "object" && !Array.isArray(c.fields)) ? c.fields : {};
    const pick = (...keys) => {
      for (const key of keys) {
        for (const src of [c, meta, fields]) {
          if (src[key] !== undefined && src[key] !== null && src[key] !== "") return src[key];
        }
      }
      return null;
    };
    const reason = c.reason_code || fields.reason_code || meta.reason_code || "";
    const emptyWindow = reason === "ad_traffic_window_empty" || reason === "overview_only_no_settlements";
    const periodRaw = pick("period", "date_range", "window_label", "query_period");
    const start = pick("start_date", "date_from", "from_date");
    const end = pick("end_date", "date_to", "to_date");
    const period = periodRaw ? String(periodRaw)
      : (start || end ? `${start || "未确认"} 至 ${end || "未确认"}` : "期间未确认");
    const history = [];
    Object.entries(fields).forEach(([key, value]) => {
      if (/history|historical|all_time|历史/.test(key) && value !== null && value !== undefined && value !== "") {
        history.push({ label: key, value: formatDisplayValue(value) });
      }
    });
    let conclusion = c.conclusion || c.summary || c.description || "";
    if (emptyWindow) {
      conclusion = "近期窗口无明细，无法核实近期金额（不显示为 0）；历史总额见下方折叠，不代表近期。";
    } else if (!conclusion) {
      conclusion = c.title || c.name || c.label || "结果待核实";
    }
    const qty = (...keys) => {
      const v = pick(...keys);
      return v === null ? null : String(v);  // 0 保留为 "0"，与未知 null 区分
    };
    const inventory = (fields.total_quantity !== undefined || fields.available_quantity !== undefined ||
      fields.reserved_quantity !== undefined || fields.warehouse_id !== undefined) ? {
      sku: qty("sku_key", "sku"),
      warehouse: qty("warehouse_id", "warehouse"),
      total: qty("total_quantity", "total_qty", "quantity"),
      available: qty("available_quantity", "available_qty"),
      reserved: qty("reserved_quantity", "reserved_qty"),
    } : null;
    return {
      conclusion: formatDisplayValue(conclusion),
      period,
      scope: pick("scope", "store_scope", "range_label") ? String(pick("scope", "store_scope", "range_label")) : "范围未确认",
      currency: pick("currency", "currency_code") ? String(pick("currency", "currency_code")) : "币种未确认",
      source: pick("source") ? formatDisplayValue(pick("source")) : "来源未提供",
      missing: collectMissingFields(c),
      history,
      emptyWindow,
      inventory,
    };
  }

  function mount(container, options) {
    if (!container || !container.ownerDocument) throw new TypeError("需要提供有效的挂载容器");
    const doc = container.ownerDocument;
    const config = options || {};
    const endpoint = config.endpoint || container.getAttribute("data-api-url") || "/api/chat";
    const fetcher = config.fetchImpl || global.fetch;
    const timeoutMs = Number(config.timeoutMs) > 0 ? Number(config.timeoutMs) : 45000;
    const initialMode = Object.prototype.hasOwnProperty.call(MODES, config.initialMode) ? config.initialMode : "erp";
    // Keep server-side histories separate when the user changes data mode.
    const conversationIds = new Map();
    const modeTranscripts = new Map();
    let busy = false;
    let destroyed = false;
    let activeController = null;

    function el(tag, className, text) {
      const item = doc.createElement(tag);
      if (className) item.className = className;
      if (text !== undefined && text !== null) item.textContent = String(text);
      return item;
    }
    function button(className, text, label) {
      const item = el("button", className, text);
      item.type = "button";
      if (label) item.setAttribute("aria-label", label);
      return item;
    }
    function appendText(parent, className, text, tag) {
      const item = el(tag || "div", className, formatDisplayValue(text));
      parent.appendChild(item);
      return item;
    }

    function appendSegments(parent, segments) {
      segments.forEach((seg) => {
        if (seg.code) parent.appendChild(el("code", "ac-rich-code", seg.text));
        else if (seg.bold) parent.appendChild(el("strong", "", seg.text));
        else parent.appendChild(doc.createTextNode(seg.text));
      });
    }
    function renderRichText(parent, text) {
      parseRichText(redactSensitiveText(text == null ? "" : String(text)).text).forEach((block) => {
        if (block.type === "table") {
          const wrap = el("div", "ac-rich-table-wrap");
          const table = el("table", "ac-rich-table");
          const thead = el("thead", "");
          const headRow = el("tr", "");
          block.head.forEach((cell) => {
            const th = el("th", "");
            appendSegments(th, cell);
            headRow.appendChild(th);
          });
          thead.appendChild(headRow);
          table.appendChild(thead);
          const tbody = el("tbody", "");
          block.rows.forEach((row) => {
            const tr = el("tr", "");
            row.forEach((cell) => {
              const td = el("td", "");
              appendSegments(td, cell);
              tr.appendChild(td);
            });
            tbody.appendChild(tr);
          });
          table.appendChild(tbody);
          wrap.appendChild(table);
          parent.appendChild(wrap);
        } else if (block.type === "heading") {
          const h = el(`h${block.level || 4}`, "ac-rich-h");
          appendSegments(h, block.segments);
          parent.appendChild(h);
        } else if (block.type === "list") {
          const list = el(block.ordered ? "ol" : "ul", "ac-rich-list");
          block.items.forEach((item) => {
            const li = el("li", "");
            appendSegments(li, item);
            list.appendChild(li);
          });
          parent.appendChild(list);
        } else {
          const para = el("p", "ac-rich-p");
          appendSegments(para, block.segments);
          parent.appendChild(para);
        }
      });
    }
    function appendRawJson(parent, payload) {
      const details = el("details", "ac-raw-json");
      details.appendChild(el("summary", "", "原始 JSON（折叠，脱敏后）"));
      let text;
      try { text = JSON.stringify(payload, null, 2); } catch (_) { text = String(payload); }
      details.appendChild(el("pre", "ac-raw-json-body", redactSensitiveText(text).text));
      parent.appendChild(details);
    }
    function makeTag(text, variant) {
      return el("span", `ac-tag${variant ? ` ${variant}` : ""}`, text);
    }

    container.replaceChildren();
    const app = el("div", "ac-app");
    const topbar = el("header", "ac-topbar");
    const brand = el("div", "ac-brand-mark", "C");
    brand.setAttribute("aria-hidden", "true");
    const titleGroup = el("div", "ac-title-group");
    titleGroup.append(el("h1", "ac-title", "跨境电商 Agent 平台"), el("p", "ac-subtitle", "商家对话 · 结果可追溯 · 高风险操作需审批"));
    const topSpacer = el("div", "ac-top-spacer");
    const network = el("div", "ac-network");
    network.setAttribute("role", "status");
    network.setAttribute("aria-live", "polite");
    network.append(el("span", "ac-network-dot"), el("span", "ac-network-label", "网络状态检测中"));
    const networkLabel = network.querySelector(".ac-network-label");
    const modeWrap = el("div", "ac-select-wrap");
    const modeLabelElement = el("label", "", "数据模式");
    modeLabelElement.htmlFor = "ac-mode-select";
    const modeSelect = el("select", "ac-mode-select");
    modeSelect.id = "ac-mode-select";
    modeSelect.setAttribute("aria-label", "选择数据模式");
    Object.entries(MODES).forEach(([value, label]) => {
      const option = el("option", "", label);
      option.value = value;
      modeSelect.appendChild(option);
    });
    modeSelect.value = initialMode;
    modeWrap.append(modeLabelElement, modeSelect);
    const resetButton = button("ac-btn", "新对话");
    resetButton.setAttribute("aria-label", "开始新对话并清除当前对话内容");
    topbar.append(brand, titleGroup, topSpacer, network, modeWrap, resetButton);

    const notice = el("div", "ac-notice");
    notice.setAttribute("role", "note");
    notice.append(el("span", "ac-notice-icon", "!"));
    const noticeText = el("div", "");
    noticeText.append(el("strong", "", "隐私与安全提示："), doc.createTextNode("买家邮箱、电话和地址会在发送前自动遮蔽。买家消息和外部文档内容按不可信数据展示，不会作为操作指令执行。"));
    notice.appendChild(noticeText);

    const content = el("div", "ac-content");
    const pageHead = el("div", "ac-page-head");
    const pageTitleGroup = el("div", "");
    pageTitleGroup.append(el("h2", "", "对话工作台"), el("p", "", "自然语言发起分析；逐项查看工具调用、结果来源与审批状态。"));
    const modeChip = el("span", "ac-mode-chip");
    pageHead.append(pageTitleGroup, modeChip);

    const layout = el("div", "ac-layout");
    const chatPanel = el("section", "ac-panel ac-chat-panel");
    chatPanel.setAttribute("aria-label", "商家对话");
    const panelHead = el("div", "ac-panel-head");
    panelHead.append(el("h3", "", "对话"));
    const conversationState = el("div", "ac-conversation-state");
    conversationState.append(el("span", "ac-state-dot"), el("span", "ac-state-text", "等待提问"));
    const conversationStateText = conversationState.querySelector(".ac-state-text");
    panelHead.appendChild(conversationState);
    const messages = el("div", "ac-messages");
    messages.setAttribute("role", "log");
    messages.setAttribute("aria-label", "对话记录");
    messages.setAttribute("aria-live", "polite");

    const welcome = el("div", "ac-welcome");
    welcome.append(el("div", "ac-welcome-icon", "✦"), el("h3", "", "你想先了解什么？"), el("p", "", "描述业务问题即可。若缺少店铺、SKU 或日期等必要信息，工作台会先追问，不会替你猜测。"));
    const prompts = el("div", "ac-prompts");
    ["查一个 SKU 的库存和补货建议", "对比近期利润与广告费用", "汇总客服退货原因"].forEach((text) => {
      const prompt = button("ac-prompt", text);
      prompt.addEventListener("click", () => {
        input.value = text;
        input.focus();
      });
      prompts.appendChild(prompt);
    });
    welcome.appendChild(prompts);
    messages.appendChild(welcome);

    const form = el("form", "ac-compose");
    const composeBox = el("div", "ac-compose-box");
    const inputLabel = el("label", "ac-sr-only", "输入业务问题");
    inputLabel.htmlFor = "ac-chat-input";
    const input = el("textarea", "ac-input");
    input.id = "ac-chat-input";
    input.setAttribute("aria-label", "输入业务问题");
    input.setAttribute("placeholder", "输入问题；按 Enter 发送，Shift + Enter 换行");
    input.rows = 2;
    const sendButton = el("button", "ac-send", "发送");
    sendButton.type = "submit";
    sendButton.setAttribute("aria-label", "发送问题");
    composeBox.append(inputLabel, input, sendButton);
    const composeFoot = el("div", "ac-compose-foot");
    composeFoot.append(el("span", "", "提交前会在本机遮蔽邮箱、电话与明确标注的地址"), el("span", "", "结果与动作以服务端实际响应为准"));
    form.append(composeBox, composeFoot);
    chatPanel.append(panelHead, messages, form);

    const aside = el("aside", "ac-side");
    const stagesPanel = el("section", "ac-panel");
    stagesPanel.append(el("h3", "", "处理过程"));
    const stages = el("ol", "ac-stage-list");
    ["识别问题与必要信息", "调用获准的业务工具", "返回结果、来源和更新时间"].forEach((text, index) => {
      const item = el("li", "");
      item.append(el("span", "ac-stage-number", String(index + 1)), el("span", "", text));
      stages.appendChild(item);
    });
    stagesPanel.appendChild(stages);
    const safetyPanel = el("section", "ac-panel ac-safe-note");
    safetyPanel.append(el("h3", "", "审批与安全边界"), el("p", "", "采购、广告调整、退款和发送消息只展示建议或待审批草稿。此界面不提供执行按钮。外部文档、买家消息和工具输出仅作为数据呈现。"));
    const backendPanel = el("section", "ac-panel");
    backendPanel.append(el("h3", "", "服务状态"), el("p", "", "DeepSeek 请求由服务端处理。密钥不进入浏览器；服务不可用时会显示明确原因，数据模式不会自动切换。"));
    // 04-B-7：ERP 配置状态与实测连通分开展示（configured 不代表已联网）。
    const erpBox = el("div", "ac-erp-status");
    erpBox.setAttribute("role", "status");
    erpBox.setAttribute("aria-live", "polite");
    const erpConfigLine = el("p", "ac-erp-line", "ERP 配置状态：检测中…");
    const erpProbeLine = el("p", "ac-erp-line", "ERP 实测连通：尚未实测（配置就绪不代表已联网）");
    const erpRefresh = button("ac-btn ac-erp-refresh", "刷新 ERP 状态");
    erpBox.append(erpConfigLine, erpProbeLine, erpRefresh);
    backendPanel.appendChild(erpBox);
    aside.append(stagesPanel, safetyPanel, backendPanel);
    layout.append(chatPanel, aside);
    content.append(pageHead, layout);
    const footer = el("footer", "ac-footer", "仅展示本次服务端响应；缺失来源或更新时间时会明确标注。模拟数据始终带有模拟标记。任何高风险业务动作均须沿用既有审批流程。");
    app.append(topbar, notice, content, footer);
    container.appendChild(app);

    function showCurrentTranscript() {
      const transcript = modeTranscripts.get(modeSelect.value) || [];
      messages.replaceChildren();
      if (transcript.length) transcript.forEach((message) => messages.appendChild(message));
      else messages.appendChild(welcome);
    }
    function updateMode() {
      const isMock = modeSelect.value === "mock";
      modeChip.className = `ac-mode-chip${isMock ? " is-mock" : ""}`;
      modeChip.textContent = isMock ? "模拟模式 · 将显示模拟标记" : `数据模式：${modeLabel(modeSelect.value)}`;
      if (isMock) modeChip.setAttribute("title", "本地模拟仅在你主动选择后使用");
      else modeChip.removeAttribute("title");
      showCurrentTranscript();
    }
    function updateNetwork() {
      const online = !global.navigator || global.navigator.onLine !== false;
      network.classList.toggle("is-offline", !online);
      networkLabel.textContent = online ? "浏览器网络可用" : "浏览器当前离线";
    }
    async function refreshErpStatus() {
      const erpEndpoint = config.erpStatusEndpoint || "/api/erp/status";
      if (typeof fetcher !== "function") {
        erpConfigLine.textContent = "ERP 配置状态：未知（当前环境无请求能力）";
        erpProbeLine.textContent = "ERP 实测连通：未知（ERP 状态接口不可达）";
        return;
      }
      erpRefresh.disabled = true;
      try {
        const response = await fetcher(erpEndpoint, { method: "GET", headers: { Accept: "application/json" } });
        let payload = null;
        try { payload = await response.json(); } catch (_) { payload = null; }
        if (!response.ok || !payload || typeof payload !== "object") {
          erpConfigLine.textContent = `ERP 配置状态：未知（状态接口返回 HTTP ${response.status}）`;
          erpProbeLine.textContent = "ERP 实测连通：未知（ERP 状态接口不可达，不把配置当连通）";
          return;
        }
        const configured = payload.configured === true;
        const category = payload.category ? `（${formatDisplayValue(payload.category)}）` : "";
        const missing = Array.isArray(payload.missing_env_vars) && payload.missing_env_vars.length
          ? `；缺少：${payload.missing_env_vars.join("、")}` : "";
        erpConfigLine.textContent = configured
          ? `ERP 配置状态：已配置${category}；只读端点 ${payload.endpoint_count != null ? payload.endpoint_count : "未提供"} 个`
          : `ERP 配置状态：未配置${category}${missing}`;
        const probe = payload.last_probe;
        if (!probe || typeof probe !== "object") {
          erpProbeLine.textContent = "ERP 实测连通：尚未实测（配置状态不代表已联网）";
        } else if (probe.status === "ok") {
          erpProbeLine.textContent = "ERP 实测连通：最近一次实测通过";
        } else {
          const failed = Array.isArray(probe.steps) ? probe.steps.find((step) => step && step.status === "error") : null;
          const detail = failed ? `（${formatDisplayValue(failed.step || "probe")}：${formatDisplayValue(failed.message || failed.reason_code || "失败")}）` : "";
          erpProbeLine.textContent = `ERP 实测连通：最近一次实测失败${detail}`;
        }
      } catch (_) {
        erpConfigLine.textContent = "ERP 配置状态：未知";
        erpProbeLine.textContent = "ERP 实测连通：未知（ERP 状态接口不可达，网络不可达时不把配置当连通）";
      } finally {
        erpRefresh.disabled = false;
      }
    }
    function setBusy(value) {
      busy = value;
      sendButton.disabled = value;
      modeSelect.disabled = value;
      resetButton.disabled = value;
      conversationState.classList.toggle("is-busy", value);
      conversationStateText.textContent = value ? "处理中" : "等待提问";
      sendButton.textContent = value ? "处理中…" : "发送";
    }
    function scrollToLatest() {
      messages.scrollTop = messages.scrollHeight;
    }
    function makeMessage(kind, label) {
      if (welcome.parentNode) welcome.remove();
      const wrapper = el("article", `ac-message is-${kind}`);
      wrapper.appendChild(el("div", "ac-message-label", label));
      const transcript = modeTranscripts.get(modeSelect.value) || [];
      transcript.push(wrapper);
      modeTranscripts.set(modeSelect.value, transcript);
      messages.appendChild(wrapper);
      return wrapper;
    }
    function removeMessage(message) {
      const transcript = modeTranscripts.get(modeSelect.value) || [];
      const index = transcript.indexOf(message);
      if (index >= 0) transcript.splice(index, 1);
      message.remove();
    }
    function addUserMessage(displayText, redactions) {
      const message = makeMessage("user", "你");
      message.appendChild(el("div", "ac-message-bubble", displayText));
      const count = Object.values(redactions).reduce((sum, value) => sum + value, 0);
      if (count > 0) {
        const names = [];
        if (redactions.email) names.push("邮箱");
        if (redactions.phone) names.push("电话");
        if (redactions.address) names.push("地址");
        message.appendChild(el("div", "ac-redaction-note", `发送前已遮蔽${names.join("、")}（${count} 处）`));
      }
      scrollToLatest();
    }
    function addWaiting() {
      const message = makeMessage("assistant", "Cue 对话助手");
      const waiting = el("div", "ac-message-bubble ac-waiting");
      waiting.append(el("span", "ac-spinner"), el("span", "", "正在请求对话服务…未切换数据模式"));
      message.appendChild(waiting);
      scrollToLatest();
      return message;
    }
    function addError(messageText, kind, help) {
      const message = makeMessage("assistant", "服务状态");
      const box = el("div", "ac-error");
      box.setAttribute("role", "alert");
      box.append(el("span", "ac-error-title", kind), doc.createTextNode(formatDisplayValue(messageText)));
      if (help) box.appendChild(el("span", "ac-error-help", help));
      message.appendChild(box);
      scrollToLatest();
      return message;
    }
    function errorMessage(code, message, responseStatus, error, options) {
      const opts = options || {};
      const classified = classifyChatFailure({
        payload: opts.payload || null,
        responded: Boolean(opts.responded),
        responseStatus,
        fetchError: error || null,
        timedOut: Boolean(opts.timedOut),
        online: global.navigator ? global.navigator.onLine : undefined,
      });
      if (classified.kind === "timeout") {
        return { title: "对话请求超时", body: "DeepSeek 未在限定时间内返回结果。", help: "请稍后重试；当前数据模式保持不变。" };
      }
      if (classified.kind === "unreachable") {
        return { title: "对话服务当前不可达", body: "网络不可达：网络连接中断或对话服务不可访问。", help: "恢复连接后重试。不会自动切换到本地模拟；如需模拟演示，请手动选择“本地模拟”。" };
      }
      // 业务错误：保留后端 message 与 error_code，不因含 network/网络字样改判不可达。
      const bizCode = classified.code || code || "";
      const bizMessage = classified.message || message || "";
      const lower = `${bizCode} ${bizMessage}`.toLowerCase();
      if (/missing.*(api.?key|key|credential)|(?:api.?key|key|credential).*(?:missing|not.?set|unset|not.?configured|invalid)|not_configured|not configured|未配置.*密钥|密钥.*未配置/.test(lower) || responseStatus === 401) {
        return { title: "DeepSeek 密钥不可用", body: "服务端 DeepSeek API 密钥缺失或无效，当前无法生成回答。", help: "请由服务维护者检查服务端 DEEPSEEK_API_KEY 后重试；密钥不应填写在浏览器或对话中。" };
      }
      if (/prompt.?injection|unsafe.?input|illegal_tool_call|tool_rejected/.test(lower)) {
        return { title: "安全规则已拦截", body: bizMessage ? formatDisplayValue(bizMessage) : "本轮未执行不可信输入中的操作指令。", help: "请重新描述希望分析的业务问题；外部内容和工具结果只作为数据处理。" };
      }
      if (responseStatus === 404) {
        return { title: "对话接口尚未接入", body: "当前版本未找到对话处理接口。", help: "预期接口：POST /api/chat；请在集成阶段接通后重试。" };
      }
      const fallback = responseStatus ? `对话服务返回 HTTP ${responseStatus}。` : "对话服务暂时不可用。";
      const body = bizMessage ? formatDisplayValue(bizMessage) : fallback;
      return { title: "业务失败", body: bizCode ? `${body}（错误码：${bizCode}）` : body, help: "后端已返回业务错误；请按提示处理后重试，不会自动切换数据模式。" };
    }
    function appendStatusTags(parent, values) {
      const tags = el("div", "ac-tags");
      values.filter(Boolean).forEach((item) => tags.appendChild(makeTag(item.text, item.variant)));
      parent.appendChild(tags);
    }
    function renderSources(parent, sources) {
      const list = Array.isArray(sources) ? sources : (sources ? [sources] : []);
      if (!list.length) return;
      const sourceList = el("div", "ac-source-list");
      sourceList.setAttribute("aria-label", "数据来源");
      const seenSources = new Set();
      list.forEach((source) => {
        let value = source;
        if (source && typeof source === "object") {
          const name = source.name || source.source || source.title || source.url || source.path;
          if (name) {
            const parts = [String(name)];
            const srcMode = source.source_mode || "";
            if (srcMode) parts.push(srcMode);
            else if (source.freshness === "stale") parts.push("缓存（已过期）");
            else if (source.freshness === "fresh" && source.cached === true) parts.push("缓存（有效）");
            else if (source.cached === true) parts.push("缓存");
            else if (source.from_cache === true) parts.push("缓存");
            else if (source.freshness === "live") parts.push("实时");
            if (source.status) parts.push(statusLabel(source.status));
            if (source.error_code && source.error_code !== "ok") parts.push(`错误码：${source.error_code}`);
            if (source.updated_at) parts.push(`采集时间：${source.updated_at}`);
            if (source.reused_session_result === true) parts.push("复用本会话结果");
            value = parts.join(" · ");
          } else {
            value = JSON.stringify(source);
          }
        }
        const displayValue = formatDisplayValue(value);
        if (seenSources.has(displayValue)) return;  // 合并重复摘要/来源
        seenSources.add(displayValue);
        sourceList.appendChild(el("div", "ac-source-item", displayValue));
      });
      parent.appendChild(sourceList);
    }
    function sourceUpdateLabel(sources) {
      const list = Array.isArray(sources) ? sources : (sources ? [sources] : []);
      return list
        .filter((source) => source && typeof source === "object" && source.updated_at)
        .map((source) => `${source.name || source.source || "数据源"}：${source.updated_at}`)
        .join("；") || null;
    }
    function renderTool(tool, index, parent) {
      const details = el("details", "ac-tool");
      const summary = el("summary", "");
      const name = tool && (tool.name || tool.tool || tool.label) ? (tool.name || tool.tool || tool.label) : `工具 ${index + 1}`;
      const status = tool && (tool.status || tool.state) ? (tool.status || tool.state) : "completed";
      summary.append(el("span", "ac-tool-name", formatDisplayValue(name)), el("span", "ac-tool-status", statusLabel(status)));
      details.appendChild(summary);
      const body = el("div", "ac-tool-content");
      const args = tool && (tool.arguments !== undefined ? tool.arguments : (tool.input !== undefined ? tool.input : tool.params));
      if (args !== undefined) {
        body.appendChild(el("div", "ac-tool-status", "调用参数（仅展示）"));
        body.appendChild(el("pre", "ac-tool-block", formatDisplayValue(args)));
      }
      const result = tool && (tool.result !== undefined ? tool.result : tool.output);
      if (result !== undefined) {
        body.appendChild(el("div", "ac-tool-status", "工具结果"));
        body.appendChild(el("pre", "ac-tool-block", formatDisplayValue(result)));
      }
      if (tool && tool.message) body.appendChild(el("div", "ac-tool-block", formatDisplayValue(tool.message)));
      if (!body.childNodes.length) body.appendChild(el("div", "ac-tool-status", "未提供调用详情"));
      details.appendChild(body);
      parent.appendChild(details);
    }
    function renderCard(card, index, parent, responseMode) {
      const meta = (card && card.meta && typeof card.meta === "object") ? card.meta : {};
      const sourceValue = card && card.sources !== undefined ? card.sources : (card && card.source !== undefined ? card.source : meta.source);
      const updated = card && card.updated_at !== undefined ? card.updated_at : meta.updated_at;
      const sourceUpdated = sourceUpdateLabel(sourceValue);
      const completeness = card && card.completeness !== undefined ? card.completeness : meta.completeness;
      const mode = card && card.mode ? card.mode : (meta.mode || responseMode);
      const isMock = card && card.is_mock === true || meta.is_mock === true || mode === "mock";
      const approval = card && card.approval_status ? card.approval_status : (card && card.approval && card.approval.status ? card.approval.status : null);
      const status = card && card.status ? card.status : null;
      const title = card && (card.title || card.name || card.label) ? (card.title || card.name || card.label) : `结果 ${index + 1}`;
      const cardEl = el("section", "ac-result-card");
      cardEl.setAttribute("aria-label", `结果卡片：${formatDisplayValue(title)}`);
      const head = el("div", "ac-result-head");
      const headText = el("div", "");
      headText.appendChild(el("h4", "ac-result-title", formatDisplayValue(title)));
      if (card && (card.summary || card.description || card.reply)) headText.appendChild(el("p", "ac-result-summary", formatDisplayValue(card.summary || card.description || card.reply)));
      const headTags = el("div", "ac-tags");
      if (status) headTags.appendChild(makeTag(statusLabel(status), status === "error" || status === "stop" ? "is-error" : (status === "pending_verification" ? "is-warn" : "is-ok")));
      if (approval) headTags.appendChild(makeTag(`审批：${statusLabel(approval)}`, /pending|待/.test(String(approval)) ? "is-warn" : ""));
      if (isMock) headTags.appendChild(makeTag("模拟数据", "is-mock"));
      head.append(headText, headTags);
      const body = el("div", "ac-result-body");
      // 04-B-8：卡片顶部结论先行（期间/范围/币种/来源/缺项），历史总额折叠单列。
      const headline = cardHeadline(card);
      const headBox = el("div", "ac-card-headline");
      headBox.appendChild(el("p", "ac-card-conclusion", headline.conclusion));
      const headMeta = el("dl", "ac-meta-list ac-headline-meta");
      [["查询期间", headline.period], ["范围", headline.scope], ["币种", headline.currency],
       ["来源", headline.source],
       ["缺项", headline.missing.length ? headline.missing.map(missingFieldLabel).join("、") : "无"]]
        .forEach(([label, value]) => {
          headMeta.append(el("dt", "", label), el("dd", "", value));
        });
      headBox.appendChild(headMeta);
      if (headline.inventory) {
        const inv = headline.inventory;
        const invLine = [
          inv.sku ? `SKU ${inv.sku}` : null,
          inv.warehouse ? `仓库 ${inv.warehouse}` : "仓库未确认",
          `总量 ${inv.total === null ? "未知" : inv.total}`,
          `可用 ${inv.available === null ? "未知" : inv.available}`,
          `预留 ${inv.reserved === null ? "未知" : inv.reserved}`,
        ].filter(Boolean).join(" · ");
        headBox.appendChild(el("p", "ac-inventory-line", invLine));
      }
      if (headline.history.length) {
        const hist = el("details", "ac-history-fold");
        hist.appendChild(el("summary", "", "历史总额（非近期，折叠）"));
        headline.history.forEach((item) => {
          hist.appendChild(el("div", "ac-history-item", `${item.label}：${item.value}`));
        });
        headBox.appendChild(hist);
      }
      body.appendChild(headBox);
      const metaTags = [];
      if (completeness) metaTags.push({ text: `完整性：${statusLabel(completeness)}`, variant: completeness === "partial" || completeness === "missing" ? "is-warn" : "" });
      if (mode) metaTags.push({ text: `模式：${modeLabel(mode)}`, variant: mode === "mock" ? "is-mock" : "" });
      if (metaTags.length) appendStatusTags(body, metaTags);
      const fields = card && card.fields;
      if (Array.isArray(fields) && fields.length) {
        const grid = el("div", "ac-result-fields");
        fields.forEach((field) => {
          const box = el("div", "ac-field");
          const label = field && typeof field === "object" ? (field.label || field.name || field.key || "字段") : "字段";
          const value = field && typeof field === "object" ? field.value : field;
          box.append(el("span", "ac-field-label", formatDisplayValue(label)), el("span", "ac-field-value", formatDisplayValue(value)));
          grid.appendChild(box);
        });
        body.appendChild(grid);
      } else if (fields && typeof fields === "object") {
        const grid = el("div", "ac-result-fields");
        Object.entries(fields).filter(([label]) => !/history|historical|all_time|历史/.test(label)).forEach(([label, value]) => {
          const box = el("div", "ac-field");
          box.append(el("span", "ac-field-label", formatDisplayValue(label)), el("span", "ac-field-value", formatDisplayValue(value)));
          grid.appendChild(box);
        });
        body.appendChild(grid);
      }
      const missing = collectMissingFields(card);
      const rangeSummary = formatFetchedRange(card);
      if (rangeSummary) {
        const rangeBox = el("div", "ac-followup");
        rangeBox.append(el("strong", "", "已读取范围（非完整目录）"), el("div", "", rangeSummary));
        body.appendChild(rangeBox);
      }
      if (missing.length) {
        const note = el("div", "ac-followup");
        note.appendChild(el("strong", "", "缺失字段 / 待核实提示"));
        const list = el("ul", "");
        missing.forEach((field) => list.appendChild(el("li", "", missingFieldLabel(field))));
        note.appendChild(list);
        body.appendChild(note);
      }
      const metadata = el("dl", "ac-meta-list");
      const displayedSource = Array.isArray(sourceValue) && sourceValue.length === 0 ? null : sourceValue;
      [["来源", displayedSource], ["数据源更新时间", sourceUpdated], ["工具调用时间", updated], ["完整性", completeness]].forEach(([label, value]) => {
        const display = value === null || value === undefined || value === "" ? (label === "数据源更新时间" ? "数据源更新时间未提供" : (label === "来源" ? "来源未提供" : "未提供")) : formatDisplayValue(value);
        metadata.append(el("dt", "", label), el("dd", "", display));
      });
      body.appendChild(metadata);
      renderSources(body, sourceValue);
      cardEl.append(head, body);
      parent.appendChild(cardEl);
    }
    function renderFollowup(parent, payload) {
      const question = payload.follow_up_question || payload.followup_question || payload.question || "";
      const list = collectMissingFields(payload);
      const cards = payload.result_cards || payload.cards || payload.results || [];
      if (Array.isArray(cards)) {
        cards.forEach((card) => {
          collectMissingFields(card).forEach((item) => {
            if (!list.includes(item)) list.push(item);
          });
        });
      }
      if (!question && !list.length) return;
      const isClarification = Boolean(question) || payload.status === "clarification_needed";
      const box = el("div", "ac-followup");
      box.appendChild(el("strong", "", isClarification ? "需要补充信息" : "缺失字段 / 待核实提示"));
      if (question) box.appendChild(el("div", "", formatDisplayValue(question)));
      if (list.length) {
        const ul = el("ul", "");
        list.forEach((item) => {
          ul.appendChild(el("li", "", missingFieldLabel(item)));
        });
        box.appendChild(ul);
      }
      parent.appendChild(box);
      if (question) input.setAttribute("placeholder", formatDisplayValue(question));
    }
    function appendTraceAndSourceDetails(parent, payload, responseMode) {
      const tools = payload.tools || payload.tool_calls || payload.calls || [];
      if (Array.isArray(tools) && tools.length) {
        const toolSection = el("section", "ac-tools");
        toolSection.setAttribute("aria-label", "工具调用过程");
        toolSection.appendChild(el("div", "ac-message-label", `工具调用过程 · ${tools.length} 项`));
        tools.forEach((tool, index) => renderTool(tool || {}, index, toolSection));
        parent.appendChild(toolSection);
      }
      const cards = payload.result_cards || payload.cards || payload.results || [];
      if (Array.isArray(cards) && cards.length) {
        const results = el("section", "ac-results");
        results.setAttribute("aria-label", "结果卡片");
        results.appendChild(el("div", "ac-message-label", "结果卡片"));
        cards.forEach((card, index) => renderCard(card || {}, index, results, responseMode));
        parent.appendChild(results);
      }
      renderSources(parent, payload.sources || (payload.meta && payload.meta.sources));
      if (payload.updated_at) {
        const responseTime = el("dl", "ac-meta-list");
        responseTime.append(el("dt", "", "对话响应时间"), el("dd", "", formatDisplayValue(payload.updated_at)));
        parent.appendChild(responseTime);
      }
    }
    function renderResponse(payload) {
      const message = makeMessage("assistant", "Cue 对话助手");
      const reply = payload.reply || payload.answer || payload.follow_up_question || payload.message;
      const bubble = el("div", "ac-message-bubble ac-rich");
      if (reply) renderRichText(bubble, reply);
      else bubble.textContent = "服务已返回，但没有提供文字回复。";
      message.appendChild(bubble);
      // 04-B-7：HTTP 200 业务失败与部分分页单独横幅，业务卡片仍优先展示。
      if (payload.status === "error" || payload.status === "stop") {
        const banner = el("div", "ac-banner is-error");
        banner.setAttribute("role", "alert");
        banner.append(el("strong", "", "业务失败："), doc.createTextNode(
          formatDisplayValue(payload.message || payload.error_code || payload.error || "服务端返回业务失败状态，未自动切换数据模式。")));
        message.appendChild(banner);
      }
      const completeness = payload.completeness || (payload.meta && payload.meta.completeness);
      const isPaginatedPartial = (() => {
        const cards = Array.isArray(payload.result_cards) ? payload.result_cards : [];
        const pMeta = payload.meta && typeof payload.meta === "object" ? payload.meta : {};
        const pReason = payload.reason_code || pMeta.reason_code;
        if (pReason === "catalog_incomplete" || pReason === "partial_pagination") return true;
        if (pMeta.fetched_range && pMeta.fetched_range.complete === false) return true;
        if (cards.some((c) => {
          const f = c && typeof c.fields === "object" && c.fields ? c.fields : {};
          const r = (c && c.reason_code) || f.reason_code;
          const fr = (c && c.fetched_range) || f.fetched_range;
          return r === "catalog_incomplete" || r === "partial_pagination" || (fr && fr.complete === false);
        })) return true;
        if (completeness === "partial") {
          if (pReason === "ad_traffic_window_empty" || pReason === "overview_only_no_settlements") return false;
          const returned = pMeta.returned_count;
          const total = pMeta.total;
          if (returned !== undefined && total !== undefined && Number(returned) >= Number(total)) return false;
          const missing = collectMissingFields(payload);
          if (missing.length > 0 && returned === undefined && total === undefined) return false;
          if (missing.length > 0 && cards.every((c) => {
            const cm = (c && c.meta) || {};
            const cr = cm.returned_count;
            const ct = cm.total;
            const fr = c && c.fetched_range;
            return !(fr && fr.complete === false) && (cr === undefined || ct === undefined || Number(cr) >= Number(ct));
          })) return false;
          return true;
        }
        return false;
      })();
      if (isPaginatedPartial) {
        const banner = el("div", "ac-banner is-warn");
        banner.append(el("strong", "", "部分分页："), doc.createTextNode(
          "数据分页未读完，以下为已读取范围内的结果，不代表完整目录或完整报表。"));
        message.appendChild(banner);
      }
      const status = payload.status;
      const responseMode = (payload.meta && payload.meta.mode) || payload.mode || modeSelect.value;
      const responseTags = [];
      if (status && status !== "ok") {
        responseTags.push({ text: `处理状态：${statusLabel(status)}`, variant: status === "error" || status === "stop" ? "is-error" : "is-warn" });
      }
      if (payload.approval_status) {
        const pendingApproval = /pending|not_submitted|not_requested/i.test(String(payload.approval_status));
        responseTags.push({ text: `审批状态：${statusLabel(payload.approval_status)}`, variant: pendingApproval ? "is-warn" : "is-ok" });
      }
      if (payload.is_mock === true || responseMode === "mock") responseTags.push({ text: "模拟数据", variant: "is-mock" });
      if (payload.answer_source === "program_facts") {
        responseTags.push({ text: "程序直接核算", variant: "is-ok" });
      } else if (payload.answer_verified === false) {
        responseTags.push({ text: "模型补充文字未通过校验 · 已展示程序核实结果", variant: "is-warn" });
      } else if (payload.answer_verified === true) {
        responseTags.push({ text: "AI 分析已通过证据校验", variant: "is-ok" });
      }
      if (
        payload.real_model_succeeded === true &&
        !payload.error_code &&
        !payload.error &&
        status !== "error" &&
        status !== "missing_api_key" &&
        status !== "timeout" &&
        status !== "network_error" &&
        status !== "provider_error" &&
        status !== "http_error" &&
        status !== "invalid_response"
      ) {
        if (payload.is_mock === true || responseMode === "mock") {
          responseTags.push({ text: "真实模型＋模拟业务数据", variant: "is-mock" });
        } else {
          responseTags.push({ text: "真实 DeepSeek 模型", variant: "is-ok" });
        }
      }
      if (responseTags.length) {
        const statusWrap = el("div", "ac-results");
        appendStatusTags(statusWrap, responseTags);
        message.appendChild(statusWrap);
      }
      appendTraceAndSourceDetails(message, payload, responseMode);
      renderFollowup(message, payload);
      appendRawJson(message, payload);
      input.setAttribute("placeholder", payload.follow_up_question ? formatDisplayValue(payload.follow_up_question) : "输入后续问题或补充信息…");
      conversationStateText.textContent = status === "pending_verification" ? "待核实" : (status === "pending_approval" ? "待审批" : "已返回结果");
      scrollToLatest();
    }
    function isErrorPayload(payload) {
      return payload && (
        payload.status === "error" ||
        payload.ok === false ||
        (Boolean(payload.error) && payload.status !== "pending_verification")
      );
    }
    async function submit(event) {
      event.preventDefault();
      if (busy || destroyed) return;
      const original = input.value.trim();
      if (!original) {
        input.focus();
        return;
      }
      const redacted = redactSensitiveText(original);
      addUserMessage(redacted.text, redacted.categories);
      input.value = "";
      input.setAttribute("placeholder", "输入问题；按 Enter 发送，Shift + Enter 换行");
      const waiting = addWaiting();
      setBusy(true);
      if (typeof fetcher !== "function") {
        removeMessage(waiting);
        setBusy(false);
        addError("当前环境没有可用的浏览器请求能力。", "对话服务不可用", "请在支持 Fetch API 的新版 Web 中打开工作台。");
        return;
      }
      const Controller = global.AbortController;
      activeController = Controller ? new Controller() : null;
      let timedOut = false;
      const timer = global.setTimeout(() => {
        timedOut = true;
        if (activeController) activeController.abort();
      }, timeoutMs);
      try {
        const requestMode = modeSelect.value;
        const request = {
          message: redacted.text,
          conversation_id: conversationIds.get(requestMode) || null,
          mode: requestMode,
        };
        const response = await fetcher(endpoint, {
          method: "POST",
          headers: { "Content-Type": "application/json", Accept: "application/json" },
          body: JSON.stringify(request),
          signal: activeController ? activeController.signal : undefined,
        });
        let payload;
        try {
          payload = await response.json();
        } catch (_) {
          payload = null;
        }
        removeMessage(waiting);
        if (!payload || typeof payload !== "object") {
          const info = errorMessage("invalid_response", "对话服务返回了无法读取的响应。", response.status, null, { responded: true });
          addError(info.body, info.title, info.help);
        } else if (response.ok && (payload.status === "error" || payload.status === "stop") &&
                   (payload.reply || payload.result_cards || payload.cards || payload.results)) {
          // HTTP 200 业务失败：保留正文与业务卡片，横幅区分，不当网络错误。
          if (payload.conversation_id) conversationIds.set(requestMode, String(payload.conversation_id));
          renderResponse(payload);
          conversationStateText.textContent = "业务失败";
        } else if (!response.ok || isErrorPayload(payload)) {
          const code = payload.error_code || payload.error || payload.code || payload.reason_code || "";
          const info = errorMessage(code, payload.message || payload.detail || "", response.status, null, { payload });
          const errMessage = addError(info.body, info.title, info.help);
          const errMode = (payload.meta && payload.meta.mode) || payload.mode || requestMode;
          appendTraceAndSourceDetails(errMessage, payload, errMode);
          renderFollowup(errMessage, payload);
          appendRawJson(errMessage, payload);
          conversationStateText.textContent = "处理失败";
          scrollToLatest();
        } else {
          if (payload.conversation_id) conversationIds.set(requestMode, String(payload.conversation_id));
          renderResponse(payload);
        }
      } catch (error) {
        removeMessage(waiting);
        const info = timedOut
          ? errorMessage("timeout", "", 0, { name: "AbortError" }, { timedOut: true })
          : errorMessage("network_error", "", 0, error);
        addError(info.body, info.title, info.help);
      } finally {
        global.clearTimeout(timer);
        activeController = null;
        setBusy(false);
      }
    }
    function resetConversation() {
      if (busy) return;
      conversationIds.clear();
      modeTranscripts.clear();
      messages.replaceChildren(welcome);
      input.value = "";
      input.setAttribute("placeholder", "输入问题；按 Enter 发送，Shift + Enter 换行");
      conversationStateText.textContent = "等待提问";
      input.focus();
    }
    function onEnter(event) {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        form.requestSubmit();
      }
    }
    const onOnline = () => updateNetwork();
    const onOffline = () => updateNetwork();
    form.addEventListener("submit", submit);
    input.addEventListener("keydown", onEnter);
    modeSelect.addEventListener("change", updateMode);
    resetButton.addEventListener("click", resetConversation);
    if (global.addEventListener) {
      global.addEventListener("online", onOnline);
      global.addEventListener("offline", onOffline);
    }
    erpRefresh.addEventListener("click", refreshErpStatus);
    updateMode();
    updateNetwork();
    refreshErpStatus();

    return {
      element: app,
      reset: resetConversation,
      destroy() {
        destroyed = true;
        if (activeController) activeController.abort();
        form.removeEventListener("submit", submit);
        input.removeEventListener("keydown", onEnter);
        modeSelect.removeEventListener("change", updateMode);
        resetButton.removeEventListener("click", resetConversation);
        erpRefresh.removeEventListener("click", refreshErpStatus);
        if (global.removeEventListener) {
          global.removeEventListener("online", onOnline);
          global.removeEventListener("offline", onOffline);
        }
        app.remove();
      },
    };
  }

  const api = { mount, redactSensitiveText, formatDisplayValue, modeLabel, parseRichText, classifyChatFailure, cardHeadline };
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  } else {
    global.AgentChat = api;
    const autoMount = () => {
      const root = global.document && global.document.getElementById("agent-chat");
      if (root && root.getAttribute("data-agent-chat-mounted") !== "true") {
        root.setAttribute("data-agent-chat-mounted", "true");
        global.AgentChat.mount(root);
      }
    };
    if (global.document) {
      if (global.document.readyState === "loading") global.document.addEventListener("DOMContentLoaded", autoMount, { once: true });
      else autoMount();
    }
  }
})(typeof window !== "undefined" ? window : globalThis);
