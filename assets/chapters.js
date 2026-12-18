/* Interactive 4-layer architecture inspector & platform section navigation. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);

  /* 1. Interactive 4-Layer System Architecture Blueprint */
  const layers = {
    agent: {
      eyebrow: "Layer 01 · Agent Computer",
      title: "Runs inside a physically isolated Linux desktop sandbox",
      summary:
        "The agent works on an ordinary personal computer—desktop, browser, local files, terminal, mail, chat, and calendar. Because capable agents can otherwise inspect or tamper with simulator code in the same container, the sandbox is physically isolated from the world engine, while its OS clock stays synced during fast-forward.",
      ioLabel: "How the agent interacts",
      ioText:
        "Receives the user’s request and normal app updates; operates apps via GUI or files, messages people, and sets its own waits, timers, or polling scripts to check back later.",
      ruleLabel: "Isolation boundary",
      ruleText:
        "Ordinary app domains and interfaces only—no access to world engine internals, NPC prompts, or backend databases.",
    },
    apps: {
      eyebrow: "Layer 02 · Personal & Business Apps",
      title: "Stateful everyday apps and domain websites",
      summary:
        "Personal apps (mail, messaging, cloud drive, notes, calendar) run alongside domain websites such as banking, venue booking, shopping, and coursework—each packaged as a reusable module with real logins, permissions, and persistent records.",
      ioLabel: "How data flows",
      ioText:
        "Handles authorized requests from both the agent and simulated staff; stores real files, orders, approvals, and account transactions across days.",
      ruleLabel: "Consistency rule",
      ruleText:
        "Both pre-task opening scripts and live actions go through the same application APIs and permission checks, keeping cross-app records consistent.",
    },
    engine: {
      eyebrow: "Layer 03 · World Engine",
      title: "Virtual time, idle fast-forward, business workflows, and simulated people",
      summary:
        "Runs in its own container outside the agent sandbox. Before handoff, it executes pre-opening history via real app APIs to mock a consistent user computer. During a run, it advances virtual time across days, fast-forwards idle gaps while syncing the sandbox clock, and drives bounded NPCs.",
      ioLabel: "How events unfold",
      ioText:
        "Advances scheduled business updates (bank postings, order processing, replies) and pauses fast-forward when the agent wakes via its own timer/polling or when the user sends a message.",
      ruleLabel: "Role permissions",
      ruleText:
        "Each bounded NPC only accesses records and tools permitted by its role; external updates land asynchronously in normal apps, requiring the agent to check and follow up on its own.",
    },
    verifier: {
      eyebrow: "Layer 04 · World State & Trajectories",
      title: "Cross-app state snapshots and full multi-round trajectories",
      summary:
        "Every run captures the pre-opening starting snapshot, all cross-app business state changes, and the agent’s full multi-round desktop and tool trajectory—ready for replay, state inspection, or training.",
      ioLabel: "What it exports",
      ioText:
        "Initial and final backend records across all apps, virtual world-clock timelines, desktop screenshots, and structured multi-turn tool/GUI traces.",
      ruleLabel: "Clean state lineage",
      ruleText:
        "Pre-opening history and live agent actions are recorded distinctly, making every downstream update in emails, files, and ledgers directly traceable.",
    },
  };

  const nodes = [...document.querySelectorAll("[data-arch-layer]")];
  const detailPanel = $("arch-detail-panel");

  function selectLayer(key) {
    const data = layers[key];
    if (!data || !detailPanel) return;
    nodes.forEach((btn) => {
      const active = btn.dataset.archLayer === key;
      btn.setAttribute("aria-selected", String(active));
      btn.tabIndex = active ? 0 : -1;
    });
    window.LW_I18N.set("arch-detail-eyebrow", data.eyebrow);
    window.LW_I18N.set("arch-detail-title", data.title);
    window.LW_I18N.set("arch-detail-summary", data.summary);
    window.LW_I18N.set("arch-detail-io-label", data.ioLabel);
    window.LW_I18N.set("arch-detail-io-text", data.ioText);
    window.LW_I18N.set("arch-detail-rule-label", data.ruleLabel);
    window.LW_I18N.set("arch-detail-rule-text", data.ruleText);
    window.LW_I18N.translate(detailPanel);
  }

  if (nodes.length && detailPanel) {
    nodes.forEach((btn, i) => {
      btn.addEventListener("click", () => selectLayer(btn.dataset.archLayer));
      btn.addEventListener("keydown", (e) => {
        let next = i;
        if (e.key === "ArrowRight" || e.key === "ArrowDown")
          next = (i + 1) % nodes.length;
        else if (e.key === "ArrowLeft" || e.key === "ArrowUp")
          next = (i - 1 + nodes.length) % nodes.length;
        else if (e.key === "Home") next = 0;
        else if (e.key === "End") next = nodes.length - 1;
        else return;
        e.preventDefault();
        selectLayer(nodes[next].dataset.archLayer);
        nodes[next].focus();
      });
    });
    selectLayer("agent");
  }

  /* 2. Platform jump links & deep-link compatibility (#recorded-gui, #assembly, #sample, #scoring) */
  const jumpLinks = [...document.querySelectorAll("[data-platform-jump]")];
  const moduleIds = jumpLinks.map((a) => a.dataset.platformJump);

  function setActiveJump(id) {
    jumpLinks.forEach((a) =>
      a.classList.toggle("active", a.dataset.platformJump === id),
    );
  }

  if (jumpLinks.length) {
    jumpLinks.forEach((a) => {
      a.addEventListener("click", () => setActiveJump(a.dataset.platformJump));
    });

    const observer = new IntersectionObserver(
      (entries) => {
        const visible = entries
          .filter((e) => e.isIntersecting)
          .sort((a, b) => b.intersectionRatio - a.intersectionRatio);
        if (visible.length) setActiveJump(visible[0].target.id);
      },
      { rootMargin: "-25% 0px -55% 0px", threshold: [0.1, 0.35] },
    );

    moduleIds.forEach((id) => {
      const el = $(id);
      if (el) observer.observe(el);
    });

    function syncHash() {
      const id = decodeURIComponent(location.hash.slice(1));
      if (moduleIds.includes(id)) setActiveJump(id);
    }
    window.addEventListener("hashchange", syncHash);
    syncHash();
  }
})();
