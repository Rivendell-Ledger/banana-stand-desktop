/* The Stand 2.0 shell: sidebar, drawer, theme, privacy, notifications bell and the
   command palette. Vanilla, defer-loaded, no inline handlers — the CSP is strict.

   Everything server-backed that a page needs before first paint is rendered by Jinja
   from SQLite. This file only handles the interactions after the page is up, and it
   writes every preference through POST /prefs/* so the phone and the laptop agree. */
(() => {
  "use strict";

  const root = document.documentElement;
  const body = document.body;
  const meta = document.querySelector('meta[name="csrf"]');
  const CSRF = meta ? meta.content : "";
  const money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });

  async function post(url, data = {}, extra = {}) {
    const payload = new URLSearchParams({ csrf: CSRF, ...data });
    try {
      const res = await fetch(url, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded",
          "X-Requested-With": "fetch",
        },
        body: payload,
        ...extra,
      });
      let json = null;
      try { json = await res.json(); } catch (err) { /* a redirect, not JSON */ }
      return { ok: res.ok, status: res.status, json };
    } catch (err) {
      return { ok: false, status: 0, json: null };
    }
  }

  /* ---------------------------------------------------------------- toasts */
  const toastLayer = (() => {
    let layer = null;
    return () => {
      if (!layer) {
        layer = document.createElement("div");
        layer.className = "toasts";
        layer.setAttribute("role", "status");
        layer.setAttribute("aria-live", "polite");
        document.body.appendChild(layer);
      }
      return layer;
    };
  })();

  function toast(message, options = {}) {
    const layer = toastLayer();
    const node = document.createElement("div");
    node.className = "toast" + (options.error ? " toast-error" : "");
    const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    icon.setAttribute("viewBox", "0 0 24 24");
    icon.setAttribute("width", "18");
    icon.setAttribute("height", "18");
    icon.setAttribute("fill", "none");
    icon.setAttribute("stroke", "currentColor");
    icon.setAttribute("stroke-width", "2");
    icon.setAttribute("aria-hidden", "true");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", options.error ? "m6 6 12 12M18 6 6 18" : "m4.5 12.5 5 5 10-11");
    path.setAttribute("stroke-linecap", "round");
    path.setAttribute("stroke-linejoin", "round");
    icon.appendChild(path);
    const text = document.createElement("span");
    text.className = "toast-msg";
    text.textContent = message;
    node.append(icon, text);
    if (options.action && typeof options.action.run === "function") {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "toast-action";
      button.textContent = options.action.label || "Undo";
      button.addEventListener("click", () => {
        options.action.run();
        node.remove();
      });
      node.appendChild(button);
    }
    layer.appendChild(node);
    const life = options.duration || (options.action ? 7000 : 3600);
    setTimeout(() => node.remove(), life);
    return node;
  }
  window.bsToast = toast;

  /* ---------------------------------------------------------------- sidebar */
  const sidebar = document.querySelector("[data-sidebar]");
  const collapseBtn = document.querySelector("[data-sidebar-toggle]");

  function paintCollapsed(collapsed) {
    body.classList.toggle("is-nav-collapsed", collapsed);
    if (!collapseBtn) return;
    collapseBtn.setAttribute("aria-pressed", collapsed ? "true" : "false");
    const label = collapsed ? "Expand navigation" : "Collapse navigation";
    collapseBtn.setAttribute("aria-label", label);
    collapseBtn.title = label;
  }

  if (collapseBtn) {
    collapseBtn.addEventListener("click", () => {
      const collapsed = !body.classList.contains("is-nav-collapsed");
      paintCollapsed(collapsed);
      post("/prefs/sidebar", { value: collapsed ? "1" : "0" });
    });
  }

  /* ---------------------------------------------------------------- phone drawer */
  const drawerBtn = document.querySelector("[data-drawer-open]");

  function setDrawer(open) {
    body.classList.toggle("drawer-open", open);
    if (drawerBtn) drawerBtn.setAttribute("aria-expanded", open ? "true" : "false");
    if (open && sidebar) {
      const first = sidebar.querySelector("a[href], button");
      if (first) first.focus({ preventScroll: true });
    } else if (!open && drawerBtn) {
      drawerBtn.focus({ preventScroll: true });
    }
  }

  if (drawerBtn) {
    drawerBtn.addEventListener("click", () => setDrawer(!body.classList.contains("drawer-open")));
  }
  document.querySelectorAll("[data-drawer-close]").forEach((el) =>
    el.addEventListener("click", () => setDrawer(false)));
  if (sidebar) {
    sidebar.addEventListener("click", (event) => {
      if (event.target.closest("a[href]") && window.matchMedia("(max-width: 1023px)").matches) {
        setDrawer(false);
      }
    });
  }

  /* ---------------------------------------------------------------- theme */
  const themeBtn = document.querySelector("[data-theme-toggle]");
  const systemQuery = window.matchMedia("(prefers-color-scheme: light)");

  function effectiveTheme(pref) {
    if (pref === "light" || pref === "dark") return pref;
    return systemQuery.matches ? "light" : "dark";
  }

  function paintTheme(pref) {
    const effective = effectiveTheme(pref);
    root.dataset.theme = effective;
    root.dataset.pref = pref;
    if (!themeBtn) return;
    themeBtn.setAttribute("aria-label", `Switch to ${effective === "dark" ? "light" : "dark"} theme`);
    themeBtn.title = `Theme: ${pref === "system" ? "system" : effective}`;
  }

  paintTheme(root.dataset.pref || "dark");
  systemQuery.addEventListener("change", () => {
    if ((root.dataset.pref || "dark") === "system") paintTheme("system");
  });

  if (themeBtn) {
    themeBtn.addEventListener("click", () => {
      const effective = root.dataset.theme === "light" ? "light" : "dark";
      const next = effective === "dark" ? "light" : "dark";
      paintTheme(next);
      post("/prefs/theme", { value: next }).then((res) => {
        if (!res.ok) toast("Theme not saved — it will reset on the next page", { error: true });
      });
    });
  }

  /* ---------------------------------------------------------------- privacy */
  const veilForm = document.querySelector("[data-veil-form]");
  const veilButton = document.querySelector("[data-privacy]");
  const stashedTitles = [];

  function veilTitles(hidden) {
    if (hidden) {
      document.querySelectorAll("[title]").forEach((el) => {
        const text = el.getAttribute("title");
        if (text && text.indexOf("$") >= 0) {
          stashedTitles.push([el, text]);
          el.removeAttribute("title");
        }
      });
    } else {
      stashedTitles.splice(0).forEach(([el, text]) => el.setAttribute("title", text));
    }
  }

  function paintPrivacy(hidden) {
    root.classList.toggle("is-private", hidden);
    veilTitles(hidden);
    if (veilButton) {
      veilButton.setAttribute("aria-pressed", hidden ? "true" : "false");
      veilButton.setAttribute("aria-label", hidden ? "Privacy mode on" : "Privacy mode");
      veilButton.title = hidden ? "Show amounts" : "Hide amounts";
    }
    if (veilForm) {
      const field = veilForm.querySelector('input[name="value"]');
      if (field) field.value = hidden ? "0" : "1";
    }
    document.cookie = "bs_privacy=" + (hidden ? "1" : "0") + "; path=/; max-age=31536000; samesite=lax";
  }

  function togglePrivacy() {
    const hidden = !root.classList.contains("is-private");
    paintPrivacy(hidden);
    post("/prefs/privacy", { value: hidden ? "1" : "0" }).then((res) => {
      if (!res.ok) toast("Privacy not saved — it will reset on the next page", { error: true });
    });
    return hidden;
  }

  paintPrivacy(root.classList.contains("is-private"));

  if (veilForm && veilButton) {
    veilForm.addEventListener("submit", (event) => {
      event.preventDefault();
      togglePrivacy();
    });
    veilButton.addEventListener("click", (event) => {
      event.preventDefault();
      togglePrivacy();
    });
  }

  /* ---------------------------------------------------------------- notifications bell */
  const bell = document.querySelector("[data-bell]");
  const bellBtn = document.querySelector("[data-bell-toggle]");
  const bellPanel = document.querySelector("[data-bell-panel]");

  function setBell(open) {
    if (!bellPanel || !bellBtn) return;
    bellPanel.hidden = !open;
    bellBtn.setAttribute("aria-expanded", open ? "true" : "false");
  }

  if (bellBtn && bellPanel) {
    bellBtn.addEventListener("click", (event) => {
      event.stopPropagation();
      setBell(bellPanel.hidden);
    });
    document.addEventListener("click", (event) => {
      if (!bellPanel.hidden && bell && !bell.contains(event.target)) setBell(false);
    });
    bellPanel.addEventListener("click", (event) => {
      const item = event.target.closest("[data-bell-read]");
      if (item) {
        // Keep the request alive while the browser follows the link.
        post("/notifications/read", { key: item.dataset.bellRead }, { keepalive: true });
        item.closest(".bell-item")?.classList.remove("is-unread");
      }
    });
    document.querySelectorAll('form[action="/notifications/read"]').forEach((form) => {
      form.addEventListener("submit", (event) => {
        if (!form.querySelector('input[name="all"]')) return;
        event.preventDefault();
        post("/notifications/read", { all: "1" }).then((res) => {
          if (!res.ok) { form.submit(); return; }
          bellPanel.querySelectorAll(".bell-item").forEach((el) => el.classList.remove("is-unread"));
          const count = bellBtn.querySelector("[data-bell-count]");
          if (count) count.remove();
          toast("Notifications marked read");
        });
      });
    });
  }

  /* ---------------------------------------------------------------- command palette */
  const palette = document.querySelector("[data-palette]");
  const paletteInput = document.querySelector("[data-palette-input]");
  const paletteResults = document.querySelector("[data-palette-results]");
  let paletteItems = [];
  let paletteIndex = 0;
  let paletteTimer = null;
  let paletteAbort = null;
  let paletteLastFocus = null;

  function paletteSkeleton() {
    if (!paletteResults) return;
    paletteResults.replaceChildren();
    for (let i = 0; i < 3; i += 1) {
      const row = paletteEl("div", "palette-item");
      const main = paletteEl("span", "palette-item-main");
      main.appendChild(paletteEl("span", "skel skel-line w60"));
      main.appendChild(paletteEl("span", "skel skel-line w40"));
      row.appendChild(main);
      paletteResults.appendChild(row);
    }
  }

  function openPalette() {
    if (!palette) return;
    paletteLastFocus = document.activeElement;
    palette.hidden = false;
    setBell(false);
    setDrawer(false);
    if (paletteInput) {
      paletteInput.value = "";
      paletteInput.focus({ preventScroll: true });
      paletteInput.select();
    }
    paletteSkeleton();
    searchPalette("");
  }

  function closePalette(restore = true) {
    if (!palette || palette.hidden) return;
    palette.hidden = true;
    if (paletteAbort) paletteAbort.abort();
    if (restore && paletteLastFocus && paletteLastFocus.focus) paletteLastFocus.focus({ preventScroll: true });
  }

  function paletteEl(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text != null) el.textContent = text;
    return el;
  }

  function renderPalette(data) {
    if (!paletteResults) return;
    paletteResults.replaceChildren();
    paletteItems = [];
    if (!data.groups || !data.groups.length) {
      const empty = paletteEl("div", "palette-empty",
        data.query ? `Nothing matches “${data.query}”.` : "No results.");
      paletteResults.appendChild(empty);
      return;
    }
    data.groups.forEach((group) => {
      paletteResults.appendChild(paletteEl("p", "palette-group-title", group.label));
      group.items.forEach((item) => {
        const row = paletteEl("div", "palette-item");
        row.setAttribute("role", "option");
        row.setAttribute("aria-selected", "false");
        row.dataset.kind = item.kind || "page";
        if (item.href) row.dataset.href = item.href;
        if (item.action) row.dataset.action = item.action;
        const main = paletteEl("span", "palette-item-main");
        main.appendChild(paletteEl("span", "palette-item-label", item.label));
        if (item.detail) main.appendChild(paletteEl("span", "palette-item-detail", item.detail));
        row.appendChild(main);
        if (typeof item.amount_cents === "number") {
          const amount = paletteEl("span", "palette-item-amt mny", money.format(item.amount_cents / 100));
          row.appendChild(amount);
        }
        row.addEventListener("mousemove", () => selectPalette(paletteItems.indexOf(row)));
        row.addEventListener("click", () => runPalette(row));
        paletteResults.appendChild(row);
        paletteItems.push(row);
      });
    });
    selectPalette(0);
  }

  function selectPalette(index) {
    if (!paletteItems.length) return;
    paletteIndex = Math.max(0, Math.min(paletteItems.length - 1, index));
    paletteItems.forEach((item, i) => {
      const on = i === paletteIndex;
      item.setAttribute("aria-selected", on ? "true" : "false");
      if (on) item.scrollIntoView({ block: "nearest" });
    });
  }

  function runPalette(row) {
    if (!row) return;
    const action = row.dataset.action;
    const href = row.dataset.href;
    if (action === "privacy") {
      const hidden = togglePrivacy();
      toast(hidden ? "Amounts hidden" : "Amounts visible");
      closePalette(false);
      return;
    }
    if (action === "theme") {
      const next = root.dataset.theme === "light" ? "dark" : "light";
      paintTheme(next);
      post("/prefs/theme", { value: next });
      toast(`${next === "dark" ? "Dark" : "Light"} theme`);
      closePalette(false);
      return;
    }
    if (href) window.location.href = href;
  }

  async function searchPalette(query) {
    if (!paletteResults) return;
    if (paletteAbort) paletteAbort.abort();
    paletteAbort = new AbortController();
    try {
      const res = await fetch(`/api/search?q=${encodeURIComponent(query)}`, {
        credentials: "same-origin",
        signal: paletteAbort.signal,
        headers: { Accept: "application/json" },
      });
      if (!res.ok) throw new Error("search failed");
      renderPalette(await res.json());
    } catch (err) {
      if (err.name === "AbortError") return;
      paletteResults.replaceChildren(paletteEl("div", "palette-empty", "Search is unavailable right now."));
    }
  }

  function queuePaletteSearch() {
    clearTimeout(paletteTimer);
    const query = paletteInput ? paletteInput.value : "";
    paletteTimer = setTimeout(() => searchPalette(query), 130);
  }

  if (palette) {
    document.querySelectorAll("[data-palette-open]").forEach((btn) =>
      btn.addEventListener("click", openPalette));
    palette.querySelectorAll("[data-palette-close]").forEach((el) =>
      el.addEventListener("click", () => closePalette()));
    if (paletteInput) {
      paletteInput.addEventListener("input", queuePaletteSearch);
      paletteInput.addEventListener("keydown", (event) => {
        if (event.key === "ArrowDown") { event.preventDefault(); selectPalette(paletteIndex + 1); }
        else if (event.key === "ArrowUp") { event.preventDefault(); selectPalette(paletteIndex - 1); }
        else if (event.key === "Enter") { event.preventDefault(); runPalette(paletteItems[paletteIndex]); }
        else if (event.key === "Escape") { event.preventDefault(); closePalette(); }
      });
    }
  }

  // Ctrl/Cmd+K from anywhere; Escape closes the palette first, then the drawer.
  document.addEventListener("keydown", (event) => {
    const key = (event.key || "").toLowerCase();
    if ((event.ctrlKey || event.metaKey) && key === "k") {
      event.preventDefault();
      if (palette && !palette.hidden) closePalette();
      else openPalette();
      return;
    }
    if (key === "escape") {
      if (palette && !palette.hidden) { closePalette(); return; }
      if (body.classList.contains("drawer-open")) setDrawer(false);
      else if (bellPanel && !bellPanel.hidden) setBell(false);
    }
  });

  /* The shortcut hint follows the platform: a Mac shows ⌘K, everything else Ctrl K. */
  if (/Mac|iPhone|iPad/.test(navigator.platform || "")) {
    document.querySelectorAll("[data-kbd-hint], .side-kbd").forEach((el) => { el.textContent = "⌘K"; });
  }

  /* A palette action can land on a page with ?panel=: open that panel on arrival. */
  const panelName = new URLSearchParams(window.location.search).get("panel");
  if (panelName) {
    const opener = document.querySelector(`[data-toggle-panel="${panelName}"]`);
    if (opener && opener.getAttribute("aria-expanded") !== "true") opener.click();
  }


  /* ---------------------------------------------------------------- popovers
     One manager for every `[data-pop-toggle="id"]` button and the `.pop` it opens.
     Pages that own a popover (Budget settings, the report range menu, the filter
     panels) only need the two attributes: focus, Escape, tap-outside and
     one-open-at-a-time are handled here so each page cannot invent its own. */
  const popovers = [];
  function closePops(except) {
    popovers.forEach((entry) => {
      if (entry.panel === except) return;
      entry.panel.hidden = true;
      entry.button.setAttribute("aria-expanded", "false");
    });
  }
  document.querySelectorAll("[data-pop-toggle]").forEach((button) => {
    const panel = document.getElementById(button.dataset.popToggle);
    if (!panel) return;
    popovers.push({ button, panel });
    button.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      const open = panel.hidden;
      closePops(panel);
      panel.hidden = !open;
      button.setAttribute("aria-expanded", open ? "true" : "false");
      if (open) {
        const first = panel.querySelector("input, select, a, button");
        if (first) first.focus({ preventScroll: true });
      }
    });
    panel.addEventListener("click", (event) => event.stopPropagation());
  });
  if (popovers.length) {
    document.addEventListener("click", () => closePops(null));
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape") return;
      const open = popovers.find((entry) => !entry.panel.hidden);
      if (!open) return;
      closePops(null);
      open.button.focus();
    });
  }

  /* Progress bars write their own widths: the CSP forbids an inline style attribute.
     The share bars on Cash Flow and Reports use the same hook, so one pass paints every
     bar on the page and a page cannot forget its own. */
  function paintBars(scope) {
    scope.querySelectorAll(".prog-fill[data-pct], .prog-tick[data-pct],"
      + " .cf-bar-fill[data-pct], .rpt-bar-fill[data-pct]").forEach((el) => {
      const pct = Math.max(0, Math.min(100, Number(el.dataset.pct) || 0));
      if (el.classList.contains("prog-tick")) el.style.left = `calc(${pct}% - 1px)`;
      else el.style.width = `${pct}%`;
    });
  }
  paintBars(document);
  window.bsPaintBars = paintBars;

  /* The styleguide's demo button — the one place a toast is worth showing on purpose. */
  document.querySelectorAll("[data-demo-toast]").forEach((btn) =>
    btn.addEventListener("click", () => toast("Saved. That is what a toast looks like.")));
  document.querySelectorAll("[data-demo-undo]").forEach((btn) =>
    btn.addEventListener("click", () => toast("Transaction deleted.", {
      action: { label: "Undo", run: () => toast("Restored.") },
    })));

  /* Preferences forms that save in place (Settings → Display/Preferences). They use the
     same data-save contract as the rest of Settings, which app.js already handles. */

  /* ---------------------------------------------------------------- shortcuts (P5)
     `?` opens the map, `g` then a key navigates, `/` opens the palette on its search,
     `n` starts a new transaction, Esc closes whatever this file opened. Every handler
     bails while an input/select/textarea/contenteditable has focus, so typing a
     merchant that starts with "g" never navigates away. On the ledger, P2's own `?`
     opens the help card — that page keeps it. */
  const shortcuts = document.querySelector("[data-shortcuts-panel]");
  const GOTO = {
    d: "/", t: "/transactions", b: "/budget", a: "/accounts", r: "/reports",
    c: "/cash-flow", i: "/investments", g: "/goals",
  };
  let gPending = 0;

  function openShortcuts() {
    if (!shortcuts) return;
    shortcuts.hidden = false;
    document.body.classList.add("shortcuts-open");
    const close = shortcuts.querySelector("[data-shortcuts-close]");
    if (close) close.focus({ preventScroll: true });
  }
  function closeShortcuts() {
    if (!shortcuts || shortcuts.hidden) return;
    shortcuts.hidden = true;
    document.body.classList.remove("shortcuts-open");
    const opener = document.querySelector("[data-shortcuts-open]");
    if (opener) opener.focus({ preventScroll: true });
  }
  document.querySelectorAll("[data-shortcuts-open]").forEach((btn) =>
    btn.addEventListener("click", openShortcuts));
  if (shortcuts) {
    shortcuts.querySelectorAll("[data-shortcuts-close]").forEach((el) =>
      el.addEventListener("click", closeShortcuts));
    shortcuts.addEventListener("click", (event) => {
      if (event.target === shortcuts) closeShortcuts();
    });
  }

  function typing(event) {
    const el = event.target;
    if (!el) return false;
    const tag = (el.tagName || "").toLowerCase();
    return tag === "input" || tag === "textarea" || tag === "select" || el.isContentEditable;
  }

  document.addEventListener("keydown", (event) => {
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.key === "Escape") {
      if (shortcuts && !shortcuts.hidden) { event.preventDefault(); closeShortcuts(); }
      return;
    }
    if (typing(event)) return;
    const key = (event.key || "").toLowerCase();
    if (gPending) {
      clearTimeout(gPending);
      gPending = 0;
      if (GOTO[key]) {
        event.preventDefault();
        window.location.href = GOTO[key];
      }
      return;
    }
    if (key === "g") {
      gPending = window.setTimeout(() => { gPending = 0; }, 900);
      return;
    }
    if (key === "?" && !document.querySelector(".tx-help-card")) {
      event.preventDefault();
      openShortcuts();
      return;
    }
    if (key === "/") {
      event.preventDefault();
      openPalette();
      return;
    }
    if (key === "n") {
      event.preventDefault();
      window.location.href = "/transactions?panel=new-txn";
    }
  });

  /* Every handler above is bound by now. Pages and tests use this flag instead of
     guessing from a toast helper that was assigned earlier in the file. */
  window.bsShellReady = true;
})();
