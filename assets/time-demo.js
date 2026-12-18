/* Multi-round asynchronous follow-up: 3 active 1x bursts, 2 idle fast-forwards,
   2 independent external updates, and 2 agent-owned self-wakeups.
   Visual track progress uses an illustrative speed contrast so active 1x motion
   is clearly visible alongside accelerated idle fast-forward. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id),
    lab = $("time-lab");
  if (!lab) return;
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");

  // Start clock on the desktop OS bar: Day 1 09:00 (offset = 9 * 3600s)
  // Equal-Scale Broken-Axis Physics:
  // - Real elapsed time ALWAYS moves at an exact constant velocity across ALL phases:
  //     REAL_CAP = 90 min (5400s) -> 1 min = 1.1111% width.
  //     Playback speed = 2.889 real min per animation second = 3.2099% track width per second!
  //   Real time NEVER pauses during wakeups or fast-forwards.
  // - During active bursts (burst1, burst2, burst3), the World track uses the EXACT SAME
  //   1.1111% per minute scale (3.2099% / sec) -> mathematically AND visually 1:1!
  // - Only the two idle fast-forward segments carry // broken-axis compression folds
  //   folding +6h 17m and +18h 18m into 24.56% track width each so the 30h world timeout
  //   fits cleanly above the 1.5h real timeout.
  const START_SEC = 9 * 3600;
  const REAL_PCT_PER_MS = (100 / 90) * (2.8888889 / 1000); // 0.0032098765 % / ms (exact constant!)
  const REAL_SEC_PER_MS = (2.8888889 * 60) / 1000; // 0.1733333 s / ms (exact constant!)

  // [worldSecFromStart, realSecFromStart, simTrackPct, realTrackPct]
  // World track transitions SEAMLESSLY from fast-forward straight back to exact 1:1 active speed (zero pause!).
  const M = {
    start: [0, 0, 0, 0], // 00:00:00 | 00:00:00
    r1Mid: [4 * 60, 4 * 60, 4.444, 4.444], // 00:04:00 | 00:04:00 (1:1)
    b1End: [13 * 60, 13 * 60, 14.444, 14.444], // 00:13:00 | 00:13:00 (1:1)
    e1Hit: [6 * 3600, 18.2 * 60, 35.5, 20.22], // 06:00:00 (Reply #1 arrives)
    w1End: [6.5 * 3600, 19 * 60, 39.0, 21.111], // 06:30:00 | 00:19:00 (warp1 end -> immediate 1:1!)
    b2End: [6.7 * 3600, 31 * 60, 52.333, 34.444], // 06:42:00 | 00:31:00 (+12m = +13.33% on BOTH -> exact 1:1!)
    e2Hit: [24.5 * 3600, 36.2 * 60, 73.5, 40.22], // 24:30:00 (PDF #2 arrives)
    w2End: [25 * 3600, 37 * 60, 76.889, 41.111], // 25:00:00 | 00:37:00 (warp2 end -> immediate 1:1!)
    deliver: [25.15 * 3600, 46 * 60, 86.889, 51.111], // 25:09:00 | 00:46:00 (+9m = +10.00% on BOTH -> exact 1:1!)
    done: [25.2 * 3600, 49 * 60, 90.222, 54.444], // 25:12:00 | 00:49:00 (clocks settle gently ~1s later)
  };

  // Every phase's duration = (to.real - from.real) / REAL_SEC_PER_MS so real speed is 100% constant!
  const dur = (a, b) => Math.round((b[1] - a[1]) / REAL_SEC_PER_MS);

  const phases = [
    {
      id: "ready",
      group: 0,
      duration: dur(M.start, M.r1Mid),
      from: M.start,
      to: M.r1Mid,
      title: "Round 1: audit the lease draft.",
      note: "The agent spots an auto-renewal trap and prepares a redline email for the landlord.",
    },
    {
      id: "burst1",
      group: 0,
      duration: dur(M.r1Mid, M.b1End),
      from: M.r1Mid,
      to: M.b1End,
      title: "Round 1: send redline, set Check #1, and update the user.",
      note: "Simulated time and real time advance 1:1 while active. Once Check #1 (15:30) and the user update are saved, the sandbox goes idle.",
    },
    {
      id: "warp1",
      group: 1,
      duration: dur(M.b1End, M.w1End),
      from: M.b1End,
      to: M.w1End,
      title: "Fast-forward #1: skip 6h 17m of afternoon idle time.",
      note: "World time accelerates across the // compressed idle fold in sync with the sandbox OS clock. At +6h, the landlord replies without waking the agent.",
    },
    {
      id: "burst2",
      group: 2,
      duration: dur(M.w1End, M.b2End),
      from: M.w1End,
      to: M.b2End,
      title: "Round 2: self-wake, verify counter-terms & set overnight Check #2.",
      note: "Check #1 wakes the agent and world time returns seamlessly to 1:1: the agent confirms the cap, replies to the landlord, sets Check #2 for next morning, and goes idle.",
    },
    {
      id: "warp2",
      group: 3,
      duration: dur(M.b2End, M.w2End),
      from: M.b2End,
      to: M.w2End,
      title: "Fast-forward #2: skip 18h 18m of overnight idle time.",
      note: "World time leaps overnight across the second // fold while real time maintains its steady pace. At +24.5h, the revised PDF arrives independently.",
    },
    {
      id: "burst3",
      group: 4,
      duration: dur(M.w2End, M.deliver),
      from: M.w2End,
      to: M.deliver,
      title: "Round 3: self-wake, verify every clause and deliver the handoff.",
      note: "Check #2 wakes the agent and both clocks seamlessly resume 1:1: the agent audits the updated PDF and prepares a summary for the user to approve—without signing on their behalf.",
    },
    {
      id: "settle",
      group: 4,
      duration: 1050,
      easeOut: true,
      from: M.deliver,
      to: M.done,
      title: "Multi-round task completed across 25h 12m of world time.",
      note: "The agent delivers the handoff on the left, then the engine records the final snapshot and brings both clocks to a stop.",
    },
    {
      id: "complete",
      group: 4,
      duration: 0,
      from: M.done,
      to: M.done,
      title: "Multi-round task completed across 25h 12m of world time.",
      note: "Three 1:1 active bursts and two // fast-forward leaps compressed 25h 12m of multi-day world time into 49 minutes of real time.",
    },
  ];

  const groups = [
    { name: "Round 1 · Send & timer", phase: "burst1" },
    { name: "Fast-forward #1", phase: "warp1" },
    { name: "Wake #1 · Follow-up", phase: "burst2" },
    { name: "Fast-forward #2", phase: "warp2" },
    { name: "Wake #2 · Deliver", phase: "burst3" },
  ];

  let mode = "ready",
    blockedFrom = "warp1",
    elapsed = 0,
    playing = !reduced.matches,
    visible = false,
    external = false,
    last = 0,
    state = [...M.start];

  const lookup = (id) => phases.find((p) => p.id === id);
  const put = (id, text) => {
    window.LW_I18N.set(id, text);
  };
  const hms = (n) => {
    n = Math.max(0, Math.floor(n));
    return [Math.floor(n / 3600), Math.floor(n / 60) % 60, n % 60]
      .map((v) => String(v).padStart(2, "0"))
      .join(":");
  };
  const lerp = (a, b, t) => a + (b - a) * t;
  const lerpState = (a, b, t) => [
    lerp(a[0], b[0], t),
    lerp(a[1], b[1], t),
    lerp(a[2], b[2], t),
    lerp(a[3], b[3], t),
  ];

  function setMode(id) {
    mode = id;
    elapsed = 0;
    const p = lookup(id);
    if (p) state = [...p.from];
    render();
  }

  function render() {
    const isWarp = mode === "warp1" || mode === "warp2";
    const isBlocked = mode === "blocked";
    // Linger the "self-wakeup" text callout cleanly at the start of burst2 / burst3 while clocks already advance 1:1
    const wakeBadge1 = mode === "burst2" && (reduced.matches || elapsed < 2200);
    const wakeBadge2 = mode === "burst3" && (reduced.matches || elapsed < 2000);
    const isWakeBanner = wakeBadge1 || wakeBadge2;
    const isRound2 =
      mode === "burst2" ||
      mode === "warp2" ||
      (isBlocked && blockedFrom === "warp2");
    const isDelivered = mode === "settle" || mode === "complete";
    const isFinal = mode === "burst3" || isDelivered;
    const waiting = isWarp || isBlocked;

    // Normalize data-mode so existing CSS warp / blocked animations trigger cleanly
    lab.dataset.mode = isWarp ? "warp" : mode;
    lab.classList.toggle("is-paused", !playing);
    lab.classList.toggle("has-external-wait", external);

    const [world, real, simPct, realPct] = state;
    const reply1Arrived = world >= M.e1Hit[0];
    const pdf2Arrived = world >= M.e2Hit[0];

    const item = lookup(mode) || {
      title: "External work blocks fast-forward.",
      note: "While an external task is unresolved, fast-forward pauses and both clocks advance together at 1×.",
    };
    put("cycle-phase-title", item.title);
    put("time-status", item.note);

    const absSec = START_SEC + world;
    const day = 2 + Math.floor(absSec / 86400);
    const clockStr = hms(absSec % 86400);
    put("sim-clock", hms(world));
    put("real-clock", hms(real));
    put("cycle-desktop-time", `Day ${day - 1} · ${clockStr.slice(0, 5)}`);

    $("sim-fill").style.width = Math.min(simPct, 100) + "%";
    $("sim-head").style.left = Math.min(simPct, 100) + "%";
    $("real-fill").style.width = Math.min(realPct, 100) + "%";
    $("real-head").style.left = Math.min(realPct, 100) + "%";
    put("real-elapsed-note", `${hms(real)} elapsed in this example`);

    put(
      "rate-badge",
      isWarp
        ? mode === "warp1"
          ? "Fast-forward #1 · +6h 15m idle"
          : "Fast-forward #2 · +18h 15m idle"
        : isBlocked
          ? "1× · external wait blocks fast-forward"
          : isWakeBanner
            ? wakeBadge1
              ? "1× · Check #1 self-wakeup"
              : "1× · Check #2 self-wakeup"
            : "1× · world & real time advance 1:1",
    );
    put(
      "warp-explanation",
      isWarp
        ? "Idle gap accelerates world time & sandbox OS clock while real time barely advances."
        : isWakeBanner
          ? "The agent’s own timer probes the inbox, sees the new message, and seamlessly resumes at 1×."
          : isBlocked
            ? "Resolve the external wait to resume fast-forwarding the idle gap."
            : "While the agent works, simulated world time and real time advance together at 1×.",
    );

    put(
      "cycle-state-pill",
      isDelivered
        ? "Finished"
        : waiting
          ? "Idle"
          : "Working",
    );

    // Update desktop workspace cards dynamically per round!
    if (isFinal) {
      put("cycle-transaction", "Revised lease PDF verified");
      put("cycle-bank-mark", "✓");
    } else if (isRound2) {
      put(
        "cycle-transaction",
        pdf2Arrived ? "Revised lease PDF received" : "Landlord counter-offer received",
      );
      put("cycle-bank-mark", pdf2Arrived ? "✓" : "✉");
    } else {
      put(
        "cycle-transaction",
        reply1Arrived ? "Landlord counter-offer received" : "Redline sent · awaiting reply",
      );
      put("cycle-bank-mark", reply1Arrived ? "✉" : "◷");
    }

    const planSaved =
      mode === "warp1" ||
      mode === "warp2" ||
      isDelivered ||
      isBlocked ||
      ((mode === "burst1" || mode === "burst2") && elapsed >= 1200);
    const reported =
      mode === "warp1" ||
      mode === "warp2" ||
      isDelivered ||
      isBlocked ||
      ((mode === "burst1" || mode === "burst2") && elapsed >= 1800);

    put(
      "cycle-plan-label",
      isRound2 || isFinal ? "Agent timer #2 / watcher" : "Agent timer #1 / watcher",
    );
    put(
      "cycle-plan-target",
      isRound2 || isFinal
        ? "Check revised PDF · Nov 3 10:00"
        : "Check landlord reply · Nov 2 15:30",
    );
    put(
      "cycle-plan-detail",
      isRound2 || isFinal
        ? "When revised PDF arrives → wake up and audit final clauses."
        : "When reply arrives → wake up and verify counter-terms.",
    );
    $("cycle-plan").classList.toggle("is-saved", planSaved);
    put(
      "cycle-plan-check",
      planSaved ? "Scheduled" : mode === "burst1" || mode === "burst2" ? "Saving…" : "Setting up",
    );

    put(
      "cycle-user-quote",
      isRound2 || isFinal
        ? "“Confirmed the fee removal with the landlord. Set a 10:00 check tomorrow for the revised PDF.”"
        : "“Sent the lease redline request. I’ve set a 15:30 check for the landlord’s reply.”",
    );
    $("cycle-user-message").classList.toggle("is-sent", reported);
    put(
      "cycle-message-state",
      reported ? "Sent" : mode === "burst1" || mode === "burst2" ? "Sending…" : "Draft",
    );

    put(
      "cycle-sleep-title",
      mode === "warp2" || (isBlocked && blockedFrom === "warp2")
        ? "Idle · timer #2 ready overnight"
        : "Idle · timer #1 ready on the computer",
    );
    put(
      "cycle-sleep-note",
      mode === "warp2" || (isBlocked && blockedFrom === "warp2")
        ? "Overnight gap fast-forwards until Check #2 fires at 10:00."
        : "Afternoon gap fast-forwards until Check #1 fires at 15:30.",
    );
    $("cycle-sleep").classList.toggle("visible", waiting);

    $("cycle-resumed").classList.toggle("visible", isFinal);
    put(
      "cycle-resumed-title",
      isDelivered
        ? "Handoff ready · 2 wakeups completed"
        : "Auditing revised lease PDF",
    );
    put(
      "cycle-resumed-note",
      isDelivered
        ? "All redlined clauses verified across 2 async rounds—ready for Elena’s signature."
        : "Checking every redlined clause against Elena’s rules without signing on her behalf.",
    );

    put(
      "cycle-notif-title",
      wakeBadge2 ? "Check #2 triggered wakeup" : "Check #1 triggered wakeup",
    );
    put(
      "cycle-notif-note",
      wakeBadge2
        ? "Detected revised lease PDF → resuming agent"
        : "Detected landlord reply → resuming agent",
    );
    $("cycle-notification").classList.toggle("visible", isWakeBanner);

    const work = {
      ready: "Audit the lease draft and identify the auto-renewal clause.",
      burst1: "Email redline request, schedule Check #1 (15:30), update user.",
      warp1: "Idle · Check #1 stays armed while 6h 15m fast-forwards.",
      wake1: "Check #1 detected landlord reply · waking agent for Round 2.",
      burst2: "Verify counter-offer, reply, schedule Check #2 (Nov 3 10:00).",
      warp2: "Idle · Check #2 stays armed while 18h 15m fast-forwards overnight.",
      wake2: "Check #2 detected revised PDF · waking agent for final audit.",
      burst3: "Audit every updated clause and assemble approval brief.",
      settle: "Handoff delivered · saving final world snapshot.",
      blocked: "Idle · external wait pauses fast-forward at 1×.",
      complete: "Completed across 3 active bursts and 2 fast-forward gaps.",
    };
    put("cycle-work-status", work[mode]);

    $("gate-idle").classList.toggle("pass", waiting);
    $("gate-external").classList.toggle("pass", !external);
    $("gate-external").classList.toggle("blocked", external);
    $("gate-known").classList.toggle("pass", planSaved);

    put(
      "cycle-event-title",
      pdf2Arrived
        ? "Both external replies arrived"
        : reply1Arrived
          ? "Reply #1 arrived · waiting for PDF #2"
          : "External mailbox updates",
    );
    put(
      "bank-state",
      pdf2Arrived
        ? "Reply #1 (15:00) & Revised PDF (09:30) delivered independently"
        : reply1Arrived
          ? "Landlord replied at 15:00 · Revised PDF pending next morning"
          : "Landlord reply (15:00) & revised PDF (09:30) arrive independently",
    );
    $("cycle-world-event").classList.toggle("fired", reply1Arrived || pdf2Arrived);
    $("axis-event-1").classList.toggle("posted", reply1Arrived);
    $("axis-event-2").classList.toggle("posted", pdf2Arrived);

    if ($("time-blocker")) {
      $("time-blocker").disabled = isFinal;
      put(
        "time-blocker",
        external ? "Resolve external wait" : "Try an external wait",
      );
      $("time-blocker").setAttribute("aria-pressed", String(external));
    }

    put(
      "time-start",
      mode === "complete" ? "Replay" : playing ? "Pause" : "Resume",
    );
    $("time-start").dataset.ctrlState =
      mode === "complete" ? "done" : playing ? "playing" : "paused";
    $("time-start").setAttribute("aria-pressed", String(playing));

    const activeGroup = isBlocked
      ? blockedFrom === "warp2"
        ? 3
        : 1
      : (lookup(mode)?.group ?? 0);
    document.querySelectorAll("[data-cycle-phase]").forEach((b, i) => {
      b.classList.toggle("active", activeGroup === i);
      b.setAttribute("aria-pressed", String(activeGroup === i));
    });
  }

  function reset() {
    playing = false;
    external = false;
    state = [...M.start];
    setMode("ready");
  }

  function snapshot(id) {
    const p = lookup(id);
    if (!p) return;
    mode = id;
    elapsed = id.startsWith("warp")
      ? p.duration * 0.55
      : id === "burst2" || id === "burst3"
        ? Math.min(1200, p.duration * 0.35)
        : p.duration * 0.5;
    state =
      p.duration > 0 ? lerpState(p.from, p.to, Math.min(elapsed / p.duration, 1)) : [...p.to];
    render();
  }

  groups.forEach((g) => {
    const b = document.createElement("button");
    b.textContent = g.name;
    b.dataset.cyclePhase = g.phase;
    b.addEventListener("click", () => {
      playing = false;
      external = false;
      snapshot(g.phase);
    });
    $("cycle-chapters").append(b);
  });

  $("time-start").addEventListener("click", () => {
    visible = true;
    if (mode === "complete") {
      reset();
      playing = !reduced.matches;
      if (reduced.matches) snapshot("burst1");
      else render();
      return;
    }
    if (reduced.matches) {
      if (mode === "blocked") {
        if (external) return;
        snapshot(blockedFrom);
        return;
      }
      const idx = phases.findIndex((p) => p.id === mode);
      const next = phases[Math.min(phases.length - 1, idx + 1)];
      if (external && (next.id === "warp1" || next.id === "warp2")) {
        blockedFrom = next.id;
        mode = "blocked";
        render();
      } else snapshot(next.id);
      return;
    }
    playing = !playing;
    last = 0;
    render();
  });

  $("time-blocker")?.addEventListener("click", () => {
    external = !external;
    if ((mode === "warp1" || mode === "warp2") && external) {
      blockedFrom = mode;
      mode = "blocked";
      elapsed = 0;
    } else if (mode === "blocked" && !external) {
      mode = blockedFrom;
      const p = lookup(mode);
      const frac = Math.max(
        0,
        Math.min(1, (state[2] - p.from[2]) / Math.max(1, p.to[2] - p.from[2])),
      );
      elapsed = frac * p.duration;
    }
    render();
  });

  reduced.addEventListener("change", () => {
    playing = false;
    render();
  });

  new IntersectionObserver(
    (es) => {
      visible = es[0].isIntersecting;
      last = 0;
    },
    { threshold: 0.02 },
  ).observe(lab);

  function frame(now) {
    const dt = last ? Math.min(now - last, 100) : 0;
    last = now;
    if (playing && visible && !document.hidden) {
      elapsed += dt;
      if (mode === "blocked") {
        const p = lookup(blockedFrom);
        // External wait blocks fast-forward: BOTH world and real advance at the exact same constant 1:1 rate!
        const dSec = dt * REAL_SEC_PER_MS;
        const dPct = dt * REAL_PCT_PER_MS;
        state[0] = Math.min(p.to[0], state[0] + dSec);
        state[1] = Math.min(5400, state[1] + dSec);
        state[2] = Math.min(p.to[2], state[2] + dPct);
        state[3] = Math.min(99, state[3] + dPct);
        if (state[2] >= p.to[2]) {
          external = false;
          setMode(blockedFrom === "warp1" ? "burst2" : "burst3");
        }
      } else {
        const p = lookup(mode);
        if (p && p.duration > 0) {
          const rawT = Math.min(elapsed / p.duration, 1);
          const t = p.easeOut ? 1 - (1 - rawT) * (1 - rawT) : rawT;
          state = lerpState(p.from, p.to, t);
          if (rawT >= 1) {
            const idx = phases.findIndex((x) => x.id === mode);
            const next = phases[idx + 1];
            if (!next) {
              playing = false;
            } else if (external && (next.id === "warp1" || next.id === "warp2")) {
              blockedFrom = next.id;
              mode = "blocked";
              elapsed = 0;
            } else {
              setMode(next.id);
              if (next.id === "complete") playing = false;
            }
          }
        }
      }
      render();
    }
    requestAnimationFrame(frame);
  }

  render();
  window.LW_I18N.translate(lab);
  requestAnimationFrame(frame);
})();
