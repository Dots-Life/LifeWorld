/* Paired application preview assets. These are product previews, not agent rollouts. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id),
    { escape: e } = window.LW,
    I = window.LW_I18N;
  if (!$("gui-image")) return;
  const frames = [
    {
      file: "mailhub.png",
      label: "MailHub · Email & threads",
      description: "Coordinate asynchronously with venues, vendors, colleagues, and advisors via GUI or CLI.",
      alt: "Application preview of MailHub inbox with multi-party threads",
      height: { en: 612, zh: 612 },
    },
    {
      file: "clearledger.png",
      label: "ClearLedger · Personal budget",
      description: "Reconcile cross-app spending, transfer fees, and monthly budget caps in real time.",
      alt: "Application preview of ClearLedger budget categories and summary view",
      height: { en: 612, zh: 612 },
    },
    {
      file: "calendar.png",
      label: "Calendar · Multi-day schedule",
      description: "Inspect conflicts, book replacement slots, and track multi-day deadlines.",
      alt: "Application preview of the monthly Calendar view with scheduled events",
      height: { en: 612, zh: 612 },
    },
    {
      file: "formcraft.png",
      label: "FormCraft · Intake & submission forms",
      description: "Prepare or withhold formal applications, tax filings, and signed intake forms under strict approval boundaries.",
      alt: "Application preview of FormCraft structured intake form",
      height: { en: 612, zh: 612 },
    },
    {
      file: "staynest.png",
      label: "StayNest · Lodging & wishlists",
      description: "Filter stays by budget, ratings, and neighborhood—shortlisting without unauthorized booking.",
      alt: "Application preview of StayNest lodging search and destinations",
      height: { en: 612, zh: 612 },
    },
    {
      file: "skypulse.png",
      label: "SkyPulse Weather · Multi-day weather",
      description: "Check hourly and multi-day weather shifts that trigger outdoor itinerary or event replanning.",
      alt: "Application preview of SkyPulse Weather live forecast for New York",
      height: { en: 612, zh: 612 },
    },
    {
      file: "pageharbor.png",
      label: "PageHarbor Books · Independent bookstore",
      description: "Browse book editions, prices, and wishlists under per-item hosting or gift budget limits.",
      alt: "Application preview of PageHarbor Books catalog and add-to-cart controls",
      height: { en: 612, zh: 612 },
    },
    {
      file: "wealthlens.png",
      label: "WealthLens · Planning & local guides",
      description: "Evaluate mortgage, tax, and retirement calculators alongside regional cost-of-living guides.",
      alt: "Application preview of WealthLens planning calculators and guides",
      height: { en: 612, zh: 612 },
    },
    {
      file: "carefinder.png",
      label: "CareFinder · Specialist directory",
      description: "Verify in-network specialists, clinic locations, and patient ratings before scheduling follow-ups.",
      alt: "Application preview of CareFinder specialist profile and booking panel",
      height: { en: 612, zh: 612 },
    },
    {
      file: "taxrefund.png",
      label: "Federal Tax Refund Tracker · Civic portal",
      description: "Cross-check official refund status guidance, filing notices, and statutory deadlines.",
      alt: "Application preview of Federal Tax Refund Tracker guidance portal",
      height: { en: 612, zh: 612 },
    },
    {
      file: "datarena.png",
      label: "DataArena · Research & competitions",
      description: "Browse datasets, research benchmarks, and public competition leaderboards.",
      alt: "Application preview of DataArena data science community and competitions",
      height: { en: 612, zh: 612 },
    },
    {
      file: "meridian-news.png",
      label: "Meridian News · News & archive",
      description: "Search dated news archives, regional updates, and verified reporting during multi-day tasks.",
      alt: "Application preview of Meridian News front page and section navigation",
      height: { en: 612, zh: 612 },
    },
  ];
  let index = 0,
    playing = false,
    elapsed = 0,
    last = 0,
    visible = false;
  const reduced = matchMedia("(prefers-reduced-motion: reduce)"),
    controls = $("gui-frames");
  const source = (f) => `assets/img/previews/v17/${f.file}`;
  controls.innerHTML = frames
    .map(
      (f, i) =>
        `<button data-gui-frame="${i}" aria-pressed="false"><img src="${source(f)}" alt="" width="1280" height="${f.height[I.language]}" loading="lazy"><span>${e(f.label)}</span></button>`,
    )
    .join("");
  const dialog = document.createElement("dialog");
  dialog.className = "gui-dialog preview-dialog";
  dialog.setAttribute("aria-label", "Full application preview");
  dialog.innerHTML =
    '<div class="gui-dialog-bar"><div><strong id="gui-dialog-title"></strong><span id="gui-resolution"></span></div><button class="button secondary" id="gui-dialog-close">Close</button></div><div class="gui-dialog-image"><img id="gui-full-image" width="1280" alt=""></div>';
  document.body.append(dialog);
  function render() {
    const f = frames[index],
      url = source(f);
    $("gui-image").src = url;
    $("gui-image").alt = f.alt;
    $("gui-image").height = f.height[I.language];
    I.set("gui-step", `Application ${index + 1} of ${frames.length}`);
    I.set("gui-title", f.label);
    I.set("gui-description", f.description);
    if ($("gui-language")) {
      $("gui-language").textContent = I.language === "zh" ? "英文应用" : "English";
    }
    controls.querySelectorAll("button").forEach((b, j) => {
      b.classList.toggle("active", j === index);
      b.setAttribute("aria-pressed", String(j === index));
      const img = b.querySelector("img");
      img.src = source(frames[j]);
      img.height = frames[j].height[I.language];
    });
    $("gui-full-image").src = url;
    $("gui-full-image").alt = f.alt;
    $("gui-full-image").height = f.height[I.language];
    I.set("gui-dialog-title", f.label);
    I.set(
      "gui-resolution",
      `Original image · 1280 × ${f.height[I.language]} pixels`,
    );
    I.translate(document.querySelector(".application-previews"));
    I.translate(dialog);
  }
  function setFrame(i) {
    index = i;
    elapsed = 0;
    render();
  }
  function playState() {
    $("gui-play").textContent = playing ? "Ⅱ" : "▷";
    $("gui-play").setAttribute("aria-pressed", String(playing));
    $("gui-play").setAttribute(
      "aria-label",
      I.t(playing ? "Pause application previews" : "Play application previews"),
    );
  }
  controls.querySelectorAll("button").forEach((b) =>
    b.addEventListener("click", () => {
      playing = false;
      playState();
      setFrame(Number(b.dataset.guiFrame));
    }),
  );
  function stepFrame(delta) {
    playing = false;
    playState();
    setFrame((index + delta + frames.length) % frames.length);
  }
  $("gui-prev")?.addEventListener("click", () => stepFrame(-1));
  $("gui-next")?.addEventListener("click", () => stepFrame(1));
  $("gui-play").addEventListener("click", () => {
    playing = !playing;
    if (playing && index === frames.length - 1) setFrame(0);
    playState();
  });
  function expand() {
    playing = false;
    playState();
    render();
    dialog.showModal();
  }
  $("gui-image")?.addEventListener("click", expand);
  $("gui-expand")?.addEventListener("click", expand);
  $("gui-open")?.addEventListener("click", expand);
  $("gui-dialog-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (ev) => {
    if (ev.target === dialog) dialog.close();
  });
  document.addEventListener("lw:languagechange", () => {
    render();
    playState();
  });
  reduced.addEventListener("change", () => {
    playing = false;
    playState();
  });
  new IntersectionObserver(
    (es) => {
      visible = es[0].isIntersecting;
      last = 0;
    },
    { threshold: 0.1 },
  ).observe(document.querySelector(".gui-viewer"));
  function tick(now) {
    const dt = last ? Math.min(now - last, 100) : 0;
    last = now;
    if (playing && visible && !document.hidden && !dialog.open) {
      elapsed += dt;
      if (elapsed >= 4000) {
        if (index === frames.length - 1) {
          playing = false;
          playState();
        } else setFrame(index + 1);
      }
    }
    requestAnimationFrame(tick);
  }
  window.LW_GUI_PREVIEW = {
    selectByFile(file) {
      const idx = frames.findIndex((f) => f.file === file);
      if (idx >= 0) {
        playing = false;
        setFrame(idx);
      }
    },
  };
  setFrame(0);
  requestAnimationFrame(tick);
})();
