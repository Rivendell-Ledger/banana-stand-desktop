/* Accounts page (P4a): card collapse, drag reorder, the sync-all button and the
   attribution bars. No inline handlers: everything is bound here, and every write goes
   to a real endpoint with the page's CSRF token. */
(() => {
  "use strict";

  const csrfField = document.getElementById("acct-csrf");
  const csrf = csrfField ? csrfField.value : "";
  const toast = window.bsToast || (() => {});

  /* ---------------------------------------------------------------- bars
     CSP forbids an inline style attribute, so a width comes from data-pct. */
  document.querySelectorAll(".attrib-fill[data-pct]").forEach((el) => {
    const pct = Number(el.dataset.pct);
    if (!Number.isFinite(pct)) return;
    el.style.width = Math.max(0, Math.min(100, pct)) + "%";
  });

  /* ---------------------------------------------------------------- collapse
     A card's open state is remembered server-side; the row survives another browser. */
  document.querySelectorAll("details[data-acct-card]").forEach((card) => {
    card.addEventListener("toggle", () => {
      const body = new FormData();
      body.append("csrf", csrf);
      body.append("group", card.dataset.acctCard || "");
      body.append("collapsed", card.open ? "0" : "1");
      fetch("/accounts/collapse", {
        method: "POST", body, credentials: "same-origin",
        headers: { "X-Requested-With": "fetch" },
      }).catch(() => { /* the next load simply opens it again */ });
    });
  });

  /* ---------------------------------------------------------------- drag reorder
     Only in edit mode. The drop writes the whole card's order to the database. */
  let dragging = null;
  const postOrder = (ids) => {
    const body = new FormData();
    body.append("csrf", csrf);
    body.append("ids", ids.join(","));
    fetch("/accounts/order", {
      method: "POST", body, credentials: "same-origin",
      headers: { "X-Requested-With": "fetch" },
    }).then((res) => {
      if (!res.ok) toast("That order was not saved", { error: true });
      else toast("Order saved");
    }).catch(() => toast("That order was not saved", { error: true }));
  };

  document.querySelectorAll("[data-acct-rows]").forEach((list) => {
    list.addEventListener("dragstart", (event) => {
      const row = event.target.closest(".acct-row2[draggable='true']");
      if (!row) return;
      dragging = row;
      row.classList.add("is-dragging");
      if (event.dataTransfer) {
        event.dataTransfer.effectAllowed = "move";
        try { event.dataTransfer.setData("text/plain", row.dataset.account || ""); } catch (e) { /* IE */ }
      }
    });
    list.addEventListener("dragend", () => {
      if (dragging) dragging.classList.remove("is-dragging");
      dragging = null;
    });
    list.addEventListener("dragover", (event) => {
      if (!dragging) return;
      // A type card owns its own order: dropping into another card would imply an order
      // between two lists that do not have one. Ignore the gesture instead.
      if (dragging.parentElement !== list) return;
      event.preventDefault();
      const over = event.target.closest(".acct-row2[draggable='true']");
      if (!over || over === dragging) return;
      const box = over.getBoundingClientRect();
      const after = event.clientY > box.top + box.height / 2;
      list.insertBefore(dragging, after ? over.nextSibling : over);
    });
    list.addEventListener("drop", (event) => {
      if (!dragging || dragging.parentElement !== list) return;
      event.preventDefault();
      const ids = Array.from(list.querySelectorAll(".acct-row2[draggable='true']"))
        .map((row) => row.dataset.account).filter(Boolean);
      postOrder(ids);
    });
  });

  /* ---------------------------------------------------------------- sync all
     Runs the existing bank sync for every connection and reports what came back. */
  const syncForm = document.querySelector("form[data-sync-all]");
  if (syncForm) {
    syncForm.addEventListener("submit", (event) => {
      event.preventDefault();
      const button = syncForm.querySelector("button[type='submit']");
      const label = button ? (button.dataset.label || button.textContent) : "";
      if (button) {
        button.disabled = true;
        button.dataset.label = label;
        button.textContent = button.dataset.busy || "Syncing…";
      }
      fetch(syncForm.action, {
        method: "POST", body: new FormData(syncForm), credentials: "same-origin",
        headers: { "X-Requested-With": "fetch" },
      })
        .then((res) => res.json())
        .then((data) => {
          toast(data.message || "Sync finished", { error: Number(data.failed) > 0 });
          if (Number(data.synced) > 0) setTimeout(() => location.reload(), 900);
        })
        .catch(() => toast("The sync could not run", { error: true }))
        .finally(() => {
          if (button) {
            button.disabled = false;
            button.textContent = label;
          }
        });
    });
  }

  /* ---------------------------------------------------------------- menus
     Only one account menu open at a time, and a click elsewhere closes it. */
  const menus = Array.from(document.querySelectorAll("details[data-acct-menu]"));
  menus.forEach((menu) => {
    menu.addEventListener("toggle", () => {
      if (!menu.open) return;
      menus.forEach((other) => { if (other !== menu) other.open = false; });
    });
  });
  document.addEventListener("click", (event) => {
    if (event.target.closest("details[data-acct-menu]")) return;
    menus.forEach((menu) => { menu.open = false; });
  });
})();
