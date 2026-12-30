const state = {
  range: "today",
  trendRange: "7d",
  perfRange: "30d",
  perfGranularity: "day",
  upstreamSort: "errors",
  startDate: "",
  endDate: "",
  retentionDays: 180,
  granularity: "day",
  metric: "tokens",
  provider: "",
  model: "",
  tokenLabel: "",
  currency: "CNY",
  modelsData: null,
  lastSummary: null,
  lastTs: null,
  lastModels: null,
  lastPerf: null,
  lastUpstream: null,
  lastQuotas: null,
  recentPage: 1,
  recentPageSize: 50,
  recentProvider: "",
  recentResult: "",
  recentRequestId: "",
  detailEventId: "",
  detailData: null,
  detailPayloads: {},
  lastDaily: null,
  lastStorage: null,
  lastRecent: null,
  lastUpdated: null,
};
let trendChart = null;
let perfLatencyChart = null;
let perfQualityChart = null;
let pieChart = null;
let dateRangePicker = null;
let dateBoundsKey = "";
const RANGE_DAYS = { today: 1, "7d": 7, "30d": 30, "90d": 90, "180d": 180 };
const LINE_METRICS = new Set(["duration", "ttft", "success_rate", "cache_hit_rate"]);
const RATE_METRICS = new Set(["success_rate", "cache_hit_rate"]);
const USAGE_METRICS = new Set(["tokens", "requests", "cost"]);
const LANG_KEY = "llm-gateway-lang";
const I18N = window.LLM_GATEWAY_DASHBOARD_I18N;
const PALETTE_LIGHT = ["#2563eb","#10b981","#f59e0b","#8b5cf6","#ec4899","#06b6d4","#94a3b8","#ef4444","#14b8a6"];
const PALETTE_DARK = ["#6ea0ff","#4ade80","#fbbf24","#a78bfa","#f472b6","#22d3ee","#94a3b8","#f87171","#2dd4bf"];
const THEME_KEY = "llm-gateway-theme";
const $ = (id) => document.getElementById(id);
let currentLang = document.documentElement.dataset.lang === "en" ? "en" : "zh";
function t(key, vars) {
  const table = I18N[currentLang] || I18N.zh;
  let text = table[key] ?? I18N.zh[key] ?? key;
  if (vars) {
    for (const [name, value] of Object.entries(vars)) {
      text = text.split(`{${name}}`).join(String(value));
    }
  }
  return text;
}
function metricLabel(metric) {
  return t("metric." + metric);
}
function datePickerLocale() {
  return DATE_PICKER_LOCALES[currentLang] || DATE_PICKER_LOCALES.zh;
}
function applyStaticI18n() {
  document.querySelectorAll("[data-i18n]").forEach((el) => {
    el.textContent = t(el.dataset.i18n);
  });
  document.querySelectorAll("[data-i18n-title]").forEach((el) => {
    el.title = t(el.dataset.i18nTitle);
  });
  document.querySelectorAll("[data-i18n-aria-label]").forEach((el) => {
    el.setAttribute("aria-label", t(el.dataset.i18nAriaLabel));
  });
  document.querySelectorAll("[data-i18n-placeholder]").forEach((el) => {
    el.placeholder = t(el.dataset.i18nPlaceholder);
  });
  translateStaticSelects();
}
function translateStaticSelects() {
  const metricSel = $("metricSel");
  if (metricSel) {
    Array.from(metricSel.options).forEach((opt) => {
      opt.textContent = metricLabel(opt.value);
    });
  }
  const granSel = $("granularitySel");
  if (granSel) {
    Array.from(granSel.options).forEach((opt) => {
      opt.textContent = t(opt.value === "month" ? "gran.month" : "gran.day");
    });
  }
  const recentResultSel = $("recentResultSel");
  if (recentResultSel) {
    Array.from(recentResultSel.options).forEach((opt) => {
      opt.textContent = opt.value === "ok"
        ? t("recent.ok")
        : opt.value === "error"
          ? t("recent.error")
          : t("recent.allResults");
    });
  }
  const staticPlaceholders = [
    ["providerSel", "filter.allProviders"],
    ["recentProviderSel", "filter.allProviders"],
    ["modelSel", "filter.allModels"],
    ["tokenSel", "filter.allTokens"],
  ];
  staticPlaceholders.forEach(([id, key]) => {
    const sel = $(id);
    if (sel && sel.options.length === 1 && sel.options[0].value === "") {
      sel.options[0].textContent = t(key);
    }
  });
}
function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}
function themeName() {
  return document.documentElement.dataset.theme === "dark" ? "dark" : "light";
}
function chartPalette() {
  return themeName() === "dark" ? PALETTE_DARK : PALETTE_LIGHT;
}
function syncThemeButton() {
  const btn = $("themeToggle");
  if (!btn) return;
  const dark = themeName() === "dark";
  const label = dark ? t("themeLight") : t("themeDark");
  btn.title = label;
  btn.setAttribute("aria-label", label);
}
function syncLangButton() {
  const seg = $("langSeg");
  if (seg) {
    const label = t("langLabel");
    seg.title = label;
    seg.setAttribute("aria-label", label);
  }
  document.querySelectorAll("#langSeg button").forEach((btn) => {
    const active = btn.dataset.lang === currentLang;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-pressed", String(active));
  });
}
function setTheme(theme) {
  document.documentElement.dataset.theme = theme;
  try { localStorage.setItem(THEME_KEY, theme); } catch (_) {}
  syncThemeButton();
}
function toggleTheme() {
  setTheme(themeName() === "dark" ? "light" : "dark");
  if (state.lastQuotas && state.lastSummary) {
    renderQuotas(state.lastQuotas, state.lastSummary);
  }
  if (state.lastTs) renderTimeseries(state.lastTs);
  if (state.lastPerf) renderPerformance(state.lastPerf);
  if (state.lastModels && state.lastSummary) {
    renderModels(state.lastModels, state.lastSummary, state.lastTs);
  }
}

function esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, (c) => ({
    "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"
  }[c]));
}
function trimFixed(value, digits) {
  return Number(value.toFixed(digits)).toString();
}
function fmtNum(n) {
  n = Number(n || 0);
  const abs = Math.abs(n);
  if (currentLang === "zh") {
    if (abs >= 1e8) return trimFixed(n / 1e8, 2) + "亿";
    if (abs >= 1e4) return trimFixed(n / 1e4, 1) + "万";
  } else {
    if (abs >= 1e9) return trimFixed(n / 1e9, 2) + "B";
    if (abs >= 1e6) return trimFixed(n / 1e6, 2) + "M";
    if (abs >= 1e3) return trimFixed(n / 1e3, 1) + "K";
  }
  if (!Number.isInteger(n) && n !== 0) return trimFixed(n, 2);
  return String(n);
}
function costSymbol(currency) {
  const c = currency || state.currency || "CNY";
  return c === "USD" ? "$" : c === "CNY" ? "¥" : c + " ";
}
function fmtCostExact(n, currency) {
  n = Number(n || 0);
  const symbol = costSymbol(currency);
  if (n === 0) return symbol + "0";
  return symbol + n.toFixed(8).replace(/0+$/, "").replace(/\.$/, "");
}
function roundPrice(n) {
  const value = Number(n || 0);
  const sign = value < 0 ? -1 : 1;
  return sign * Math.round((Math.abs(value) + Number.EPSILON) * 100) / 100;
}
function fmtCost(n, currency) {
  const symbol = costSymbol(currency);
  return symbol + roundPrice(n).toFixed(2);
}
function metricGroupBy(metric) {
  if (metric === "requests" || metric === "cost") return "provider";
  return "model";
}
function fmtMetricValue(value, metric, currency) {
  if (value === null || value === undefined) return "-";
  const number = Number(value);
  if (metric === "cost") return fmtCost(number, currency);
  if (RATE_METRICS.has(metric)) return `${number.toFixed(2).replace(/\.?0+$/, "")}%`;
  if (metric === "duration" || metric === "ttft") return fmtMs(number);
  return fmtNum(number);
}
function fmtMs(ms) {
  ms = Number(ms || 0);
  if (!ms) return "-";
  if (ms >= 1000) return (ms/1000).toFixed(2) + "s";
  return Math.round(ms) + "ms";
}
function fmtBytes(n) {
  n = Number(n || 0);
  if (n >= 1024 * 1024) return trimFixed(n / (1024 * 1024), 2) + " MB";
  if (n >= 1024) return trimFixed(n / 1024, 1) + " KB";
  return Math.round(n) + " B";
}
function fmtShare(value, total) {
  const pct = total ? Number(value || 0) / Number(total) * 100 : 0;
  return pct > 0 && pct < 0.1 ? "<0.1%" : pct.toFixed(1) + "%";
}
function fmtTime(ts) {
  const d = new Date(Number(ts) * 1000);
  const p = (x) => String(x).padStart(2, "0");
  return `${p(d.getMonth()+1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
function fmtDate(date) {
  const p = (x) => String(x).padStart(2, "0");
  return `${date.getFullYear()}-${p(date.getMonth()+1)}-${p(date.getDate())}`;
}
function dayToDate(day) {
  const [year, month, date] = day.split("-").map(Number);
  return new Date(year, month - 1, date);
}
function shiftDay(day, delta) {
  const date = dayToDate(day);
  date.setDate(date.getDate() + delta);
  return fmtDate(date);
}
function presetRangeDates(range) {
  const today = fmtDate(new Date());
  const days = Math.min(
    RANGE_DAYS[range] || 30,
    Math.max(1, Number(state.retentionDays) || 180)
  );
  return {
    from: shiftDay(today, -(Math.max(1, days) - 1)),
    to: today,
  };
}
function rangeQuery() {
  if (state.range === "custom") {
    return { from: state.startDate, to: state.endDate };
  }
  return { range: state.range };
}
function recentQuery() {
  return {
    ...rangeQuery(),
    provider: state.recentProvider || state.provider,
    result: state.recentResult,
    request_id: state.recentRequestId,
    limit: state.recentPageSize,
    offset: (state.recentPage - 1) * state.recentPageSize,
  };
}
async function fetchRecent() {
  let recent = await getJSON("/api/stats/recent?" + params(recentQuery()));
  const total = Number(recent.total || 0);
  const totalPages = Math.max(1, Math.ceil(total / state.recentPageSize));
  if (state.recentPage > totalPages) {
    state.recentPage = totalPages;
    recent = await getJSON("/api/stats/recent?" + params(recentQuery()));
  }
  return recent;
}
async function loadRecentOnly() {
  try {
    $("recentMeta").textContent = t("loading");
    renderRecent(await fetchRecent());
    const scroll = document.querySelector(".table-scroll-recent");
    if (scroll) scroll.scrollTop = 0;
  } catch (err) {
    $("recentMeta").textContent = t("loadFailed", { message: err.message });
  }
}
function trendQuery() {
  return { range: state.trendRange };
}
function rangeLabel(data) {
  if (!data) return "";
  if (data.range === "custom") {
    return `${data.from || ""} ~ ${data.to || ""}`;
  }
  const key = "range." + data.range;
  return I18N[currentLang][key] ? t(key) : (data.range || "");
}
function badge(status, text) {
  const label = text || (I18N[currentLang]["badge." + status]
    ? t("badge." + status)
    : status);
  return `<span class="badge ${esc(status)}">${esc(label)}</span>`;
}
function outcomeBadge(outcome) {
  if (!outcome) return "-";
  const cls = outcome === "completed" ? "ok"
    : outcome === "incomplete" ? "warning"
    : outcome === "failed" || outcome === "cancelled" ? "blocked" : "";
  const key = "outcome." + outcome;
  const label = I18N[currentLang][key] ? t(key) : outcome;
  return `<span class="badge ${cls}">${esc(label)}</span>`;
}
const TOKEN_SEVERITY_LEVELS = [
  { threshold: 600000, className: "token-critical" },
  { threshold: 400000, className: "token-high" },
  { threshold: 200000, className: "token-elevated" },
];
function tokenSeverity(event) {
  const total = Number(
    event.total_tokens
      || (Number(event.input_tokens || 0) + Number(event.output_tokens || 0))
      || 0
  );
  if (!total) return null;
  const level = TOKEN_SEVERITY_LEVELS.find((item) => total >= item.threshold);
  return level ? { ...level, total } : null;
}
function tokenValueHtml(event, value) {
  const text = esc(fmtNum(value));
  const level = tokenSeverity(event);
  if (!level) return text;
  const title = t("tokens.severityTitle", {
    total: fmtNum(level.total),
    threshold: fmtNum(level.threshold),
  });
  return `<span class="token-value ${level.className}" title="${esc(title)}">${text}</span>`;
}
function tokenLabelText(label) {
  const key = "token." + label;
  return I18N[currentLang][key] ? t(key) : (label || "-");
}
function adapterLabel(name) {
  if (name === "responses_via_chat_v1") return t("adapter.responsesViaChat");
  return name || "-";
}
function seriesLabel(name) {
  if (name === "未缓存输入") return t("quota.uncachedInput");
  if (name === "缓存命中") return t("quota.cachedInput");
  if (name === "输出") return t("quota.output");
  if (name === "other") return t("common.other");
  return name || "-";
}
async function getJSON(url) {
  const res = await fetch(url, { cache: "no-store" });
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  return res.json();
}

function params(extra) {
  const p = new URLSearchParams();
  if (state.provider) p.set("provider", state.provider);
  if (state.model) p.set("model", state.model);
  if (state.tokenLabel) p.set("token_label", state.tokenLabel);
  for (const [k, v] of Object.entries(extra || {})) {
    if (v !== undefined && v !== null && v !== "") p.set(k, v);
  }
  return p.toString();
}

function updateRangeUI() {
  const custom = state.range === "custom";
  $("dateRange").classList.toggle("active", custom);
  $("rangeSeg").querySelectorAll("button").forEach((b) => {
    b.classList.toggle("active", !custom && b.dataset.range === state.range);
  });
}

function updateDateBounds() {
  if (!dateRangePicker) return;
  const today = new Date();
  const days = Math.max(1, Number(state.retentionDays) || 180);
  const minDate = new Date(
    today.getFullYear(), today.getMonth(), today.getDate() - (days - 1)
  );
  const maxDate = new Date(
    today.getFullYear(), today.getMonth(), today.getDate()
  );
  const key = `${fmtDate(minDate)}:${fmtDate(maxDate)}`;
  if (key === dateBoundsKey) return;
  dateBoundsKey = key;
  dateRangePicker.update({ minDate, maxDate }, { silent: true });
}

function syncDateRange(from, to) {
  if (!from || !to) return;
  if (!dateRangePicker) {
    $("dateRangeInput").value = `${from} ~ ${to}`;
    return;
  }
  dateRangePicker.clear({ silent: true });
  dateRangePicker.selectDate(
    [dayToDate(from), dayToDate(to)],
    { silent: true }
  );
}

function applyCustomDateRange(from, to) {
  if (!from || !to) return;
  if (from > to) [from, to] = [to, from];
  state.range = "custom";
  state.startDate = from;
  state.endDate = to;
  state.recentPage = 1;
  updateRangeUI();
  loadAll();
}

function initDateRangePicker() {
  if (typeof AirDatepicker === "undefined") return;
  const picker = new AirDatepicker("#dateRangeInput", {
    range: true,
    toggleSelected: false,
    locale: datePickerLocale(),
    navTitles: {
      days: (dp) => {
        const year = dp.viewDate.getFullYear();
        const month = dp.viewDate.getMonth();
        if (currentLang === "zh") return `${year}年 ${month + 1}月`;
        return `${datePickerLocale().months[month]} ${year}`;
      },
    },
    multipleDatesSeparator: " ~ ",
    position: "bottom left",
    offset: 8,
    autoClose: false,
    buttons: false,
    onSelect: () => {
      const dates = picker.selectedDates || [];
      if (dates.length < 2) return;
      applyCustomDateRange(fmtDate(dates[0]), fmtDate(dates[1]));
      picker.hide();
    },
    onHide: () => {
      if (dateRangePicker !== picker) return;
      const dates = picker.selectedDates || [];
      if (dates.length !== 1) return;
      const day = fmtDate(dates[0]);
      syncDateRange(day, day);
      applyCustomDateRange(day, day);
    },
  });
  dateRangePicker = picker;
  updateDateBounds();
  const initial = presetRangeDates(state.range);
  syncDateRange(initial.from, initial.to);
}

function rebuildDateRangePicker() {
  if (typeof AirDatepicker === "undefined") return;
  let from;
  let to;
  if (state.range === "custom" && state.startDate && state.endDate) {
    from = state.startDate;
    to = state.endDate;
  } else {
    const preset = presetRangeDates(state.range);
    from = preset.from;
    to = preset.to;
  }
  if (dateRangePicker && typeof dateRangePicker.destroy === "function") {
    dateRangePicker.destroy();
  }
  dateRangePicker = null;
  dateBoundsKey = "";
  initDateRangePicker();
  syncDateRange(from, to);
}

function fetchPerformance() {
  const base = {
    range: state.perfRange,
    granularity: state.perfGranularity,
    group_by: "provider",
  };
  return Promise.all([
    getJSON("/api/stats/timeseries?" + params({ ...base, metric: "duration" })),
    getJSON("/api/stats/timeseries?" + params({ ...base, metric: "ttft" })),
    getJSON("/api/stats/timeseries?" + params({ ...base, metric: "success_rate" })),
    getJSON("/api/stats/timeseries?" + params({ ...base, metric: "cache_hit_rate" })),
  ]).then(([duration, ttft, success_rate, cache_hit_rate]) => ({
    duration,
    ttft,
    success_rate,
    cache_hit_rate,
  }));
}

function fetchUpstreamErrors() {
  return getJSON("/api/stats/upstream-errors?" + params({
    ...rangeQuery(),
    granularity: "auto",
  }));
}

async function loadPerformance() {
  try {
    const perf = await fetchPerformance();
    state.lastPerf = perf;
    renderPerformance(perf);
  } catch (err) {
    $("perfMeta").textContent = t("loadFailed", { message: err.message });
  }
}

async function loadAll({ refreshRecent = true } = {}) {
  $("subtitle").textContent = t("loading");
  try {
    const query = rangeQuery();
    const recentOpen = Boolean($("recentCard") && $("recentCard").open);
    const [summary, quotas, ts, models, daily, storage, recent, perf, upstream] = await Promise.all([
      getJSON("/api/stats/summary?" + params(query)),
      getJSON("/api/stats/quotas"),
      getJSON("/api/stats/timeseries?" + params({
        ...trendQuery(),
        granularity: state.granularity,
        metric: state.metric,
        group_by: metricGroupBy(state.metric),
      })),
      getJSON("/api/stats/models?" + params(query)),
      getJSON("/api/stats/daily?" + params(query)),
      getJSON("/api/stats/storage").catch(() => null),
      refreshRecent && recentOpen ? fetchRecent() : Promise.resolve(null),
      fetchPerformance().catch(() => null),
      fetchUpstreamErrors().catch(() => null),
    ]);
    state.currency = summary.currency || "CNY";
    if (summary.retention_days) {
      state.retentionDays =
        Number(summary.retention_days) || state.retentionDays;
    }
    updateDateBounds();
    if (summary.from && summary.to) {
      if (state.range === "custom") {
        if (summary.from !== state.startDate || summary.to !== state.endDate) {
          state.startDate = summary.from;
          state.endDate = summary.to;
          syncDateRange(summary.from, summary.to);
        }
      } else if (
        !(dateRangePicker && dateRangePicker.visible) &&
        $("dateRangeInput").value !== `${summary.from} ~ ${summary.to}`
      ) {
        syncDateRange(summary.from, summary.to);
      }
    }
    state.modelsData = models;
    state.lastSummary = summary;
    state.lastTs = ts;
    state.lastModels = models;
    state.lastPerf = perf;
    state.lastUpstream = upstream;
    state.lastQuotas = quotas;
    state.lastDaily = daily;
    state.lastStorage = storage;
    if (recent) state.lastRecent = recent;
    state.lastUpdated = new Date();
    renderFilters(models);
    renderSummary(summary);
    renderQuotas(quotas, summary);
    renderTimeseries(ts);
    if (perf) renderPerformance(perf);
    renderUpstreamErrors(upstream);
    renderDaily(daily);
    renderModels(models, summary, ts);
    renderStorage(storage);
    if (recent) renderRecent(recent);
    renderSubtitle();
  } catch (err) {
    $("subtitle").textContent = t("loadFailed", { message: err.message });
  }
}

async function reloadTrend() {
  try {
    const ts = await getJSON("/api/stats/timeseries?" + params({
      ...trendQuery(),
      granularity: state.granularity,
      metric: state.metric,
      group_by: metricGroupBy(state.metric),
    }));
    state.lastTs = ts;
    renderTimeseries(ts);
    if (state.lastModels && state.lastSummary) {
      renderModels(state.lastModels, state.lastSummary, ts);
    }
  } catch (err) {
    $("subtitle").textContent = t("loadFailed", { message: err.message });
  }
}

function renderDaily(daily) {
  const days = daily.days || [];
  $("dailyMeta").textContent = t("daily.meta", {
    range: rangeLabel(daily),
    days: days.length,
  });
  const tbody = $("dailyTbody");
  if (!days.length) {
    tbody.innerHTML = `<tr><td colspan="10" class="empty">${esc(t("noData"))}</td></tr>`;
    return;
  }
  tbody.innerHTML = days.map((d) => `
    <tr>
      <td>${esc(d.day)}</td>
      <td class="num">${fmtNum(d.requests)}</td>
      <td class="num">${Number(d.success_rate || 0).toFixed(1)}%</td>
      <td class="num">${fmtNum(d.input_tokens)}</td>
      <td class="num">${fmtNum(d.output_tokens)}</td>
      <td class="num">${Number(d.cache_hit_rate || 0).toFixed(1)}%</td>
      <td class="num">${fmtNum(d.total_tokens)}</td>
      <td class="num" title="${esc(t("cost.exactTitle", { value: fmtCostExact(d.cost, daily.currency) }))}">${esc(fmtCost(d.cost, daily.currency))}</td>
      <td class="num">${fmtMs(d.avg_duration_ms)}</td>
      <td class="num">${fmtMs(d.avg_ttft_ms)}</td>
    </tr>`).join("");
}

function renderStorage(storage) {
  if (!storage || !storage.enabled) return;
  const parts = [
    storage.records_enabled ? t("footnote.storage") : t("footnote.metadataOnly"),
    t("footnote.retention", { days: storage.retention_days }),
    t("footnote.rows", { rows: fmtNum(storage.rows) }),
    t("footnote.size", { size: fmtBytes(storage.total_bytes) }),
  ];
  if (storage.records_enabled) {
    parts.push(t("footnote.recordsDetail", {
      rows: fmtNum(storage.records_rows || 0),
      size: fmtBytes(storage.records_bytes || 0),
      days: storage.records_retention_days || 0,
    }));
    if (storage.records_max_rows) {
      parts.push(t("footnote.recordsMaxRows", {
        rows: fmtNum(storage.records_max_rows),
      }));
    }
  }
  $("footnote").textContent = parts.join(" · ");
}

function renderSubtitle() {
  if (!state.lastSummary) {
    $("subtitle").textContent = t("loading");
    return;
  }
  const now = state.lastUpdated || new Date();
  const locale = currentLang === "zh" ? "zh-CN" : "en-GB";
  $("subtitle").textContent = t("subtitle", {
    days: state.lastSummary.retention_days || state.retentionDays || 180,
    time: now.toLocaleTimeString(locale, { hour12: false }),
  });
}

function renderCachedData() {
  if (state.modelsData) renderFilters(state.modelsData);
  if (state.lastSummary) renderSummary(state.lastSummary);
  if (state.lastQuotas && state.lastSummary) {
    renderQuotas(state.lastQuotas, state.lastSummary);
  }
  if (state.lastTs) renderTimeseries(state.lastTs);
  if (state.lastPerf) renderPerformance(state.lastPerf);
  if (state.lastUpstream) renderUpstreamErrors(state.lastUpstream);
  if (state.lastDaily) renderDaily(state.lastDaily);
  if (state.lastModels && state.lastSummary) {
    renderModels(state.lastModels, state.lastSummary, state.lastTs);
  }
  if (state.lastStorage) renderStorage(state.lastStorage);
  if (state.lastRecent) renderRecent(state.lastRecent);
  if (!state.lastStorage) {
    $("footnote").textContent =
      t("footnote.storage") + (currentLang === "zh" ? "。" : ".");
  }
  if (state.detailData && !$("detailModal").hidden) renderDetail(state.detailData);
  renderSubtitle();
}

function applyLanguage(renderData = true) {
  document.documentElement.lang = currentLang === "zh" ? "zh-CN" : "en";
  document.documentElement.dataset.lang = currentLang;
  document.title = t("docTitle");
  applyStaticI18n();
  syncThemeButton();
  syncLangButton();
  rebuildDateRangePicker();
  if (renderData) renderCachedData();
  document.querySelectorAll("select").forEach((sel) => {
    if (sel.id) syncCustomSelect(sel);
  });
}

function setLanguage(lang) {
  if (lang !== "zh" && lang !== "en") return;
  if (lang === currentLang) return;
  currentLang = lang;
  try { localStorage.setItem(LANG_KEY, lang); } catch (_) {}
  applyLanguage(true);
}

const SELECT_STATE = new WeakMap();
let selectDocBound = false;

function optionText(option) {
  return option ? String(option.textContent || "").trim() : "";
}

function selectItems(state) {
  return Array.from(state.menu.querySelectorAll(".select-option"));
}

function enabledSelectItems(items) {
  const indexes = [];
  items.forEach((item, index) => {
    if (item.getAttribute("aria-disabled") !== "true") indexes.push(index);
  });
  return indexes;
}

function updateSelectActive(state, index, scroll = false) {
  const items = selectItems(state);
  items.forEach((item) => item.classList.remove("active"));
  const enabled = enabledSelectItems(items);
  if (!enabled.length) {
    state.active = -1;
    state.trigger.removeAttribute("aria-activedescendant");
    return;
  }
  let next = index;
  if (!enabled.includes(next)) {
    next = next < enabled[0] ? enabled[0] : enabled[enabled.length - 1];
  }
  state.active = next;
  const item = items[next];
  item.classList.add("active");
  state.trigger.setAttribute("aria-activedescendant", item.id);
  if (scroll) item.scrollIntoView({ block: "nearest" });
}

function moveSelectActive(state, delta) {
  const items = selectItems(state);
  const enabled = enabledSelectItems(items);
  if (!enabled.length) return;
  const current = enabled.indexOf(state.active);
  const next = current === -1
    ? (delta > 0 ? enabled[0] : enabled[enabled.length - 1])
    : enabled[Math.min(enabled.length - 1, Math.max(0, current + delta))];
  updateSelectActive(state, next, true);
}

function closeCustomSelect(state) {
  state.wrap.classList.remove("open", "align-right", "open-up");
  state.trigger.setAttribute("aria-expanded", "false");
  state.trigger.removeAttribute("aria-activedescendant");
}

function openCustomSelect(state, direction = 0) {
  document.querySelectorAll(".select-wrap.open").forEach((wrap) => {
    if (wrap === state.wrap) return;
    const select = wrap.querySelector("select");
    const other = select && SELECT_STATE.get(select);
    if (other) closeCustomSelect(other);
  });
  syncCustomSelect(state.select);
  state.wrap.classList.add("open");
  state.wrap.classList.remove("align-right", "open-up");
  state.trigger.setAttribute("aria-expanded", "true");
  const items = selectItems(state);
  const enabled = enabledSelectItems(items);
  if (direction < 0) {
    updateSelectActive(
      state,
      enabled.length ? enabled[enabled.length - 1] : -1,
      true
    );
  } else {
    const selectedIndex = items.findIndex(
      (item) => item.getAttribute("aria-selected") === "true"
    );
    updateSelectActive(state, selectedIndex, true);
  }
  const rect = state.trigger.getBoundingClientRect();
  const menuRect = state.menu.getBoundingClientRect();
  if (rect.left + menuRect.width > document.documentElement.clientWidth - 8) {
    state.wrap.classList.add("align-right");
  }
  if (
    window.innerHeight - rect.bottom < menuRect.height + 12
    && rect.top > menuRect.height + 12
  ) {
    state.wrap.classList.add("open-up");
  }
}

function chooseSelectOption(state, item) {
  const value = item.dataset.value || "";
  const changed = state.select.value !== value;
  closeCustomSelect(state);
  if (changed) {
    state.select.value = value;
    state.select.dispatchEvent(new Event("change", { bubbles: true }));
  }
  syncCustomSelect(state.select);
  state.trigger.focus();
}

function syncCustomSelect(select) {
  const state = SELECT_STATE.get(select);
  if (!state) return;
  const selected = select.selectedOptions && select.selectedOptions[0];
  const selectedValue = select.value;
  state.value.textContent = optionText(selected);
  state.trigger.title = optionText(selected);
  state.menu.innerHTML = "";
  let selectedIndex = -1;
  Array.from(select.options).forEach((option, index) => {
    const text = optionText(option);
    const item = document.createElement("div");
    item.className = "select-option";
    item.id = `${select.id}-opt-${index}`;
    item.dataset.value = option.value;
    item.setAttribute("role", "option");
    item.setAttribute("aria-selected", option.value === selectedValue ? "true" : "false");
    if (option.disabled) item.setAttribute("aria-disabled", "true");
    item.title = text;
    const label = document.createElement("span");
    label.className = "select-option-text";
    label.textContent = text;
    item.appendChild(label);
    item.addEventListener("click", () => chooseSelectOption(state, item));
    state.menu.appendChild(item);
    if (option.value === selectedValue) selectedIndex = index;
  });
  state.active = selectedIndex;
  updateSelectActive(state, selectedIndex);
}

function updateSelectTitle(sel) {
  const option = sel.selectedOptions && sel.selectedOptions[0];
  sel.title = option ? option.textContent : "";
  syncCustomSelect(sel);
}

function createCustomSelect(select) {
  if (SELECT_STATE.has(select)) return SELECT_STATE.get(select);
  const wrap = document.createElement("div");
  wrap.className = "select-wrap";
  wrap.dataset.selectId = select.id;
  select.parentNode.insertBefore(wrap, select);
  wrap.appendChild(select);

  const trigger = document.createElement("button");
  trigger.type = "button";
  trigger.className = "select-trigger";
  trigger.setAttribute("aria-haspopup", "listbox");
  trigger.setAttribute("aria-expanded", "false");
  const label = select.getAttribute("aria-label") || select.title || "";
  if (label) trigger.setAttribute("aria-label", label);
  const value = document.createElement("span");
  value.className = "select-value";
  const chevron = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  chevron.setAttribute("class", "select-chevron");
  chevron.setAttribute("viewBox", "0 0 12 12");
  chevron.setAttribute("aria-hidden", "true");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", "M2.5 4.5 6 8l3.5-3.5");
  chevron.appendChild(path);
  trigger.append(value, chevron);
  const menu = document.createElement("div");
  menu.className = "select-menu";
  menu.id = `${select.id}-menu`;
  menu.setAttribute("role", "listbox");
  trigger.setAttribute("aria-controls", menu.id);
  wrap.append(trigger, menu);

  select.tabIndex = -1;
  select.setAttribute("aria-hidden", "true");
  const state = { select, wrap, trigger, menu, value, active: -1 };
  SELECT_STATE.set(select, state);

  trigger.addEventListener("click", () => {
    if (state.wrap.classList.contains("open")) closeCustomSelect(state);
    else openCustomSelect(state);
  });
  trigger.addEventListener("keydown", (event) => {
    const open = state.wrap.classList.contains("open");
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!open) {
        openCustomSelect(state, event.key === "ArrowUp" ? -1 : 0);
      } else {
        moveSelectActive(state, event.key === "ArrowDown" ? 1 : -1);
      }
    } else if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      if (!open) {
        openCustomSelect(state);
      } else {
        const item = selectItems(state)[state.active];
        if (item && item.getAttribute("aria-disabled") !== "true") {
          chooseSelectOption(state, item);
        }
      }
    } else if (event.key === "Escape") {
      if (open) {
        event.preventDefault();
        closeCustomSelect(state);
      }
    } else if (event.key === "Tab") {
      if (open) closeCustomSelect(state);
    } else if (open && (event.key === "Home" || event.key === "End")) {
      event.preventDefault();
      const items = selectItems(state);
      const enabled = enabledSelectItems(items);
      if (enabled.length) {
        updateSelectActive(
          state,
          event.key === "Home" ? enabled[0] : enabled[enabled.length - 1],
          true
        );
      }
    }
  });
  syncCustomSelect(select);
  return state;
}

function initCustomSelects() {
  document.querySelectorAll("select").forEach((select) => {
    if (select.id) createCustomSelect(select);
  });
  if (selectDocBound) return;
  selectDocBound = true;
  document.addEventListener("pointerdown", (event) => {
    document.querySelectorAll(".select-wrap.open").forEach((wrap) => {
      if (wrap.contains(event.target)) return;
      const select = wrap.querySelector("select");
      const state = select && SELECT_STATE.get(select);
      if (state) closeCustomSelect(state);
    });
  });
  window.addEventListener("resize", () => {
    document.querySelectorAll(".select-wrap.open").forEach((wrap) => {
      const select = wrap.querySelector("select");
      const state = select && SELECT_STATE.get(select);
      if (state) closeCustomSelect(state);
    });
  });
}

function renderFilters(models) {
  const pSel = $("providerSel");
  const mSel = $("modelSel");
  const tSel = $("tokenSel");
  const rpSel = $("recentProviderSel");
  const filters = models.filters || {};
  const currentP = state.provider;
  const currentM = state.model;
  const currentT = state.tokenLabel;
  const providers = (filters.providers || models.providers || []).map((x) => x.provider);
  pSel.innerHTML = `<option value="">${esc(t("filter.allProviders"))}</option>` +
    providers.map((p) => `<option value="${esc(p)}">${esc(p)}</option>`).join("");
  if (!providers.includes(currentP)) state.provider = "";
  pSel.value = state.provider;
  updateSelectTitle(pSel);
  if (!providers.includes(state.recentProvider)) state.recentProvider = "";
  rpSel.innerHTML = `<option value="">${esc(t("filter.allProviders"))}</option>` +
    providers.map((p) => `<option value="${esc(p)}">${esc(p)}</option>`).join("");
  rpSel.value = state.recentProvider;
  updateSelectTitle(rpSel);

  const allModels = filters.models || (models.models || []).map((x) => ({ provider: x.provider, model: x.model }));
  const modelList = allModels
    .filter((x) => !state.provider || x.provider === state.provider)
    .map((x) => ({ provider: x.provider, model: x.model }));
  const hasCurrent = modelList.some((x) => x.model === currentM);
  if (!hasCurrent) state.model = "";
  mSel.innerHTML = `<option value="">${esc(t("filter.allModels"))}</option>` +
    modelList.map((x) => `<option value="${esc(x.model)}">${esc(x.model)}</option>`).join("");
  mSel.value = state.model;
  updateSelectTitle(mSel);

  const tokens = (filters.tokens || []).map((x) => x.token_label);
  if (!tokens.includes(currentT)) state.tokenLabel = "";
  tSel.innerHTML = `<option value="">${esc(t("filter.allTokens"))}</option>` +
    tokens.map((tok) => `<option value="${esc(tok)}">${esc(tokenLabelText(tok))}</option>`).join("");
  tSel.value = state.tokenLabel;
  updateSelectTitle(tSel);
}

function renderSummary(s) {
  const comparison = (current, previous, positiveIsGood = true) => {
    if (
      !s.previous
      || !s.previous.available
      || Number(s.previous.total_requests || 0) === 0
      || previous === null
      || previous === undefined
    ) {
      return {
        text: t("summary.noCompare"),
        tone: "",
        title: s.previous?.available
          ? t("summary.prevNoCalls")
          : t("summary.prevUnavailable"),
      };
    }
    const currentValue = Number(current || 0);
    const previousValue = Number(previous || 0);
    if (previousValue === 0) {
      return {
        text: currentValue === 0 ? t("summary.flat") : t("summary.prevZero"),
        tone: "",
        title: t("summary.prevLabel", { value: previousValue }),
      };
    }
    const pct = (currentValue - previousValue) / previousValue * 100;
    if (Math.abs(pct) < 0.05) {
      return {
        text: t("summary.flat"),
        tone: "",
        title: t("summary.prevLabel", { value: previousValue }),
      };
    }
    const tone = (pct > 0) === positiveIsGood ? "good" : "bad";
    return {
      text: t("summary.delta", {
        sign: pct > 0 ? "+" : "",
        pct: pct.toFixed(1),
      }),
      tone,
      title: t("summary.prevLabel", { value: previousValue }),
    };
  };
  const cards = [
    {
      label: t("summary.requests"),
      value: fmtNum(s.total_requests),
      hint: t("summary.requestsHint", {
        rate: Number(s.success_rate || 0).toFixed(1),
        blocked: esc(fmtNum(s.blocked_requests)),
      }),
      delta: comparison(s.total_requests, s.previous?.total_requests),
    },
    {
      label: t("summary.tokens"),
      value: fmtNum(s.total_tokens),
      hint: t("summary.tokensHint", {
        input: esc(fmtNum(s.input_tokens)),
        output: esc(fmtNum(s.output_tokens)),
        rate: Number(s.cache_hit_rate || 0).toFixed(1),
      }),
      delta: comparison(s.total_tokens, s.previous?.total_tokens),
    },
    {
      label: t("summary.cost", { currency: esc(s.currency || "CNY") }),
      value: fmtCost(s.total_cost, s.currency),
      exact: fmtCostExact(s.total_cost, s.currency),
      hint: t("summary.costHint", {
        today: esc(fmtCost(s.today?.cost, s.currency)),
        month: esc(fmtCost(s.this_month?.cost, s.currency)),
      }),
      hintTitle: t("summary.costHint", {
        today: fmtCostExact(s.today?.cost, s.currency),
        month: fmtCostExact(s.this_month?.cost, s.currency),
      }),
      delta: comparison(s.total_cost, s.previous?.total_cost),
    },
    {
      label: t("summary.latency"),
      value: fmtMs(s.avg_duration_ms),
      hint: t("summary.latencyHint", {
        ttft: esc(fmtMs(s.avg_ttft_ms)),
        model: s.top_model ? esc(s.top_model.model) : "-",
      }),
      delta: comparison(s.avg_duration_ms, s.previous?.avg_duration_ms, false),
    },
  ];
  $("kpis").innerHTML = cards.map((c) => `
    <div class="card kpi">
      <div class="kpi-head">
        <div class="label">${c.label}</div>
        <span class="kpi-delta ${c.delta.tone}" title="${esc(c.delta.title)}">${esc(c.delta.text)}</span>
      </div>
      <div class="value"${c.exact ? ` title="${esc(t("cost.exactTitle", { value: c.exact }))}"` : ""}>${esc(c.value)}</div>
      <div class="hint" title="${esc(c.hintTitle || c.hint)}">${c.hint}</div>
    </div>`).join("");
}

function renderQuotas(quotas, summary) {
  const rules = quotas.rules || [];
  if (!rules.length) {
    $("quotaSection").style.display = "none";
    return;
  }
  const hasDaily = rules.some((r) => (r.daily || []).length);
  const monthUsage = quotas.month_usage || summary.this_month || {};
  const elapsedDays = Math.max(
    1,
    Number(String(quotas.day || summary.today?.day || "").slice(-2)) || 1
  );
  $("quotaSection").style.display = "block";
  $("quotaTitle").textContent = hasDaily
    ? t("quota.titleDaily")
    : t("quota.titleMonthly");
  $("quotaMeta").textContent = hasDaily
    ? t("quota.metaDaily", {
        day: quotas.day,
        month: quotas.month,
        count: rules.length,
      })
    : t("quota.metaMonth", {
        month: quotas.month,
        count: rules.length,
      });
  $("monthOverviewNote").textContent = t("quota.byDays", { days: elapsedDays });
  $("monthRequests").textContent = fmtNum(monthUsage.requests);
  $("monthDailyTokens").textContent = fmtNum(
    Number(monthUsage.total_tokens ?? monthUsage.tokens ?? 0) / elapsedDays
  );
  $("monthCost").textContent = fmtCost(
    monthUsage.cost,
    quotas.currency || state.currency
  );
  const monthStats = quotas.month_stats || {};
  const monthRequests = Number(
    monthStats.requests ?? monthUsage.requests ?? 0
  );
  $("monthSuccessRate").textContent = monthRequests
    ? `${Number(monthStats.success_rate || 0).toFixed(1)}%`
    : "-";
  $("monthAvgDuration").textContent = fmtMs(monthStats.avg_duration_ms);
  $("monthCacheHitRate").textContent = monthRequests
    ? `${Number(monthStats.cache_hit_rate || 0).toFixed(1)}%`
    : "-";
  const uncachedInput = Number(monthStats.uncached_input_tokens || 0);
  const cachedInput =
    Number(monthStats.cache_read_tokens || 0) +
    Number(monthStats.cache_write_tokens || 0);
  const outputTokens = Number(monthStats.output_tokens || 0);
  const colors = chartPalette();
  const tokenParts = [
    { label: t("quota.uncachedInput"), value: uncachedInput, color: colors[0] },
    { label: t("quota.cachedInput"), value: cachedInput, color: colors[1] },
    { label: t("quota.output"), value: outputTokens, color: colors[2] },
  ];
  const tokenTotal = tokenParts.reduce((sum, part) => sum + part.value, 0);
  $("monthTokenTotal").textContent = tokenTotal
    ? t("quota.total", { value: fmtNum(tokenTotal) })
    : "-";
  $("monthTokenBar").innerHTML = tokenTotal
    ? tokenParts.map((part) => `
        <span style="width:${(part.value / tokenTotal * 100).toFixed(2)}%;background:${part.color}"></span>`).join("")
    : "";
  $("monthTokenLegend").innerHTML = tokenParts.map((part) => `
    <span>
      <span class="legend-dot" style="background:${part.color}"></span>
      ${esc(part.label)}<b>${fmtNum(part.value)}</b>
      <span>${tokenTotal ? fmtShare(part.value, tokenTotal) : "-"}</span>
    </span>`).join("");
  const monthTokens = Number(
    monthUsage.total_tokens ?? monthUsage.tokens ?? 0
  );
  const monthDate = new Date(`${quotas.month || ""}-01T00:00:00`);
  const fallbackDaysInMonth = Number.isNaN(monthDate.getTime())
    ? 30
    : new Date(
        monthDate.getFullYear(),
        monthDate.getMonth() + 1,
        0
      ).getDate();
  const forecast = quotas.month_forecast || {};
  const daysInMonth = Number(forecast.days_in_month || fallbackDaysInMonth);
  const projectedTokens = Number(
    forecast.projected_tokens ?? (monthTokens / elapsedDays * daysInMonth)
  );
  const projectedCost = Number(
    forecast.projected_cost
      ?? (Number(monthUsage.cost || 0) / elapsedDays * daysInMonth)
  );
  const tokenLimit = rules.reduce((limit, rule) => {
    if (limit > 0 || rule.scope !== "global") return limit;
    const metric = (rule.monthly || []).find((item) => item.metric === "tokens");
    return metric ? Number(metric.limit || 0) : limit;
  }, 0);
  if (rules.length === 1) {
    const rule = rules[0];
    $("quotaBlockNote").innerHTML =
      `${esc(rule.label || rule.id)} ${badge(rule.status)}`;
  } else {
    $("quotaBlockNote").textContent = t("quota.ruleCount", {
      count: rules.length,
    });
  }
  const forecastMeta = [
    tokenLimit > 0
      ? t("quota.projectedLimit", {
          pct: (projectedTokens / tokenLimit * 100).toFixed(1),
        })
      : "",
    t("quota.projectedCost", {
      cost: fmtCost(projectedCost, quotas.currency || state.currency),
    }),
    forecast.days_remaining === undefined
      ? ""
      : t("quota.daysRemaining", {
          days: Number(forecast.days_remaining),
        }),
  ].filter(Boolean);
  $("monthProjectedTokens").textContent = t("quota.projectedTokens", {
    value: fmtNum(projectedTokens),
  });
  $("monthForecastMeta").textContent = forecastMeta.join(" · ");
  $("quotaGrid").innerHTML = rules.map((r) => {
    const renderPeriod = (title, list, showTitle) => {
      if (!list || !list.length) return "";
      return list.map((m) => {
        const rawPct = Number(m.pct || 0);
        const pct = Math.min(100, Math.max(0, rawPct));
        const threshold = Math.min(
          100,
          Math.max(0, Number(r.warn_ratio || 0.8) * 100)
        );
        const metricName = m.metric === "requests"
          ? t("quota.metric.requests")
          : m.metric === "cost"
            ? t("quota.metric.cost")
            : m.metric === "tokens"
              ? "Tokens"
              : m.metric;
        const usedTxt = m.metric === "cost"
          ? fmtCost(m.used, quotas.currency)
          : fmtNum(m.used);
        const limitTxt = m.metric === "cost"
          ? fmtCost(m.limit, quotas.currency)
          : fmtNum(m.limit);
        const delta = Number(m.limit || 0) - Number(m.used || 0);
        const deltaTxt = m.metric === "cost"
          ? fmtCost(Math.abs(delta), quotas.currency)
          : fmtNum(Math.abs(delta));
        const balanceTxt = delta >= 0
          ? t("quota.remaining", { value: deltaTxt })
          : t("quota.exceeded", { value: deltaTxt });
        const usedTitle = m.metric === "cost"
          ? ` title="${esc(t("cost.exactTitle", { value: fmtCostExact(m.used, quotas.currency) }))}"`
          : "";
        const limitTitle = m.metric === "cost"
          ? ` title="${esc(fmtCostExact(m.limit, quotas.currency))}"`
          : "";
        return `
          <div class="quota-period">
            ${showTitle ? `<div class="quota-period-title"><b>${esc(title)}</b> · ${esc(metricName)}</div>` : ""}
            <div class="month-metrics">
              <div class="month-metric">
                <div class="label">${esc(t("quota.used"))}</div>
                <div class="value"${usedTitle}>${esc(usedTxt)}</div>
              </div>
              <div class="month-metric">
                <div class="label">${esc(t("quota.limit"))}</div>
                <div class="value"${limitTitle}>${esc(limitTxt)}</div>
              </div>
              <div class="month-metric">
                <div class="label">${esc(t("quota.usageRate"))}</div>
                <div class="value">${rawPct.toFixed(1)}%</div>
              </div>
            </div>
            <div class="quota-track ${esc(m.status)}" role="meter"
              aria-label="${esc(title)} ${esc(t("quota.aria", { metric: metricName }))}"
              aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct.toFixed(1)}">
              <span class="quota-fill" style="width:${pct}%"></span>
              <i class="quota-threshold" style="left:${threshold}%"
                title="${esc(t("quota.warnTitle", { pct: threshold.toFixed(0) }))}"></i>
            </div>
            <div class="quota-foot">
              <span>${esc(t("quota.warnLine", { pct: threshold.toFixed(0) }))}</span>
              <span>${esc(balanceTxt)}</span>
            </div>
          </div>`;
      }).join("");
    };
    const showPeriodTitle =
      (r.monthly || []).length + (r.daily || []).length > 1;
    return `
      <div class="quota-card ${esc(r.status)}">
        ${rules.length > 1 ? `<div class="quota-period-title"><b>${esc(r.label || r.id)}</b> ${badge(r.status)}</div>` : ""}
        <div class="quota-periods">
          ${renderPeriod(t("quota.thisMonth"), r.monthly, showPeriodTitle)}
          ${renderPeriod(t("quota.today"), r.daily, showPeriodTitle)}
        </div>
      </div>`;
  }).join("");
}

function renderTimeseries(ts) {
  const buckets = ts.buckets || [];
  const series = ts.series || [];
  const colors = chartPalette();
  const metric = ts.metric || "tokens";
  const metricName = metricLabel(metric);
  const isLine = LINE_METRICS.has(metric);
  const granLabel = t(ts.granularity === "month" ? "gran.month" : "gran.day");
  $("chartTitle").textContent = metric === "token_breakdown"
    ? t("trend.mixTitle", { granularity: granLabel })
    : t("trend.metricTitle", { metric: metricName, granularity: granLabel });
  $("chartMeta").textContent = t("trend.meta", {
    range: rangeLabel(ts),
    count: buckets.length,
  });

  $("chartLegend").innerHTML = series.map((s, i) => `
    <span class="legend-item" data-idx="${i}">
      <span class="legend-dot" style="background:${colors[i % colors.length]}"></span>
      ${esc(seriesLabel(s.name))} <span class="muted">(${esc(fmtMetricValue(s.total, metric, ts.currency))})</span>
    </span>`).join("");

  if (trendChart) {
    trendChart.destroy();
    trendChart = null;
  }
  const canvas = $("trendCanvas");
  if (!buckets.length || !series.length || typeof Chart === "undefined") {
    return;
  }

  const muted = cssVar("--muted") || "#93a1b5";
  const border = cssVar("--border") || "#2a3444";
  const panel = cssVar("--panel") || "#171e29";
  const text = cssVar("--text") || "#e8eef7";
  const labels = buckets.map((b) => (ts.granularity === "month" ? b : b.slice(5)));
  const datasets = series.map((s, i) => {
    const color = colors[i % colors.length];
    const data = (s.values || []).map((v) => (
      v === null || v === undefined ? null : Number(v)
    ));
    if (isLine) {
      return {
        label: seriesLabel(s.name),
        data,
        borderColor: color,
        backgroundColor: color,
        borderWidth: 2,
        pointRadius: 2,
        pointHoverRadius: 4,
        pointBackgroundColor: color,
        tension: 0.2,
        spanGaps: false,
        fill: false,
      };
    }
    return {
      label: seriesLabel(s.name),
      data,
      backgroundColor: color,
      borderColor: color,
      borderWidth: 0,
      borderRadius: 2,
      maxBarThickness: 32,
    };
  });

  trendChart = new Chart(canvas.getContext("2d"), {
    type: isLine ? "line" : "bar",
    data: { labels, datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: { display: false },
        tooltip: {
          backgroundColor: panel,
          titleColor: text,
          bodyColor: text,
          borderColor: border,
          borderWidth: 1,
          padding: 10,
          filter: (item) => (
            isLine || Number(item.parsed.y || 0) !== 0
          ),
          callbacks: {
            title: (items) => (items.length ? buckets[items[0].dataIndex] : ""),
            label: (ctx) => {
              const raw = ctx.parsed.y;
              if (raw === null || raw === undefined) {
                return ` ${ctx.dataset.label}: -`;
              }
              const txt = fmtMetricValue(raw, metric, ts.currency);
              return ` ${ctx.dataset.label}: ${txt}`;
            },
            footer: (items) => {
              if (!items.length) return "";
              if (isLine) {
                const overall = (ts.totals || [])[items[0].dataIndex];
                return t("trend.overall", {
                  value: fmtMetricValue(overall, metric, ts.currency),
                });
              }
              const sum = items.reduce(
                (acc, item) => acc + Number(item.parsed.y || 0),
                0
              );
              return t("trend.total", {
                value: fmtMetricValue(sum, metric, ts.currency),
              });
            },
          },
        },
      },
      scales: {
        x: {
          stacked: !isLine,
          grid: { display: false },
          ticks: { color: muted, maxRotation: 0, autoSkip: true, maxTicksLimit: 10 },
          border: { color: border },
        },
        y: {
          stacked: !isLine,
          beginAtZero: true,
          ...(RATE_METRICS.has(metric) ? { max: 100 } : {}),
          grid: { color: border },
          ticks: {
            color: muted,
            callback: (val) => formatAxis(val, metric, ts.currency),
          },
          border: { display: false },
        },
      },
    },
  });
}
function formatAxis(v, metric, currency) {
  if (metric === "cost") return fmtCost(v, currency);
  if (RATE_METRICS.has(metric)) return `${Math.round(Number(v))}%`;
  if (metric === "duration" || metric === "ttft") {
    return Number(v) === 0 ? "0" : fmtMs(v);
  }
  return fmtNum(v);
}

function renderPerfLegend(id, items) {
  $(id).innerHTML = items.map((it) => `
    <span class="legend-item">
      <span class="legend-dot" style="background:${it.color}"></span>
      ${esc(it.name)} <span class="muted">(${it.value === null || it.value === undefined ? "-" : esc(fmtMetricValue(it.value, it.metric, it.currency))})</span>
    </span>`).join("");
}

function buildPerfChart(canvas, datasets, buckets, currency, percentAxis) {
  if (typeof Chart === "undefined") return null;
  const colors = chartPalette();
  const muted = cssVar("--muted") || "#93a1b5";
  const border = cssVar("--border") || "#2a3444";
  const panel = cssVar("--panel") || "#171e29";
  const text = cssVar("--text") || "#e8eef7";
  return new Chart(canvas.getContext("2d"), {
    type: "line",
    data: {
      labels: buckets.map((b) => b.slice(5)),
      datasets: datasets.map((s, i) => {
        const color = s.color || colors[i % colors.length];
        return {
          label: s.name,
          metric: s.metric,
          data: (s.values || []).map((v) => (
            v === null || v === undefined ? null : Number(v)
          )),
          borderColor: color,
          backgroundColor: color,
          borderWidth: 2,
          pointRadius: 2,
          pointHoverRadius: 4,
          pointBackgroundColor: color,
          tension: 0.2,
          spanGaps: false,
          fill: false,
        };
      }),
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: { display: false },
        tooltip: {
          backgroundColor: panel,
          titleColor: text,
          bodyColor: text,
          borderColor: border,
          borderWidth: 1,
          padding: 10,
          callbacks: {
            title: (items) => (items.length ? buckets[items[0].dataIndex] : ""),
            label: (ctx) => {
              const raw = ctx.parsed.y;
              if (raw === null || raw === undefined) {
                return ` ${ctx.dataset.label}: -`;
              }
              return ` ${ctx.dataset.label}: ${fmtMetricValue(raw, ctx.dataset.metric, currency)}`;
            },
          },
        },
      },
      scales: {
        x: {
          grid: { display: false },
          ticks: { color: muted, maxRotation: 0, autoSkip: true, maxTicksLimit: 10 },
          border: { color: border },
        },
        y: {
          beginAtZero: true,
          ...(percentAxis ? { max: 100 } : {}),
          grid: { color: border },
          ticks: {
            color: muted,
            callback: (val) => (
              percentAxis ? `${Math.round(Number(val))}%` : formatAxis(val, "duration", currency)
            ),
          },
          border: { display: false },
        },
      },
    },
  });
}

function renderPerformance(perf) {
  const colors = chartPalette();
  const duration = perf.duration || {};
  const ttft = perf.ttft || {};
  const success = perf.success_rate || {};
  const cache = perf.cache_hit_rate || {};
  const buckets = duration.buckets || ttft.buckets || [];
  const currency = duration.currency || state.currency;
  $("perfMeta").textContent = buckets.length
    ? t("perf.meta", {
        range: rangeLabel(duration),
        count: buckets.length,
      })
    : t("perf.noData");
  renderPerfLegend("perfLatencyLegend", [
    { name: t("perf.avgDuration"), color: colors[0], value: duration.overall, metric: "duration", currency },
    { name: t("perf.ttft"), color: colors[1], value: ttft.overall, metric: "ttft", currency },
  ]);
  renderPerfLegend("perfQualityLegend", [
    { name: t("perf.successRate"), color: colors[1], value: success.overall, metric: "success_rate", currency },
    { name: t("perf.cacheHitRate"), color: colors[2], value: cache.overall, metric: "cache_hit_rate", currency },
  ]);
  if (perfLatencyChart) {
    perfLatencyChart.destroy();
    perfLatencyChart = null;
  }
  if (perfQualityChart) {
    perfQualityChart.destroy();
    perfQualityChart = null;
  }
  if (!buckets.length) return;
  perfLatencyChart = buildPerfChart(
    $("perfLatencyCanvas"),
    [
      { name: t("perf.avgDuration"), metric: "duration", values: duration.totals || [], color: colors[0] },
      { name: t("perf.ttft"), metric: "ttft", values: ttft.totals || [], color: colors[1] },
    ],
    buckets,
    currency,
    false
  );
  perfQualityChart = buildPerfChart(
    $("perfQualityCanvas"),
    [
      { name: t("perf.successRate"), metric: "success_rate", values: success.totals || [], color: colors[1] },
      { name: t("perf.cacheHitRate"), metric: "cache_hit_rate", values: cache.totals || [], color: colors[2] },
    ],
    buckets,
    currency,
    true
  );
}

function upstreamIntervalLabel(minutes) {
  if (minutes === 1440) return t("upstream.blockDay");
  if (minutes % 60 === 0) return t("upstream.blockHours", { count: minutes / 60 });
  return t("upstream.blockMinutes", { count: minutes });
}

function bucketSpanText(bucket, minutes) {
  if (minutes === 1440) return bucket.slice(5);
  const [hour, minute] = bucket.slice(11).split(":").map(Number);
  const end = hour * 60 + minute + minutes;
  const pad = (value) => String(value).padStart(2, "0");
  return `${bucket.slice(5)}–${pad(Math.floor(end / 60))}:${pad(end % 60)}`;
}

function upstreamLatestState(row) {
  const attempts = row.attempts || [];
  const counts = row.counts || [];
  const rates = row.rates || [];
  for (let i = attempts.length - 1; i >= 0; i -= 1) {
    if (!attempts[i]) continue;
    if (!(counts[i] || 0)) return "ok";
    return Number(rates[i] || 0) >= 25 ? "error" : "warn";
  }
  return "unknown";
}

function fmtUptime(attempted, errors) {
  if (!attempted) return "-";
  const uptime = Math.max(0, (attempted - errors) / attempted * 100);
  if (uptime >= 100) return "100%";
  return uptime >= 99 ? `${uptime.toFixed(2)}%` : `${uptime.toFixed(1)}%`;
}

function upstreamTimeline(row, spans, palette) {
  const [okColor, warnColor, errorColor, unknownColor] = [
    palette[1],
    palette[2],
    palette[7],
    palette[6],
  ];
  const width = 600;
  const height = 32;
  const count = spans.length;
  if (!count) return "";
  const cell = width / count;
  const gap = Math.min(2, cell * 0.25);
  const counts = row.counts || [];
  const rates = row.rates || [];
  const attempts = row.attempts || [];
  const bucketCats = row.bucket_categories || [];
  const marks = [];
  for (let i = 0; i < count; i += 1) {
    const span = spans[i];
    if (!span) break;
    const attempted = Number(attempts[i] || 0);
    const errors = counts[i] || 0;
    let color = unknownColor;
    let opacity = 0.35;
    let tip = `${span}\n${t("upstream.unknownPoint")}`;
    if (attempted) {
      const rate = Number(rates[i] || 0);
      color = errors
        ? (rate >= 25 ? errorColor : warnColor)
        : okColor;
      opacity = errors ? 0.95 : 0.8;
      tip =
        `${span}\n` +
        t("upstream.point", {
          errors: fmtNum(errors),
          attempted: fmtNum(attempted),
          rate: `${rate.toFixed(1)}%`,
        });
      if (errors) {
        const cats = bucketCats[i] || {};
        tip += `\n${t("upstream.tip", {
          disconnect: cats.disconnect || 0,
          stream: cats.stream_failed || 0,
          http5xx: cats.http_5xx || 0,
          rateLimited: cats.rate_limited || 0,
          other: cats.other || 0,
        })}`;
      }
    }
    marks.push(
      `<rect x="${(i * cell + gap / 2).toFixed(2)}" y="4" width="${Math.max(1, cell - gap).toFixed(2)}" height="${height - 8}"` +
      ` rx="${Math.max(0.4, Math.min(3, (cell - gap) * 0.35)).toFixed(1)}" fill="${color}" fill-opacity="${opacity.toFixed(2)}"` +
      ` data-tip="${esc(tip)}"/>`
    );
  }
  return `<svg class="up-timeline" viewBox="0 0 ${width} ${height}" preserveAspectRatio="none" aria-hidden="true">` +
    `<rect x="0" y="4" width="${width}" height="${height - 8}" rx="4" fill="var(--track)" fill-opacity="0.45"/>` +
    marks.join("") +
    `</svg>`;
}

function upstreamAxisTicks(data) {
  const buckets = (data && data.buckets) || [];
  if (!buckets.length) return [];
  const days = new Set(buckets.map((bucket) => bucket.slice(0, 10))).size;
  const steps = days === 1 ? 4 : Math.min(4, days - 1);
  return Array.from({ length: steps + 1 }, (_, index) => {
    const ratio = index / steps;
    const bucket = buckets[Math.min(buckets.length - 1, Math.floor(ratio * buckets.length))];
    const label = days === 1
      ? (index === steps ? "24:00" : bucket.slice(11))
      : bucket.slice(5, 10);
    return {
      pct: ratio * 100,
      label,
      edge: index === 0 ? "start" : index === steps ? "end" : "mid",
    };
  });
}

let upTipEl = null;

function hideUpTooltip() {
  if (upTipEl) upTipEl.hidden = true;
}

function showUpTooltip(evt, text) {
  if (!upTipEl) {
    upTipEl = document.createElement("div");
    upTipEl.className = "up-tooltip";
    upTipEl.hidden = true;
    document.body.appendChild(upTipEl);
  }
  upTipEl.textContent = text;
  upTipEl.hidden = false;
  const pad = 12;
  const rect = upTipEl.getBoundingClientRect();
  let left = evt.clientX + pad;
  let top = evt.clientY + pad;
  if (left + rect.width + 8 > window.innerWidth) {
    left = evt.clientX - rect.width - pad;
  }
  if (top + rect.height + 8 > window.innerHeight) {
    top = evt.clientY - rect.height - pad;
  }
  upTipEl.style.left = `${Math.max(4, left)}px`;
  upTipEl.style.top = `${Math.max(4, top)}px`;
}

function renderUpstreamErrors(data) {
  const colors = chartPalette();
  const rows = (data && data.rows) || [];
  const tbody = $("upstreamTbody");
  if (!tbody) return;
  const buckets = (data && data.buckets) || [];
  $("upstreamInterval").textContent = data && data.bucket_minutes
    ? upstreamIntervalLabel(data.bucket_minutes)
    : "";
  const axis = $("upstreamAxis");
  if (axis) {
    axis.innerHTML = upstreamAxisTicks(data).map((tick) => (
      `<span class="up-axis-tick up-axis-${tick.edge}" style="left:${tick.pct.toFixed(2)}%">${esc(tick.label)}</span>`
    )).join("");
  }
  const ranked = rows.filter((row) => row.errors > 0);
  const dayLabel = data && data.from && data.from === data.to ? data.from : "";
  $("upstreamMeta").textContent = ranked.length
    ? t(dayLabel ? "upstream.metaDay" : "upstream.meta", {
        range: rangeLabel(data),
        day: dayLabel,
        pairs: ranked.length,
        errors: fmtNum(data.total_errors),
        attempted: fmtNum(data.total_attempted),
      })
    : t("upstream.empty");
  if (!ranked.length) {
    tbody.innerHTML = `<tr><td colspan="4" class="empty">${esc(t("upstream.empty"))}</td></tr>`;
    return;
  }
  const byRate = state.upstreamSort === "rate";
  ranked.sort((a, b) => (
    byRate
      ? (b.error_rate - a.error_rate) || (b.errors - a.errors)
      : (b.errors - a.errors) || (b.error_rate - a.error_rate)
  ));
  const spans = buckets.map((bucket) =>
    bucket > data.as_of ? "" : bucketSpanText(bucket, data.bucket_minutes)
  );
  tbody.innerHTML = ranked.map((row) => {
    const latest = upstreamLatestState(row);
    return `
      <tr data-provider="${esc(row.provider)}" data-model="${esc(row.model)}">
        <td>
          <div class="up-pair">
            <span class="up-model" title="${esc(row.model)}"><i class="up-status-dot up-status-${latest}"></i>${esc(row.model)}</span>
            <span class="up-provider">${esc(row.provider)}</span>
          </div>
        </td>
        <td class="up-timeline-cell">
          ${upstreamTimeline(row, spans, colors)}
        </td>
        <td class="num up-rate">${esc(fmtUptime(row.attempted, row.errors))}</td>
        <td class="num">${fmtNum(row.errors)} / ${fmtNum(row.attempted)}</td>
      </tr>`;
  }).join("");
}

function renderModels(models, summary, ts) {
  const colors = chartPalette();
  const rows = (models.models || []).filter((r) =>
    (!state.provider || r.provider === state.provider) &&
    (!state.model || r.model === state.model)
  );
  const metric = ts.metric || "tokens";
  const distMetric = USAGE_METRICS.has(metric) ? metric : "tokens";
  const distVals = rows.map((r) => ({
    name: r.model,
    value: distMetric === "requests"
      ? r.requests
      : distMetric === "cost"
        ? r.cost
        : r.total_tokens,
  })).filter((x) => x.value > 0).sort((a, b) => b.value - a.value);
  const total = distVals.reduce((acc, x) => acc + Number(x.value || 0), 0) || 1;
  const metricName = metricLabel(distMetric);
  $("distTitle").textContent = t("dist.titleWithMetric", { metric: metricName });
  $("distMeta").textContent = distVals.length > 8
    ? t("dist.metaMerged", { count: distVals.length })
    : t("dist.meta", { count: distVals.length });
  renderModelPie(distVals, distMetric, metricName, models.currency);
  $("distList").innerHTML = distVals.length
    ? distVals.map((x, i) => {
        const rawPct = x.value / total * 100;
        const barPct = Math.max(0.5, rawPct);
        const pctTxt = fmtShare(x.value, total);
        const valTxt = distMetric === "cost" ? fmtCost(x.value, models.currency) : fmtNum(x.value);
        return `
          <div class="dist-row" title="${esc(x.name)} · ${esc(valTxt)} · ${esc(pctTxt)}">
            <div class="dist-head">
              <span class="dist-name">${esc(x.name)}</span>
              <span class="dist-val">${esc(valTxt)} · ${esc(pctTxt)}</span>
            </div>
            <div class="dist-bar"><span style="width:${barPct.toFixed(1)}%;background:${colors[i % colors.length]}"></span></div>
          </div>`;
      }).join("")
    : `<div class="empty">${esc(t("noData"))}</div>`;

  const tbody = $("modelTbody");
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="10" class="empty">${esc(t("noData"))}</td></tr>`;
    return;
  }
  tbody.innerHTML = rows.map((r) => {
    return `
      <tr data-provider="${esc(r.provider)}" data-model="${esc(r.model)}">
        <td title="${esc(r.model)}">${esc(r.model)}</td>
        <td class="num">${fmtNum(r.requests)}</td>
        <td class="num">${Number(r.success_rate || 0).toFixed(1)}%</td>
        <td class="num">${fmtNum(r.input_tokens)}</td>
        <td class="num">${fmtNum(r.output_tokens)}</td>
        <td class="num">${Number(r.cache_hit_rate || 0).toFixed(1)}%</td>
        <td class="num">${fmtNum(r.total_tokens)}</td>
        <td class="num" title="${esc(t("cost.exactTitle", { value: fmtCostExact(r.cost, models.currency) }))}">${esc(fmtCost(r.cost, models.currency))}</td>
        <td class="num">${fmtMs(r.avg_duration_ms)}</td>
        <td class="num">${fmtMs(r.avg_ttft_ms)}</td>
      </tr>`;
  }).join("");
}

