(function (global) {
  "use strict";

  const HISTORY_KEY = "merchant_history_v1";
  const PENDING_CHAT_KEY = "merchant_pending_chat_v1";
  const MAIN_LINKS = [
    ["/#home", "首页"],
    ["/#research", "选品调研"],
    ["/#supply", "供应链与补货"],
    ["/#profit", "利润与对账"],
    ["/#ads", "广告运营"],
    ["/#cs", "客服与退货"]
  ];
  const AUX_LINKS = [
    ["/#imports", "数据导入"],
    ["/#approvals", "审批中心"],
    ["/#history", "对话记录"],
    ["/chat/", "AI 对话", true]
  ];
  const SYS_LINKS = [
    ["/#walkthrough", "走查清单"],
    ["/#diagnostics", "维护与诊断"]
  ];
  const QUICK_TASKS = [
    ["选品调研", "调研美国站 pet water fountain"],
    ["供应链查库存", "查询 MY-DEMO-R001-BL-S 的可用库存和仓库"],
    ["利润与对账", "查询近期销售和利润情况"],
    ["广告运营", "最近广告费用和 ACOS 是多少？"],
    ["客服与退货", "分析尺码偏小的退货原因与回复草稿"]
  ];
  const ICONS = {
    "/#home": "M3 10.5L12 3l9 7.5M5 9.5V20h14V9.5",
    "/#research": "M11 4.5a6.5 6.5 0 1 0 0 13 6.5 6.5 0 0 0 0-13zM20 20l-4-4",
    "/#supply": "M3 7l9-4 9 4-9 4zM3 7v10l9 4 9-4V7M12 11v10",
    "/#profit": "M4 19V5M4 19h16M8 15l3-4 3 2 5-6",
    "/#ads": "M3 5h18l-7 8v6l-4 2v-8z",
    "/#cs": "M4 5h16v11H9l-5 4z",
    "/#imports": "M12 3v12M8 11l4 4 4-4M5 19h14",
    "/#approvals": "M9 12l2 2 4-4M12 3l7 3v6c0 4.5-3 7.5-7 9-4-1.5-7-4.5-7-9V6z",
    "/#history": "M12 4a8 8 0 1 0 0 16 8 8 0 0 0 0-16zM12 8v4l3 2",
    "/chat/": "M21 12a8 8 0 0 1-8 8H5l-2 2 1-5a8 8 0 1 1 17-5z",
    "/#walkthrough": "M9 6h11M9 12h11M9 18h11M4 6l1 1 2-2M4 12l1 1 2-2M4 18l1 1 2-2",
    "/#diagnostics": "M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6zM12 2v3M12 19v3M4.9 4.9l2.1 2.1M17 17l2.1 2.1M2 12h3M19 12h3"
  };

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

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }

  function makeIcon(d) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("width", "17");
    svg.setAttribute("height", "17");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.8");
    svg.style.flex = "none";
    const p = document.createElementNS("http://www.w3.org/2000/svg", "path");
    p.setAttribute("d", d);
    svg.appendChild(p);
    return svg;
  }

  function consumePendingDraft(storage) {
    if (!storage) return null;
    let raw = null;
    try {
      raw = storage.getItem(PENDING_CHAT_KEY);
      if (raw !== null) storage.removeItem(PENDING_CHAT_KEY);
    } catch (_) {
      return null;
    }
    if (!raw) return null;
    try {
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== "object") return null;
      const safe = redactSensitiveText(parsed.text || "");
      return {
        text: safe.text.trim(),
        mode: ["mock", "erp", "import", "online"].includes(parsed.mode) ? parsed.mode : "",
        from: ["home", "research", "supply", "profit", "ads", "cs", "history"].includes(parsed.from) ? parsed.from : ""
      };
    } catch (_) {
      return null;
    }
  }

  function recordHistory(q, mode, from, storage) {
    const store = storage || (typeof sessionStorage !== "undefined" ? sessionStorage : null);
    if (!store) return null;
    const raw = String(q || "").trim();
    if (!raw) return null;
    const redacted = redactSensitiveText(raw).text;
    try {
      const arr = JSON.parse(store.getItem(HISTORY_KEY) || "[]");
      const d = new Date();
      const pad = (n) => String(n).padStart(2, "0");
      const at = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
      const entry = { at, mode: mode || "mock", q: redacted, from: from || "chat" };
      arr.unshift(entry);
      store.setItem(HISTORY_KEY, JSON.stringify(arr.slice(0, 40)));
      return entry;
    } catch (_) {
      return null;
    }
  }

  function buildNavSection(label, items) {
    const sec = el("div", "ms-sec");
    sec.appendChild(el("div", "ms-lbl", label));
    const nav = el("nav", "ms-nav");
    items.forEach(([href, name, active]) => {
      const a = el("a", active ? "active" : "");
      a.href = href;
      if (ICONS[href]) a.appendChild(makeIcon(ICONS[href]));
      a.appendChild(el("span", "", name));
      nav.appendChild(a);
    });
    sec.appendChild(nav);
    return sec;
  }

  function mountShell() {
    if (!global.document || !document.body || document.querySelector(".ms-side")) return;

    const params = new URLSearchParams(window.location.search || "");
    const walkOn = params.get("walk") === "1";
    const fromParam = params.get("from") || "";
    const modeParam = params.get("mode") || "";

    const backdrop = el("div", "ms-backdrop");
    const side = el("aside", "ms-side");
    side.setAttribute("aria-label", "商家工作台导航");

    const brand = el("a", "ms-brand");
    brand.href = "/#home";
    brand.appendChild(el("div", "ms-logo", "商"));
    const brandTxt = el("div");
    brandTxt.append(el("b", "", "跨境电商工作台"), el("span", "", "商家决策与对话"));
    brand.appendChild(brandTxt);

    side.append(
      brand,
      buildNavSection("业务任务", MAIN_LINKS),
      el("div", "ms-div"),
      buildNavSection("辅助工具", AUX_LINKS)
    );
    if (walkOn) {
      side.append(el("div", "ms-div"), buildNavSection("走查与维护", SYS_LINKS));
    }
    side.appendChild(el("div", "ms-foot", "对话历史仅在发送后记录脱敏内容，仅保存在当前会话。"));

    const mobBar = el("div", "ms-mob-bar");
    const menuBtn = el("button", "ms-menu-btn", "☰");
    menuBtn.type = "button";
    menuBtn.setAttribute("aria-label", "打开导航菜单");
    const mobTitle = el("strong", "", "AI 对话工作台");
    mobTitle.style.fontSize = "14px";
    const backHome = el("a", "", "← 首页");
    backHome.href = "/#home";
    backHome.style.marginLeft = "auto";
    backHome.style.fontSize = "13px";
    backHome.style.color = "#2563EB";
    backHome.style.textDecoration = "none";
    mobBar.append(menuBtn, mobTitle, backHome);

    const toggle = (open) => {
      side.classList.toggle("open", open);
      backdrop.classList.toggle("show", open);
    };
    menuBtn.addEventListener("click", () => toggle(!side.classList.contains("open")));
    backdrop.addEventListener("click", () => toggle(false));

    document.body.prepend(backdrop, side, mobBar);

    // 仅从本标签页 sessionStorage 一次性读取脱敏草稿，不从 URL 读自由文本
    const draft = consumePendingDraft(typeof sessionStorage !== "undefined" ? sessionStorage : null);
    const preMode = (draft && draft.mode) || (["mock", "erp", "import", "online"].includes(modeParam) ? modeParam : "");
    const fromPage = (draft && draft.from) || (["home", "research", "supply", "profit", "ads", "cs", "history"].includes(fromParam) ? fromParam : "");

    // 若 URL 意外带有旧式自由文本参数 q，立即清除地址栏（不写入历史）
    if (params.has("q") && window.history && window.history.replaceState) {
      params.delete("q");
      const clean = params.toString();
      window.history.replaceState(null, "", window.location.pathname + (clean ? `?${clean}` : ""));
    }

    let attempts = 0;
    const enhance = () => {
      attempts += 1;
      const form = document.querySelector(".ac-compose");
      const input = document.querySelector(".ac-input");
      const modeSel = document.querySelector(".ac-select-wrap select");
      if ((!form || !input) && attempts < 20) {
        setTimeout(enhance, 50);
        return;
      }
      if (!form || !input) return;

      if (!document.querySelector(".ms-quickbar")) {
        const qb = el("div", "ms-quickbar");
        qb.appendChild(el("span", "ms-qlbl", "五项快捷任务："));
        QUICK_TASKS.forEach(([label, prompt]) => {
          const btn = el("button", "ms-qbtn", label);
          btn.type = "button";
          btn.addEventListener("click", () => {
            input.value = prompt;
            input.focus();
          });
          qb.appendChild(btn);
        });
        form.parentNode.insertBefore(qb, form);
      }

      if (preMode && modeSel && ["mock", "erp", "import", "online"].includes(preMode)) {
        modeSel.value = preMode;
        modeSel.dispatchEvent(new Event("change", { bubbles: true }));
      }
      if (draft && draft.text) {
        input.value = draft.text;
        const note = el("div", "ms-prefill-note");
        note.appendChild(el("span", "", "已脱敏带入问题，请核对上方「数据模式」后点击发送（未发送不记入历史）。"));
        if (fromPage && ["research", "supply", "profit", "ads", "cs"].includes(fromPage)) {
          const back = el("a", "", "← 返回对应业务页");
          back.href = `/#${fromPage}`;
          back.style.color = "#1D4ED8";
          back.style.fontWeight = "600";
          note.appendChild(back);
        }
        form.parentNode.insertBefore(note, form);
      }

      // 仅在实际点击发送 / 回车提交时记录一条脱敏历史（防止 capture/bubble 重复）
      let lastSubmitText = "";
      let lastSubmitAt = 0;
      const onSubmit = () => {
        const text = (input.value || "").trim();
        const now = Date.now();
        if (!text) return;
        const safe = redactSensitiveText(text).text;
        if (safe === lastSubmitText && now - lastSubmitAt < 800) return;
        lastSubmitText = safe;
        lastSubmitAt = now;
        recordHistory(safe, modeSel ? modeSel.value : "mock", fromPage || "chat");
      };
      form.addEventListener("submit", onSubmit, true);
    };
    enhance();
  }

  const api = {
    HISTORY_KEY,
    PENDING_CHAT_KEY,
    redactSensitiveText,
    consumePendingDraft,
    recordHistory,
    mountShell
  };
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  } else {
    global.MerchantShell = api;
    if (global.document) {
      if (global.document.readyState === "loading") {
        global.document.addEventListener("DOMContentLoaded", mountShell, { once: true });
      } else {
        mountShell();
      }
    }
  }
})(typeof window !== "undefined" ? window : globalThis);
