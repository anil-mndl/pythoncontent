(() => {
  "use strict";

  function showPlaceholder(image) {
    if (!(image instanceof HTMLImageElement) || !image.isConnected) return;

    const label = image.alt.trim();
    const initials = label.split(/\s+/).filter(Boolean).slice(0, 2)
      .map(word => Array.from(word)[0]).join("").toLocaleUpperCase() || "?";
    const layout = getComputedStyle(image);
    const placeholder = document.createElement("div");
    placeholder.className = image.className;
    placeholder.style.cssText = image.style.cssText;
    placeholder.classList.add("artwork", "artwork-sage", "flex", "items-center",
      "justify-center", "overflow-hidden");
    if (image.id) placeholder.id = image.id;
    if (layout.position === "static") placeholder.style.position = "relative";
    placeholder.style.maxWidth = "100%";

    // Galleries may use intrinsic dimensions instead of an aspect-ratio class.
    if (layout.aspectRatio.startsWith("auto")) {
      const width = Number(image.getAttribute("width"));
      const height = Number(image.getAttribute("height"));
      placeholder.style.aspectRatio = width > 0 && height > 0
        ? `${width} / ${height}` : "4 / 3";
    }

    placeholder.setAttribute("role", "img");
    placeholder.setAttribute("aria-label", label || "Image unavailable");
    if (image.getAttribute("aria-hidden") === "true" || image.alt === "") {
      placeholder.setAttribute("aria-hidden", "true");
    }
    placeholder.title = "Image unavailable";
    const monogram = document.createElement("span");
    monogram.className = "font-editorial text-3xl italic";
    monogram.setAttribute("aria-hidden", "true");
    monogram.textContent = initials;
    placeholder.append(monogram);
    image.replaceWith(placeholder);
  }

  // Image errors do not bubble; capture also covers lazy-loaded images.
  window.addEventListener("error", event => showPlaceholder(event.target), true);

  function replaceAlreadyFailedImages() {
    document.querySelectorAll("img").forEach(image => {
      if (image.complete && image.naturalWidth === 0) showPlaceholder(image);
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", replaceAlreadyFailedImages, {once: true});
  } else {
    replaceAlreadyFailedImages();
  }
})();
