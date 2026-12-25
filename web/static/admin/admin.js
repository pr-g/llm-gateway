const pathName = location.pathname;
const page = pathName.startsWith('/admin/')
  ? pathName.split('/')[2]
  : (pathName === '/token' || pathName === '/token.html' ? 'api-keys' : 'providers');
const app = document.getElementById('app');
const refreshModelsBtn = document.getElementById('refreshModelsBtn');
const themeToggle = document.getElementById('themeToggle');
const THEME_KEY = 'llm-gateway-theme';
const LANG_KEY = 'llm-gateway-lang';
const I18N = window.LLM_GATEWAY_ADMIN_I18N;
let overview = null;
let modelSearch = '';
let modelProvider = '';
const expandedModels = new Set();
const pendingModelToggles = new Set();
let currentLang = document.documentElement.dataset.lang === 'en' ? 'en' : 'zh';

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
function numberLocale() {
  return currentLang === 'zh' ? 'zh-CN' : 'en-US';
}
function pageKey() {
  if (page === 'api-keys') return 'apiKeys';
  if (page === 'models' || page === 'system') return page;
  return 'providers';
}
function applyStaticI18n() {
  document.querySelectorAll('[data-i18n]').forEach((el) => {
    el.textContent = t(el.dataset.i18n);
  });
  document.querySelectorAll('[data-i18n-title]').forEach((el) => {
    el.title = t(el.dataset.i18nTitle);
  });
  document.querySelectorAll('[data-i18n-aria-label]').forEach((el) => {
    el.setAttribute('aria-label', t(el.dataset.i18nAriaLabel));
  });
  document.querySelectorAll('[data-i18n-placeholder]').forEach((el) => {
    el.placeholder = t(el.dataset.i18nPlaceholder);
  });
}

