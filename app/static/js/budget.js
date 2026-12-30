/* Budget (P3): the inline planned cells, the group collapse, the right panel's tabs.
 *
 * Everything the page needs before paint is server-rendered. This file only saves a
 * typed plan and repaints the handful of readouts the server answered with, so the
 * numbers on screen are always the ones the database holds — never a local guess. */
(() => {
  "use strict";

  const meta = document.querySelector('meta[name="csrf"]');
  const CSRF = meta ? meta.content : "";
  const money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
  const toast = (message, options) => (window.bsToast ? window.bsToast(message, options) : null);

  async function post(url, data) {
    const payload = new URLSearchParams({ csrf: CSRF, ...data });
    try {
      const res = await fetch(url, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/x-www-form-urlencoded", "X-Requested-With": "fetch" },
        body: payload,
      });
      let json = null;
      try { json = await res.json(); } catch (err) { /* a redirect, not JSON */ }
      return { ok: res.ok, json };
    } catch (err) {
      return { ok: false, json: null };
    }
  }

  function cents(text) {
    const clean = String(text || "").replace(/[^0-9.\-]/g, "");
    const value = Number.parseFloat(clean);
    return Number.isFinite(value) ? Math.round(value * 100) : null;
  }

  function write(selector, text) {
    document.querySelectorAll(selector).forEach((el) => { el.textContent = text; });
  }

  /* ---------------------------------------------------------------- inline plan */
  let saving = false;

  function closeEditor(editor, button) {
    if (editor && editor.parentElement) editor.remove();
    if (button) button.hidden = false;
  }

  function openEditor(button) {
    if (button.dataset.editing === "1") return;
    const wrap = document.createElement("span");
    wrap.className = "bud-editor";
    const input = document.createElement("input");
    input.className = "input bud-input";
    input.type = "text";
    input.inputMode = "decimal";
    input.value = button.dataset.cents && Number(button.dataset.cents)
      ? (Number(button.dataset.cents) / 100).toFixed(2) : "";
    input.placeholder = "0.00";
    input.setAttribute("aria-label", button.getAttribute("aria-label") || "Planned amount");
    const future = document.createElement("label");
    future.className = "bud-future";
    const box = document.createElement("input");
    box.type = "checkbox";
    future.append(box, document.createTextNode(" all future months"));
    wrap.append(input, future);
    button.hidden = true;
    button.dataset.editing = "1";
    button.parentElement.insertBefore(wrap, button);
    input.focus();
    input.select();

    const cancel = () => {
      button.dataset.editing = "";
      closeEditor(wrap, button);
    };

    const save = async () => {
      if (saving || button.dataset.editing !== "1") return;
      const value = input.value.trim();
      if (value === (button.dataset.cents ? (Number(button.dataset.cents) / 100).toFixed(2) : "")) {
        cancel();
        return;
      }
      saving = true;
      input.disabled = true;
      const kind = button.dataset.kind;
      const isIncome = kind === "income";
      const url = isIncome ? "/budget/save" : "/budget/set";
      const data = isIncome
        ? { month: button.dataset.month, expected_income: value }
        : { month: button.dataset.month, category_id: button.dataset.category,
            cents: value, future: box.checked ? "1" : "0" };
      const answer = await post(url, data);
      saving = false;
      input.disabled = false;
      if (!answer.ok || !answer.json || answer.json.ok === false) {
        input.disabled = false;
        toast((answer.json && answer.json.error) || "That amount was not saved.", { error: true });
        input.focus();
        return;
      }
      const json = answer.json;
      button.dataset.editing = "";
      closeEditor(wrap, button);
      const saved = isIncome ? json.expected_income_cents : cents(value);
      button.dataset.cents = String(saved);
      button.textContent = money.format(saved / 100);

      // The no-JS twin of this cell has to learn the new value too, or turning scripting
      // off later and pressing Save would write the old number back.
      const twin = isIncome
        ? document.querySelector("[data-income-hidden]")
        : document.querySelector(`[data-plan-hidden="${button.dataset.category}"]`);
      if (twin) twin.value = (saved / 100).toFixed(2);

      if (isIncome) {
        write("[data-budget-income]", money.format((json.expected_income_cents || 0) / 100));
        if (json.actual_income_cents !== undefined) {
          write("[data-budget-actual-income]", money.format((json.actual_income_cents || 0) / 100));
        }
        write("[data-panel-income-planned]",
              `${money.format((json.expected_income_cents || 0) / 100)} planned`);
        if (json.actual_income_cents !== undefined) {
          write("[data-panel-income-note]",
                `Planned ${money.format((json.expected_income_cents || 0) / 100)} · `
                + `earned ${money.format((json.actual_income_cents || 0) / 100)}`);
        }
        if (json.income_remaining_cents !== undefined && json.income_remaining_cents !== null) {
          const remaining = json.income_remaining_cents;
          const pillText = (remaining < 0 ? "\u2212" : "+")
            + money.format(Math.abs(remaining) / 100);
          write("[data-income-remaining]", pillText);
          write("[data-panel-income-remaining]", pillText);
          document.querySelectorAll("[data-income-remaining]").forEach((el) => {
            el.classList.toggle("pill-neg", remaining < 0);
            el.classList.toggle("pill-pos", remaining >= 0);
          });
        }
        if (json.actual_income_cents !== undefined && json.expected_income_cents) {
          const pct = Math.max(0, Math.min(100,
            json.actual_income_cents / json.expected_income_cents * 100));
          document.querySelectorAll("[data-panel-income-fill]").forEach((el) => {
            el.dataset.pct = pct.toFixed(1);
            el.style.width = `${pct}%`;
          });
        }
        if (json.left_to_budget_cents !== undefined && json.left_to_budget_cents !== null) {
          write("[data-budget-left]", money.format(json.left_to_budget_cents / 100));
        }
        toast("Expected income saved");
        return;
      }

      write("[data-budget-budgeted]", money.format((json.budgeted_cents || 0) / 100));
      write("[data-budget-spent]", money.format((json.spent_cents || 0) / 100));
      write("[data-budget-left]",
            json.left_to_budget_cents === null || json.left_to_budget_cents === undefined
              ? "—" : money.format(json.left_to_budget_cents / 100));

      const row = button.closest(".bud-row");
      if (row && json.row) {
        const pill = row.querySelector(".bud-remaining .pill");
        if (pill) {
          pill.textContent = (json.row.remaining_cents >= 0 ? "+" : "−")
            + money.format(Math.abs(json.row.remaining_cents) / 100);
          pill.classList.toggle("pill-neg", json.row.remaining_cents < 0);
          pill.classList.toggle("pill-pos", json.row.remaining_cents >= 0);
        }
        const fill = row.querySelector(".prog-fill");
        if (fill) fill.style.width = `${Math.max(0, Math.min(100, json.row.pct || 0))}%`;
        row.classList.toggle("is-over", json.row.remaining_cents < 0);
      }

      const name = button.dataset.name || "the plan";
      const applied = json.future ? ` for ${json.months} months` : "";
      toast(`Planned ${money.format((saved || 0) / 100)} · ${name}${applied}`, {
        action: json.apply_id ? {
          label: "Undo",
          run: async () => {
            const undone = await post(`/budget/undo/${json.apply_id}`, {});
            if (undone.ok) {
              toast("Plan restored");
              window.setTimeout(() => window.location.reload(), 400);
            } else {
              toast("Could not undo that — reload and check the plan.", { error: true });
            }
          },
        } : null,
      });
    };

    input.addEventListener("keydown", (event) => {
      // Enter belongs to this cell. The legacy whole-form save still listens for Enter
      // inside the budget form (it is the no-JS path's handler); letting the event bubble
      // would post every other cell's last known value over this one.
      if (event.key === "Enter") { event.preventDefault(); event.stopPropagation(); save(); }
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); cancel(); button.focus(); }
    });
    input.addEventListener("blur", () => window.setTimeout(save, 120));
  }

  document.querySelectorAll("[data-plan-edit]").forEach((button) => {
    button.addEventListener("click", () => openEditor(button));
    button.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); openEditor(button); }
    });
  });

  /* ---------------------------------------------------------------- group collapse
     The state lives in the database (`ui_state`), keyed by user, so a collapsed group
     stays collapsed on the phone and after a reload. Nothing is kept in the browser. */
  document.querySelectorAll("[data-group-toggle]").forEach((button) => {
    button.addEventListener("click", async () => {
      const group = button.closest(".bud-group");
      if (!group) return;
      const collapsed = !group.classList.contains("is-collapsed");
      group.classList.toggle("is-collapsed", collapsed);
      button.setAttribute("aria-expanded", collapsed ? "false" : "true");
      const answer = await post("/budget/collapse", {
        group: button.dataset.groupName,
        collapsed: collapsed ? "1" : "0",
        month: button.dataset.month || "",
      });
      if (!answer.ok) toast("That collapse was not saved.", { error: true });
    });
  });

  /* ---------------------------------------------------------------- panel tabs */
  const tabs = Array.from(document.querySelectorAll("[data-panel-tab]"));
  const panes = Array.from(document.querySelectorAll("[data-panel-pane]"));
  tabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      const key = tab.dataset.panelTab;
      tabs.forEach((other) => {
        const active = other === tab;
        other.classList.toggle("is-active", active);
        other.setAttribute("aria-selected", active ? "true" : "false");
      });
      panes.forEach((pane) => { pane.hidden = pane.dataset.panelPane !== key; });
    });
  });
})();
