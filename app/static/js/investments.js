/* Investments (P4a): tab switching without a reload, and the holding drawer's close.
   Every panel is server-rendered; this only decides which one is on screen and keeps
   `?tab=` in the URL so a refresh or a shared link opens the same tab. */
(() => {
  "use strict";

  const tabs = Array.from(document.querySelectorAll("[data-inv-tab]"));
  const panels = Array.from(document.querySelectorAll("[data-panel]"));

  const show = (name) => {
    tabs.forEach((tab) => {
      const on = tab.dataset.invTab === name;
      tab.classList.toggle("is-active", on);
      tab.setAttribute("aria-selected", on ? "true" : "false");
    });
    panels.forEach((panel) => { panel.hidden = panel.dataset.panel !== name; });
  };

  if (tabs.length) {
    tabs.forEach((tab) => {
      tab.addEventListener("click", (event) => {
        // Middle-click / cmd-click still opens a real URL in a new tab.
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.button !== 0) return;
        const name = tab.dataset.invTab;
        if (!name) return;
        event.preventDefault();
        show(name);
        const url = new URL(location.href);
        url.searchParams.set("tab", name);
        url.searchParams.delete("holding");
        history.replaceState(null, "", url.toString());
        window.scrollTo({ top: 0, behavior: "instant" in document.documentElement.style ? "instant" : "auto" });
      });
    });
    // Back/forward between tabs.
    window.addEventListener("popstate", () => {
      const name = new URL(location.href).searchParams.get("tab") || "holdings";
      if (panels.some((p) => p.dataset.panel === name)) show(name);
    });
  }

  /* The drawer closes back to the table it came from. */
  document.querySelectorAll("[data-holding-close]").forEach((el) => {
    el.addEventListener("click", (event) => {
      event.preventDefault();
      const url = new URL(location.href);
      url.searchParams.delete("holding");
      location.href = url.toString();
    });
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (!document.querySelector("[data-holding-drawer]")) return;
    const url = new URL(location.href);
    url.searchParams.delete("holding");
    location.href = url.toString();
  });
})();
