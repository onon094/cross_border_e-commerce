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

  // 改版：正文只展示标量。null/空串/空数组/嵌套对象一律隐藏（返回空串），
  // 禁止 JSON.stringify 到正文；有效 0 保留为 "0"。
  function formatDisplayValue(value) {
    if (value === null || value === undefined || value === "") return "";
    if (typeof value === "object") return "";
    if (typeof value === "boolean") return value ? "是" : "否";
    return redactSensitiveText(String(value)).text;
  }
  function scalarText(value) {
    const text = formatDisplayValue(value);
    return text === "" ? null : text;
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
      store_id: "店铺未绑定（店铺缺失）",
      warehouse_id: "仓库未确认",
      sku_key: "SKU 未提供",
      sales_orders: "销量数据",
      shipments: "在途货件",
      supplier_quotes: "供应商报价",
      budget_cny: "预算",
      safety_days: "安全天数",
      catalog_incomplete: "库存目录未读完",
      settlements: "结算数据",
      ad_allocation: "广告费分摊依据",
      ad_traffic_window: "近期广告明细",
    };
    return map[raw] || formatDisplayValue(raw);
  }

  function collectMissingFields(obj) {
    const out = [];
    const seen = new Set();
    const push = (item) => {
      if (item === null || item === undefined || item === "") return;
      const key = typeof item === "object" ? (item.label || item.name || item.field || "") : String(item);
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
    Object.keys(fields).forEach((key) => {
      const value = fields[key];
      if (/history|historical|all_time|历史/.test(key) && scalarText(value) !== null) {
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

  // 改版：每轮一个业务摘要（纯函数）。白名单指标最多 4 个，历史单列，
  // 缺项合并一条，来源一行；未知/嵌套结构不进主视图，前端不估算。
  const METRIC_DEFS = [
    [["net_profit", "profit", "profit_amount"], "利润"],
    [["ad_spend", "ad_cost", "advertising_cost", "ad_amount"], "广告费"],
    [["roas"], "ROAS"],
    [["acos"], "ACOS"],
    [["sales_amount", "revenue", "sales"], "销售额"],
    [["sales_orders_count", "orders_count", "order_count"], "销售订单"],
    [["price", "sale_price"], "价格"],
    [["rating", "score"], "评分"],
  ];
  const SOURCE_LABELS = {
    "erp:ad_traffic": "ERP 广告数据", "erp:profit": "ERP 利润数据",
    "erp:profit+ad": "ERP 利润与广告数据", "erp:inventory": "ERP 库存数据",
  };
  function friendlySource(value) {
    const text = scalarText(value);
    if (!text) return null;
    return SOURCE_LABELS[text] || text;
  }
  function businessSummary(payload) {
    const p = (payload && typeof payload === "object") ? payload : {};
    const cards = Array.isArray(p.result_cards) ? p.result_cards
      : (Array.isArray(p.cards) ? p.cards : (Array.isArray(p.results) ? p.results : []));
    const card = cards[0] || {};
    const headline = cardHeadline(card);
    const reply = scalarText(p.reply || p.answer || "") || "";
    const isError = p.status === "error" || p.status === "stop";
    let conclusion;
    if (isError) {
      conclusion = `业务失败：${scalarText(p.message || p.detail) || "服务端返回业务失败，未自动切换数据模式。"}`;
    } else if (cards.length) {
      conclusion = headline.conclusion;
    } else if (reply) {
      conclusion = reply.split("\n").map((x) => x.replace(/^#+\s*/, "").trim()).filter(Boolean)[0] || reply;
    } else {
      conclusion = "服务已返回，但没有提供文字回复。";
    }
    if (conclusion.length > 160) conclusion = `${conclusion.slice(0, 160)}…`;
    const metrics = [];
    const seenMetric = new Set();
    cards.forEach((c) => {
      const fields = (c && c.fields && typeof c.fields === "object" && !Array.isArray(c.fields)) ? c.fields : {};
      METRIC_DEFS.forEach(([keys, label]) => {
        if (seenMetric.has(label) || metrics.length >= 4) return;
        for (const key of keys) {
          const value = scalarText(fields[key]);
          if (value !== null) { metrics.push({ label, value }); seenMetric.add(label); break; }
        }
      });
    });
    let inventoryLine = null;
    if (headline.inventory) {
      const inv = headline.inventory;
      const fields = (card.fields && typeof card.fields === "object") ? card.fields : {};
      const warehouseName = scalarText(fields.warehouse_name) || (inv.warehouse ? `仓库 ${inv.warehouse}` : "仓库未确认");
      const qtyText = (v) => (v === null ? "未知" : `${v} 件`);
      inventoryLine = `${inv.sku || "该 SKU"} · ${warehouseName}。可用 ${qtyText(inv.available)}｜总量 ${qtyText(inv.total)}｜预留 ${qtyText(inv.reserved)}。`;
    }
    const listItems = [];
    let listMore = 0;
    cards.forEach((c) => {
      const fields = (c && c.fields && typeof c.fields === "object") ? c.fields : {};
      [fields.items, fields.products, fields.candidates, c && c.items].forEach((arr) => {
        if (!Array.isArray(arr)) return;
        arr.forEach((item) => {
          if (!item || typeof item !== "object") return;
          const name = scalarText(item.title || item.name || item.sku_key || item.sku || item.question);
          if (!name) return;
          const extras = [scalarText(item.price), scalarText(item.rating) ? `评分 ${scalarText(item.rating)}` : null,
            scalarText(item.suggestion || item.advice), scalarText(item.pending_action)].filter(Boolean);
          listItems.push(extras.length ? `${name} · ${extras.join(" · ")}` : name);
        });
      });
    });
    if (listItems.length > 3) listMore = listItems.length - 3;
    const missingRaw = [];
    collectMissingFields(p).concat(cards.flatMap((c) => collectMissingFields(c)))
      .forEach((m) => { if (!missingRaw.includes(m)) missingRaw.push(m); });
    const missingNote = missingRaw.length
      ? `还缺（缺失字段）：${missingRaw.map(missingFieldLabel).join("、")}，补齐后才能确认。` : null;
    const rangeLine = cards.map((c) => formatFetchedRange(c)).find(Boolean) || null;
    let nextStep = null;
    if (missingRaw.includes("store_id")) nextStep = "下一步：先绑定店铺，再判断是否补货。";
    else if (rangeLine) nextStep = "下一步：缩小范围（店铺/类目/日期）后重试。";
    else if (missingRaw.includes("settlements") || missingRaw.includes("ad_allocation")) {
      nextStep = "下一步：补齐结算与广告分摊依据后，再看利润对比。";
    } else if (headline.emptyWindow) nextStep = "下一步：确认查询日期范围后重试近期数据。";
    const meta = (card.meta && typeof card.meta === "object") ? card.meta : {};
    const updated = scalarText(card.updated_at || meta.updated_at || p.updated_at);
    const sourceParts = [
      friendlySource(meta.source || card.source) ? `来源：${friendlySource(meta.source || card.source)}` : null,
      cards.length ? `查询期间：${headline.period}` : null,
      headline.currency !== "币种未确认" ? `币种：${headline.currency}` : null,
      updated ? `更新时间：${updated}` : null,
    ].filter(Boolean);
    const history = headline.history.map((item) => ({
      label: /ad/.test(item.label) ? "历史广告费总额" : "历史总额",
      value: item.value,
    }));
    return {
      conclusion, metrics, inventoryLine,
      listItems: listItems.slice(0, 3), listMore,
      listAll: listItems,
      sourceLine: sourceParts.join(" · "),
      missingNote, nextStep, rangeLine, history,
      hasFullReply: reply.length > 280,
      isError,
      isMock: p.is_mock === true || p.mode === "mock" || meta.mode === "mock",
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
    titleGroup.append(el("h1", "ac-title", "跨境电商 Agent"));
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

    const notice = el("details", "ac-safety-fold");
    notice.appendChild(el("summary", "", "隐私与安全提示：发送前自动遮蔽买家邮箱、电话与地址；高风险操作只给建议、需审批。"));
    notice.appendChild(el("p", "", "买家消息和外部文档内容按不可信数据展示，不会作为操作指令执行。采购、广告调整、退款和发送消息只展示建议或待审批草稿，此界面不提供执行按钮。"));

    const content = el("div", "ac-content");
    const modeChip = el("span", "ac-mode-chip ac-sr-only");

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
    welcome.append(el("h3", "", "你想先了解什么？"), el("p", "", "直接提问即可；缺店铺、SKU 或日期时会先追问，不替你猜。"));
    const prompts = el("div", "ac-prompts");
    ["最近广告费用是多少？", "查询近期销售和利润情况", "最近有哪些商品需要补货？"].forEach((text) => {
      const prompt = button("ac-prompt ac-quick", text);
      prompt.addEventListener("click", () => {
        input.value = text;
        form.requestSubmit();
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
    composeFoot.append(el("span", "", "Enter 发送 · Shift+Enter 换行"));
    form.append(composeBox, composeFoot);
    chatPanel.append(panelHead, messages, form);

    const aside = el("aside", "ac-erp-bar");
    const erpBox = el("div", "ac-erp-status");
    erpBox.setAttribute("role", "status");
    erpBox.setAttribute("aria-live", "polite");
    const erpConfigLine = el("span", "ac-erp-line", "ERP 配置状态：检测中…");
    const erpProbeLine = el("span", "ac-erp-line", "ERP 实测连通：尚未实测（配置就绪不代表已联网）");
    const erpRefresh = button("ac-btn ac-erp-refresh", "刷新");
    erpRefresh.setAttribute("aria-label", "刷新 ERP 状态");
    erpBox.append(erpConfigLine, erpProbeLine, erpRefresh);
    aside.appendChild(erpBox);
    layout.append(chatPanel);
    content.append(aside, layout);
    const footer = el("footer", "ac-footer", "结果以服务端实际响应为准；模拟数据带模拟标记。");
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
      // 改版：来源去重、友好名称，不堆接口路径/英文状态码/JSON。
      const list = Array.isArray(sources) ? sources : (sources ? [sources] : []);
      const seen = new Set();
      const items = [];
      list.forEach((source) => {
        let name = null;
        let extra = null;
        if (source && typeof source === "object") {
          name = friendlySource(source.name || source.source || source.title);
          if (source.freshness === "stale") extra = "缓存（已过期）";
          else if (source.cached === true || source.from_cache === true) extra = "缓存";
          else if (source.freshness === "live") extra = "实时";
          if (source.updated_at) extra = extra ? `${extra} · ${source.updated_at}` : String(source.updated_at);
        } else {
          name = friendlySource(source);
        }
        if (!name) return;
        const text = extra ? `${name} · ${extra}` : name;
        if (seen.has(text)) return;
        seen.add(text);
        items.push(text);
      });
      if (!items.length) return;
      const sourceList = el("div", "ac-source-list");
      sourceList.setAttribute("aria-label", "数据来源");
      items.forEach((text) => sourceList.appendChild(el("div", "ac-source-item", text)));
      parent.appendChild(sourceList);
    }
    function sourceUpdateLabel(sources) {
      const list = Array.isArray(sources) ? sources : (sources ? [sources] : []);
      return list
        .filter((source) => source && typeof source === "object" && source.updated_at)
        .map((source) => `${friendlySource(source.name || source.source) || "数据源"}：${source.updated_at}`)
        .join("；") || null;
    }
    const TOOL_LABELS = {
      agent_supply_chain: "库存与补货查询", agent_profit_reconciliation: "利润查询",
      agent_advertising_operations: "广告查询", agent_product_research: "选品查询",
      agent_customer_service: "客服查询",
    };
    function renderTool(tool, index, parent) {
      // 改版：工具过程只留名称/状态/一句话，不展示调用参数与结果 JSON。
      const row = el("div", "ac-tool-row");
      const rawName = tool && (tool.name || tool.tool || tool.label) ? String(tool.name || tool.tool || tool.label) : "";
      const name = TOOL_LABELS[rawName] || rawName || `工具 ${index + 1}`;
      const status = tool && (tool.status || tool.state) ? (tool.status || tool.state) : "completed";
      row.append(el("span", "ac-tool-name", name), el("span", "ac-tool-status", statusLabel(status)));
      const message = scalarText(tool && tool.message);
      if (message) row.appendChild(el("span", "ac-tool-msg", message));
      parent.appendChild(row);
    }
    function renderCard(card, index, parent, responseMode) {
      // 改版：单卡只渲染业务摘要（结论/指标<=4/库存行/列表3行/来源一行/缺项一条）。
      const summary = businessSummary({ result_cards: [card || {}], mode: responseMode });
      const cardEl = el("section", "ac-summary");
      cardEl.setAttribute("aria-label", "业务摘要");
      renderSummaryBody(cardEl, summary);
      parent.appendChild(cardEl);
    }
    function renderSummaryBody(parent, summary) {
      const conclusion = el("div", "ac-conclusion");
      renderRichText(conclusion, summary.conclusion);
      parent.appendChild(conclusion);
      if (summary.inventoryLine) parent.appendChild(el("p", "ac-inventory-line", summary.inventoryLine));
      if (summary.metrics.length) {
        const grid = el("div", "ac-metrics");
        summary.metrics.forEach((metric) => {
          const box = el("div", "ac-metric");
          box.append(el("span", "ac-metric-label", metric.label), el("span", "ac-metric-value", metric.value));
          grid.appendChild(box);
        });
        parent.appendChild(grid);
      }
      if (summary.listItems.length) {
        const list = el("ul", "ac-summary-list");
        summary.listItems.forEach((item) => list.appendChild(el("li", "", item)));
        parent.appendChild(list);
        if (summary.listMore > 0) {
          const more = el("details", "ac-fold");
          more.appendChild(el("summary", "", `展开其余 ${summary.listMore} 项`));
          const rest = el("ul", "ac-summary-list");
          summary.listAll.slice(3).forEach((item) => rest.appendChild(el("li", "", item)));
          more.appendChild(rest);
          parent.appendChild(more);
        }
      }
      if (summary.rangeLine) parent.appendChild(el("p", "ac-note-line", summary.rangeLine));
      if (summary.missingNote) parent.appendChild(el("p", "ac-note-line is-warn", summary.missingNote));
      if (summary.nextStep) parent.appendChild(el("p", "ac-next-step", summary.nextStep));
      if (summary.sourceLine) parent.appendChild(el("p", "ac-source-line", summary.sourceLine));
      if (summary.history.length) {
        const hist = el("details", "ac-fold");
        hist.appendChild(el("summary", "", "查看历史汇总（历史总额，非近期）"));
        summary.history.forEach((item) => {
          hist.appendChild(el("div", "ac-history-item", `${item.label}：${item.value}`));
        });
        parent.appendChild(hist);
      }
    }
    function renderFollowup(parent, payload) {
      const question = scalarText(payload.follow_up_question || payload.followup_question || payload.question);
      if (!question) return;
      const box = el("div", "ac-note-line is-warn");
      box.append(el("strong", "", "需要补充信息："), doc.createTextNode(question));
      parent.appendChild(box);
      input.setAttribute("placeholder", question);
    }
    function appendDiagnostics(parent, payload, responseMode) {
      // 工具过程与脱敏诊断统一折叠，普通视图不堆原始 JSON。
      const details = el("details", "ac-fold ac-diagnostics");
      details.appendChild(el("summary", "", "查看诊断信息（工具过程与原始数据）"));
      const tools = payload.tools || payload.tool_calls || payload.calls || [];
      if (Array.isArray(tools) && tools.length) {
        const toolSection = el("section", "ac-tools");
        toolSection.setAttribute("aria-label", "工具调用过程");
        toolSection.appendChild(el("div", "ac-message-label", `工具调用过程 · ${tools.length} 项`));
        tools.forEach((tool, index) => renderTool(tool || {}, index, toolSection));
        details.appendChild(toolSection);
      }
      renderSources(details, payload.sources || (payload.meta && payload.meta.sources));
      appendRawJson(details, payload);
      parent.appendChild(details);
    }
    function appendTraceAndSourceDetails(parent, payload, responseMode) {
      appendDiagnostics(parent, payload, responseMode);
    }
    function renderResponse(payload) {
      const message = makeMessage("assistant", "助手");
      const summary = businessSummary(payload);
      const reply = scalarText(payload.reply || payload.answer || "") || "";
      const box = el("div", "ac-summary");
      renderSummaryBody(box, summary);
      message.appendChild(box);
      if (payload.status === "error" || payload.status === "stop") {
        const banner = el("div", "ac-banner is-error");
        banner.setAttribute("role", "alert");
        banner.append(el("strong", "", "业务失败："), doc.createTextNode(
          scalarText(payload.message || payload.error_code || payload.error) || "服务端返回业务失败状态，未自动切换数据模式。"));
        message.appendChild(banner);
      }
      const cards = Array.isArray(payload.result_cards) ? payload.result_cards : [];
      const partial = summary.rangeLine || cards.some((c) => formatFetchedRange(c));
      if (partial && payload.status !== "error") {
        const banner = el("div", "ac-banner is-warn");
        banner.append(el("strong", "", "部分分页："), doc.createTextNode(
          "数据分页未读完，以上为已读取范围内的结果，不代表完整目录或完整报表。"));
        message.appendChild(banner);
      }
      const tags = [];
      if (summary.isMock) tags.push({ text: "模拟数据", variant: "is-mock" });
      if (payload.approval_status && /pending|not_submitted|not_requested/i.test(String(payload.approval_status))) {
        tags.push({ text: `审批：${statusLabel(payload.approval_status)}`, variant: "is-warn" });
      }
      if (tags.length) appendStatusTags(message, tags);
      // 长回答且已有可靠结构化摘要时折叠完整正文；无卡片时正文即结论，不折叠截断。
      if (summary.hasFullReply && cards.length) {
        const full = el("details", "ac-fold");
        full.appendChild(el("summary", "", "查看完整回答"));
        const fullBody = el("div", "ac-full-reply");
        renderRichText(fullBody, reply);
        full.appendChild(fullBody);
        message.appendChild(full);
      } else if (reply && !cards.length && reply !== summary.conclusion) {
        const body = el("div", "ac-full-reply");
        renderRichText(body, reply);
        message.appendChild(body);
      }
      renderFollowup(message, payload);
      appendDiagnostics(message, payload, (payload.meta && payload.meta.mode) || payload.mode || modeSelect.value);
      input.setAttribute("placeholder", payload.follow_up_question ? formatDisplayValue(payload.follow_up_question) : "输入后续问题或补充信息…");
      const status = payload.status;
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
          renderFollowup(errMessage, payload);
          appendDiagnostics(errMessage, payload, errMode);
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

  const api = { mount, redactSensitiveText, formatDisplayValue, modeLabel, parseRichText, classifyChatFailure, cardHeadline, businessSummary };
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
