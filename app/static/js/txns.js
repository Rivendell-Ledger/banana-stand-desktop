/* The transactions workspace: one script for the ledger's own controls.
 *
 * No inline handlers and no inline styles anywhere (the CSP is `style-src 'self'`), so
 * every position/width here is set through CSSOM. Server state lives in the URL and the
 * database; nothing in this file writes browser storage.
 */
(function () {
  "use strict";

  const CSRF = (document.querySelector('meta[name="csrf"]') || {}).content || "";
  const money = (cents) =>
    (cents < 0 ? "−" : "") + "$" + (Math.abs(cents) / 100).toFixed(2).replace(/\B(?=(\d{3})+(?!\d))/g, ",");

  async function post(url, body) {
    const data = new FormData();
    data.append("csrf", CSRF);
    Object.entries(body || {}).forEach(([key, value]) => data.append(key, value));
    const response = await fetch(url, {
      method: "POST",
      body: data,
      headers: { "X-Requested-With": "fetch" },
      credentials: "same-origin",
    });
    try {
      return await response.json();
    } catch (error) {
      return { ok: false, error: "Could not save." };
    }
  }

  /* ---------------------------------------------------------------- filters popover */
  const fx = document.querySelector("[data-fx]");
  if (fx) {
    const panes = Array.from(fx.querySelectorAll("[data-fx-pane]"));
    const tabs = Array.from(fx.querySelectorAll("[data-fx-tab]"));
    tabs.forEach((tab) => {
      tab.addEventListener("click", () => {
        tabs.forEach((other) => other.classList.toggle("is-active", other === tab));
        panes.forEach((pane) => { pane.hidden = pane.dataset.fxPane !== tab.dataset.fxTab; });
      });
    });

    // Search inside a pane: hide non-matching options without touching their state.
    fx.querySelectorAll("[data-fx-filter]").forEach((input) => {
      input.addEventListener("input", () => {
        const pane = input.closest("[data-fx-pane]");
        const needle = input.value.trim().toLowerCase();
        pane.querySelectorAll(".fx-opt").forEach((opt) => {
          const label = (opt.textContent || "").toLowerCase();
          opt.hidden = Boolean(needle) && !label.includes(needle);
        });
      });
    });

    // Select all in the visible pane.
    fx.querySelectorAll("[data-fx-all]").forEach((box) => {
      box.addEventListener("change", () => {
        const pane = box.closest("[data-fx-pane]");
        pane.querySelectorAll('.fx-opt input[type="checkbox"]').forEach((input) => {
          if (!input.closest(".fx-opt").hidden) input.checked = box.checked;
        });
        updateCount();
      });
    });

    const updateCount = () => {
      const checked = fx.querySelectorAll('.fx-pane input[type="checkbox"]:checked').length
        + (fx.querySelector('input[name="amount_min"]').value ? 1 : 0)
        + (fx.querySelector('input[name="amount_max"]').value ? 1 : 0);
      const target = fx.querySelector("[data-fx-count]");
      if (target) target.textContent = `${checked} filter${checked === 1 ? "" : "s"} selected`;
    };
    fx.addEventListener("change", (event) => {
      if (event.target.matches('input[type="checkbox"]')) updateCount();
    });
    updateCount();

    // The transfer check box is the old ?kind=transfer in disguise.
    const transfer = fx.querySelector("[data-fx-transfer]");
    if (transfer) {
      transfer.addEventListener("change", () => {
        const hidden = fx.querySelector('input[name="kind"]');
        if (transfer.checked && !hidden) {
          const field = document.createElement("input");
          field.type = "hidden";
          field.name = "kind";
          field.value = "transfer";
          field.dataset.fxTransferKind = "1";
          fx.appendChild(field);
        } else if (!transfer.checked) {
          const field = fx.querySelector("[data-fx-transfer-kind]");
          if (field) field.remove();
        }
      });
    }

    // Custom date range: reveal the two inputs instead of navigating away first.
    const custom = fx.querySelector("[data-range-custom]");
    const customLink = document.querySelector("[data-range-custom-link]");
    if (customLink && custom) {
      customLink.addEventListener("click", (event) => {
        event.preventDefault();
        custom.hidden = false;
        const first = custom.querySelector("input");
        if (first) first.focus();
      });
    }
  }

  /* ---------------------------------------------------------------- bulk edit */
  const bulk = document.getElementById("bulk-form");
  const list = document.querySelector("[data-tx-list]");
  if (bulk && list) {
    const boxes = Array.from(list.querySelectorAll(".tx-pick"));
    const label = bulk.querySelector("[data-bulk-count]");
    const op = bulk.querySelector("[data-bulk-op]");
    let last = null;

    const refresh = () => {
      const chosen = boxes.filter((box) => box.checked);
      bulk.hidden = chosen.length === 0;
      if (label) label.textContent = `${chosen.length} selected`;
      boxes.forEach((box) => box.closest(".tx-row-wrap").classList.toggle("is-picked", box.checked));
    };
    const syncFields = () => {
      bulk.querySelectorAll("[data-bulk-for]").forEach((field) => {
        const on = (field.dataset.bulkFor || "").split(" ").includes(op.value);
        field.hidden = !on;
        field.disabled = !on;
      });
    };

    boxes.forEach((box, index) => {
      box.addEventListener("click", (event) => {
        // Shift-click takes the range, the way a file list does.
        if (event.shiftKey && last !== null) {
          const [from, to] = [Math.min(last, index), Math.max(last, index)];
          for (let i = from; i <= to; i += 1) boxes[i].checked = box.checked;
        }
        last = index;
        refresh();
      });
    });

    const multi = document.querySelector("[data-edit-multiple]");
    if (multi) {
      multi.addEventListener("click", () => {
        const on = !document.body.classList.contains("tx-multi");
        document.body.classList.toggle("tx-multi", on);
        multi.setAttribute("aria-pressed", String(on));
        multi.classList.toggle("is-active", on);
        if (!on) { boxes.forEach((box) => { box.checked = false; }); refresh(); }
      });
    }

    op.addEventListener("change", syncFields);
    syncFields();
    bulk.addEventListener("submit", (event) => {
      const count = boxes.filter((box) => box.checked).length;
      if (op.value === "delete" && !window.confirm(`Delete ${count} transaction${count === 1 ? "" : "s"}? You can undo it straight after.`)) {
        event.preventDefault();
        return;
      }
      if (!op.value) { event.preventDefault(); return; }
      // A hidden field would still post its value and confuse the route; drop them.
      bulk.querySelectorAll("[data-bulk-for]").forEach((field) => {
        if (field.hidden) field.disabled = true;
      });
    });
    const clear = bulk.querySelector("[data-bulk-clear]");
    if (clear) clear.addEventListener("click", () => {
      boxes.forEach((box) => { box.checked = false; });
      refresh();
    });
    refresh();
  }

  /* ---------------------------------------------------------------- drawer + keyboard */
  const rows = Array.from(document.querySelectorAll("[data-txn-row]"));
  const drawer = document.querySelector("[data-txn-drawer]");
  let focusIndex = rows.findIndex((row) => row.closest(".tx-row-wrap").classList.contains("is-open"));

  const openRow = (row) => { if (row) window.location.href = row.getAttribute("href"); };
  const currentRow = () => (focusIndex >= 0 ? rows[focusIndex] : null);
  const drawerTxnId = drawer ? (new URLSearchParams(window.location.search).get("open") || "") : "";

  document.addEventListener("keydown", (event) => {
    const tag = (event.target.tagName || "").toLowerCase();
    if (tag === "input" || tag === "textarea" || tag === "select" || event.metaKey || event.ctrlKey || event.altKey) return;
    const key = event.key;
    if (key === "j" || key === "ArrowDown") {
      event.preventDefault();
      if (rows.length) {
        focusIndex = Math.min(rows.length - 1, focusIndex + 1);
        rows[focusIndex].focus();
        rows[focusIndex].closest(".tx-row-wrap").scrollIntoView({ block: "nearest" });
      }
    } else if (key === "k" || key === "ArrowUp") {
      event.preventDefault();
      focusIndex = Math.max(0, focusIndex - 1);
      if (rows[focusIndex]) rows[focusIndex].focus();
    } else if (key === "Enter") {
      const row = currentRow();
      if (row && document.activeElement === row) { event.preventDefault(); openRow(row); }
    } else if (key === "?") {
      const help = document.querySelector(".tx-help-card");
      if (help) { help.open = true; help.scrollIntoView({ block: "center" }); }
    } else if (drawer && drawerTxnId) {
      const actions = {
        r: () => drawer.querySelector("[data-review-btn]").closest("form").requestSubmit(),
        c: () => { const select = drawer.querySelector("#d-category"); if (select) select.focus(); },
        e: () => { const btn = drawer.querySelector('[data-edit="merchant"]'); if (btn) btn.click(); },
        h: () => drawer.querySelector("[data-hide-btn]").closest("form").requestSubmit(),
      };
      if (actions[key]) { event.preventDefault(); actions[key](); }
      else if (key === "Escape") window.location.href = drawer.getAttribute("data-close-url") || "/transactions";
    }
  });
  rows.forEach((row, index) => {
    row.addEventListener("focus", () => { focusIndex = index; });
  });

  /* ---------------------------------------------------------------- drawer field selects */
  document.querySelectorAll("[data-field-form]").forEach((form) => {
    const select = form.querySelector("[data-field-select]");
    if (!select) return;
    select.dataset.previous = select.value;
    select.addEventListener("change", async () => {
      const status = form.querySelector("[data-field-status]");
      const data = await post(form.getAttribute("action"), { field: form.querySelector('[name="field"]') ? form.querySelector('[name="field"]').value : "", value: select.value });
      if (data.ok) {
        if (status) status.textContent = "Saved";
        if (window.bsToast) window.bsToast("Saved", { duration: 1600 });
      } else {
        select.value = select.dataset.previous;
        if (window.bsToast) window.bsToast(data.error || "Could not save.", { error: true });
      }
      select.dataset.previous = select.value;
    });
  });

  /* ---------------------------------------------------------------- inline drawer actions */
  document.querySelectorAll("[data-inline-form]").forEach((form) => {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const data = await post(form.getAttribute("action"), Object.fromEntries(new FormData(form).entries()));
      if (data.ok) window.location.reload();
      else if (window.bsToast) window.bsToast(data.error || "Could not save.", { error: true });
    });
  });

  /* ---------------------------------------------------------------- copy the statement */
  document.querySelectorAll("[data-copy]").forEach((button) => {
    button.addEventListener("click", async () => {
      const source = button.closest(".tx-inline").querySelector("[data-copy-value]");
      const text = source ? (source.dataset.copyValue || source.textContent || "").trim() : "";
      try {
        await navigator.clipboard.writeText(text);
        if (window.bsToast) window.bsToast("Copied the original statement", { duration: 1600 });
      } catch (error) {
        if (window.bsToast) window.bsToast("Copy is blocked in this browser", { error: true });
      }
    });
  });

  /* ---------------------------------------------------------------- confirm destructive */
  document.querySelectorAll("form[data-confirm]").forEach((form) => {
    form.addEventListener("submit", (event) => {
      if (!window.confirm(form.dataset.confirm)) event.preventDefault();
    });
  });

  /* ---------------------------------------------------------------- a row marked reviewed */
  if (drawer) {
    const reviewed = drawer.querySelector("[data-review-btn]");
    if (reviewed) reviewed.closest("form").setAttribute("data-inline-form", "");
  }

  /* ---------------------------------------------------------------- money totals stay honest */
  const panel = document.querySelector("[data-summary-panel]");
  if (panel && !panel.querySelector(".tx-panel-v")) {
    panel.hidden = true;
  }

  /* ---------------------------------------------------------------- the summary toggle */
  /* One button, two layouts. On a desktop the panel is the right-hand column and open by
     default; below 1180px it is a card at the top of the list and closed by default (the
     stylesheet owns that default, so nothing flashes). A tap therefore has to do whatever
     the *current* viewport needs, so the href is rebuilt from the panel's real visibility
     instead of the server's desktop-shaped guess — that guess is what made the button look
     dead on a phone. */
  const summaryToggle = document.querySelector("[data-summary-toggle]");
  if (panel && summaryToggle) {
    const syncSummary = () => {
      const open = !panel.hidden && window.getComputedStyle(panel).display !== "none";
      const url = new URL(window.location.href);
      url.searchParams.delete("summary");
      url.searchParams.set("summary", open ? "0" : "1");
      summaryToggle.setAttribute("href", url.pathname + "?" + url.searchParams.toString());
      summaryToggle.setAttribute("aria-pressed", open ? "true" : "false");
    };
    syncSummary();
    const narrow = window.matchMedia("(max-width: 1180px)");
    if (narrow.addEventListener) narrow.addEventListener("change", syncSummary);
    else if (narrow.addListener) narrow.addListener(syncSummary);
  }

  window.bsLedgerMoney = money;
})();
