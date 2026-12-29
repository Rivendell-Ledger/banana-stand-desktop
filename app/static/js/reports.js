/* Reports (P3): the controls that change the view, the Sankey's click-through and the
 * PNG download. No money is computed here — the server answers with the numbers and the
 * page is re-rendered from its own URL, so a reload shows exactly the same report. */
(() => {
  "use strict";

  /* A select or the compare switch submits its form: the URL is the report's state, so
     there is no client-side copy to fall out of step with it. */
  document.querySelectorAll("[data-rpt-select], [data-rpt-compare]").forEach((control) => {
    control.addEventListener("change", () => {
      const form = control.closest("form");
      if (form) form.requestSubmit();
    });
  });

  /* Sankey click-through: a ribbon or a block opens the transactions behind it. */
  document.querySelectorAll(".rpt-sankey [data-href]").forEach((node) => {
    const href = node.dataset.href;
    node.style.cursor = "pointer";
    node.addEventListener("click", () => window.location.assign(href));
    node.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        window.location.assign(href);
      }
    });
  });

  /* PNG of the Sankey, drawn in the browser: the SVG is serialised, painted onto a
     canvas at 2x and downloaded as a blob. No external library, no inline script. */
  const pngButton = document.querySelector("[data-png-download]");
  const pngTarget = document.querySelector("[data-png-target] svg");
  if (pngButton && pngTarget) {
    pngButton.addEventListener("click", () => {
      const clone = pngTarget.cloneNode(true);
      clone.setAttribute("xmlns", "http://www.w3.org/2000/svg");
      const width = Number(pngTarget.viewBox.baseVal.width) || 880;
      const height = Number(pngTarget.viewBox.baseVal.height) || 420;
      clone.setAttribute("width", String(width));
      clone.setAttribute("height", String(height));
      // A flat background: a transparent PNG of pale ribbons is unreadable on a dark slide.
      const background = document.createElementNS("http://www.w3.org/2000/svg", "rect");
      background.setAttribute("x", "0");
      background.setAttribute("y", "0");
      background.setAttribute("width", String(width));
      background.setAttribute("height", String(height));
      background.setAttribute("fill", "#ffffff");
      clone.insertBefore(background, clone.firstChild);

      const source = new XMLSerializer().serializeToString(clone);
      const url = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(source);
      const image = new Image();
      image.onload = () => {
        const canvas = document.createElement("canvas");
        canvas.width = Math.round(width * 2);
        canvas.height = Math.round(height * 2);
        const ctx = canvas.getContext("2d");
        ctx.fillStyle = "#ffffff";
        ctx.fillRect(0, 0, canvas.width, canvas.height);
        ctx.drawImage(image, 0, 0, canvas.width, canvas.height);
        canvas.toBlob((blob) => {
          if (!blob) return;
          const link = document.createElement("a");
          link.href = URL.createObjectURL(blob);
          link.download = "banana-stand-cash-flow.png";
          document.body.appendChild(link);
          link.click();
          URL.revokeObjectURL(link.href);
          link.remove();
        }, "image/png");
      };
      image.onerror = () => {
        if (window.bsToast) window.bsToast("The PNG could not be drawn — the SVG download is there.", { error: true });
      };
      image.src = url;
    });
  }
})();