function themeName() {
  return document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light';
}
function syncThemeButton() {
  const dark = themeName() === 'dark';
  const label = dark ? t('themeLight') : t('themeDark');
  themeToggle.title = label;
  themeToggle.setAttribute('aria-label', label);
}
function syncLangButton() {
  const seg = document.getElementById('langSeg');
  if (!seg) return;
  const label = t('langLabel');
  seg.title = label;
  seg.setAttribute('aria-label', label);
  seg.querySelectorAll('button[data-lang]').forEach((btn) => {
    const active = btn.dataset.lang === currentLang;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-pressed', String(active));
  });
}
function applyLanguage() {
  document.documentElement.lang = currentLang === 'zh' ? 'zh-CN' : 'en';
  document.documentElement.dataset.lang = currentLang;
  document.title = t('docTitle');
  applyStaticI18n();
  syncThemeButton();
  syncLangButton();
  if (overview) {
    render();
  } else {
    document.getElementById('pageTitle').textContent = t(`page.${pageKey()}.title`);
    document.getElementById('pageSubtitle').textContent = t('loading');
    app.innerHTML = `<div class="card empty">${esc(t('loadingGateway'))}</div>`;
  }
}
function setLanguage(lang) {
  if (lang !== 'zh' && lang !== 'en') return;
  if (lang === currentLang) return;
  currentLang = lang;
  try { localStorage.setItem(LANG_KEY, lang); } catch (_) {}
  applyLanguage();
}
themeToggle.addEventListener('click', () => {
  const next = themeName() === 'dark' ? 'light' : 'dark';
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem(THEME_KEY, next); } catch (_) {}
  syncThemeButton();
});
document.getElementById('langSeg').addEventListener('click', (event) => {
  const button = event.target.closest('button[data-lang]');
  if (button) setLanguage(button.dataset.lang);
});

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}
function trimFixed(value, digits) {
  return Number(value.toFixed(digits)).toString();
}
function fmtNum(value) {
  const n = Number(value || 0);
  const abs = Math.abs(n);
  if (currentLang === 'zh') {
    if (abs >= 1e8) return trimFixed(n / 1e8, 2) + '亿';
    if (abs >= 1e4) return trimFixed(n / 1e4, 1) + '万';
  } else {
    if (abs >= 1e9) return trimFixed(n / 1e9, 2) + 'B';
    if (abs >= 1e6) return trimFixed(n / 1e6, 2) + 'M';
    if (abs >= 1e3) return trimFixed(n / 1e3, 1) + 'K';
  }
  return new Intl.NumberFormat(numberLocale()).format(n);
}
function fmtBytes(value) {
  let n = Number(value || 0);
  if (n >= 1024 * 1024 * 1024) return (n / 1024 / 1024 / 1024).toFixed(2) + ' GB';
  if (n >= 1024 * 1024) return (n / 1024 / 1024).toFixed(2) + ' MB';
  if (n >= 1024) return (n / 1024).toFixed(1) + ' KB';
  return n + ' B';
}
function fmtPrice(value) {
  if (value === null || value === undefined || value === '') return '-';
  const n = Number(value);
  if (!Number.isFinite(n)) return '-';
  const abs = Math.abs(n);
  const digits = abs >= 1 || abs === 0
    ? 2
    : Math.min(8, Math.max(2, Math.ceil(-Math.log10(abs)) + 3));
  return n.toLocaleString(numberLocale(), {
    minimumFractionDigits: 2,
    maximumFractionDigits: digits
  });
}
function currencySymbol(currency) {
  if (currency === 'CNY') return '¥';
  if (currency === 'USD') return '$';
  return currency ? `${currency} ` : '';
}
function fmtFactor(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return '-';
  return n.toLocaleString(numberLocale(), { maximumFractionDigits: 2 });
}
function fmtTokens(value) {
  const n = Number(value || 0);
  if (!n) return '-';
  if (n >= 1e6) return (n / 1e6).toLocaleString(numberLocale(), { maximumFractionDigits: 2 }) + 'M';
  if (n >= 1e3) return (n / 1e3).toLocaleString(numberLocale(), { maximumFractionDigits: 1 }) + 'K';
  return new Intl.NumberFormat(numberLocale()).format(n);
}
function fmtExactNumber(value) {
  const n = Number(value || 0);
  if (!n) return '';
  return new Intl.NumberFormat(numberLocale()).format(n);
}
function modalityText(list) {
  const labels = {
    text: t('modality.text'),
    image: t('modality.image'),
    audio: t('modality.audio'),
    video: t('modality.video'),
    file: t('modality.file')
  };
  const items = Array.isArray(list) ? list : [];
  if (!items.length) return '-';
  return items.map((item) => labels[item] || item).join(' / ');
}
function fmtTime(value) {
  if (!value) return t('notRecorded');
  const d = new Date(Number(value) * 1000);
  if (Number.isNaN(d.getTime())) return String(value);
  const p = (v) => String(v).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
function protocolLabel(name) {
  return {
    responses: 'Responses',
    messages: 'Messages',
    chat_completions: 'Chat Completions'
  }[name] || name || '-';
}
function protocolBadge(name) {
  const tone = name === 'responses' ? 'blue' : name === 'messages' ? 'amber' : 'green';
  return `<span class="badge ${tone}">${esc(protocolLabel(name))}</span>`;
}
function adapterLabel(name) {
  if (name === 'responses_via_chat_v1') return t('adapter.responsesViaChat');
  return name || '-';
}
function adapterBadge(name) {
  return `<span class="badge blue" title="${esc(name)}">${esc(adapterLabel(name))}</span>`;
}
function compatibilityRoute(item) {
  const incoming = {
    '/v1/responses': 'responses',
    '/v1/messages': 'messages',
    '/v1/chat/completions': 'chat_completions'
  }[item.route];
  const from = incoming
    ? protocolBadge(incoming)
    : `<code>${esc(item.route || '-')}</code>`;
  const adapter = item.adapter
    ? `<div class="compat-adapter"><span class="badge blue" title="${esc(item.adapter)}">${esc(adapterLabel(item.adapter))}</span></div>`
    : '';
  const note = incoming
    ? `<div class="compat-note">${t('compat.inbound', { route: esc(item.route), protocol: esc(protocolLabel(incoming)) })}</div>`
    : '';
  const path = incoming
    ? t('compat.path', { from: protocolLabel(incoming), to: protocolLabel(item.upstream_protocol) })
    : t('compat.to', { protocol: protocolLabel(item.upstream_protocol) });
  return `<div class="compat-route" title="${esc(path)}">
    <div class="compat-flow">${from}<span class="route-arrow">→</span>${protocolBadge(item.upstream_protocol)}</div>
    ${adapter}${note}
  </div>`;
}
function visibilityInfo(value) {
  const normalized = value || 'list';
  const info = {
    list: { label: t('visibility.list'), title: t('visibility.listTitle') },
    hide: { label: t('visibility.hide'), title: t('visibility.hideTitle') }
  }[normalized] || { label: normalized, title: normalized };
  return { normalized, label: info.label, title: info.title };
}
function badge(text, tone = '') {
  return `<span class="badge ${tone}">${esc(text)}</span>`;
}
function showToast(text, tone = '', options = {}) {
  return window.LLMGatewayToast.show(text, {
    tone,
    closeLabel: t('toast.dismiss'),
    ...options
  });
}
function dismissToasts() {
  window.LLMGatewayToast.dismissAll();
}
async function getJSON(url, options) {
  const res = await fetch(url, { cache: 'no-store', ...(options || {}) });
  let payload = null;
  try { payload = await res.json(); } catch (_) {}
  if (!res.ok) {
    const message = payload?.error?.message || `${res.status} ${res.statusText}`;
    throw new Error(message);
  }
  return payload;
}
async function load() {
  try {
    overview = await getJSON('/api/admin/overview');
    render();
  } catch (err) {
    app.innerHTML = `<div class="card empty">${esc(t('loadFailed', { message: err.message }))}</div>`;
    showToast(t('loadFailed', { message: err.message }), 'error');
  }
}
async function refreshModels() {
  if (!refreshModelsBtn) return;
  refreshModelsBtn.disabled = true;
  showToast(t('refreshingModels'), 'warn', { key: 'models-refresh', duration: 0 });
  try {
    const result = await getJSON('/api/models/refresh', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}'
    });
    await load();
    showToast(t('modelsRefreshed', { count: result.count || 0 }), 'ok', { key: 'models-refresh' });
  } catch (err) {
    showToast(t('modelsRefreshFailed', { message: err.message }), 'error', { key: 'models-refresh' });
  } finally {
    refreshModelsBtn.disabled = false;
  }
}
function renderProviders(data) {
  const providers = data.providers || [];
  const protocolCount = providers.reduce((sum, p) => sum + (p.protocols || []).length, 0);
  const adapterCount = providers.reduce((sum, p) => sum + (p.adapters || []).length, 0);
  const unconfigured = providers.filter((p) => !p.protocols_configured).length;
  const cards = `
    <div class="grid">
      <div class="card kpi"><div class="label">Provider</div><div class="value">${providers.length}</div><div class="hint">${unconfigured ? esc(t('provider.kpi.unconfigured', { count: unconfigured })) : esc(t('provider.kpi.allConfigured'))}</div></div>
      <div class="card kpi"><div class="label">${esc(t('provider.kpi.protocols'))}</div><div class="value">${protocolCount}</div><div class="hint">${esc(t('provider.kpi.passthrough'))}</div></div>
      <div class="card kpi"><div class="label">${esc(t('provider.kpi.adapters'))}</div><div class="value">${adapterCount}</div><div class="hint">${esc(t('provider.kpi.adaptersHint'))}</div></div>
      <div class="card kpi"><div class="label">${esc(t('provider.kpi.models'))}</div><div class="value">${fmtNum(data.catalog?.model_count || 0)}</div><div class="hint">${esc(t('provider.kpi.updatedAt', { time: fmtTime(data.catalog?.updated_at) }))}</div></div>
    </div>`;
  const items = providers.map((provider) => {
    const protocols = (provider.protocols || []).map((item) => {
      const endpoint = item.endpoint ? `<code>${esc(item.endpoint)}</code>` : `<span class="meta">${esc(t('provider.baseUrlJoin'))}</span>`;
      return `<div style="margin:6px 0">${protocolBadge(item.id)} ${endpoint} ${badge(t('provider.auth', { auth: item.auth || 'default' }))}</div>`;
    }).join('') || `<span class="meta">${esc(t('provider.noProtocols'))}</span>`;
    const adapters = (provider.adapters || []).map((item) => {
      const scope = (item.models || []).length ? item.models.map((x) => `<code>${esc(x)}</code>`).join(' ') : `<span class="meta">${esc(t('provider.allModels'))}</span>`;
      return `<div style="margin:6px 0">${adapterBadge(item.name)} ${item.profile ? badge(`profile: ${item.profile}`) : ''}${item.legacy ? badge(t('provider.legacyCompat'), 'amber') : ''}<div class="meta">${t('provider.modelScope', { scope })}</div></div>`;
    }).join('') || `<span class="meta">${esc(t('provider.none'))}</span>`;
    const warning = provider.protocols_configured ? '' : `<div class="banner show warn" style="margin:8px 0">${t('provider.warning')}</div>`;
    return `<section class="card">
      <div class="provider-head"><div><span class="provider-name">${esc(provider.display_name)}</span> <code>${esc(provider.id)}</code></div><div>${badge(t('provider.modelCount', { count: provider.model_count || 0 }), 'green')}${badge(t('provider.prefix', { prefix: provider.prefix || '-' }))}</div></div>
      ${warning}
      <dl class="kv">
        <dt>Base URL</dt><dd>${provider.base_url ? `<code>${esc(provider.base_url)}</code>` : '-'}</dd>
        <dt>${esc(t('provider.nativeProtocols'))}</dt><dd>${protocols}</dd>
        <dt>${esc(t('provider.adapters'))}</dt><dd>${adapters}</dd>
        <dt>${esc(t('provider.modelOverrides'))}</dt><dd>${Object.keys(provider.model_overrides || {}).length ? Object.entries(provider.model_overrides).map(([k, v]) => `<code>${esc(k)}</code> → ${v.map(protocolBadge).join(' ')}`).join('<br>') : `<span class="meta">${esc(t('provider.none'))}</span>`}</dd>
      </dl>
    </section>`;
  }).join('');
  app.innerHTML = cards + `<div class="section-title"><h2>${esc(t('provider.sectionTitle'))}</h2><span class="meta">${esc(t('provider.sectionMeta'))}</span></div><div class="provider-list">${items || `<div class="card empty">${esc(t('provider.empty'))}</div>`}</div>`;
}
function reasoningText(levels) {
  if (!Array.isArray(levels) || !levels.length) return '-';
  return levels.map((item) => typeof item === 'string' ? item : (item.effort || item.level || item.name || '')).filter(Boolean).join(' / ') || '-';
}
function shortModelName(model) {
  let name = String(model.display_name || model.slug || '').trim();
  for (const provider of [model.provider_name, model.provider]) {
    const providerName = String(provider || '').trim();
    if (!providerName) continue;
    for (const separator of ['/', ' · ']) {
      const prefix = `${providerName}${separator}`;
      if (name.toLowerCase().startsWith(prefix.toLowerCase())) {
        name = name.slice(prefix.length);
        break;
      }
    }
    if (name) break;
  }
  return name || model.slug || '-';
}
function pricingSourceType(price) {
  return price?.source_type || price?.source?.type || 'local';
}
function pricingSourceLabel(price) {
  const type = pricingSourceType(price);
  if (type === 'local') return t('pricing.sourceLocal');
  if (type === 'models_dev') return 'models.dev';
  if (type === 'litellm') return 'LiteLLM';
  return price.source_label || type;
}
function pricingRuleSummary(price) {
  if (!price) return '';
  if (currentLang === 'en') return price.rule_summary_en || price.rule_summary || '';
  return price.rule_summary_zh || price.rule_summary || '';
}
function pricingNotes(price) {
  const symbol = currencySymbol(price.currency);
  const notes = [];
  if (price.cache_read !== null && price.cache_read !== undefined) {
    notes.push(t('pricing.cacheRead', { price: `${symbol}${fmtPrice(price.cache_read)}` }));
  }
  if (price.cache_write !== null && price.cache_write !== undefined) {
    notes.push(t('pricing.cacheWrite', { price: `${symbol}${fmtPrice(price.cache_write)}` }));
  }
  if (price.tiers > 0) notes.push(t('pricing.tiers', { count: price.tiers }));
  const ruleSummary = pricingRuleSummary(price);
  if (ruleSummary) notes.push(pricingSummaryText(ruleSummary));
  else if (price.adapter_summary) notes.push(pricingSummaryText(price.adapter_summary));
  else if (Number(price.peak_multiplier || 1) > 1) notes.push(t('pricing.peak', { factor: fmtFactor(price.peak_multiplier) }));
  if (pricingSourceType(price) !== 'local') notes.push(pricingSourceLabel(price));
  return notes;
}
function pricingAdapterLabel(price) {
  const adapter = price.adapter || '';
  if (adapter === 'standard') return t('pricing.standard');
  if (adapter === 'conditional') return t('pricing.conditional');
  if (adapter === 'weekday_peak') return currentLang === 'zh' ? '工作日峰谷' : 'Weekday peak/off-peak';
  if (adapter === 'deepseek_weekday_peak') return currentLang === 'zh' ? 'DeepSeek 工作日峰谷' : 'DeepSeek weekday peak/off-peak';
  return price.adapter_label || t('pricing.standard');
}
function pricingSummaryText(summary) {
  if (!summary || currentLang !== 'en') return summary || '';
  const translated = {
    '工作日峰时计价，周末空闲': 'Weekday peak pricing; off-peak on weekends',
    '工作日峰时计价，周末及节假日空闲': 'Weekday peak pricing; off-peak on weekends and holidays',
    '工作日峰时 ×2，周末及法定节假日空闲': 'Weekday peak ×2; off-peak on weekends and holidays'
  };
  return translated[summary] || summary;
}
function pricingSummary(price) {
  if (!price) return `<span class="meta">${esc(t('pricing.unconfigured'))}</span>`;
  const symbol = currencySymbol(price.currency);
  const notes = pricingNotes(price);
  return `<div class="price-main">${esc(symbol + fmtPrice(price.input))}<span class="price-slash">/</span>${esc(symbol + fmtPrice(price.output))}</div>
    ${notes.length ? `<div class="price-note">${esc(notes.join(' · '))}</div>` : ''}`;
}
function pricingDetail(price) {
  if (!price) return `<span class="meta">${esc(t('pricing.unconfiguredPrice'))}</span>`;
  const symbol = currencySymbol(price.currency);
  const cacheRead = price.cache_read === null || price.cache_read === undefined
    ? `<dd class="muted-value">${esc(t('pricing.sameAsInput'))}</dd>`
    : `<dd>${esc(symbol + fmtPrice(price.cache_read))}</dd>`;
  const cacheWrite = price.cache_write === null || price.cache_write === undefined
    ? `<dd class="muted-value">${esc(t('pricing.notConfigured'))}</dd>`
    : `<dd>${esc(symbol + fmtPrice(price.cache_write))}</dd>`;
  const ruleTitle = pricingAdapterLabel(price);
  const ruleSummary = pricingRuleSummary(price);
  const sourceLabel = pricingSourceLabel(price);
  const sourceLine = price.updated_at
    ? t('pricing.sourceUpdated', { source: sourceLabel, time: fmtTime(price.updated_at) })
    : t('pricing.source', { source: sourceLabel });
  const metas = [t('pricing.currency', { currency: price.currency || '-' })];
  if (Number(price.peak_multiplier || 1) > 1) metas.push(t('pricing.peak', { factor: fmtFactor(price.peak_multiplier) }));
  if (price.tiers > 0) metas.push(t('pricing.tiers', { count: price.tiers }));
    return `<dl class="price-detail">
      <div><dt>${esc(t('pricing.input'))}</dt><dd>${esc(symbol + fmtPrice(price.input))}</dd></div>
      <div><dt>${esc(t('pricing.output'))}</dt><dd>${esc(symbol + fmtPrice(price.output))}</dd></div>
      <div><dt>${esc(t('pricing.cacheReadLabel'))}</dt>${cacheRead}</div>
      <div><dt>${esc(t('pricing.cacheWriteLabel'))}</dt>${cacheWrite}</div>
    </dl>
    <div class="price-rule">
      <div>${esc(t('pricing.rule', { rule: ruleTitle }))}</div>
      ${ruleSummary ? `<div>${esc(pricingSummaryText(ruleSummary))}</div>` : (price.adapter_summary ? `<div>${esc(pricingSummaryText(price.adapter_summary))}</div>` : '')}
      <div>${esc(sourceLine)}</div>
      <div>${esc(metas.join(' · '))}</div>
    </div>`;
}
function reasoningChips(levels) {
  if (!Array.isArray(levels) || !levels.length) return '<span class="meta">-</span>';
  const chips = levels.map((item) => {
    if (typeof item === 'string') return `<span class="reasoning-chip">${esc(item)}</span>`;
    const label = item.effort || item.level || item.name || '';
    if (!label) return '';
    return `<span class="reasoning-chip" title="${esc(item.description || '')}">${esc(label)}</span>`;
  }).filter(Boolean);
  return chips.length ? `<div class="reasoning-chips">${chips.join('')}</div>` : '<span class="meta">-</span>';
}
function modelRow(model) {
  const open = expandedModels.has(model.slug);
  const enabled = model.enabled !== false;
  const name = shortModelName(model);
  const displayTitle = [model.display_name, model.description].filter(Boolean).join(currentLang === 'zh' ? '：' : ': ');
  const native = (model.native_protocols || []).map(protocolBadge).join('') || `<span class="meta">${esc(t('model.notDeclared'))}</span>`;
  const inference = model.protocols_configured
    ? ''
    : `<span class="badge amber" title="${esc(t('model.inferredTitle'))}">${esc(t('model.inferred'))}</span>`;
  const compatCount = (model.compatibility || []).length;
  const exactContext = fmtExactNumber(model.context_window);
  const exactOutput = fmtExactNumber(model.max_output_tokens);
  const availability = modelAvailabilityHtml(name, model.slug, model.visibility, enabled);
  return `<tr class="model-row${open ? ' is-open' : ''}${enabled ? '' : ' is-disabled'}" data-model="${esc(model.slug)}" data-visibility="${esc(model.visibility || 'list')}">
      <td class="col-model">
        <div class="model-name" title="${esc(displayTitle)}">${esc(name)}</div>
        <code class="model-slug">${esc(model.slug)}</code>
      </td>
      <td class="col-protocol">
        <div class="protocol-tags">${native}${inference}</div>
        ${compatCount ? `<div class="model-compat-note">${esc(t('model.compatRoutes', { count: compatCount }))}</div>` : ''}
      </td>
      <td class="col-visibility">${availability}</td>
      <td class="col-num" title="${esc(exactContext ? `${exactContext} tokens` : '')}">${esc(fmtTokens(model.context_window))}</td>
      <td class="col-num" title="${esc(exactOutput ? `${exactOutput} tokens` : '')}">${esc(fmtTokens(model.max_output_tokens))}</td>
      <td class="col-modality">${esc(modalityText(model.input_modalities))}</td>
      <td class="col-reasoning">${esc(reasoningText(model.supported_reasoning_levels))}</td>
      <td class="col-price">${pricingSummary(model.pricing)}</td>
      <td class="col-expand"><button class="expand-btn" type="button" aria-expanded="${open}" aria-label="${esc(open ? t('model.collapse', { name }) : t('model.expand', { name }))}" title="${esc(open ? t('model.collapseTitle') : t('model.expandTitle'))}">
          <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 6l4 4 4-4"/></svg>
        </button></td>
    </tr>`;
}
function modelAvailabilityHtml(name, slug, visibility, enabled) {
  const switchLabel = enabled
    ? t('model.switchAriaDisable', { name })
    : t('model.switchAriaEnable', { name });
  const switchTitle = enabled
    ? t('model.switchDisableTitle')
    : t('model.switchEnableTitle');
  const info = enabled ? visibilityInfo(visibility) : { normalized: 'disabled', label: t('visibility.disabled') };
  const tone = info.normalized === 'list' ? 'list' : (info.normalized === 'hide' ? 'hide' : 'disabled');
  return `<button class="visibility-toggle ${tone}" type="button" role="switch" aria-checked="${enabled}" aria-label="${esc(switchLabel)}" title="${esc(switchTitle)}" data-action="toggle-model" data-model="${esc(slug)}" data-enabled="${enabled}">
    <span class="visibility-marker ${tone === 'list' ? '' : tone}" aria-hidden="true"></span>
    <span>${esc(info.label)}</span>
  </button>`;
}
function modelDetailRow(model) {
  const open = expandedModels.has(model.slug);
  const native = (model.native_protocols || []).map(protocolBadge).join('') || `<span class="meta">${esc(t('model.notDeclared'))}</span>`;
  const configured = model.protocols_configured
    ? `<span class="badge green">${esc(t('model.explicit'))}</span>`
    : `<span class="badge amber" title="${esc(t('model.inferredTitle'))}">${esc(t('model.compatInferred'))}</span>`;
  const compat = (model.compatibility || []).map(compatibilityRoute).join('')
    || `<span class="meta">${esc(t('model.noCompat'))}</span>`;
  const exactContext = fmtExactNumber(model.context_window);
  const exactOutput = fmtExactNumber(model.max_output_tokens);
  return `<tr class="model-detail-row"${open ? '' : ' hidden'}>
      <td colspan="9">
        <div class="model-detail-panel">
          <section class="detail-block">
            <h4>${esc(t('model.sectionProtocols'))}</h4>
            <div class="detail-field">
              <div class="detail-label">${esc(t('model.nativeProtocols'))} ${configured}</div>
              <div class="protocol-tags">${native}</div>
            </div>
            <div class="detail-field">
              <div class="detail-label">${esc(t('model.compatRouteLabel'))}</div>
              ${compat}
            </div>
          </section>
          <section class="detail-block">
            <h4>${esc(t('model.sectionCapabilities'))}</h4>
            <dl class="model-specs">
              <div><dt>${esc(t('model.contextWindow'))}</dt><dd>${esc(fmtTokens(model.context_window))}${exactContext ? ` <span class="spec-exact">${esc(exactContext)}</span>` : ''}</dd></div>
              <div><dt>${esc(t('model.maxOutput'))}</dt><dd>${esc(fmtTokens(model.max_output_tokens))}${exactOutput ? ` <span class="spec-exact">${esc(exactOutput)}</span>` : ''}</dd></div>
              <div><dt>${esc(t('model.inputModalities'))}</dt><dd>${esc(modalityText(model.input_modalities))}</dd></div>
              <div><dt>${esc(t('model.outputModalities'))}</dt><dd>${esc(modalityText(model.output_modalities))}</dd></div>
              <div><dt>${esc(t('model.reasoningLevels'))}</dt><dd>${reasoningChips(model.supported_reasoning_levels)}</dd></div>
            </dl>
          </section>
          <section class="detail-block">
            <h4>${esc(t('model.sectionPricing'))} <span>${esc(t('pricing.perMillion'))}</span></h4>
            ${pricingDetail(model.pricing)}
          </section>
        </div>
      </td>
    </tr>`;
}
function providerDirectory(data) {
  const directory = new Map();
  for (const provider of data.providers || []) {
    directory.set(provider.id, {
      id: provider.id,
      name: provider.display_name || provider.id,
      prefix: provider.prefix || `${provider.id}/`
    });
  }
  for (const model of data.models || []) {
    if (!directory.has(model.provider)) {
      directory.set(model.provider, {
        id: model.provider,
        name: model.provider_name || model.provider || '-',
        prefix: `${model.provider}/`
      });
    }
  }
  return directory;
}
function filteredModelList(data) {
  const allModels = data.models || [];
  const query = modelSearch.trim().toLowerCase();
  return allModels.filter((model) => {
    if (modelProvider && model.provider !== modelProvider) return false;
    if (!query) return true;
    const haystack = [
      model.slug,
      model.display_name,
      model.provider_name,
      model.provider,
      model.description,
      ...(model.native_protocols || []).map(protocolLabel)
    ].join(' ').toLowerCase();
    return haystack.includes(query);
  });
}
function groupModelsByProvider(models, directory) {
  const groups = new Map();
  for (const model of models) {
    const key = model.provider || '';
    if (!groups.has(key)) {
      const info = directory.get(key) || { name: key || '-', prefix: `${key}/` };
      groups.set(key, { key, name: info.name, prefix: info.prefix, models: [] });
    }
    groups.get(key).models.push(model);
  }
  const result = [...groups.values()].sort((a, b) => a.name.localeCompare(b.name, numberLocale()));
  return result;
}
function renderCatalogBody(data) {
  const allModels = data.models || [];
  if (!allModels.length) {
    return `<div class="card empty-state">${esc(t('catalog.empty'))}</div>`;
  }
  const filtered = filteredModelList(data);
  if (!filtered.length) {
    return `<div class="card empty-state">
      <div>${esc(t('catalog.noMatch'))}</div>
      <button class="btn" type="button" data-action="clear-filters">${esc(t('catalog.clearFilters'))}</button>
    </div>`;
  }
  const groups = groupModelsByProvider(filtered, providerDirectory(data));
  return `<div class="catalog-panel"><div class="catalog-scroll-hint">${esc(t('catalog.scrollHint'))}</div><div class="catalog-scroll"><table class="catalog-table">
      <thead><tr>
        <th scope="col">${esc(t('catalog.col.model'))}</th>
        <th scope="col">${esc(t('catalog.col.nativeProtocols'))}</th>
        <th scope="col">${esc(t('catalog.col.status'))}</th>
        <th scope="col" class="num-col">${esc(t('catalog.col.context'))}</th>
        <th scope="col" class="num-col">${esc(t('catalog.col.maxOutput'))}</th>
        <th scope="col">${esc(t('catalog.col.modalities'))}</th>
        <th scope="col">${esc(t('catalog.col.reasoning'))}</th>
        <th scope="col">${esc(t('catalog.col.price'))} <span class="th-note">${esc(t('pricing.perMillion'))}</span></th>
        <th scope="col"><span class="sr-only">${esc(t('catalog.col.expand'))}</span></th>
      </tr></thead>
      ${groups.map((group) => `<tbody class="catalog-group">
        <tr class="group-row"><th colspan="9" scope="rowgroup">
          <span class="group-name">${esc(group.name)}</span>
          <code class="group-prefix">${esc(group.prefix)}</code>
          <span class="group-count">${esc(t('catalog.modelCount', { count: group.models.length }))}</span>
        </th></tr>
        ${group.models.map((model) => modelRow(model) + modelDetailRow(model)).join('')}
      </tbody>`).join('')}
    </table></div></div>`;
}
function toggleModelRow(row) {
  const slug = row.dataset.model;
  const detail = row.nextElementSibling;
  if (!slug || !detail || !detail.classList.contains('model-detail-row')) return;
  const open = !expandedModels.has(slug);
  if (open) expandedModels.add(slug); else expandedModels.delete(slug);
  row.classList.toggle('is-open', open);
  detail.hidden = !open;
  const button = row.querySelector('.expand-btn');
  if (button) {
    button.setAttribute('aria-expanded', String(open));
    const name = row.querySelector('.model-name')?.textContent || '';
    button.setAttribute('aria-label', open ? t('model.collapse', { name }) : t('model.expand', { name }));
    button.title = open ? t('model.collapseTitle') : t('model.expandTitle');
  }
}
async function toggleModelVisibility(button) {
  const slug = button.dataset.model;
  const nextEnabled = button.dataset.enabled !== 'true';
  if (!slug || pendingModelToggles.has(slug)) return;
  pendingModelToggles.add(slug);
  const model = (overview?.models || []).find((item) => item.slug === slug);
  const previousEnabled = model ? model.enabled !== false : !nextEnabled;
  const row = button.closest('tr.model-row');
  if (model) model.enabled = nextEnabled;
  updateModelRowState(row, nextEnabled);
  try {
    const result = await getJSON('/api/admin/models/visibility', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model: slug, enabled: nextEnabled }),
    });
    const actualEnabled = result && typeof result.enabled === 'boolean' ? result.enabled : nextEnabled;
    if (model) model.enabled = actualEnabled;
    if (actualEnabled !== nextEnabled) updateModelRowState(row, actualEnabled);
    showToast(t(actualEnabled ? 'catalog.modelEnabled' : 'catalog.modelDisabled', { model: slug }), 'ok', {
      key: `model-toggle:${slug}`
    });
  } catch (err) {
    if (model) model.enabled = previousEnabled;
    updateModelRowState(row, previousEnabled);
    showToast(t('catalog.modelUpdateFailed', { message: err.message }), 'error', {
      key: `model-toggle:${slug}`
    });
  } finally {
    pendingModelToggles.delete(slug);
  }
}
function updateModelRowState(row, enabled) {
  if (!row) return;
  const name = row.querySelector('.model-name')?.textContent || '';
  const slug = row.dataset.model || '';
  const visibility = row.dataset.visibility || 'list';
  row.classList.toggle('is-disabled', !enabled);
  const statusCell = row.querySelector('.col-visibility');
  if (statusCell) {
    statusCell.innerHTML = modelAvailabilityHtml(name, slug, visibility, enabled);
    const nextSwitch = statusCell.querySelector('[data-action="toggle-model"]');
    if (nextSwitch) nextSwitch.focus();
  }
}
function renderModels(data) {
  const allModels = data.models || [];
  const directory = providerDirectory(data);
  if (modelProvider && !directory.has(modelProvider)) modelProvider = '';
  const providerCounts = new Map();
  for (const model of allModels) {
    providerCounts.set(model.provider, (providerCounts.get(model.provider) || 0) + 1);
  }
  const providerOptions = [...directory.values()]
    .filter((provider) => providerCounts.has(provider.id))
    .sort((a, b) => a.name.localeCompare(b.name, numberLocale()))
    .map((provider) => `<option value="${esc(provider.id)}"${provider.id === modelProvider ? ' selected' : ''}>${esc(provider.name)} (${providerCounts.get(provider.id)})</option>`)
    .join('');
  const filteredCount = filteredModelList(data).length;
  app.innerHTML = `
    <div class="model-filter-bar">
      <input id="modelSearch" type="search" placeholder="${esc(t('catalog.searchPlaceholder'))}" aria-label="${esc(t('catalog.searchAria'))}" value="${esc(modelSearch)}" />
      <select id="providerFilter" aria-label="${esc(t('catalog.providerFilterAria'))}">
        <option value="">${esc(t('catalog.allProviders'))}</option>${providerOptions}
      </select>
      <span class="model-filter-count" id="modelCount">${esc(t('catalog.showing', { filtered: filteredCount, total: allModels.length }))}</span>
      <span class="model-catalog-meta">${esc(t('catalog.cacheUpdated', { time: fmtTime(data.catalog?.updated_at) }))}</span>
    </div>
    <div id="modelResults">${renderCatalogBody(data)}</div>`;
  const searchInput = document.getElementById('modelSearch');
  const providerSelect = document.getElementById('providerFilter');
  const results = document.getElementById('modelResults');
  const updateResults = () => {
    const current = overview || data;
    const count = filteredModelList(current).length;
    document.getElementById('modelCount').textContent = t('catalog.showing', { filtered: count, total: (current.models || []).length });
    results.innerHTML = renderCatalogBody(current);
  };
  searchInput.addEventListener('input', () => {
    modelSearch = searchInput.value;
    updateResults();
  });
  providerSelect.addEventListener('change', () => {
    modelProvider = providerSelect.value;
    updateResults();
  });
  results.addEventListener('click', (event) => {
    const clear = event.target.closest('[data-action="clear-filters"]');
    if (clear) {
      modelSearch = '';
      modelProvider = '';
      searchInput.value = '';
      providerSelect.value = '';
      updateResults();
      searchInput.focus();
      return;
    }
    const toggle = event.target.closest('[data-action="toggle-model"]');
    if (toggle) {
      event.stopPropagation();
      toggleModelVisibility(toggle);
      return;
    }
    const row = event.target.closest('tr.model-row');
    if (row) toggleModelRow(row);
  });
}
function renderSystem(data) {
  const gateway = data.gateway || {};
  const catalog = data.catalog || {};
  const storage = data.storage || {};
  const recordMaxBytes = storage.records_max_bytes
    ? t('system.recordsMaxPayload', { size: fmtBytes(storage.records_max_bytes) })
    : t('system.recordsUnlimited');
  const recordLimits = [
    t('system.recordsBytes', { size: fmtBytes(storage.records_bytes || 0) }),
    storage.records_max_total_bytes
      ? t('system.recordsMaxTotal', { size: fmtBytes(storage.records_max_total_bytes) })
      : t('system.recordsMaxTotalUnlimited'),
    recordMaxBytes,
    storage.records_max_rows
      ? t('system.recordsMaxRows', { rows: fmtNum(storage.records_max_rows) })
      : '',
  ].filter(Boolean).join(' · ');
  const cacheRows = Object.entries(catalog.provider_cache || {}).map(([id, item]) => `<tr><td><code>${esc(id)}</code></td><td>${fmtNum(item.model_count || 0)}</td><td>${esc(fmtTime(item.checked_at))}</td><td>${item.source_url ? `<code>${esc(item.source_url)}</code>` : '-'}</td></tr>`).join('');
  const catalogError = catalog.error ? `<div class="banner show error">${esc(t('system.snapshotError', { error: catalog.error }))}</div>` : '';
  app.innerHTML = `
    ${catalogError}
    <div class="grid">
      <div class="card kpi"><div class="label">${esc(t('system.listen'))}</div><div class="value" style="font-size:17px">${esc(gateway.listen || '-')}</div><div class="hint">${esc(gateway.stats_enabled ? t('system.statsEnabled') : t('system.statsDisabled'))}</div></div>
      <div class="card kpi"><div class="label">${esc(t('system.catalog'))}</div><div class="value">${fmtNum(catalog.model_count || 0)}</div><div class="hint">${esc(t('provider.kpi.updatedAt', { time: fmtTime(catalog.updated_at) }))}</div></div>
      <div class="card kpi"><div class="label">${esc(t('system.autoRefresh'))}</div><div class="value">${gateway.refresh_interval_sec || 0}s</div><div class="hint">${esc(t('system.ttlHint'))}</div></div>
      <div class="card kpi"><div class="label">${esc(t('system.storageUsage'))}</div><div class="value">${fmtBytes(storage.total_bytes || 0)}</div><div class="hint">${esc(t('system.storageHint', { rows: fmtNum(storage.rows || 0), days: storage.retention_days || 0 }))}</div></div>
      <div class="card kpi"><div class="label">${esc(t('system.records'))}</div><div class="value">${storage.records_enabled ? fmtBytes(storage.records_bytes || 0) : '-'}</div><div class="hint">${storage.records_enabled ? esc(t('system.recordsEnabled', { rows: fmtNum(storage.records_rows || 0), days: storage.records_retention_days || 0 })) : esc(t('system.recordsDisabled'))}</div></div>
    </div>
    <div class="section-title"><h2>${esc(t('system.runtimeConfig'))}</h2></div>
    <section class="card"><dl class="kv">
      <dt>${esc(t('system.configFile'))}</dt><dd><code>${esc(gateway.config_path || '-')}</code></dd>
      <dt>${esc(t('system.defaultModel'))}</dt><dd><code>${esc(gateway.default_model || '-')}</code></dd>
      <dt>${esc(t('system.modelCache'))}</dt><dd><code>${esc(gateway.model_cache_path || '-')}</code></dd>
      <dt>${esc(t('system.codexCatalog'))}</dt><dd><code>${esc(gateway.codex_catalog_path || '-')}</code></dd>
      <dt>${esc(t('system.statsDb'))}</dt><dd>${storage.enabled ? `<code>${esc(storage.file || '-')}</code>` : esc(t('system.disabled'))}${storage.enabled ? ` · ${fmtBytes(storage.db_bytes || 0)} + WAL ${fmtBytes(storage.wal_bytes || 0)}` : ''}</dd>
      <dt>${esc(t('system.records'))}</dt><dd>${storage.records_enabled ? `${esc(t('system.recordsEnabled', { rows: fmtNum(storage.records_rows || 0), days: storage.records_retention_days || 0 }))} · ${esc(recordLimits)}` : esc(t('system.recordsDisabled'))}</dd>
    </dl></section>
    <div class="section-title"><h2>${esc(t('system.providerCache'))}</h2><span class="meta">${esc(t('system.providerCacheMeta'))}</span></div>
    <div class="table-wrap"><table>
      <thead><tr><th>${esc(t('system.col.provider'))}</th><th>${esc(t('system.col.models'))}</th><th>${esc(t('system.col.lastCheck'))}</th><th>${esc(t('system.col.source'))}</th></tr></thead>
      <tbody>${cacheRows || `<tr><td colspan="4" class="empty">${esc(t('system.noCache'))}</td></tr>`}</tbody>
    </table></div>`;
}
function copyText(text, button) {
  const original = button.textContent;
  const done = () => {
    button.textContent = t('apikey.copied');
    setTimeout(() => { button.textContent = original; }, 1200);
  };
  const fallback = () => {
    const area = document.createElement('textarea');
    area.value = text;
    area.style.position = 'fixed';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();
    try { document.execCommand('copy'); } catch (_) {}
    document.body.removeChild(area);
  };
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(done).catch(() => { fallback(); done(); });
  } else {
    fallback();
    done();
  }
}
function fmtIsoTime(value) {
  if (!value) return '-';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  const pad = (part) => String(part).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}
