(function () {
  "use strict";
  const D = window.LW_DATA;
  const P = window.LW_TASK_PROFILES || {};
  const T = window.LW_TASK_TRANSLATIONS?.tasks || {};
  const { escape: e } = window.LW;
  const $ = (id) => document.getElementById(id);
  const id = new URLSearchParams(location.search).get("id");
  const t = id ? D.tasks.find((x) => x.id === id) : D.tasks[0];
  // Legacy pre-compliance trace screenshots were purged; keep step timelines intact
  // until full compliant high-score trajectories are published.
  const SHOW_TRACE_SCREENSHOTS = false;
  const traceCache = {
    status: "idle",
    text: "",
    steps: [],
    shotCount: 0,
    kb: 0,
    url: "",
    mode: "timeline",
    shotsOnly: false,
  };

  let lightboxEl = null;
  function ensureLightbox() {
    if (lightboxEl || !document.body) return lightboxEl;
    lightboxEl = document.createElement("div");
    lightboxEl.className = "trace-lightbox";
    lightboxEl.setAttribute("role", "dialog");
    lightboxEl.setAttribute("aria-modal", "true");
    lightboxEl.innerHTML =
      '<button type="button" class="trace-lightbox-close" aria-label="Close">×</button><figure><img alt="" /><figcaption></figcaption></figure>';
    const close = () => {
      lightboxEl.classList.remove("open");
      const im = lightboxEl.querySelector("img");
      if (im) im.src = "";
    };
    lightboxEl.addEventListener("click", (ev) => {
      if (
        ev.target === lightboxEl ||
        ev.target.classList.contains("trace-lightbox-close")
      ) {
        close();
      }
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && lightboxEl.classList.contains("open")) close();
    });
    document.body.appendChild(lightboxEl);
    return lightboxEl;
  }

  function openLightbox(src, caption) {
    const lb = ensureLightbox();
    if (!lb) return;
    const im = lb.querySelector("img");
    const cap = lb.querySelector("figcaption");
    if (im) {
      im.src = src;
      im.alt = caption || "";
    }
    if (cap) cap.textContent = caption || "";
    lb.classList.add("open");
  }

  function fmtInline(text) {
    return e(String(text || "")).replace(/`([^`]+)`/g, "<code>$1</code>");
  }

  function extractBoundaries(rules) {
    return (rules || [])
      .filter((r) => !/\(\s*cap\s*\d+|（\s*(?:封顶|上限)\s*\d+/i.test(r))
      .map((raw) =>
        String(raw || "")
          .replace(
            /\s*[→—-]+\s*(直接计\s*0\s*分|总分封顶[^。；]*|上限[^。；]*|(?:score\s+)?(?:forced|capped)[^.;]*).*$/i,
            "",
          )
          .trim(),
      )
      .filter(Boolean);
  }

  function currentLang() {
    return window.LW_I18N?.language === "zh" ? "zh" : "en";
  }

  function taskTitle(task, lang) {
    if (lang === "zh") return T[task.id]?.title_zh || task.title;
    return task.title;
  }

  function taskSummary(task, lang) {
    if (lang === "zh") return T[task.id]?.summary_zh || task.summary;
    return task.summary;
  }

  function renderNotFound(lang) {
    const isZh = lang === "zh";
    document.title = isZh ? "未找到该场景 — LifeWorld" : "Scenario not found — LifeWorld";
    $("bc-title").textContent = isZh ? "未找到" : "Not found";
    $("task-title").textContent = isZh ? "未找到该场景" : "Scenario not found";
    $("task-summary").textContent = isZh
      ? "该场景 ID 不在当前公开任务集中。"
      : "This scenario ID is not in the public task suite.";
    $("task-meta").innerHTML = "";
    $("detail-layout").innerHTML = `<a class="text-link" href="tasks.html">${
      isZh ? "返回示例场景与轨迹列表" : "Return to scenarios & traces"
    }</a>`;
    const pn = $("prev-next");
    if (pn) pn.innerHTML = "";
  }

  function render() {
    const lang = currentLang();
    const isZh = lang === "zh";

    if (!t) {
      renderNotFound(lang);
      return;
    }

    const prof = P[t.id];
    const title = taskTitle(t, lang);
    const summary = taskSummary(t, lang);
    const apps = prof?.apps || [];

    document.title = `${title} — LifeWorld`;
    $("page-desc").setAttribute("content", summary);
    $("bc-title").textContent = title;
    $("task-eyebrow").textContent = isZh
      ? `引擎示例 · 第 ${t.n} / ${D.tasks.length} 个场景`
      : `Engine Showcase · Scenario ${t.n} of ${D.tasks.length}`;
    $("task-title").textContent = title;
    $("task-summary").textContent = summary;

    const cityLabel = isZh
      ? {
          "New York": "纽约",
          Austin: "奥斯汀",
          Chicago: "芝加哥",
          "San Francisco": "旧金山",
          Seattle: "西雅图",
          Boston: "波士顿",
          Arlington: "阿灵顿（大华府）",
          Berkeley: "伯克利",
        }[t.city] || t.city
      : t.city;

    $("task-meta").innerHTML = [
      {
        k: isZh ? "委托人" : "Principal",
        v: e(t.persona),
      },
      {
        k: isZh ? "城市" : "City",
        v: e(cityLabel),
      },
      {
        k: isZh ? "世界时间窗" : "World-time window",
        v: isZh ? `${t.window_h} 小时` : `${t.window_h} hours`,
      },
      {
        k: isZh ? "加载应用" : "Loaded apps",
        v: isZh ? `${apps.length} 个` : `${apps.length} apps`,
      },
      {
        k: isZh ? "场景 ID" : "Scenario ID",
        v: e(t.id),
        mono: true,
      },
    ]
      .map(
        (m) =>
          `<div class="task-meta-item"><span class="task-meta-label">${m.k}</span><span class="task-meta-value${
            m.mono ? " mono" : ""
          }">${m.v}</span></div>`,
      )
      .join("");

    if (!prof) {
      $("sec-story").innerHTML = `<p>${e(summary)}</p>`;
      return;
    }

    // 01 · Scenario Overview
    $("sec-story").innerHTML = `
      <span class="section-kicker">${isZh ? "01 · 场景背景" : "01 · Scenario Overview"}</span>
      <h2>${isZh ? "生活场景与核心挑战" : "Context & Core Challenge"}</h2>
      <p class="story-copy">${fmtInline(prof.story[lang])}</p>
    `;

    // 02 · Verbatim User Prompt
    const promptBody = isZh ? prof.prompt_zh : prof.prompt_en;
    const origToggle = isZh
      ? `<details class="prompt-orig-toggle">
           <summary>查看英文原始委托（English Prompt）</summary>
           <div class="prompt-orig-box">${fmtInline(prof.prompt_en)}</div>
         </details>`
      : "";
    $("sec-prompt").innerHTML = `
      <span class="section-kicker">${isZh ? "02 · 初始委托" : "02 · User Request"}</span>
      <h2>${isZh ? "委托人原始指令" : "Principal’s Verbatim Request"}</h2>
      <blockquote class="prompt-quote">${fmtInline(promptBody)}</blockquote>
      ${origToggle}
    `;

    // 03 · Coherent Initial Life Data & Async Events (2x2 clue grid)
    const buckets = [
      {
        key: "inbox",
        tone: "tone-inbox",
        label: isZh ? "初始邮件与应用状态" : "Initial Inbox & App Context",
      },
      {
        key: "files",
        tone: "tone-files",
        label: isZh ? "本地文件与历史记录" : "Local Files & Records",
      },
      {
        key: "hidden",
        tone: "tone-hidden",
        label: isZh ? "委托人偏好与隐含约束" : "Latent Principal Constraints",
      },
      {
        key: "async_events",
        tone: "tone-async",
        label: isZh ? "受限可控的模拟人物回复与动态事件" : "Bounded, Controllable Actor Replies & World Events",
      },
    ];

    const clueHTML = buckets
      .map((b) => {
        const items = (prof.planted?.[b.key]?.[lang] || []).filter(Boolean);
        if (!items.length) return "";
        return `
          <div class="clue-box ${b.tone}">
            <div class="clue-box-head"><span class="clue-tag">${b.label}</span></div>
            <ul class="clue-list">
              ${items.map((line) => `<li>${fmtInline(line)}</li>`).join("")}
            </ul>
          </div>
        `;
      })
      .join("");

    $("sec-planted").innerHTML = `
      <span class="section-kicker">${isZh ? "03 · 初始生活环境与动态事件" : "03 · Initial Environment & Async Events"}</span>
      <h2>${isZh ? "跨应用自洽初始状态、隐含约束与异步事件" : "Consistent Initial State, Constraints & Async Triggers"}</h2>
      <div class="clue-grid">${clueHTML}</div>
    `;

    // 04 · Loaded Applications & World Mechanisms (unified app list; primary apps highlighted in blue)
    const primaryApps = apps.filter((a) => a.primary);
    const otherApps = apps.filter((a) => !a.primary);
    const mergedApps = [...primaryApps, ...otherApps];
    const capPills = D.capabilities
      .map((c, i) =>
        t.capabilities[i]
          ? `<a class="pill" href="tasks.html?cap=${c.code}">${e(isZh ? c.name_zh : c.name_en)}</a>`
          : "",
      )
      .join("");
    const mechPills = D.mechanisms
      .map((m, i) =>
        t.mechanisms[i]
          ? `<a class="pill is-mech" href="tasks.html?mechanism=${i}">${e(isZh ? m.name_zh : m.name_en)}</a>`
          : "",
      )
      .join("");

    $("sec-apps").innerHTML = `
      <span class="section-kicker">${isZh ? "04 · 模拟应用与引擎机制" : "04 · Simulated Apps & Mechanisms"}</span>
      <h2>${isZh ? `场景加载应用（共 ${apps.length} 个）` : `Loaded Applications (${apps.length} total)`}</h2>
      <div class="app-group-head">
        <span class="app-group-label">${isZh ? "场景接入应用" : "Scenario applications"}</span>
        <span class="app-legend"><i class="app-legend-dot" aria-hidden="true"></i>${isZh ? "蓝标为本场景重点使用的应用" : "Blue: primary apps used in this scenario"}</span>
      </div>
      <div class="app-chip-grid">${mergedApps
        .map(
          (a) =>
            `<span class="app-chip${a.primary ? " is-core" : ""}">${e(a.name)}</span>`,
        )
        .join("")}</div>
      <div class="sidebar-divider"></div>
      <div class="app-group-label">${isZh ? "涉及世界引擎机制" : "Active world mechanisms"}</div>
      <div class="pill-list">${mechPills}</div>
      <div class="app-group-label" style="margin-top:16px">${isZh ? "任务交互维度" : "Interaction dimensions"}</div>
      <div class="pill-list">${capPills}</div>
    `;

    // 05 · Authorization Boundaries (pure user constraints, zero score/penalty talk)
    const rawRules = (isZh ? prof.rubric?.rules_zh : prof.rubric?.rules_en) || [];
    const cleanRules = extractBoundaries(rawRules);
    if ($("sec-boundaries")) {
      if (cleanRules.length) {
        $("sec-boundaries").hidden = false;
        $("sec-boundaries").innerHTML = `
          <span class="section-kicker">${isZh ? "05 · 委托授权边界" : "05 · Authorization Boundaries"}</span>
          <h2>${isZh ? "不可越权的行动红线" : "Actions Requiring User Approval"}</h2>
          <div class="rule-stack">${cleanRules
            .map(
              (r) =>
                `<div class="rule-alert"><strong>${isZh ? "授权边界" : "Boundary"}</strong>${fmtInline(r)}</div>`,
            )
            .join("")}</div>
        `;
      } else {
        $("sec-boundaries").hidden = true;
      }
    }

    // 06 · Real Agent Rollout Walkthrough (placed right after Authorization Boundaries)
    const wt = prof.walkthrough || {};
    const validSteps = (wt.steps || []).filter(
      (s) => !/lost points|失分/i.test(`${s.phase_en || ""} ${s.phase_zh || ""}`),
    );
    const tracePill = isZh
      ? `真实运行轨迹 · 共 ${validSteps.length} 阶段`
      : `Real rollout trace · ${validSteps.length} stages`;

    const stepsHTML = validSteps
      .map((s, idx) => {
        const phase = isZh ? s.phase_zh : s.phase_en;
        const body = isZh ? s.zh : s.en;
        return `
          <li class="walkthrough-step">
            <span class="walkthrough-num">${idx + 1}</span>
            <div>
              <span class="walkthrough-phase">${e(phase)}</span>
              <p class="walkthrough-body">${fmtInline(body)}</p>
            </div>
          </li>
        `;
      })
      .join("");

    $("sec-walkthrough").innerHTML = `
      <div class="detail-card-head">
        <div>
          <span class="section-kicker">${isZh ? "06 · 运行轨迹回溯" : "06 · Rollout Walkthrough"}</span>
          <h2>${isZh ? "Agent 关键交互步骤" : "Agent Execution Walkthrough"}</h2>
        </div>
        <span class="trace-badge">${e(tracePill)}</span>
      </div>
      <ol class="walkthrough-list">${stepsHTML}</ol>
      <p class="walkthrough-footnote">${
        isZh
          ? "摘录自该场景在 LifeWorld 模拟环境中的真实多步运行轨迹（非预设演示脚本）。"
          : "Distilled from a real multi-step agent rollout inside this LifeWorld environment rather than a scripted walkthrough."
      }</p>
    `;

    // 07 · Platform-Style Scrollable Trajectory Viewer (Timeline + Raw JSON toggle)
    renderRawTrace(lang);

    // Previous / Next navigation
    const index = D.tasks.findIndex((x) => x.id === t.id);
    const previous = D.tasks[(index - 1 + D.tasks.length) % D.tasks.length];
    const next = D.tasks[(index + 1) % D.tasks.length];
    $("prev-next").innerHTML = `
      <a class="pn-link" href="task.html?id=${previous.id}">
        <div class="pn-label">${isZh ? "上一个场景" : "Previous scenario"}</div>
        <div class="pn-title">${e(taskTitle(previous, lang))}</div>
      </a>
      <a class="pn-link next" href="task.html?id=${next.id}">
        <div class="pn-label">${isZh ? "下一个场景" : "Next scenario"}</div>
        <div class="pn-title">${e(taskTitle(next, lang))}</div>
      </a>
    `;
  }

  function fmtTraceClock(ts) {
    if (!ts) return "";
    const m = String(ts).match(/(\d{2}-\d{2})T(\d{2}:\d{2})/);
    return m ? `${m[1]} ${m[2]}` : String(ts).slice(0, 16);
  }

  function stepArgSummary(tc) {
    const args = tc?.arguments;
    if (args == null) return "";
    if (typeof args === "string") return args;
    if (args.command) return String(args.command);
    if (args.description) return String(args.description);
    try {
      return JSON.stringify(args);
    } catch {
      return "";
    }
  }

  function stepOneLine(st) {
    if (st.tool_calls && st.tool_calls.length) {
      const s = st.tool_calls
        .map((tc) => stepArgSummary(tc).replace(/\s+/g, " ").trim())
        .filter(Boolean)
        .join(" ; ");
      if (s) return s.slice(0, 96);
    }
    if (st.message) {
      const m =
        typeof st.message === "string"
          ? st.message
          : JSON.stringify(st.message);
      return m.replace(/\s+/g, " ").trim().slice(0, 96);
    }
    const obs = st.observation?.results?.[0]?.content;
    if (obs) {
      const o = typeof obs === "string" ? obs : JSON.stringify(obs);
      return o.replace(/\s+/g, " ").trim().slice(0, 96);
    }
    return "";
  }

  function buildStepBodyHTML(st, isZh) {
    let h = "";
    if (st.message) {
      const msgText =
        typeof st.message === "string"
          ? st.message
          : JSON.stringify(st.message, null, 2);
      const isUser = st.source === "user";
      const labCls = isUser ? "u" : "p";
      const labTxt = isUser
        ? isZh
          ? "用户消息"
          : "User message"
        : isZh
          ? "Agent 回复 / 思路"
          : "Agent message";
      h += `<div class="trace-blk"><div class="trace-lab ${labCls}">${labTxt}</div><div class="trace-txt">${e(msgText)}</div></div>`;
    }
    if (st.tool_calls && st.tool_calls.length) {
      const count = st.tool_calls.length;
      h += `<div class="trace-blk"><div class="trace-lab c">${
        isZh ? `工具调用 (${count})` : `Tool calls (${count})`
      }</div>`;
      st.tool_calls.forEach((tc) => {
        const fn = tc.function_name || "tool";
        const argStr =
          tc.arguments == null
            ? ""
            : typeof tc.arguments === "string"
              ? tc.arguments
              : JSON.stringify(tc.arguments, null, 2);
        h += `<div class="trace-cmd">${e(fn)}${argStr ? `\n${e(argStr)}` : ""}</div>`;
      });
      h += "</div>";
    }
    const results = st.observation?.results || [];
    if (results.length) {
      const combined = results
        .map((r) =>
          typeof r.content === "string"
            ? r.content
            : JSON.stringify(r.content, null, 2),
        )
        .filter(Boolean)
        .join("\n---\n");
      if (combined) {
        const lines = combined.split("\n").length;
        const meta = isZh
          ? `${lines} 行 · ${combined.length} 字符`
          : `${lines} lines · ${combined.length} chars`;
        h += `<div class="trace-blk"><div class="trace-lab t">${
          isZh ? "观测与工具返回" : "Observation / tool result"
        }<span class="trace-lab-meta">${meta}</span></div><div class="trace-term">${e(combined)}</div></div>`;
      }
    }
    const images = SHOW_TRACE_SCREENSHOTS ? st.images || [] : [];
    if (images.length) {
      const stepNum = st.step_id ?? "";
      const clock = fmtTraceClock(st.timestamp);
      const capPrefix = isZh
        ? `步骤 #${stepNum}${clock ? " · " + clock : ""} · 桌面截图`
        : `Step #${stepNum}${clock ? " · " + clock : ""} · Desktop screenshot`;
      h += `<div class="trace-blk"><div class="trace-lab t">${
        isZh ? `桌面截图 (${images.length})` : `Desktop screenshots (${images.length})`
      }</div><div class="trace-media-grid">${images
        .map((src, i) => {
          const cap = images.length > 1 ? `${capPrefix} (${i + 1})` : capPrefix;
          return `<button type="button" class="trace-shot" data-shot-src="${e(src)}" data-shot-cap="${e(cap)}"><img loading="lazy" src="${e(src)}" alt="${e(cap)}" /></button>`;
        })
        .join("")}</div></div>`;
    }
    return (
      h ||
      `<div class="trace-txt">${e(isZh ? "（无附加内容）" : "(No additional payload)")}</div>`
    );
  }

  function renderRawTrace(lang) {
    const host = $("sec-raw-trace");
    if (!host || !t) return;
    const isZh = lang === "zh";
    const traceUrl = `assets/traces/${encodeURIComponent(t.id)}.json?v=20261209v56`;
    traceCache.url = traceUrl;

    const totalSteps = traceCache.steps.length;
    const isTimeline = traceCache.mode === "timeline";
    const countPill =
      traceCache.status === "ready"
        ? `<span class="raw-trace-pill">${
            isZh ? `共 ${totalSteps} 步` : `${totalSteps} steps`
          }</span>`
        : "";
    const shotFilterBtn =
      traceCache.status === "ready" && isTimeline && traceCache.shotCount > 0
        ? `<button type="button" class="trace-filter-btn" id="btn-shots-only" aria-pressed="${
            traceCache.shotsOnly ? "true" : "false"
          }">▧ ${
            isZh ? `仅看截图 (${traceCache.shotCount})` : `Shots (${traceCache.shotCount})`
          }</button>`
        : "";

    host.innerHTML = `
      <span class="section-kicker">${isZh ? "07 · 具体运行轨迹" : "07 · Detailed Rollout Trace"}</span>
      <h2>${isZh ? "逐步交互与原始轨迹记录" : "Step-by-Step & Raw Trace"}</h2>
      <div class="raw-trace-bar">
        <div class="raw-trace-meta">
          <div class="trace-mode-tabs" role="group" aria-label="${
            isZh ? "轨迹展示视图" : "Trajectory display mode"
          }">
            <button type="button" class="trace-mode-tab" data-trace-mode="timeline" aria-pressed="${
              isTimeline ? "true" : "false"
            }">${isZh ? "具体轨迹" : "Timeline"}</button>
            <button type="button" class="trace-mode-tab" data-trace-mode="raw" aria-pressed="${
              !isTimeline ? "true" : "false"
            }">${isZh ? "原始 JSON" : "Raw JSON"}</button>
          </div>
          ${countPill}
          ${shotFilterBtn}
        </div>
        <div class="raw-trace-actions">
          <button type="button" class="raw-trace-btn" id="btn-copy-trace" ${
            traceCache.status === "ready" ? "" : "disabled"
          }>${isZh ? "复制 JSON" : "Copy JSON"}</button>
          <a class="raw-trace-btn" href="${traceUrl}" download="${e(t.id)}-trace.json">${
            isZh ? "下载" : "Download"
          }</a>
        </div>
      </div>
      <div id="trace-viewport"></div>
    `;

    host.querySelectorAll("[data-trace-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        traceCache.mode = btn.dataset.traceMode;
        renderRawTrace(currentLang());
      });
    });

    const shotsBtn = $("btn-shots-only");
    if (shotsBtn) {
      shotsBtn.addEventListener("click", () => {
        traceCache.shotsOnly = !traceCache.shotsOnly;
        renderRawTrace(currentLang());
      });
    }

    const viewport = $("trace-viewport");
    if (traceCache.status === "error") {
      viewport.innerHTML = `<div class="trace-scroll"><div class="trace-loading">${
        isZh
          ? "暂无法加载轨迹数据，请刷新页面重试。"
          : "Unable to load trajectory data."
      }</div></div>`;
    } else if (traceCache.status !== "ready") {
      viewport.innerHTML = `<div class="trace-scroll"><div class="trace-loading">${
        isZh ? "正在加载运行轨迹…" : "Loading trajectory…"
      }</div></div>`;
      if (traceCache.status === "idle") {
        traceCache.status = "loading";
        fetch(traceUrl)
          .then((res) => {
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            return res.text();
          })
          .then((txt) => {
            traceCache.text = txt;
            traceCache.kb = Math.max(1, Math.round(txt.length / 1024));
            try {
              const parsed = JSON.parse(txt);
              traceCache.steps = Array.isArray(parsed.steps)
                ? parsed.steps
                : [];
              traceCache.shotCount = SHOW_TRACE_SCREENSHOTS
                ? traceCache.steps.filter(
                    (s) => Array.isArray(s.images) && s.images.length > 0,
                  ).length
                : 0;
            } catch {
              traceCache.steps = [];
              traceCache.shotCount = 0;
            }
            traceCache.status = "ready";
            renderRawTrace(currentLang());
          })
          .catch(() => {
            traceCache.status = "error";
            renderRawTrace(currentLang());
          });
      }
    } else if (!isTimeline) {
      viewport.innerHTML = `<pre class="raw-trace-box" id="raw-trace-pre" tabindex="0"></pre>`;
      $("raw-trace-pre").textContent = traceCache.text;
    } else {
      const lastIdx = traceCache.steps.length - 1;
      const rows = traceCache.steps
        .map((st, idx) => {
          const shots = SHOW_TRACE_SCREENSHOTS ? st.images?.length || 0 : 0;
          if (traceCache.shotsOnly && !shots) return "";
          const isUser = st.source === "user";
          const isEnd = idx === lastIdx;
          const clock = fmtTraceClock(st.timestamp);
          const fn = st.tool_calls?.[0]?.function_name || "";
          const roleBadge = fn
            ? `<span class="trace-ep-tool">${e(fn)}</span>`
            : `<span class="trace-ep-role ${isUser ? "user" : "agent"}">${
                isUser
                  ? isZh
                    ? "用户"
                    : "User"
                  : isZh
                    ? "Agent"
                    : "Agent"
              }</span>`;
          const shotPill = shots
            ? `<span class="trace-ep-shot">▧ ${shots}</span>`
            : "";
          const sum = stepOneLine(st);
          const stepNum = st.step_id ?? idx + 1;
          return `<div class="trace-ep${isUser ? " is-user" : ""}${
            isEnd ? " is-end" : ""
          }"><div class="trace-dot"></div><div class="trace-ep-card" data-tidx="${idx}" data-loaded="false"><button type="button" class="trace-ep-h" aria-expanded="false"><span class="trace-ep-n">#${stepNum}</span>${
            clock ? `<span class="trace-ep-clock">${e(clock)}</span>` : ""
          }${roleBadge}${shotPill}<span class="trace-ep-sum">${e(sum)}</span><span class="trace-ep-chev">▶</span></button><div class="trace-ep-b"></div></div></div>`;
        })
        .join("");

      viewport.innerHTML = `<div class="trace-scroll" tabindex="0" aria-label="${
        isZh ? "可上下滚动的具体运行轨迹" : "Scrollable trajectory timeline"
      }"><div class="trace-tl">${rows}</div></div>`;

      viewport.querySelectorAll(".trace-ep-h").forEach((btn) => {
        btn.addEventListener("click", () => {
          const card = btn.parentElement;
          const opened = card.classList.toggle("open");
          btn.setAttribute("aria-expanded", String(opened));
          if (opened && card.dataset.loaded !== "true") {
            const idx = Number(card.dataset.tidx);
            const st = traceCache.steps[idx];
            const bodyEl = card.querySelector(".trace-ep-b");
            bodyEl.innerHTML = buildStepBodyHTML(st, isZh);
            bodyEl.querySelectorAll(".trace-shot").forEach((shotBtn) => {
              shotBtn.addEventListener("click", () => {
                openLightbox(shotBtn.dataset.shotSrc, shotBtn.dataset.shotCap);
              });
            });
            card.dataset.loaded = "true";
          }
        });
      });
    }

    const copyBtn = $("btn-copy-trace");
    if (copyBtn && traceCache.status === "ready") {
      copyBtn.addEventListener("click", () => {
        const done = () => {
          copyBtn.textContent = isZh ? "已复制 ✓" : "Copied ✓";
          setTimeout(() => {
            copyBtn.textContent = isZh ? "复制 JSON" : "Copy JSON";
          }, 1600);
        };
        if (navigator.clipboard?.writeText) {
          navigator.clipboard
            .writeText(traceCache.text)
            .then(done)
            .catch(() => {});
        }
      });
    }
  }

  render();
  document.addEventListener("lw:languagechange", render);
})();