function renderModelPie(items, metric, metricName, currency) {
  if (pieChart) {
    pieChart.destroy();
    pieChart = null;
  }
  const centerLabel = $("pieCenterLabel");
  const centerValue = $("pieCenterValue");
  if (!items.length) {
    centerLabel.textContent = t("noData");
    centerValue.textContent = "";
    return;
  }

  const maxSlices = 8;
  let chartItems = items;
  if (items.length > maxSlices) {
    const head = items.slice(0, maxSlices - 1);
    const rest = items.slice(maxSlices - 1);
    const restValue = rest.reduce((acc, x) => acc + Number(x.value || 0), 0);
    chartItems = [
      ...head,
      { name: t("dist.other", { count: rest.length }), value: restValue },
    ];
  }

  const chartTotal = chartItems.reduce((acc, x) => acc + Number(x.value || 0), 0) || 1;
  const totalTxt = metric === "cost" ? fmtCost(chartTotal, currency) : fmtNum(chartTotal);
  centerLabel.textContent = t("dist.total", { metric: metricName });
  centerValue.textContent = totalTxt;
  if (typeof Chart === "undefined") {
    return;
  }

  const panel = cssVar("--panel") || "#171e29";
  const border = cssVar("--border") || "#2a3444";
  const text = cssVar("--text") || "#e8eef7";
  const colors = chartPalette();
  pieChart = new Chart($("pieCanvas").getContext("2d"), {
    type: "doughnut",
    data: {
      labels: chartItems.map((x) => x.name),
      datasets: [
        {
          data: chartItems.map((x) => Number(x.value || 0)),
          backgroundColor: chartItems.map((_, i) => colors[i % colors.length]),
          borderColor: panel,
          borderWidth: 2,
          hoverOffset: 4,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      cutout: "66%",
      plugins: {
        legend: { display: false },
        tooltip: {
          backgroundColor: panel,
          titleColor: text,
          bodyColor: text,
          borderColor: border,
          borderWidth: 1,
          padding: 10,
          callbacks: {
            label: (ctx) => {
              const val = Number(ctx.parsed || 0);
              const valTxt = metric === "cost" ? fmtCost(val, currency) : fmtNum(val);
              const pctTxt = fmtShare(val, chartTotal);
              return " " + t("common.paren", { value: valTxt, pct: pctTxt });
            },
          },
        },
      },
    },
  });
}

function renderRecent(recent) {
  const events = recent.events || [];
  const total = Number(recent.total ?? events.length);
  const limit = Number(recent.limit || state.recentPageSize);
  const offset = Number(recent.offset || 0);
  const totalPages = Math.max(1, Math.ceil(total / limit));
  const page = Math.min(totalPages, Math.floor(offset / limit) + 1);
  state.recentPage = page;
  $("recentMeta").textContent = total
    ? t("recent.meta", { page, pages: totalPages, total })
    : t("recent.zero");
  $("recentPrev").disabled = page <= 1;
  $("recentNext").disabled = page >= totalPages;
  const tbody = $("recentTbody");
  if (!events.length) {
    tbody.innerHTML = `<tr><td colspan="17" class="empty">${esc(t("recent.empty"))}</td></tr>`;
    return;
  }
  tbody.innerHTML = events.map((e) => `
    <tr class="recent-row" data-event-id="${esc(e.id)}">
      <td>${esc(fmtTime(e.ts))}</td>
      <td><code class="request-id" title="${esc(e.request_id || "")}">${esc(e.request_id || "-")}</code></td>
      <td title="${esc(e.model)}">${esc(e.model)}</td>
      <td>${esc(e.route)}</td>
      <td>${esc(e.upstream_protocol || "-")}${e.adapter ? `<div class="muted" title="${esc(e.adapter)}">${esc(adapterLabel(e.adapter))}</div>` : ""}</td>
      <td>${esc(e.client)}</td>
      <td title="${esc(e.token_label || "")}">${esc(tokenLabelText(e.token_label))}</td>
      <td class="num">${esc(e.status)}${e.error_type ? ` <span class="muted">${esc(e.error_type)}</span>` : ""}</td>
      <td>${outcomeBadge(e.outcome)}</td>
      <td>${esc(e.reasoning_effort || "-")}</td>
      <td class="num">${fmtMs(e.duration_ms)}</td>
      <td class="num">${fmtMs(e.ttft_ms)}</td>
      <td class="num">${tokenValueHtml(e, e.input_tokens)}</td>
      <td class="num">${fmtNum(e.output_tokens)}</td>
      <td class="num" title="${esc(t("cost.exactTitle", { value: fmtCostExact(e.cost, e.currency) }))}">${esc(fmtCost(e.cost, e.currency))}</td>
      <td>${e.quota_status && e.quota_status !== "ok" ? badge(e.quota_status) : "-"}</td>
      <td><button class="btn small recent-detail-btn" type="button" data-detail-event="${esc(e.id)}">${esc(t("recent.detail"))}</button></td>
    </tr>`).join("");
}

const PAYLOAD_DISPLAY_LIMIT = 256 * 1024;

function formatPayloadText(text) {
  const raw = String(text || "");
  const trimmed = raw.trim();
  if (!trimmed || !(trimmed.startsWith("{") || trimmed.startsWith("["))) {
    return raw;
  }
  try {
    return JSON.stringify(JSON.parse(trimmed), null, 2);
  } catch (_) {
    return raw;
  }
}

function detailField(labelKey, valueHtml) {
  return `<div class="detail-item">
    <div class="detail-label">${esc(t(labelKey))}</div>
    <div class="detail-value">${valueHtml}</div>
  </div>`;
}

function payloadSection(key, titleKey, text, size, truncated) {
  const raw = String(text || "");
  const pretty = formatPayloadText(raw);
  state.detailPayloads[key] = pretty;
  if (!raw) {
    return `<section class="payload-block">
      <div class="payload-head"><div class="payload-title"><h3>${esc(t(titleKey))}</h3></div></div>
      <div class="payload-empty">${esc(t("detail.emptyPayload"))}</div>
    </section>`;
  }
  const display = pretty.length > PAYLOAD_DISPLAY_LIMIT
    ? pretty.slice(0, PAYLOAD_DISPLAY_LIMIT)
    : pretty;
  const meta = [fmtBytes(Number(size || 0) || raw.length)];
  if (truncated) meta.push(t("detail.truncated"));
  if (display.length < pretty.length) {
    meta.push(t("detail.displayTrimmed", { size: fmtBytes(PAYLOAD_DISPLAY_LIMIT) }));
  }
  return `<section class="payload-block">
    <div class="payload-head">
      <div class="payload-title">
        <h3>${esc(t(titleKey))}</h3>
        <span class="meta">${esc(meta.join(" · "))}</span>
      </div>
      <button class="btn small" type="button" data-copy-payload="${esc(key)}">${esc(t("detail.copy"))}</button>
    </div>
    <pre class="payload-pre">${esc(display)}</pre>
  </section>`;
}

function renderDetail(data) {
  $("detailTitle").textContent = t("detail.title");
  if (!data || !data.event) {
    $("detailSubtitle").textContent = "";
    $("detailBody").innerHTML = `<div class="empty">${esc(t("detail.notFound"))}</div>`;
    return;
  }
  const event = data.event;
  const record = data.record;
  $("detailSubtitle").textContent =
    `${event.model || "-"} · ${event.request_id || "-"} · ${fmtTime(event.ts)}`;

  const metaFields = [
    detailField("detail.requestId", `<code class="request-id">${esc(event.request_id || "-")}</code>`),
    detailField("detail.provider", esc(event.provider || "-")),
    detailField("recent.model", esc(event.model || "-")),
    detailField("detail.upstreamModel", esc(event.upstream_model || "-")),
    detailField("recent.route", esc(event.route || "-")),
    detailField("recent.upstreamProtocol", `${esc(event.upstream_protocol || "-")}${event.adapter ? ` · ${esc(adapterLabel(event.adapter))}` : ""}`),
    detailField("recent.client", esc(event.client || "-")),
    detailField("recent.user", esc(tokenLabelText(event.token_label))),
    detailField("recent.status", esc(event.status)),
    detailField("recent.result", outcomeBadge(event.outcome)),
    detailField("recent.reasoning", esc(event.reasoning_effort || "-")),
    detailField("detail.error", event.error_type ? `<span class="badge blocked">${esc(event.error_type)}</span>` : esc(t("detail.none"))),
    detailField("recent.quota", event.quota_status && event.quota_status !== "ok" ? badge(event.quota_status) : "-"),
    detailField("recent.cost", esc(fmtCost(event.cost, event.currency))),
  ];
  const tokenFields = [
    detailField("recent.duration", esc(fmtMs(event.duration_ms))),
    detailField("detail.ttft", esc(fmtMs(event.ttft_ms))),
    detailField("recent.input", esc(fmtNum(event.input_tokens))),
    detailField("detail.cacheRead", esc(fmtNum(event.cache_read_tokens))),
    detailField("detail.cacheWrite", esc(fmtNum(event.cache_write_tokens))),
    detailField("recent.output", esc(fmtNum(event.output_tokens))),
    detailField("detail.reasoningTokens", esc(fmtNum(event.reasoning_tokens))),
    detailField("detail.totalTokens", tokenValueHtml(event, event.total_tokens)),
  ];

  state.detailPayloads = {};
  let contentHtml;
  if (!record || !record.available) {
    const notice = data.records_enabled === false
      ? t("detail.recordsDisabled")
      : t("detail.notRecorded");
    contentHtml = `<div class="detail-notice">${esc(notice)}</div>`;
  } else {
    const clientPanel = [
      payloadSection("request", "detail.requestBody", record.request_body, record.request_size, record.request_truncated),
      payloadSection("response", "detail.responseBody", record.response_body, record.response_size, record.response_truncated),
    ].join("");
    const upstreamPanel = [
      payloadSection("upstream", "detail.upstreamRequestBody", record.upstream_request_body, record.upstream_request_size, record.upstream_request_truncated),
      payloadSection("upstream_response", "detail.upstreamResponseBody", record.upstream_response_body, record.upstream_response_size, record.upstream_response_truncated),
      record.upstream_response_body ? "" : `<div class="payload-note">${esc(t("detail.upstreamResponseNote"))}</div>`,
    ].join("");
    contentHtml = `
      <div class="payload-tabs" role="tablist">
        <button class="payload-tab active" type="button" role="tab" aria-selected="true" data-payload-tab="client">${esc(t("detail.tabClient"))}</button>
        <button class="payload-tab" type="button" role="tab" aria-selected="false" data-payload-tab="upstream">${esc(t("detail.tabUpstream"))}</button>
      </div>
      <div class="payload-panel" data-payload-panel="client">${clientPanel}</div>
      <div class="payload-panel" data-payload-panel="upstream" hidden>${upstreamPanel}</div>`;
  }

  $("detailBody").innerHTML = `
    <section class="detail-section">
      <h3>${esc(t("detail.sectionMeta"))}</h3>
      <div class="detail-grid">${metaFields.join("")}</div>
    </section>
    <section class="detail-section">
      <h3>${esc(t("detail.sectionTokens"))}</h3>
      <div class="detail-grid detail-grid-compact">${tokenFields.join("")}</div>
    </section>
    <section class="detail-section">
      <h3>${esc(t("detail.sectionContent"))}</h3>
      ${contentHtml}
    </section>`;
}

async function openRequestDetail(eventId) {
  const modal = $("detailModal");
  if (!modal || !eventId) return;
  state.detailEventId = String(eventId);
  state.detailData = null;
  state.detailPayloads = {};
  modal.hidden = false;
  document.body.classList.add("modal-open");
  $("detailTitle").textContent = t("detail.title");
  $("detailSubtitle").textContent = t("detail.loading");
  $("detailBody").innerHTML = `<div class="empty">${esc(t("detail.loading"))}</div>`;
  try {
    const data = await getJSON("/api/stats/request?id=" + encodeURIComponent(state.detailEventId));
    if (state.detailEventId !== String(eventId)) return;
    state.detailData = data;
    renderDetail(data);
  } catch (err) {
    if (state.detailEventId !== String(eventId)) return;
    $("detailSubtitle").textContent = "";
    $("detailBody").innerHTML = `<div class="empty">${esc(t("detail.loadFailed", { message: err.message }))}</div>`;
  }
}

function closeRequestDetail() {
  const modal = $("detailModal");
  if (!modal) return;
  modal.hidden = true;
  document.body.classList.remove("modal-open");
  state.detailEventId = "";
}

async function copyToClipboard(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch (_) {}
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (_) {}
  document.body.removeChild(area);
  if (!ok) throw new Error(t("detail.copyFailed"));
}

function bindControls() {
  $("rangeSeg").addEventListener("click", (evt) => {
    const btn = evt.target.closest("button[data-range]");
    if (!btn) return;
    state.range = btn.dataset.range;
    state.startDate = "";
    state.endDate = "";
    state.recentPage = 1;
    const { from, to } = presetRangeDates(state.range);
    syncDateRange(from, to);
    updateRangeUI();
    loadAll();
  });
  $("dateRange").addEventListener("click", () => {
    if (!dateRangePicker) return;
    dateRangePicker.show();
    $("dateRangeInput").focus();
  });
  $("granularitySel").addEventListener("change", (evt) => {
    state.granularity = evt.target.value;
    reloadTrend();
  });
  $("metricSel").addEventListener("change", (evt) => {
    state.metric = evt.target.value;
    reloadTrend();
  });
  $("trendRangeSeg").addEventListener("click", (evt) => {
    const btn = evt.target.closest("button[data-trend-range]");
    if (!btn) return;
    state.trendRange = btn.dataset.trendRange;
    $("trendRangeSeg").querySelectorAll("button").forEach((b) => {
      b.classList.toggle("active", b === btn);
    });
    reloadTrend();
  });
  $("perfRangeSeg").addEventListener("click", (evt) => {
    const btn = evt.target.closest("button[data-perf-range]");
    if (!btn) return;
    state.perfRange = btn.dataset.perfRange;
    $("perfRangeSeg").querySelectorAll("button").forEach((b) => {
      b.classList.toggle("active", b === btn);
    });
    loadPerformance();
  });
  $("perfGranularitySel").addEventListener("change", (evt) => {
    state.perfGranularity = evt.target.value;
    loadPerformance();
  });
  $("upstreamSortSeg").addEventListener("click", (evt) => {
    const btn = evt.target.closest("button[data-upstream-sort]");
    if (!btn) return;
    state.upstreamSort = btn.dataset.upstreamSort;
    $("upstreamSortSeg").querySelectorAll("button").forEach((b) => {
      b.classList.toggle("active", b === btn);
    });
    if (state.lastUpstream) renderUpstreamErrors(state.lastUpstream);
  });
  const upstreamTbody = $("upstreamTbody");
  if (upstreamTbody) {
    upstreamTbody.addEventListener("mousemove", (evt) => {
      const rect = evt.target.closest("rect[data-tip]");
      if (!rect) {
        hideUpTooltip();
        return;
      }
      showUpTooltip(evt, rect.getAttribute("data-tip") || "");
    });
    upstreamTbody.addEventListener("mouseleave", hideUpTooltip);
  }
  $("providerSel").addEventListener("change", (evt) => {
    state.provider = evt.target.value;
    state.model = "";
    state.recentProvider = "";
    state.recentPage = 1;
    if (state.modelsData) renderFilters(state.modelsData);
    updateSelectTitle(evt.target);
    loadAll();
  });
  $("modelSel").addEventListener("change", (evt) => {
    state.model = evt.target.value;
    state.recentPage = 1;
    updateSelectTitle(evt.target);
    loadAll();
  });
  $("tokenSel").addEventListener("change", (evt) => {
    state.tokenLabel = evt.target.value;
    state.recentPage = 1;
    updateSelectTitle(evt.target);
    loadAll();
  });
  $("recentProviderSel").addEventListener("change", (evt) => {
    state.recentProvider = evt.target.value;
    state.recentPage = 1;
    updateSelectTitle(evt.target);
    loadRecentOnly();
  });
  $("recentResultSel").addEventListener("change", (evt) => {
    state.recentResult = evt.target.value;
    state.recentPage = 1;
    updateSelectTitle(evt.target);
    loadRecentOnly();
  });
  const applyRecentRequestId = () => {
    const value = $("recentRequestId").value.trim();
    if (state.recentRequestId === value) return;
    state.recentRequestId = value;
    state.recentPage = 1;
    loadRecentOnly();
  };
  $("recentRequestId").addEventListener("change", applyRecentRequestId);
  $("recentRequestId").addEventListener("keydown", (evt) => {
    if (evt.key !== "Enter") return;
    evt.preventDefault();
    applyRecentRequestId();
    evt.target.blur();
  });
  $("recentPrev").addEventListener("click", () => {
    if (state.recentPage <= 1) return;
    state.recentPage -= 1;
    loadRecentOnly();
  });
  $("recentNext").addEventListener("click", () => {
    state.recentPage += 1;
    loadRecentOnly();
  });
  $("recentTbody").addEventListener("click", (evt) => {
    const row = evt.target.closest("tr[data-event-id]");
    if (!row) return;
    openRequestDetail(row.dataset.eventId);
  });
  const recentCard = $("recentCard");
  if (recentCard) {
    recentCard.addEventListener("toggle", () => {
      if (recentCard.open) loadRecentOnly();
    });
  }
  $("detailClose").addEventListener("click", closeRequestDetail);
  $("detailModal").addEventListener("click", (evt) => {
    if (evt.target === $("detailModal")) closeRequestDetail();
  });
  document.addEventListener("keydown", (evt) => {
    if (evt.key === "Escape" && !$("detailModal").hidden) closeRequestDetail();
  });
  $("detailBody").addEventListener("click", async (evt) => {
    const tab = evt.target.closest("button[data-payload-tab]");
    if (tab) {
      const target = tab.dataset.payloadTab;
      $("detailBody").querySelectorAll("button[data-payload-tab]").forEach((btn) => {
        const active = btn.dataset.payloadTab === target;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-selected", active ? "true" : "false");
      });
      $("detailBody").querySelectorAll("[data-payload-panel]").forEach((panel) => {
        panel.hidden = panel.dataset.payloadPanel !== target;
      });
      return;
    }
    const button = evt.target.closest("button[data-copy-payload]");
    if (!button) return;
    const text = state.detailPayloads[button.dataset.copyPayload] || "";
    if (!text) return;
    button.disabled = true;
    try {
      await copyToClipboard(text);
      button.textContent = t("detail.copied");
    } catch (_) {
      button.textContent = t("detail.copyFailed");
    } finally {
      setTimeout(() => {
        button.disabled = false;
        button.textContent = t("detail.copy");
      }, 1200);
    }
  });
  $("refreshBtn").addEventListener("click", loadAll);
  $("themeToggle").addEventListener("click", toggleTheme);
  $("langSeg").addEventListener("click", (evt) => {
    const btn = evt.target.closest("button[data-lang]");
    if (!btn) return;
    setLanguage(btn.dataset.lang);
  });
  let resizeTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      if (state.modelsData) {
        Promise.all([
          getJSON("/api/stats/timeseries?" + params({
            ...trendQuery(),
            granularity: state.granularity,
            metric: state.metric,
            group_by: metricGroupBy(state.metric),
          })),
        ]).then(([ts]) => {
          state.lastTs = ts;
          renderTimeseries(ts);
        }).catch(() => {});
      }
    }, 150);
  });
}

applyLanguage(false);
initCustomSelects();
updateRangeUI();
bindControls();
loadAll();
setInterval(() => {
  if (!document.hidden) loadAll({ refreshRecent: false });
}, 60000);