function normalizePublicOrigin(value, fallback) {
  const raw = String(value || '').trim();
  if (!raw) return fallback;
  try {
    const parsed = new URL(raw);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return fallback;
    return parsed.origin;
  } catch (_) {
    return fallback;
  }
}
function vscodeProtocolForModel(modelInfo) {
  if (!modelInfo) return 'chat-completions';
  const native = Array.isArray(modelInfo.native_protocols) ? modelInfo.native_protocols : [];
  const compatibility = Array.isArray(modelInfo.compatibility) ? modelInfo.compatibility : [];
  if (native.includes('responses') || compatibility.some((item) => item.route === '/v1/responses')) {
    return 'responses';
  }
  if (native.includes('messages')) return 'messages';
  return 'chat-completions';
}
function modelSupportsResponses(modelInfo) {
  return vscodeProtocolForModel(modelInfo) === 'responses';
}
function vscodeEndpointPath(apiType) {
  if (apiType === 'responses') return '/v1/responses';
  if (apiType === 'messages') return '/v1/messages';
  return '/v1/chat/completions';
}
function buildVscodeModel(modelInfo, origin, apiType = 'responses', providerApiType = apiType) {
  const id = String(modelInfo.slug || '');
  let contextWindow = Number(modelInfo.context_window || 0);
  if (!Number.isFinite(contextWindow) || contextWindow < 1024) contextWindow = 128000;
  let maxOutputTokens = Number(modelInfo.max_output_tokens || 0);
  if (!Number.isFinite(maxOutputTokens) || maxOutputTokens < 1) maxOutputTokens = Math.min(16000, contextWindow);
  if (maxOutputTokens >= contextWindow) maxOutputTokens = Math.max(1, Math.floor(contextWindow / 4));
  const model = {
    id,
    name: modelInfo.display_name || id,
    url: `${origin}${vscodeEndpointPath(apiType)}`,
    toolCalling: true,
    maxInputTokens: Math.max(1, contextWindow - maxOutputTokens),
    maxOutputTokens,
    ...(apiType === 'responses' ? { statefulResponses: false } : {}),
  };
  if (apiType !== providerApiType) model.apiType = apiType;
  const modalities = Array.isArray(modelInfo.input_modalities) ? modelInfo.input_modalities : [];
  if (modalities.includes('image')) model.vision = true;
  const reasoningLevels = Array.isArray(modelInfo.supported_reasoning_levels)
    ? modelInfo.supported_reasoning_levels
      .map((level) => (typeof level === 'string' ? level : level && level.effort))
      .filter(Boolean)
    : [];
  if (reasoningLevels.length) {
    model.thinking = true;
    model.supportsReasoningEffort = reasoningLevels;
    model.reasoningEffortFormat = apiType;
  }
  return model;
}
function vscodeCatalogModels(data) {
  const defaultModel = (data && data.gateway && data.gateway.default_model) || '<provider>/<model>';
  const models = Array.isArray(data && data.models) ? data.models : [];
  const rank = { responses: 0, messages: 1, 'chat-completions': 2 };
  return models
    .filter((item) => item && item.slug && item.visibility !== 'hide')
    .sort((a, b) => {
      if (a.slug === defaultModel && b.slug !== defaultModel) return -1;
      if (b.slug === defaultModel && a.slug !== defaultModel) return 1;
      const protocolDiff = rank[vscodeProtocolForModel(a)] - rank[vscodeProtocolForModel(b)];
      if (protocolDiff) return protocolDiff;
      return String(a.slug).localeCompare(String(b.slug), numberLocale());
    });
}
function buildVscodeConfig(data, origin) {
  const defaultModel = (data && data.gateway && data.gateway.default_model) || '<provider>/<model>';
  const models = Array.isArray(data && data.models) ? data.models : [];
  const visible = vscodeCatalogModels(data);
  const fallback = models.find((item) => item.slug === defaultModel) || { slug: defaultModel };
  const selected = visible[0] || fallback;
  const apiType = vscodeProtocolForModel(selected);
  return JSON.stringify([
    {
      name: 'LLM Gateway',
      vendor: 'customendpoint',
      apiKey: '${input:llmGatewayApiKey}',
      apiType,
      models: [buildVscodeModel(selected, origin, apiType, apiType)],
    },
  ], null, 2);
}
function apiKeyHistoryHtml(tokens) {
  if (!tokens.length) {
    return `<tr><td colspan="5" class="empty">${esc(t('apikey.historyEmpty'))}</td></tr>`;
  }
  return tokens.map((token) => {
    const active = token.status === 'active' && !token.revoked_at;
    const status = active
      ? `<span class="badge green">${esc(t('apikey.statusActive'))}</span>`
      : `<span class="badge red">${esc(t('apikey.statusRevoked'))}</span>${token.revoked_at ? `<div class="token-revoked-at">${esc(t('apikey.revokedAt', { time: fmtIsoTime(token.revoked_at) }))}</div>` : ''}`;
    const action = active
      ? `<button class="btn small danger" type="button" data-revoke-token="${esc(token.id)}">${esc(t('apikey.revoke'))}</button>`
      : '<span class="meta">-</span>';
    return `<tr>
      <td>${esc(token.label)}</td>
      <td><code class="token-id">#${esc(token.id)}</code></td>
      <td>${esc(fmtIsoTime(token.created_at))}</td>
      <td>${status}</td>
      <td>${action}</td>
    </tr>`;
  }).join('');
}
function renderTokenHistory() {
  const body = document.getElementById('apiKeyHistoryBody');
  if (!body) return;
  const tokens = overview && overview.access && Array.isArray(overview.access.tokens)
    ? overview.access.tokens
    : [];
  body.innerHTML = apiKeyHistoryHtml(tokens);
}
function renderApiKeys(data) {
  const defaultModel = (data && data.gateway && data.gateway.default_model) || '<provider>/<model>';
  const origin = window.location.origin;
  const access = (data && data.access) || {};
  const applyEnabled = access.apply_enabled !== false;
  const tokens = Array.isArray(access.tokens) ? access.tokens : [];
  const vscodeConfig = buildVscodeConfig(data, origin);
  const vscodeModels = vscodeCatalogModels(data);
  const vscodeNote = !vscodeModels.length
    ? t('apikey.vscodeNoModels')
    : (modelSupportsResponses(vscodeModels[0]) ? t('apikey.vscodeAllModelsNote') : t('apikey.vscodeNoResponsesNote'));
  const endpointRows = [
    ['customBaseUrl', 'apikey.endpointBase', `${origin}/v1`],
    ['customResponsesUrl', 'apikey.endpointResponses', `${origin}/v1/responses`, true],
    ['customChatUrl', 'apikey.endpointChat', `${origin}/v1/chat/completions`],
    ['customMessagesUrl', 'apikey.endpointMessages', `${origin}/v1/messages`],
    ['customModelsUrl', 'apikey.endpointModels', `${origin}/v1/models`],
    ['customModelId', 'apikey.modelId', defaultModel],
    ['customAuthHeader', 'apikey.authHeader', 'Authorization: Bearer <API Key>\nx-api-key: <API Key>'],
  ].map(([id, labelKey, value, recommended]) => `
    <div class="endpoint-item">
      <div class="endpoint-label">${esc(t(labelKey))}${recommended ? ` <span class="badge green">${esc(t('apikey.recommended'))}</span>` : ''}</div>
      <div class="copy-row">
        <code class="endpoint-value" id="${id}">${esc(value)}</code>
        <button class="btn small" data-copy-target="${id}" type="button">${esc(t('apikey.copy'))}</button>
      </div>
    </div>`).join('');
  app.innerHTML = `
    <div class="api-key-wrap api-key-stack">
      <section class="card">
        <div class="section-title" style="margin-top:0">
          <h2>${esc(t('apikey.title'))}</h2>
          <span class="meta">${esc(t('apikey.subtitle'))}</span>
        </div>
        ${applyEnabled ? `<form id="applyForm">
          <div class="field">
            <label for="labelInput">${esc(t('apikey.label'))}</label>
            <input id="labelInput" type="text" maxlength="40" required autocomplete="off" placeholder="${esc(t('apikey.placeholder'))}" />
            <div class="hint">${esc(t('apikey.hint'))}</div>
          </div>
          <button class="btn primary" id="applyBtn" type="submit">${esc(t('apikey.submit'))}</button>
        </form>` : `<div class="note">${esc(t('apikey.applyDisabled'))}</div>`}
        <div class="api-key-result" id="applyResult">
          <div class="result-title">${esc(t('apikey.issuedPrefix'))} <strong id="resultLabel"></strong>${t('apikey.issuedSuffix') ? ` ${esc(t('apikey.issuedSuffix'))}` : ''}</div>
          <div class="field">
            <label for="tokenValue">${esc(t('apikey.tokenLabel'))}</label>
            <div class="copy-row">
              <input id="tokenValue" readonly />
              <button class="btn small" id="copyTokenBtn" type="button">${esc(t('apikey.copy'))}</button>
            </div>
          </div>
          <div class="snippet-block">
            <div class="snippet-head">
              <span>${esc(t('apikey.baseUrl'))}</span>
              <button class="btn small" data-copy-target="baseUrl" type="button">${esc(t('apikey.copy'))}</button>
            </div>
            <pre id="baseUrl"></pre>
          </div>
          <div class="snippet-block">
            <div class="snippet-head">
              <span>${esc(t('apikey.codexSnippet'))}</span>
              <button class="btn small" data-copy-target="codexSnippet" type="button">${esc(t('apikey.copy'))}</button>
            </div>
            <pre id="codexSnippet"></pre>
          </div>
          <div class="snippet-block">
            <div class="snippet-head">
              <span>${esc(t('apikey.envSnippet'))}</span>
              <button class="btn small" data-copy-target="tokenEnvSnippet" type="button">${esc(t('apikey.copy'))}</button>
            </div>
            <pre id="tokenEnvSnippet"></pre>
            <div class="note">${t('apikey.envNote')}</div>
          </div>
          <div class="snippet-block">
            <div class="snippet-head">
              <span>${esc(t('apikey.claudeSnippet'))}</span>
              <button class="btn small" data-copy-target="claudeSnippet" type="button">${esc(t('apikey.copy'))}</button>
            </div>
            <pre id="claudeSnippet"></pre>
          </div>
          <div class="snippet-block">
            <div class="snippet-head">
              <span>${esc(t('apikey.curlSnippet'))}</span>
              <button class="btn small" data-copy-target="curlSnippet" type="button">${esc(t('apikey.copy'))}</button>
            </div>
            <pre id="curlSnippet"></pre>
          </div>
          <div class="note">${t('apikey.vscodeHint')}</div>
          <div class="note">${t('apikey.otherNote')}</div>
        </div>
      </section>
      <section class="card" id="customEndpoint">
        <div class="section-title" style="margin-top:0">
          <h2>${esc(t('apikey.customTitle'))}</h2>
          <span class="meta">${esc(t('apikey.customSubtitle'))}</span>
        </div>
        <div class="field">
          <label for="publicOriginInput">${esc(t('apikey.publicOrigin'))}</label>
          <input id="publicOriginInput" type="url" value="${esc(origin)}" autocomplete="off" spellcheck="false" />
          <div class="hint">${esc(t('apikey.publicOriginHint'))}</div>
        </div>
        <div class="endpoint-grid">${endpointRows}</div>
        <div class="note protocol-guide">${t('apikey.protocolGuide')}</div>
        <div class="snippet-block">
          <div class="snippet-head">
            <span>${esc(t('apikey.vscodeTitle'))}</span>
            <button class="btn small" data-copy-target="vscodeConfig" type="button">${esc(t('apikey.copy'))}</button>
          </div>
          <ol class="api-guide-steps">
            <li>${t('apikey.vscodeStep1')}</li>
            <li>${t('apikey.vscodeStep2')}</li>
            <li>${t('apikey.vscodeStep3')}</li>
          </ol>
          <pre id="vscodeConfig">${esc(vscodeConfig)}</pre>
          <div class="note">${vscodeNote}</div>
          <div class="note">${t('apikey.vscodeFullUrlNote')}</div>
          <div class="note">${t('apikey.vscodeSecretNote')}</div>
        </div>
      </section>
      <section class="card">
        <div class="section-title" style="margin-top:0">
          <h2>${esc(t('apikey.historyTitle'))}</h2>
          <span class="meta">${esc(t('apikey.historySubtitle'))}</span>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr>
              <th>${esc(t('apikey.colLabel'))}</th>
              <th>${esc(t('apikey.colId'))}</th>
              <th>${esc(t('apikey.colCreated'))}</th>
              <th>${esc(t('apikey.colStatus'))}</th>
              <th>${esc(t('apikey.colAction'))}</th>
            </tr></thead>
            <tbody id="apiKeyHistoryBody">${apiKeyHistoryHtml(tokens)}</tbody>
          </table>
        </div>
        <div class="note">${t('apikey.historyStaticNote')}</div>
      </section>
    </div>`;

  const form = document.getElementById('applyForm');
  const copyTokenBtn = document.getElementById('copyTokenBtn');
  const publicOriginInput = document.getElementById('publicOriginInput');
  let lastIssued = null;
  const fillIssuedSnippets = (issued, label, model, base) => {
    document.getElementById('resultLabel').textContent = issued.label || label;
    document.getElementById('tokenValue').value = issued.token || '';
    document.getElementById('baseUrl').textContent = base;
    document.getElementById('codexSnippet').textContent = [
      '[model_providers.llm]',
      'name = "LLM Gateway"',
      `base_url = "${base}/v1"`,
      `model_catalog_url = "${base}/v1/model_catalog.json"`,
      'env_key = "LLM_GATEWAY_API_KEY"',
      'wire_api = "responses"',
      'stream_max_retries = 100',
    ].join('\n');
    document.getElementById('tokenEnvSnippet').textContent =
      `export LLM_GATEWAY_API_KEY="${issued.token}"`;
    document.getElementById('claudeSnippet').textContent = [
      `export ANTHROPIC_BASE_URL="${base}"`,
      `export ANTHROPIC_AUTH_TOKEN="${issued.token}"`,
    ].join('\n');
    document.getElementById('curlSnippet').textContent = [
      `curl ${base}/v1/responses \\`,
      `  -H "Authorization: Bearer ${issued.token}" \\`,
      '  -H "Content-Type: application/json" \\',
      `  -d '{"model":"${model}","input":"reply only OK","max_output_tokens":16}'`,
    ].join('\n');
  };
  const applyPublicOrigin = () => {
    const base = normalizePublicOrigin(publicOriginInput.value, origin);
    publicOriginInput.value = base;
    document.getElementById('customBaseUrl').textContent = `${base}/v1`;
    document.getElementById('customResponsesUrl').textContent = `${base}/v1/responses`;
    document.getElementById('customChatUrl').textContent = `${base}/v1/chat/completions`;
    document.getElementById('customMessagesUrl').textContent = `${base}/v1/messages`;
    document.getElementById('customModelsUrl').textContent = `${base}/v1/models`;
    document.getElementById('vscodeConfig').textContent = buildVscodeConfig(data, base);
    if (lastIssued) {
      fillIssuedSnippets(lastIssued.issued, lastIssued.label, lastIssued.model, base);
    }
  };
  publicOriginInput.addEventListener('change', applyPublicOrigin);
  copyTokenBtn.addEventListener('click', () => {
    copyText(document.getElementById('tokenValue').value, copyTokenBtn);
  });
  app.querySelectorAll('[data-copy-target]').forEach((button) => {
    button.addEventListener('click', () => {
      const target = document.getElementById(button.dataset.copyTarget);
      copyText(target ? target.textContent : '', button);
    });
  });
  if (form) {
    const labelInput = document.getElementById('labelInput');
    const applyBtn = document.getElementById('applyBtn');
    const result = document.getElementById('applyResult');
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const label = labelInput.value.trim();
      if (!label) {
        showToast(t('apikey.nameRequired'), 'error');
        return;
      }
      applyBtn.disabled = true;
      dismissToasts();
      try {
        const response = await fetch('/api/access/apply', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ label }),
        });
        const issued = await response.json().catch(() => ({}));
        if (!response.ok) {
          throw new Error(issued?.error?.message || `${response.status} ${response.statusText}`);
        }
        const model = issued.default_model || defaultModel;
        const base = normalizePublicOrigin(publicOriginInput.value, origin);
        lastIssued = { issued, label, model };
        fillIssuedSnippets(issued, label, model, base);
        if (overview && issued.id) {
          if (!overview.access) overview.access = {};
          const current = Array.isArray(overview.access.tokens) ? overview.access.tokens : [];
          overview.access.tokens = [
            {
              id: issued.id,
              label: issued.label || label,
              created_at: issued.created_at || '',
              revoked_at: '',
              status: 'active',
            },
            ...current.filter((item) => item.id !== issued.id),
          ];
          renderTokenHistory();
        }
        result.classList.add('show');
        showToast(t('apikey.issuedBanner'), 'ok');
        result.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      } catch (err) {
        showToast(t('apikey.applyFailed', { message: err.message || t('apikey.retry') }), 'error');
      } finally {
        applyBtn.disabled = false;
      }
    });
  }
  const historyBody = document.getElementById('apiKeyHistoryBody');
  historyBody.addEventListener('click', async (event) => {
    const button = event.target.closest('button[data-revoke-token]');
    if (!button) return;
    const tokenId = button.dataset.revokeToken;
    const current = overview && overview.access && Array.isArray(overview.access.tokens)
      ? overview.access.tokens
      : [];
    const token = current.find((item) => item.id === tokenId);
    if (!token) return;
    if (!window.confirm(t('apikey.revokeConfirm', { label: token.label }))) return;
    button.disabled = true;
    button.textContent = t('apikey.revoking');
    dismissToasts();
    try {
      const payload = await getJSON('/api/access/revoke', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: tokenId }),
      });
      if (overview && overview.access) {
        if (Array.isArray(payload.tokens)) {
          overview.access.tokens = payload.tokens;
        } else {
          token.status = 'revoked';
          token.revoked_at = (payload.token && payload.token.revoked_at) || new Date().toISOString();
        }
      }
      renderTokenHistory();
      showToast(t('apikey.revokedBanner', { label: token.label }), 'ok');
    } catch (err) {
      renderTokenHistory();
      showToast(t('apikey.revokeFailed', { message: err.message || t('apikey.retry') }), 'error');
    }
  });
}
function render() {
  if (!overview) return;
  const key = pageKey();
  document.getElementById('pageTitle').textContent = t(`page.${key}.title`);
  document.getElementById('pageSubtitle').textContent = t(`page.${key}.subtitle`);
  document.querySelectorAll('#nav a[data-page]').forEach((link) => {
    link.classList.toggle('active', link.dataset.page === page);
  });
  if (page === 'models') renderModels(overview);
  else if (page === 'system') renderSystem(overview);
  else if (page === 'api-keys') renderApiKeys(overview);
  else renderProviders(overview);
}
if (refreshModelsBtn) refreshModelsBtn.addEventListener('click', refreshModels);
syncThemeButton();
applyLanguage();
load();
