/* Dashboard: the card grid's customize mode, the needs-attention tray and the recap's
   live bits. The layout is server-backed (POST /dashboard/layout); nothing here ever
   writes browser storage. CSP-safe: no inline handlers, no style attributes. */
(() => {
  const grid = document.querySelector("[data-dash-grid]");
  if (!grid) return;

  const csrf = grid.dataset.csrf || "";
  const endpoint = grid.dataset.endpoint || "/dashboard/layout";
  const editbar = document.querySelector("[data-editbar]");
  const gallery = document.querySelector("[data-gallery]");
  const skeleton = document.querySelector("[data-dash-skeleton]");
  const cards = () => Array.from(grid.querySelectorAll("[data-card]"));
  let editing = false;

  function state() {
    return cards().map((card) => ({
      key: card.dataset.card,
      size: card.dataset.size || "m",
      hidden: card.hasAttribute("hidden") ? 1 : 0,
    }));
  }

  async function save() {
    const body = new FormData();
    body.append("csrf", csrf);
    body.append("layout", JSON.stringify(state()));
    try {
      const res = await fetch(endpoint, {
        method: "POST", body, headers: { "X-Requested-With": "fetch" },
        credentials: "same-origin",
      });
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || "Could not save the layout.");
      return true;
    } catch (err) {
      // The arrangement stays on screen; the next reload is the authority.
      window.alert(err.message || "Could not save the layout.");
      return false;
    }
  }

  function paintSize(card, size) {
    card.classList.remove("span-s", "span-m", "span-l");
    card.classList.add(`span-${size}`);
    card.dataset.size = size;
    card.querySelectorAll("[data-size-set]").forEach((btn) => {
      const on = btn.dataset.sizeSet === size;
      btn.classList.toggle("is-on", on);
      btn.setAttribute("aria-pressed", on ? "true" : "false");
    });
  }

  function setEditing(on) {
    editing = on;
    grid.classList.toggle("is-editing", on);
    if (editbar) editbar.hidden = !on;
    document.querySelectorAll("[data-customize]").forEach((btn) => {
      btn.setAttribute("aria-pressed", on ? "true" : "false");
      btn.classList.toggle("btn-yellow", on);
      btn.classList.toggle("btn-ghost", !on);
    });
    if (!on) {
      if (gallery) gallery.hidden = true;
      const toggle = document.querySelector("[data-gallery-toggle]");
      if (toggle) toggle.setAttribute("aria-expanded", "false");
    }
    // Edit mode is the only time a card is draggable, so a normal page never
    // swallows a text selection or a scroll gesture.
    cards().forEach((card) => {
      const handle = card.querySelector("[data-drag-handle]");
      if (handle) handle.setAttribute("draggable", on ? "true" : "false");
    });
  }

  document.querySelectorAll("[data-customize]").forEach((btn) =>
    btn.addEventListener("click", () => setEditing(!editing)));
  // Settings › Dashboard links here with ?customize=1: the grid opens in edit mode so the
  // control lives in Settings, not in the dashboard's own header.
  if (new URLSearchParams(location.search).get("customize") === "1") setEditing(true);
  const done = document.querySelector("[data-customize-done]");
  if (done) done.addEventListener("click", () => {
    setEditing(false);
    save();
    if (new URLSearchParams(location.search).get("customize") === "1") {
      history.replaceState({}, "", location.pathname + location.hash);
    }
  });

  document.querySelectorAll("[data-size-set]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const card = btn.closest("[data-card]");
      if (!card || !editing) return;
      paintSize(card, btn.dataset.sizeSet);
      save();
    });
  });

  grid.addEventListener("click", (event) => {
    const hide = event.target.closest("[data-card-hide]");
    if (!hide || !editing) return;
    const card = hide.closest("[data-card]");
    if (!card) return;
    card.hidden = true;
    const box = document.querySelector(`[data-gallery-card="${card.dataset.card}"]`);
    if (box) box.checked = false;
    save();
  });

  const galleryToggle = document.querySelector("[data-gallery-toggle]");
  if (galleryToggle && gallery) {
    galleryToggle.addEventListener("click", () => {
      const open = gallery.hidden;
      gallery.hidden = !open;
      galleryToggle.setAttribute("aria-expanded", open ? "true" : "false");
    });
  }
  document.querySelectorAll("[data-gallery-card]").forEach((box) => {
    box.addEventListener("change", () => {
      const card = grid.querySelector(`[data-card="${box.dataset.galleryCard}"]`);
      if (!card) return;
      card.hidden = !box.checked;
      save();
    });
  });

  const reset = document.querySelector("[data-reset-layout]");
  if (reset) {
    reset.closest("form").addEventListener("submit", () => {
      if (skeleton) skeleton.hidden = false;
    });
  }

  /* ---------------------------------------------------------------- drag to reorder
     Pointer events, not the HTML5 drag API: it works on touch, it needs no dataTransfer
     and a test can drive it with real mouse movement. The card follows its own slot
     (outline), not a floating ghost — the grid never jumps while dragging. */
  let dragging = null;
  let dragStart = null;

  grid.addEventListener("pointerdown", (event) => {
    if (!editing) return;
    const handle = event.target.closest("[data-drag-handle]");
    if (!handle) return;
    const card = handle.closest("[data-card]");
    if (!card) return;
    event.preventDefault();
    dragging = card;
    dragStart = { x: event.clientX, y: event.clientY };
    card.classList.add("is-dragging");
    handle.setPointerCapture(event.pointerId);
  });

  grid.addEventListener("pointermove", (event) => {
    if (!dragging) return;
    const target = document.elementFromPoint(event.clientX, event.clientY);
    const over = target && target.closest("[data-card]");
    if (!over || over === dragging || over.hasAttribute("hidden")) return;
    const box = over.getBoundingClientRect();
    const before = event.clientY < box.top + box.height / 2;
    grid.insertBefore(dragging, before ? over : over.nextSibling);
  });

  const finishDrag = () => {
    if (!dragging) return;
    dragging.classList.remove("is-dragging");
    dragging = null;
    dragStart = null;
    save();
  };
  grid.addEventListener("pointerup", finishDrag);
  grid.addEventListener("pointercancel", finishDrag);

  /* The tray's collapse state is a view preference, not data. */
  const trayToggle = document.querySelector("[data-tray-toggle]");
  const trayBody = document.querySelector("[data-tray-body]");
  if (trayToggle && trayBody) {
    trayToggle.addEventListener("click", () => {
      const open = trayBody.hidden;
      trayBody.hidden = !open;
      trayToggle.setAttribute("aria-expanded", open ? "true" : "false");
      trayToggle.title = open ? "Collapse" : "Expand";
    });
  }

  /* The reset link in the URL is a one-shot note, not state. */
  const params = new URLSearchParams(window.location.search);
  if (params.get("reset")) {
    const note = document.createElement("p");
    note.className = "dash-note";
    note.setAttribute("role", "status");
    note.textContent = "The dashboard is back to its default arrangement.";
    grid.parentElement.insertBefore(note, grid);
  }
})();
