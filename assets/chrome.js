/* Shared, dependency-free site shell and diagram icon vocabulary. */
(function () {
  "use strict";
  const paths = {
    lock: '<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3M12 14v3"/>',
    check: '<circle cx="12" cy="12" r="9"/><path d="m8 12 3 3 5-6"/>',
    clock: '<circle cx="12" cy="12" r="9"/><path d="M12 6v6l4 2"/>',
    receipt: '<path d="M6 3h12v18l-3-2-3 2-3-2-3 2ZM9 7h6M9 11h6M9 15h3"/>',
    hand: '<path d="M8 12V5a2 2 0 0 1 4 0v6-8a2 2 0 0 1 4 0v8-5a2 2 0 0 1 4 0v9c0 4-3 6-6 6h-2c-3 0-5-2-7-5l-2-3a2 2 0 0 1 3-2l2 2"/>',
    key: '<circle cx="8" cy="8" r="5"/><path d="m12 12 9 9m-5-5 3-3m-1 5 3-3M6 6h.01"/>',
    bank: '<path d="m3 8 9-5 9 5ZM3 21h18M5 10v8m5-8v8m4-8v8m5-8v8M3 18h18"/>',
    mail: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="m3 6 9 7 9-7"/>',
    file: '<path d="M14 3H5v18h14V8ZM14 3v5h5M8 12h8M8 16h6"/>',
    browser:
      '<rect x="2" y="4" width="20" height="16" rx="2"/><path d="M2 9h20M5 6.5h.01M8 6.5h.01"/>',
    meal: '<path d="M4 3v7m3-7v7M3 7h5M5.5 10v11M18 3c-4 3-4 9 0 9v9M18 3v9"/>',
    transport:
      '<rect x="4" y="4" width="16" height="14" rx="3"/><path d="M4 11h16M8 7h8M7 21l2-3m8 3-2-3"/><circle cx="8" cy="15" r="1"/><circle cx="16" cy="15" r="1"/>',
    people:
      '<circle cx="9" cy="7" r="3"/><path d="M3 20v-3a6 6 0 0 1 12 0v3M16 4a3 3 0 0 1 0 6m1 3a5 5 0 0 1 4 5v2"/>',
  };
  const icon = (name) =>
    `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths[name] || paths.file}</svg>`;
  const escape = (value) =>
    String(value ?? "").replace(
      /[&<>"']/g,
      (s) =>
        ({
          "&": "&amp;",
          "<": "&lt;",
          ">": "&gt;",
          '"': "&quot;",
          "'": "&#39;",
        })[s],
    );
  const staticMark =
    '<svg viewBox="0 0 32 32" fill="none" aria-hidden="true"><circle cx="16" cy="16" r="13" stroke="currentColor" stroke-width="1.5"/><ellipse cx="16" cy="16" rx="6" ry="13" stroke="currentColor" stroke-width="1.2" transform="rotate(30 16 16)"/><path d="M4 11c8 1 16 5 24 10" stroke="currentColor" stroke-width="1.2"/><circle cx="22" cy="8" r="3" fill="currentColor" stroke="#f6f8fb" stroke-width="2"/></svg>';
  const logoParam = new URLSearchParams(window.location.search).get("logo");
  const useAnimatedLogo = logoParam !== "static" && !!window.LW_LOGO;
  const brandMark = (haloBg) =>
    useAnimatedLogo
      ? `<canvas class="brand-mark-canvas" data-lw-logo="icon" data-halo-bg="${haloBg}" width="36" height="36" aria-hidden="true"></canvas>`
      : staticMark;
  window.LW = {
    icon,
    escape,
    STATIC_MARK: staticMark,
    LOGO_MODE: useAnimatedLogo ? "animated" : "static",
    icons: (root) =>
      (root || document).querySelectorAll("[data-icon]").forEach((el) => {
        el.innerHTML = icon(el.dataset.icon);
      }),
  };
  const nav = document.getElementById("nav-host");
  const ghIcon = `<svg width="14" height="14" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true" style="vertical-align:-2px;margin-right:5px"><path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0 0 16 8c0-4.42-3.58-8-8-8Z"/></svg>`;
  const dsIcon = `<svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="vertical-align:-2px;margin-right:5px"><ellipse cx="8" cy="3.5" rx="5.5" ry="2"/><path d="M2.5 3.5v4.5c0 1.1 2.46 2 5.5 2s5.5-.9 5.5-2V3.5"/><path d="M2.5 8v4.5c0 1.1 2.46 2 5.5 2s5.5-.9 5.5-2V8"/></svg>`;
  if (nav)
    nav.outerHTML = `<a class="skip-link" href="#main-content">Skip to content</a><nav class="site-nav" aria-label="Main navigation"><div class="wrap"><a href="index.html" class="brand" aria-label="LifeWorld overview"><span class="brand-mark">${brandMark("#f6f8fb")}</span>LifeWorld</a><div class="nav-links" id="nav-links"><!-- <a href="index.html#demo">Demo</a> --><a href="index.html#why">Why LifeWorld</a><a href="index.html#architecture">Architecture</a><a href="index.html#capabilities">Core features</a><a href="index.html#suite">App environments</a><a href="https://github.com/Dots-Life/LifeWorld" target="_blank" rel="noopener noreferrer">${ghIcon}<span>GitHub</span></a><a href="https://huggingface.co/datasets/Dots-Life/LifeWorld" target="_blank" rel="noopener noreferrer">${dsIcon}<span>Dataset</span></a></div><a class="nav-gallery" href="tasks.html" ${document.body.dataset.page === "tasks.html" || document.body.dataset.page === "task.html" ? 'aria-current="page"' : ""}>Scenarios &amp; traces</a><div class="language-switch" role="group" aria-label="Website language"><button data-i18n-skip data-language="en" lang="en" aria-pressed="true">EN</button><button data-i18n-skip data-language="zh" lang="zh-CN" aria-pressed="false">中文</button></div><button class="nav-toggle" id="nav-toggle" aria-expanded="false" aria-controls="nav-links" aria-label="Open navigation">☰</button></div></nav>`;
  const main = document.querySelector("main");
  if (main) main.id = "main-content";
  const footer = document.getElementById("footer-host");
  if (footer)
    footer.outerHTML = `<footer class="site-footer"><div class="wrap"><div class="footer-layout"><div><a href="index.html" class="brand"><span class="brand-mark">${brandMark("#ffffff")}</span>LifeWorld</a><p>An executable simulated living environment for personal agents.</p></div><div class="footer-links"><!-- <a href="index.html#demo">Demo</a> --><a href="index.html#why">Why LifeWorld</a><a href="index.html#architecture">Architecture</a><a href="index.html#capabilities">Core features</a><a href="index.html#suite">App environments</a><a href="tasks.html">Scenarios &amp; traces</a><a href="https://github.com/Dots-Life/LifeWorld" target="_blank" rel="noopener noreferrer">GitHub</a><a href="https://huggingface.co/datasets/Dots-Life/LifeWorld" target="_blank" rel="noopener noreferrer">Dataset (Hugging Face)</a></div></div><p class="footer-disclaimer">All simulated website environments included in this project are fictional examples for technical evaluation only and are not affiliated with any real company, brand, or website.</p></div></footer>`;
  if (useAnimatedLogo) {
    document.querySelectorAll(".brand-mark-canvas").forEach((cv) => {
      if (cv.dataset.lwMounted) return;
      cv.dataset.lwMounted = "1";
      window.LW_LOGO.mount(cv, {
        variant: "icon",
        width: 36,
        height: 36,
        radius: 12.2,
        haloBg: cv.dataset.haloBg || "#ffffff",
      });
    });
    if (window.LW_LOGO.mountFavicon) {
      window.LW_LOGO.mountFavicon();
    }
  }
  const toggle = document.getElementById("nav-toggle"),
    links = document.getElementById("nav-links");
  const close = () => {
    links.classList.remove("is-open");
    toggle.setAttribute("aria-expanded", "false");
    toggle.setAttribute("aria-label", window.LW_I18N.t("Open navigation"));
  };
  if (toggle) {
    toggle.addEventListener("click", () => {
      const open = toggle.getAttribute("aria-expanded") !== "true";
      links.classList.toggle("is-open", open);
      toggle.setAttribute("aria-expanded", String(open));
      toggle.setAttribute(
        "aria-label",
        window.LW_I18N.t(open ? "Close navigation" : "Open navigation"),
      );
    });
    links
      .querySelectorAll("a")
      .forEach((a) => a.addEventListener("click", close));
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && links.classList.contains("is-open")) {
        close();
        toggle.focus();
      }
    });
  }
  document.querySelectorAll("[data-language]").forEach((button) => {
    button.addEventListener("click", () =>
      window.LW_I18N.setLanguage(button.dataset.language),
    );
    button.setAttribute(
      "aria-pressed",
      String(button.dataset.language === window.LW_I18N.language),
    );
  });
  window.LW.icons();
  window.LW_I18N.translate(document.querySelector(".site-nav"));
  window.LW_I18N.translate(document.querySelector(".site-footer"));
})();
