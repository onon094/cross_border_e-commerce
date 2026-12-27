(function () {
  "use strict";

  const HISTORY_KEY = "merchant_history_v1";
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

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }

  function recordHistory(q, mode, from) {
    try {
      const arr = JSON.parse(sessionStorage.getItem(HISTORY_KEY) || "[]");
      const d = new Date();
      const pad = (n) => String(n).padStart(2, "0");
      const at = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
      arr.unshift({ at, mode: mode || "mock", q, from: from || "chat" });
      sessionStorage.setItem(HISTORY_KEY, JSON.stringify(arr.slice(0, 40)));
    } catch (_) {}
  }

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
    if (!document.body || document.querySelector(".ms-side")) return;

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
      buildNavSection("辅助工具", AUX_LINKS),
      el("div", "ms-div"),
      buildNavSection("走查与维护", SYS_LINKS),
      el("div", "ms-foot", "对话历史仅保存在当前会话；模拟结果与真实接口均标明来源。")
    );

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

    // 等 AgentChat 挂载后增强快捷五项与 URL 参数预填（不自动发外网请求）
    const params = new URLSearchParams(window.location.search || "");
    const preQ = (params.get("q") || "").trim();
    const preMode = (params.get("mode") || "").trim();
    const fromPage = (params.get("from") || "").trim();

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

      // 5 个快捷业务入口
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

      // 预填来自首页/业务页的追问与来源
      if (preMode && modeSel && ["mock", "erp", "import", "online"].includes(preMode)) {
        modeSel.value = preMode;
        modeSel.dispatchEvent(new Event("change", { bubbles: true }));
      }
      if (preQ) {
        input.value = preQ;
        const note = el("div", "ms-prefill-note");
        note.appendChild(el("span", "", "已带入问题，请核对上方「数据模式」后点击发送（不会自动发起查询）。"));
        if (fromPage && ["research", "supply", "profit", "ads", "cs"].includes(fromPage)) {
          const back = el("a", "", "← 返回对应业务页");
          back.href = `/#${fromPage}`;
          back.style.color = "#1D4ED8";
          back.style.fontWeight = "600";
          note.appendChild(back);
        }
        form.parentNode.insertBefore(note, form);
      }

      // 记录发送的问题到本次会话历史
      form.addEventListener("submit", () => {
        const text = (input.value || "").trim();
        if (text) recordHistory(text, modeSel ? modeSel.value : "mock", fromPage || "chat");
      });
    };
    enhance();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mountShell, { once: true });
  } else {
    mountShell();
  }
})();
