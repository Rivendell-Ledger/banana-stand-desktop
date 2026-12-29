/* Cash Flow (P3): the bars are links, and the chart has a data-table fallback.
 *
 * The bars are drawn server-side (geometry in app/cashflow.py) so nothing here computes
 * money. A bar is a focusable `role="link"` group: Enter or Space follows it, exactly
 * like the anchor it stands for. */
(() => {
  "use strict";

  function go(href) {
    if (!href) return;
    window.location.assign(href);
  }

  document.querySelectorAll("[data-cf-bar]").forEach((group) => {
    const href = group.dataset.href;
    group.addEventListener("click", () => go(href));
    group.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        go(href);
      }
    });
  });

  const toggle = document.querySelector("[data-cf-table-toggle]");
  const table = document.getElementById("cf-data-table");
  if (toggle && table) {
    toggle.addEventListener("click", () => {
      const open = table.hidden;
      table.hidden = !open;
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
      toggle.textContent = open ? "Hide data table" : "Data table";
    });
  }
})();
