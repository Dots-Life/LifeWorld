(function () {
  "use strict";
  const D = window.LW_DATA,
    { escape: e } = window.LW,
    $ = (id) => document.getElementById(id),
    query = new URLSearchParams(location.search);

  // Build ordered principal list matching README Public Task Suite table
  const principalOrder = [
    "Hannah Mercer",
    "Elena Morales",
    "Dr. Priya Nair",
    "Owen Gallagher",
    "Claire Donovan",
    "Marcus Chen",
  ];
  const principals = principalOrder
    .map((name) => {
      const items = D.tasks.filter((t) => t.persona === name);
      if (!items.length) return null;
      return {
        name,
        city: items[0].city,
        count: items.length,
      };
    })
    .filter(Boolean);

  const initialCap = query.get("cap"),
    initialPersona = query.get("persona"),
    m = query.has("mechanism") ? Number(query.get("mechanism")) : null;
  const state = {
    cap: D.capabilities.some((c) => c.code === initialCap) ? initialCap : null,
    persona: principals.some((p) => p.name === initialPersona)
      ? initialPersona
      : null,
    mechanism:
      Number.isInteger(m) && m >= 0 && m < D.mechanisms.length ? m : null,
    search: "",
    sort: "original",
  };

  if ($("persona-filters")) {
    $("persona-filters").innerHTML = principals
      .map(
        (p) =>
          `<button class="filter-chip persona-chip" data-persona="${e(p.name)}" aria-pressed="false"><span>${e(p.name)} · ${e(p.city)}</span><em data-i18n-skip>${p.count}</em></button>`,
      )
      .join("");
  }

  $("mech-filters").innerHTML = D.mechanisms
    .map(
      (x, idx) =>
        `<button class="filter-chip" data-mech="${idx}" aria-pressed="false">${e(x.name_en)}</button>`,
    )
    .join("");

  const card = (t) => {
    const mechCount = t.mechanisms.filter(Boolean).length;
    return `<a class="task-card" href="task.html?id=${encodeURIComponent(t.id)}"><div class="task-card-top"><span>SCENARIO ${String(t.n).padStart(2, "0")}</span><span>${t.window_h} world hours</span></div><h3>${e(t.title)}</h3><div class="task-card-persona">${e(t.persona)} · ${e(t.city)}</div><p class="task-card-summary">${e(t.summary)}</p><div class="feature-tags">${D.capabilities
      .filter((c, i) => t.capabilities[i])
      .slice(0, 4)
      .map((c) => `<span class="tag">${e(c.short_en)}</span>`)
      .join(
        "",
      )}</div><div class="task-card-meta task-card-meta-split"><span>${mechCount} world mechanisms</span><span class="card-trace-cta">Replay trajectory →</span></div></a>`;
  };

  function render() {
    let list = D.tasks.filter(
      (t) =>
        (!state.persona || t.persona === state.persona) &&
        (!state.cap ||
          t.capabilities[
            D.capabilities.findIndex((c) => c.code === state.cap)
          ]) &&
        (state.mechanism === null || t.mechanisms[state.mechanism]) &&
        (!state.search ||
          [
            t.title,
            t.summary,
            t.persona,
            t.city,
            t.task_cn,
            t.id,
            window.LW_I18N.t(t.title),
            window.LW_I18N.t(t.summary),
            window.LW_I18N.t(t.persona),
            window.LW_I18N.t(t.city),
          ]
            .join(" ")
            .toLowerCase()
            .includes(state.search.toLowerCase())),
    );
    if (state.sort === "short") list.sort((a, b) => a.window_h - b.window_h);
    if (state.sort === "long") list.sort((a, b) => b.window_h - a.window_h);
    if (state.sort === "title")
      list.sort((a, b) =>
        window.LW_I18N.t(a.title).localeCompare(
          window.LW_I18N.t(b.title),
          window.LW_I18N.language === "zh" ? "zh-CN" : "en",
        ),
      );
    $("task-grid").innerHTML = list.length
      ? list.map(card).join("")
      : '<div class="empty-state">No scenarios match. Try a broader search or clear the filters.</div>';

    const suffixParts = [];
    if (state.persona) {
      const p = principals.find((x) => x.name === state.persona);
      suffixParts.push(p ? `${p.name} (${p.city})` : state.persona);
    }
    if (state.mechanism !== null) {
      suffixParts.push(D.mechanisms[state.mechanism].name_en);
    } else if (state.cap) {
      suffixParts.push(
        D.capabilities.find((c) => c.code === state.cap)?.name_en || state.cap,
      );
    }
    const baseCount = `${list.length} of ${D.tasks.length} scenarios`;
    $("filter-count").textContent = suffixParts.length
      ? [baseCount, ...suffixParts].join(" · ")
      : baseCount;

    $("filter-reset").hidden =
      !state.persona && !state.cap && state.mechanism === null && !state.search;

    document.querySelectorAll("[data-persona]").forEach((b) => {
      const on = b.dataset.persona === state.persona;
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", String(on));
    });
    document.querySelectorAll("[data-mech]").forEach((b) => {
      const on = Number(b.dataset.mech) === state.mechanism;
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", String(on));
    });

    const q = new URLSearchParams();
    if (state.persona) q.set("persona", state.persona);
    if (state.cap) q.set("cap", state.cap);
    if (state.mechanism !== null) q.set("mechanism", state.mechanism);
    history.replaceState(null, "", location.pathname + (q.size ? "?" + q : ""));
    window.LW_I18N.translate(document.querySelector(".gallery-layout"));
  }

  document.querySelectorAll("[data-persona]").forEach((b) =>
    b.addEventListener("click", () => {
      const name = b.dataset.persona;
      state.persona = state.persona === name ? null : name;
      render();
    }),
  );
  document.querySelectorAll("[data-mech]").forEach((b) =>
    b.addEventListener("click", () => {
      const idx = Number(b.dataset.mech);
      state.mechanism = state.mechanism === idx ? null : idx;
      render();
    }),
  );
  $("task-search").addEventListener("input", (ev) => {
    state.search = ev.target.value;
    render();
  });
  $("task-sort").addEventListener("change", (ev) => {
    state.sort = ev.target.value;
    render();
  });
  $("filter-reset").addEventListener("click", () => {
    state.persona = null;
    state.cap = null;
    state.mechanism = null;
    state.search = "";
    $("task-search").value = "";
    render();
  });
  document.addEventListener("lw:languagechange", render);
  render();
})();
