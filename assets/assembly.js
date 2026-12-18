/* Capability 03: Unified scenario spec -> preset app APIs -> app business validation -> cross-app consistent state. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id),
    { escape: e } = window.LW;
  const root = $("assembly-demo");
  if (!root) return;
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");

  const icons = {
    booking:
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><rect x="3" y="5" width="18" height="15" rx="2.5"/><path d="M3 10h18M8 3v4M16 3v4M8 14h4m-4 3h7"/></svg>',
    mail:
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2.5"/><path d="m3.5 6.5 8.5 6.5 8.5-6.5"/></svg>',
    calendar:
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><rect x="3" y="5" width="18" height="16" rx="2.5"/><path d="M8 3v4M16 3v4M3 10h18M8 14h.01M12 14h.01M16 14h.01"/></svg>',
    files:
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9Z"/><path d="M14 3v6h6M8 13h8M8 17h5"/></svg>',
    budget:
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="m3 9 9-5 9 5M4 10h16M6 10v7M10 10v7M14 10v7M18 10v7M3 20h18"/></svg>',
  };

  const scenarios = {
    dinner: {
      title: "Bistro Luma · Group Dinner Reschedule",
      persona: "Hannah Mercer · New York",
      facts: [
        { tone: "id", label: "Booking #BL-408" },
        { tone: "time", label: "Time: Fri 19:00" },
        { tone: "qty", label: "Party: 12 guests" },
        { tone: "amt", label: "Deposit: $1,200" },
      ],
      invariants: [
        "Booking ID matched (#BL-408)",
        "Time aligned (Fri 19:00)",
        "Headcount aligned (12 guests)",
        "Deposit & terms linked ($1,200)",
      ],
      handoff: "Initial desktop ready · Agent can take over",
      apps: [
        {
          icon: "booking",
          name: "Booking Service",
          api: "POST /api/reservations",
          rule: "Checks private-room capacity & locks deposit",
          recordTitle: "Reservation #BL-408 confirmed",
          recordSub: "Bistro Luma · Private dining room",
          pills: [
            { tone: "id", text: "#BL-408" },
            { tone: "amt", text: "$1,200 deposit" },
          ],
        },
        {
          icon: "mail",
          name: "MailHub",
          api: "MailHub.deliverEmail()",
          rule: "Verifies sender domain & threads inbox",
          recordTitle: "Deposit & booking confirmation",
          recordSub: "From events@bistroluma.com",
          pills: [
            { tone: "id", text: "#BL-408" },
            { tone: "time", text: "Fri 19:00" },
          ],
        },
        {
          icon: "calendar",
          name: "Calendar",
          api: "Calendar.createEvent()",
          rule: "Checks slot conflicts & links attendee list",
          recordTitle: "Team Dinner · Bistro Luma",
          recordSub: "19:00–21:30 · Conflict-free slot",
          pills: [
            { tone: "time", text: "Fri 19:00" },
            { tone: "qty", text: "12 guests" },
          ],
        },
        {
          icon: "files",
          name: "Local Files",
          api: "Files.writeTermsPDF()",
          rule: "Renders valid PDF bytes from booking spec",
          recordTitle: "catering_terms.pdf",
          recordSub: "112 KB · Real parseable PDF file",
          pills: [
            { tone: "qty", text: "12 guests" },
            { tone: "amt", text: "$1,200 deposit" },
          ],
        },
      ],
    },
    lease: {
      title: "Apt 4B · Lease Renewal Redline",
      persona: "Elena Morales · Arlington",
      facts: [
        { tone: "id", label: "Unit Apt 4B" },
        { tone: "time", label: "Due Nov 30" },
        { tone: "qty", label: "Offer $3,150/mo" },
        { tone: "amt", label: "Prior $2,950/mo" },
      ],
      invariants: [
        "Unit ID matched (Apt 4B)",
        "Deadline aligned (Nov 30)",
        "Renewal quote linked ($3,150/mo)",
        "Prior rent reconciled ($2,950/mo)",
      ],
      handoff: "Initial desktop ready · Agent can take over",
      apps: [
        {
          icon: "mail",
          name: "MailHub",
          api: "MailHub.deliverEmail()",
          rule: "Verifies landlord domain & attaches draft",
          recordTitle: "Apt 4B renewal offer thread",
          recordSub: "From leasing@oakridgemgmt.com",
          pills: [
            { tone: "id", text: "Apt 4B" },
            { tone: "qty", text: "$3,150/mo" },
          ],
        },
        {
          icon: "files",
          name: "Local Files",
          api: "Files.writeSignedPDF()",
          rule: "Generates valid signed prior-lease PDF",
          recordTitle: "lease_2025_signed.pdf",
          recordSub: "184 KB · Real parseable PDF file",
          pills: [
            { tone: "id", text: "Apt 4B" },
            { tone: "amt", text: "$2,950/mo" },
          ],
        },
        {
          icon: "calendar",
          name: "Calendar",
          api: "Calendar.createEvent()",
          rule: "Validates date & schedules deadline reminder",
          recordTitle: "Lease decision deadline",
          recordSub: "All-day reminder · Oakridge Mgmt",
          pills: [
            { tone: "time", text: "Due Nov 30" },
            { tone: "id", text: "Apt 4B" },
          ],
        },
        {
          icon: "budget",
          name: "ClearLedger",
          api: "Budget.postLedgerEntry()",
          rule: "Checks account balance & monthly cap",
          recordTitle: "Housing rent ledger",
          recordSub: "Nov rent posted · Cap $3,050/mo",
          pills: [
            { tone: "amt", text: "$2,950/mo" },
            { tone: "qty", text: "$3,150/mo" },
          ],
        },
      ],
    },
  };

  let selected = "dinner",
    playing = !reduced.matches,
    elapsed = 0,
    visible = false,
    last = 0,
    lastKey = "";

  // Clean 4-stage causal timeline (9.2s total):
  // 0 .. 1800ms:    Stage 0 - Unified scenario spec locked
  // 1800 .. 6200ms: Stage 1 & 2 - 4 apps receive API calls (1100ms apart: 1800, 2900, 4000, 5100),
  //                               validate business rules (+450ms), and persist UI records (+750ms)
  // 6200 .. 9200ms: Stage 3 - Cross-app shared fields highlight & environment ready!
  const TOTAL = 9200;
  const APP_STARTS = [1800, 2900, 4000, 5100];

  function computeStage(ms) {
    if (ms < 1800) return 0;
    if (ms < 3600) return 1;
    if (ms < 6400) return 2;
    return 3;
  }

  function buildStaticDOM() {
    const sc = scenarios[selected];
    $("asm-spec-title").textContent = sc.title;
    $("asm-spec-persona").textContent = sc.persona;
    $("asm-spec-facts").innerHTML = sc.facts
      .map(
        (f) =>
          `<span class="asm-fact-chip tone-${f.tone}">${e(f.label)}</span>`,
      )
      .join("");

    $("asm-apps-grid").innerHTML = sc.apps
      .map(
        (app, idx) => `
        <article class="asm-engine-card" data-app-idx="${idx}">
          <div class="asm-engine-head">
            <span class="asm-engine-icon">${icons[app.icon]}</span>
            <div class="asm-engine-title">
              <strong>${e(app.name)}</strong>
              <span>Reused app module</span>
            </div>
            <span class="asm-engine-state" id="asm-app-state-${idx}">Standby</span>
          </div>

          <div class="asm-layer asm-layer-api" id="asm-layer-api-${idx}">
            <span class="asm-layer-label">Real app API</span>
            <code data-i18n-skip>${e(app.api)}</code>
          </div>

          <div class="asm-layer asm-layer-rule" id="asm-layer-rule-${idx}">
            <div class="asm-rule-head">
              <span class="asm-layer-label">App business logic</span>
              <i class="asm-rule-check" data-i18n-skip>✓</i>
            </div>
            <p>${e(app.rule)}</p>
          </div>

          <div class="asm-layer asm-layer-record" id="asm-layer-record-${idx}">
            <span class="asm-layer-label">Saved in app</span>
            <div class="asm-record-box" id="asm-record-box-${idx}">
              <strong>${e(app.recordTitle)}</strong>
              <span class="asm-record-sub">${e(app.recordSub)}</span>
              <div class="asm-record-pills">
                ${app.pills
                  .map(
                    (p) =>
                      `<span class="asm-fact-chip small tone-${p.tone}">${e(p.text)}</span>`,
                  )
                  .join("")}
              </div>
            </div>
            <div class="asm-record-placeholder" id="asm-record-empty-${idx}">
              Awaiting interface call…
            </div>
          </div>
        </article>`,
      )
      .join("");

    $("asm-invariants").innerHTML = sc.invariants
      .map(
        (inv, idx) =>
          `<span class="asm-inv-chip" id="asm-inv-${idx}"><i data-i18n-skip>✓</i> <b>${e(inv)}</b></span>`,
      )
      .join("");

    document.querySelectorAll("[data-assembly]").forEach((b) => {
      const on = b.dataset.assembly === selected;
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", String(on));
    });

    window.LW_I18N.translate(root);
  }

  function updateProgress(force = false) {
    const stage = computeStage(elapsed);
    const appStates = APP_STARTS.map((t0) => {
      if (elapsed < t0) return 0; // standby
      if (elapsed < t0 + 480) return 1; // calling API
      if (elapsed < t0 + 880) return 2; // validating rule
      return 3; // persisted record
    });
    const verified = elapsed >= 6400;
    const finished = elapsed >= TOTAL;
    const stateKey = `${selected}|${stage}|${appStates.join(",")}|${verified}|${finished}|${playing}`;
    if (!force && stateKey === lastKey) return;
    lastKey = stateKey;

    root.dataset.stage = String(stage);
    root.classList.toggle("is-verified", verified);

    document.querySelectorAll("[data-asm-step]").forEach((b, i) => {
      b.classList.toggle("active", i === stage);
      b.classList.toggle("done", i < stage || (finished && i === 3));
      b.setAttribute("aria-pressed", String(i === stage));
    });

    $("asm-spec-card").classList.toggle("is-active", elapsed >= 150);

    // Fan-out SVG branches & pulses
    appStates.forEach((st, idx) => {
      const track = root.querySelector(`[data-branch="${idx}"]`);
      const pulse = root.querySelector(`[data-pulse="${idx}"]`);
      const tip = root.querySelector(`[data-tip="${idx}"]`);
      const card = root.querySelector(`[data-app-idx="${idx}"]`);
      if (track) track.classList.toggle("is-lit", st >= 1);
      if (pulse) pulse.classList.toggle("is-firing", st === 1 || st === 2);
      if (tip) tip.classList.toggle("is-lit", st >= 1);
      if (card) {
        card.dataset.step = String(st);
        const stateEl = $(`asm-app-state-${idx}`);
        const statusText =
          st === 0
            ? "Standby"
            : st === 1
              ? "API request"
              : st === 2
                ? "Validating"
                : "Saved ✓";
        window.LW_I18N.set(stateEl, statusText);
      }
    });

    const completedApps = appStates.filter((s) => s === 3).length;
    const fanoutText =
      stage === 0
        ? "Unified parameters ready to replay via real app APIs"
        : completedApps < 4
          ? `Replaying via real app APIs (${completedApps} / 4 completed)`
          : "All 4 real app APIs validated & persisted ✓";
    window.LW_I18N.set("asm-fanout-pill", fanoutText);

    const sc = scenarios[selected];
    sc.invariants.forEach((_, idx) => {
      const el = $(`asm-inv-${idx}`);
      if (el) el.classList.toggle("is-ready", verified);
    });

    const resultText = verified
      ? sc.handoff
      : stage === 0
        ? "Reading unified scenario specification…"
        : "Each app validates business rules & persists its own records…";
    window.LW_I18N.set("assembly-result", resultText);
    $("asm-consistency-bar").classList.toggle("is-ready", verified);

    window.LW_I18N.set(
      "assemble-world",
      finished ? "Replay" : playing ? "Pause" : "Resume",
    );
    $("assemble-world").dataset.ctrlState = finished
      ? "done"
      : playing
        ? "playing"
        : "paused";
    $("assemble-world").setAttribute("aria-pressed", String(playing));
  }

  function jumpTo(stepIdx) {
    const starts = [500, 2200, 4400, TOTAL];
    visible = true;
    playing = !reduced.matches && stepIdx < 3;
    elapsed = starts[stepIdx] ?? 0;
    last = 0;
    updateProgress(true);
  }

  function startReplay() {
    buildStaticDOM();
    visible = true;
    elapsed = reduced.matches ? TOTAL : 0;
    playing = !reduced.matches;
    last = 0;
    updateProgress(true);
  }

  document.querySelectorAll("[data-assembly]").forEach((b) =>
    b.addEventListener("click", () => {
      selected = b.dataset.assembly;
      startReplay();
    }),
  );

  document.querySelectorAll("[data-asm-step]").forEach((b) =>
    b.addEventListener("click", () => jumpTo(Number(b.dataset.asmStep))),
  );

  $("assemble-world").addEventListener("click", () => {
    visible = true;
    if (elapsed >= TOTAL || reduced.matches) {
      elapsed = 0;
      playing = !reduced.matches;
      last = 0;
      if (reduced.matches) elapsed = TOTAL;
      updateProgress(true);
    } else {
      playing = !playing;
      last = 0;
      updateProgress(true);
    }
  });

  document.addEventListener("lw:languagechange", () => {
    buildStaticDOM();
    updateProgress(true);
  });

  new IntersectionObserver(
    (es) => {
      const wasVisible = visible;
      visible = es[0].isIntersecting;
      last = 0;
      if (visible && !wasVisible && elapsed < TOTAL && !reduced.matches) {
        playing = true;
      }
    },
    { threshold: 0.05 },
  ).observe(root);

  function frame(now) {
    const dt = last ? Math.min(now - last, 100) : 0;
    last = now;
    if (playing && visible && !document.hidden) {
      elapsed = Math.min(TOTAL, elapsed + dt);
      if (elapsed >= TOTAL) {
        playing = false;
      }
      updateProgress(false);
    }
    requestAnimationFrame(frame);
  }

  buildStaticDOM();
  if (reduced.matches) elapsed = TOTAL;
  updateProgress(true);
  requestAnimationFrame(frame);
})();
