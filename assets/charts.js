/* Transparent, selectable data views; all aggregates are computed from task rows. */
(function () {
  "use strict";
  const D = window.LW_DATA,
    { escape: e, icon } = window.LW,
    $ = (id) => document.getElementById(id);
  const fmt = (v) => (Array.isArray(v) ? v.join("–") : String(v));
  window.LW.scoreHTML = (t) =>
    `<div class="score-bar"><div style="width:${t.scoring.deterministic}%">${t.scoring.deterministic}</div><div style="width:${t.scoring.llm}%">${t.scoring.llm}</div></div><div class="score-key"><div><span class="legend-swatch teal"></span><strong>World-state checks</strong><p>Records, actions and outcomes.</p></div><div><span class="legend-swatch violet"></span><strong>Model judgment</strong><p>Interpretation and communication.</p></div></div><div class="hard-rule-row"><span class="small-icon">${icon("hand")}</span><p><strong>${t.scoring.hard_rule} hard rules</strong><span>Separate checks can deduct points, cap the total or invalidate an outcome.</span></p></div>`;
  window.LW.formatScore = fmt;
  if (!$("coverage-plot")) return;
  const coverage = {
    windows: [
      "How much world time does each task allow?",
      "Each bar is one task, ordered by window length. Select a bar for its exact value. These are deadlines, not active working hours.",
    ],
    difficulty: [
      "How many kinds of requirement does each task score?",
      "Designed challenge breadth: count of scored capability dimensions per task. This is not a measured difficulty rating.",
    ],
    capabilities: [
      "Which capabilities does the sample emphasize?",
      "Each count is the number of tasks with that scoring focus. A task can contribute to several rows.",
    ],
    mechanisms: [
      "What does the world ask an agent to handle?",
      "Each count is the number of tasks using that mechanism. This describes content coverage, not success rates.",
    ],
  };
  let chart = "windows";
  function detailTask(t) {
    $("coverage-detail").innerHTML =
      `<div><strong>${e(t.title)} · ${t.window_h} world hours</strong><p>${e(t.summary)}</p></div><a class="button secondary" href="task.html?id=${encodeURIComponent(t.id)}">Inspect task</a>`;
    window.LW_I18N.translate($("coverage-detail"));
  }
  function render() {
    const [title, desc] = coverage[chart];
    $("coverage-title").textContent = title;
    $("coverage-description").textContent = desc;
    document.querySelectorAll("[data-chart]").forEach((b) => {
      const on = b.dataset.chart === chart;
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", String(on));
    });
    if (chart === "windows") {
      const sorted = [...D.tasks].sort(
        (a, b) => a.window_h - b.window_h || a.n - b.n,
      );
      $("coverage-plot").innerHTML =
        `<div class="window-plot-wrap"><div class="window-axis" aria-hidden="true"><span>120 h</span><span>60 h</span><span>0</span></div><div class="window-chart" role="group" aria-label="World-time window for each of the ${D.tasks.length} tasks">${sorted.map((t) => `<button class="window-column" data-id="${t.id}" data-hours="${t.window_h}h" style="--bar:${(t.window_h / 120) * 100}%" aria-label="${e(t.title)}: ${t.window_h} world hours" aria-pressed="false"><i></i><span class="window-dot"></span></button>`).join("")}</div></div><div class="window-ticks"><span>Shortest · 6 hours</span><span>${D.tasks.length} tasks · sorted by window</span><span>Longest · 105 hours</span></div>`;
      const select = (b) => {
        document.querySelectorAll(".window-column").forEach((x) => {
          x.classList.toggle("active", x === b);
          x.setAttribute("aria-pressed", String(x === b));
        });
        detailTask(D.tasks.find((t) => t.id === b.dataset.id));
      };
      document.querySelectorAll(".window-column").forEach((b) => {
        b.addEventListener("click", () => select(b));
        b.addEventListener("focus", () => select(b));
        b.addEventListener("mouseenter", () => select(b));
      });
      select(
        document.querySelector(
          '.window-column[data-id="v13-03-group-dinner-cancel-vs-reschedule"]',
        ) || document.querySelector(".window-column"),
      );
    } else if (chart === "difficulty") {
      const buckets = [
        ...new Set(D.tasks.map((t) => t.capabilities.filter(Boolean).length)),
      ].sort((a, b) => a - b);
      $("coverage-plot").innerHTML = `<div class="breadth-chart">${buckets
        .map((n) => {
          const count = D.tasks.filter(
            (t) => t.capabilities.filter(Boolean).length === n,
          ).length;
          return `<button class="breadth-column" data-breadth="${n}" aria-pressed="false"><strong>${count}</strong><span class="breadth-bar" style="height:${count * 12}px"></span><span>${n} dimensions</span></button>`;
        })
        .join("")}</div>`;
      const select = (b) => {
        const n = Number(b.dataset.breadth),
          tasks = D.tasks.filter(
            (t) => t.capabilities.filter(Boolean).length === n,
          );
        document
          .querySelectorAll("[data-breadth]")
          .forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
        $("coverage-detail").innerHTML =
          `<div><strong>${tasks.length} tasks score ${n} capability dimensions</strong><p>${tasks
            .slice(0, 3)
            .map((t) => e(t.title))
            .join(
              " · ",
            )}. Breadth alone does not determine model difficulty.</p></div><a class="button secondary" href="tasks.html">Explore tasks</a>`;
        window.LW_I18N.translate($("coverage-detail"));
      };
      document
        .querySelectorAll("[data-breadth]")
        .forEach((b) => b.addEventListener("click", () => select(b)));
      select(document.querySelector("[data-breadth]"));
    } else {
      const rows = D[chart]
        .map((c, i) => ({
          ...c,
          i,
          count: D.tasks.filter((t) => t[chart][i]).length,
        }))
        .sort((a, b) => b.count - a.count || a.i - b.i);
      $("coverage-plot").innerHTML =
        `<div class="coverage-bars">${rows.map((c) => `<button class="coverage-row" data-index="${c.i}" aria-pressed="false"><span class="bar-name">${e(c.name_en)}</span><span class="bar-track" aria-hidden="true"><i style="--bar:${(c.count / D.tasks.length) * 100}%"></i></span><span class="bar-value">${c.count}/${D.tasks.length}</span></button>`).join("")}</div>`;
      const select = (b) => {
        const i = Number(b.dataset.index),
          c = D[chart][i],
          tasks = D.tasks.filter((t) => t[chart][i]);
        document.querySelectorAll(".coverage-row").forEach((x) => {
          x.classList.toggle("active", x === b);
          x.setAttribute("aria-pressed", String(x === b));
        });
        const query =
          chart === "capabilities" ? `cap=${c.code}` : `mechanism=${i}`;
        $("coverage-detail").innerHTML =
          `<div><strong>${e(c.name_en)} · ${tasks.length} tasks</strong><p>Examples: ${tasks
            .slice(0, 3)
            .map((t) => e(t.title))
            .join(
              " · ",
            )}.</p></div><a class="button secondary" href="tasks.html?${query}">Browse these tasks</a>`;
        window.LW_I18N.translate($("coverage-detail"));
      };
      document
        .querySelectorAll(".coverage-row")
        .forEach((b) => b.addEventListener("click", () => select(b)));
      select(document.querySelector(".coverage-row"));
    }
  }
  document.querySelectorAll("[data-chart]").forEach((b) =>
    b.addEventListener("click", () => {
      chart = b.dataset.chart;
      render();
      window.LW_I18N.translate($("sample"));
    }),
  );
  render();
  if ($("reward-distribution")) {
    $("reward-distribution").innerHTML = D.tasks
      .map(
        (t) =>
          `<button data-reward-task="${t.id}" aria-label="${e(t.title)}: ${t.scoring.deterministic} state-check points, ${t.scoring.llm} judgment points"><span style="height:${t.scoring.llm}%"></span><i style="height:${t.scoring.deterministic}%"></i></button>`,
      )
      .join("");
    document.querySelectorAll("[data-reward-task]").forEach((b) =>
      b.addEventListener("click", () => {
        $("score-task").value = b.dataset.rewardTask;
        scoring();
      }),
    );
  }
  if ($("score-task")) {
    $("score-task").innerHTML = D.tasks
      .map((t) => `<option value="${t.id}">${e(t.title)}</option>`)
      .join("");
    $("score-task").value = "v13-03-group-dinner-cancel-vs-reschedule";
    function scoring() {
      const t = D.tasks.find((t) => t.id === $("score-task").value);
      $("score-summary").textContent = t.summary;
      document
        .querySelectorAll("[data-reward-task]")
        .forEach((b) =>
          b.setAttribute("aria-pressed", String(b.dataset.rewardTask === t.id)),
        );
      $("score-link").href = "task.html?id=" + encodeURIComponent(t.id);
      $("score-bar").innerHTML =
        `<div style="width:${t.scoring.deterministic}%">${t.scoring.deterministic} points</div><div style="width:${t.scoring.llm}%">${t.scoring.llm}</div>`;
      $("score-bar").setAttribute(
        "aria-label",
        `${t.scoring.deterministic} points from world-state checks, ${t.scoring.llm} points from model judgment`,
      );
      $("rule-count").textContent =
        `${t.scoring.hard_rule} task-specific hard rules`;
      window.LW_I18N.translate($("scoring"));
    }
    $("score-task").addEventListener("change", scoring);
    scoring();
  }
})();
