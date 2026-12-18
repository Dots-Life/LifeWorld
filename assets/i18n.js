/* Local, reversible bilingual rendering. Exact source strings are the catalog keys.
   Renderers explicitly translate their own updates; no polling or mutation observer. */
(function () {
  "use strict";
  const normalize = (s) =>
    String(s ?? "")
      .replace(/\s+/g, " ")
      .trim();
  let language = "en";
  try {
    if (localStorage.getItem("lifeworld.language") === "zh") language = "zh";
  } catch {}
  const originals = new WeakMap(),
    attributeOriginals = new WeakMap();
  const english = Object.assign(
    {},
    window.LW_TASK_TRANSLATIONS?.english || {},
    {
      用户的原始委托: "The person’s original request",
      温: "W",
      程: "C",
      陆: "L",
    },
  );
  const chinese = Object.assign(
    {},
    window.LW_STATIC_ZH || {},
    window.LW_DYNAMIC_ZH || {},
    window.LW_TASK_TRANSLATIONS?.text || {},
  );
  const tasks = window.LW_TASK_TRANSLATIONS?.tasks || {};
  for (const t of window.LW_DATA?.tasks || []) {
    const locale = tasks[t.id];
    if (!locale) continue;
    chinese[t.title] = locale.title_zh;
    chinese[t.summary] = locale.summary_zh;
    if (t.instruction_zh && locale.instruction_en) {
      english[normalize(t.instruction_zh)] = locale.instruction_en;
      chinese[normalize(locale.instruction_en)] = t.instruction_zh;
    }
  }
  const zh = new Map(
    Object.entries(chinese).map(([a, b]) => [normalize(a), b]),
  );
  const en = new Map(
    Object.entries(english).map(([a, b]) => [normalize(a), b]),
  );
  // Recover explicit localized writes (e.g. ARIA labels) without losing their source.
  for (const [original, translated] of zh) {
    const key = normalize(translated);
    if (!en.has(key)) en.set(key, original);
  }
  const missing = new Set();
  const skip =
    /^(LifeWorld|lifeworld-en|WebHarbor|WebsiteBench|OSWorld|Claude Code|Codex|OpenCode|OpenHands|OpenClaw|DeepSeek Harness|USD|CNY|NPC|Agent|GUI|PDF|API|SFT|\d[\d\s.,:×%/–—+-]*|[✳✉▷Ⅱ✓◷▦=≠→·/]+)$/;
  function sourceText(s) {
    const key = normalize(s);
    return en.get(key) || key;
  }
  function t(input, lang = language, depth = 0) {
    const source = normalize(input),
      canonical = normalize(sourceText(source));
    if (lang === "en") {
      if (en.has(source)) return en.get(source);
      if (source.includes(" · "))
        return source
          .split(" · ")
          .map((x) => en.get(x) || x)
          .join(" · ");
      return source;
    }
    if (zh.has(canonical)) return zh.get(canonical);
    if (zh.has(source)) return zh.get(source);
    if (depth < 4 && window.LW_I18N_PATTERNS) {
      for (const [pattern, replace] of window.LW_I18N_PATTERNS) {
        const match = canonical.match(pattern);
        if (match) return replace(match, (x) => t(x, lang, depth + 1));
      }
    }
    if (canonical.includes(" · ") && depth < 4)
      return canonical
        .split(" · ")
        .map((x) => t(x, lang, depth + 1))
        .join(" · ");
    if (canonical.includes(" — LifeWorld"))
      return (
        t(canonical.replace(" — LifeWorld", ""), lang, depth + 1) +
        " — LifeWorld"
      );
    if (
      /[A-Za-z]{2}/.test(canonical) &&
      !skip.test(canonical) &&
      !/^[-a-z0-9]+\.(cn|pdf|png)$/.test(canonical) &&
      !canonical.includes("@")
    )
      missing.add(canonical);
    return source;
  }
  function textNode(node) {
    const raw = node.nodeValue;
    if (!raw || !normalize(raw)) return;
    const prev = originals.get(node),
      source = prev && raw === prev.last ? prev.source : raw;
    const value = t(source);
    const lead = source.match(/^\s*/)[0],
      trail = source.match(/\s*$/)[0];
    const translated = lead + value + trail;
    if (raw !== translated) node.nodeValue = translated;
    originals.set(node, { source, last: translated });
  }
  const attributes = [
    "aria-label",
    "aria-description",
    "title",
    "alt",
    "placeholder",
  ];
  function translate(root = document) {
    if (!root) return;
    const el = root.nodeType === 9 ? root.documentElement : root;
    if (el.nodeType === 3) {
      textNode(el);
      return;
    }
    if (el.nodeType !== 1 || el.closest("[data-i18n-skip]")) return;
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, {
      acceptNode: (n) =>
        n.parentElement?.closest("script,style,noscript,[data-i18n-skip]")
          ? NodeFilter.FILTER_REJECT
          : NodeFilter.FILTER_ACCEPT,
    });
    let node;
    while ((node = walker.nextNode())) textNode(node);
    const all = [
      el,
      ...el.querySelectorAll(
        '[aria-label],[aria-description],[title],[alt],[placeholder],meta[name="description"]',
      ),
    ];
    for (const item of all) {
      if (item.closest("[data-i18n-skip]")) continue;
      let records = attributeOriginals.get(item);
      if (!records) {
        records = {};
        attributeOriginals.set(item, records);
      }
      const names = item.matches('meta[name="description"]')
        ? [...attributes, "content"]
        : attributes;
      for (const name of names) {
        if (!item.hasAttribute(name)) continue;
        const raw = item.getAttribute(name),
          prev = records[name],
          source = prev && raw === prev.last ? prev.source : raw;
        const value = t(source);
        if (raw !== value) item.setAttribute(name, value);
        records[name] = { source, last: value };
      }
    }
  }
  function set(target, source) {
    const element =
      typeof target === "string" ? document.getElementById(target) : target;
    if (!element) return;
    const value = t(source);
    if (element.textContent !== value) element.textContent = value;
    if (element.firstChild?.nodeType === 3)
      originals.set(element.firstChild, {
        source: String(source),
        last: value,
      });
  }
  function apply(lang) {
    language = lang === "zh" ? "zh" : "en";
    document.documentElement.lang = language === "zh" ? "zh-CN" : "en";
    try {
      localStorage.setItem("lifeworld.language", language);
    } catch {}
    translate(document);
    document
      .querySelectorAll("[data-language]")
      .forEach((b) =>
        b.setAttribute("aria-pressed", String(b.dataset.language === language)),
      );
    document
      .querySelectorAll("#cn-note")
      .forEach((n) => (n.lang = language === "zh" ? "zh-CN" : "en"));
    document.dispatchEvent(
      new CustomEvent("lw:languagechange", { detail: { language } }),
    );
    requestAnimationFrame(() => window.dispatchEvent(new Event("resize")));
  }
  window.LW_I18N = {
    t,
    set,
    translate,
    setLanguage: apply,
    get language() {
      return language;
    },
    get missing() {
      return [...missing];
    },
    clearMissing: () => missing.clear(),
  };
  document.documentElement.lang = language === "zh" ? "zh-CN" : "en";
  if (document.readyState === "loading")
    document.addEventListener("DOMContentLoaded", () => apply(language), {
      once: true,
    });
  else apply(language);
})();
