/* Settings · Merchants, Rules and Tags: the small amount of behaviour those pages need.
 * Everything is an outcome in the database — the preview is the only read-only call. */
(function () {
  "use strict";
  const CSRF = (document.querySelector('meta[name="csrf"]') || {}).content || "";

  /* ---------------------------------------------------------------- rule action value */
  document.querySelectorAll("form[data-rule-form]").forEach((form) => {
    const sync = () => {
      form.querySelectorAll("[data-act-type]").forEach((select) => {
        const index = select.dataset.actType;
        const kind = select.value;
        const cat = form.querySelector(`[data-act-cat="${index}"]`);
        const text = form.querySelector(`[data-act-text="${index}"]`);
        const person = form.querySelector(`[data-act-person="${index}"]`);
        if (cat) { cat.hidden = kind !== "category"; cat.disabled = kind !== "category"; }
        if (text) { text.hidden = !["tag", "merchant"].includes(kind); text.disabled = !["tag", "merchant"].includes(kind); }
        if (person) { person.hidden = kind !== "owner"; person.disabled = kind !== "owner"; }
      });
    };
    form.addEventListener("change", (event) => {
      if (event.target.matches("[data-act-type]")) sync();
    });
    sync();
  });

  /* ---------------------------------------------------------------- preview count */
  document.querySelectorAll("[data-rule-preview]").forEach((button) => {
    button.addEventListener("click", async () => {
      const form = button.closest("form");
      const out = form.querySelector("[data-preview-count]");
      const body = new FormData(form);
      const csrf = body.get("csrf") || CSRF;
      body.set("csrf", csrf);
      // A preview only needs the conditions.
      ["name", "act_type", "act_value", "act_text", "act_person"].forEach((key) => body.delete(key));
      if (out) out.textContent = "Checking…";
      try {
        const response = await fetch("/settings/rules/preview", {
          method: "POST", body, headers: { "X-Requested-With": "fetch" }, credentials: "same-origin",
        });
        const data = await response.json();
        if (!out) return;
        if (!data.ok) { out.textContent = data.error || "Could not preview."; return; }
        out.textContent = data.count
          ? `Would change ${data.count} existing transaction${data.count === 1 ? "" : "s"}`
          : "No existing transactions match yet";
      } catch (error) {
        if (out) out.textContent = "Could not preview.";
      }
    });
  });

  /* ---------------------------------------------------------------- drag to reorder */
  const list = document.querySelector("[data-rule-list]");
  if (list) {
    let dragging = null;
    list.querySelectorAll("[data-rule-id]").forEach((row) => {
      row.addEventListener("dragstart", () => { dragging = row; row.classList.add("is-dragging"); });
      row.addEventListener("dragend", async () => {
        row.classList.remove("is-dragging");
        dragging = null;
        const order = Array.from(list.querySelectorAll("[data-rule-id]"))
          .map((node) => node.dataset.ruleId).join(",");
        const body = new FormData();
        body.append("csrf", CSRF);
        body.append("order", order);
        await fetch("/settings/rules/reorder", {
          method: "POST", body, headers: { "X-Requested-With": "fetch" }, credentials: "same-origin",
        });
      });
      row.addEventListener("dragover", (event) => {
        event.preventDefault();
        if (!dragging || dragging === row) return;
        const box = row.getBoundingClientRect();
        const after = event.clientY > box.top + box.height / 2;
        row.parentNode.insertBefore(dragging, after ? row.nextSibling : row);
      });
    });
  }

  /* ---------------------------------------------------------------- confirmations */
  document.querySelectorAll("form[data-confirm]").forEach((form) => {
    form.addEventListener("submit", (event) => {
      if (!window.confirm(form.dataset.confirm)) event.preventDefault();
    });
  });
})();
