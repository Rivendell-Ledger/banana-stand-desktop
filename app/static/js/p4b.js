/* P4b: the forecasting timeline and the goal pace ticks.
   No inline styles are written from a template (CSP forbids it); positions and bar widths
   are set here with CSSOM, exactly like shell.js paints progress bars. */
(function () {
  "use strict";

  var doc = document;
  var money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 0 });

  function fmt(cents) {
    if (cents === null || cents === undefined) return "—";
    return money.format(Math.round(cents) / 100);
  }

  function place(el, pct) {
    el.style.left = Math.max(0, Math.min(100, Number(pct) || 0)) + "%";
  }

  /* ---------------------------------------------------------------- markers */
  var box = doc.querySelector("[data-fc-box]");
  if (box) {
    var start = Number(box.dataset.fcStart) || 0;
    var end = Number(box.dataset.fcEnd) || start + 1;
    var span = Math.max(1, end - start);

    doc.querySelectorAll("[data-fc-pct]").forEach(function (el) {
      place(el, el.dataset.fcPct);
    });

    /* Drag a marker: the year is the only thing it changes. */
    var drag = null;
    doc.querySelectorAll("[data-fc-drag]").forEach(function (marker) {
      marker.addEventListener("pointerdown", function (ev) {
        if (ev.button !== 0 && ev.pointerType === "mouse") return;
        var rect = box.getBoundingClientRect();
        drag = { el: marker, rect: rect, id: marker.dataset.fcDrag, moved: false };
        marker.setPointerCapture && marker.setPointerCapture(ev.pointerId);
        ev.preventDefault();
      });
    });
    doc.addEventListener("pointermove", function (ev) {
      if (!drag) return;
      var pct = ((ev.clientX - drag.rect.left) / drag.rect.width) * 100;
      pct = Math.max(0, Math.min(100, pct));
      place(drag.el, pct);
      drag.pct = pct;
      drag.moved = true;
    });
    doc.addEventListener("pointerup", function () {
      if (!drag || !drag.moved) { drag = null; return; }
      var current = drag;
      drag = null;
      var year = start + Math.round((current.pct / 100) * span);
      var form = doc.querySelector("[data-fc-move-form]");
      if (form) {
        form.action = "/forecasting/events/" + current.id + "/move";
        var field = form.querySelector("[data-fc-move-year]");
        if (field) field.value = String(year);
        form.submit();
        return;
      }
      current.el.dataset.year = String(year);
      refresh();
    });

    /* ------------------------------------------------------------ the slider */
    var slider = doc.querySelector("[data-fc-retire-slider]");
    var endInput = doc.querySelector("[data-fc-end]");
    var out = doc.querySelector("[data-fc-retire-out]");
    var timer = null;

    function refresh() {
      if (!slider) return;
      var params = new URLSearchParams();
      params.set("retire_age", slider.value);
      if (endInput) params.set("end_age", endInput.value);
      fetch("/api/forecasting/projection?" + params.toString(), { credentials: "same-origin" })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (!data.ok || !data.ready) return;
          var base = doc.querySelector("[data-fc-baseline]");
          var events = doc.querySelector("[data-fc-events]");
          if (base) base.setAttribute("points", data.baseline_points);
          if (events && data.events_points) events.setAttribute("points", data.events_points);
          var retire = doc.querySelector("[data-fc-retire]");
          if (retire) place(retire, data.retire_pct);
          var read = function (key) { return doc.querySelector('[data-fc-readout="' + key + '"]'); };
          if (read("retire")) read("retire").textContent = fmt(data.baseline_at_retirement_cents);
          if (read("retire-events")) read("retire-events").textContent = fmt(data.with_events_at_retirement_cents);
          if (read("final-events")) read("final-events").textContent = fmt(data.with_events_final_cents);
          var years = doc.querySelector(".fc-years");
          if (years && data.labels.length) {
            years.textContent = "";
            data.labels.forEach(function (label, index) {
              if (index % 5) return;
              var cell = doc.createElement("span");
              cell.setAttribute("data-fc-year", "");
              cell.textContent = label;
              years.appendChild(cell);
            });
          }
          doc.querySelectorAll("[data-fc-marker]").forEach(function (m) { place(m, m.dataset.fcPct); });
        })
        .catch(function () { /* a failed what-if leaves the drawn chart alone */ });
    }

    function queue() {
      if (out && slider) out.textContent = slider.value;
      window.clearTimeout(timer);
      timer = window.setTimeout(refresh, 250);
    }
    if (slider) slider.addEventListener("input", queue);
    if (endInput) endInput.addEventListener("change", queue);
  }

  /* ---------------------------------------------------------------- event form */
  var kind = doc.querySelector("[data-fc-kind]");
  if (kind) {
    var form = kind.closest("form");
    var hint = doc.querySelector("[data-fc-kind-hint]");
    function sync() {
      var value = kind.value;
      if (hint && kind.selectedOptions.length) hint.textContent = kind.selectedOptions[0].dataset.desc || "";
      form.querySelectorAll("[data-fc-for]").forEach(function (field) {
        var keep = field.dataset.fcFor.split(" ").indexOf(value) >= 0;
        field.hidden = !keep;
      });
    }
    kind.addEventListener("change", sync);
    sync();
  }
})();
