(function () {
  'use strict';

  const MAX_TOASTS = 3;
  const DEFAULT_DURATION = {
    ok: 3200,
    info: 4200,
    warn: 6000,
    error: 7000
  };
  const TONES = new Set(Object.keys(DEFAULT_DURATION));
  const timers = new WeakMap();
  const byKey = new Map();

  function region() {
    let element = document.getElementById('toastRegion');
    if (!element) {
      element = document.createElement('div');
      element.id = 'toastRegion';
      element.className = 'toast-region';
      element.setAttribute('aria-live', 'polite');
      element.setAttribute('aria-relevant', 'additions');
      document.body.append(element);
    }
    return element;
  }

  function dismiss(toast) {
    if (!toast) return;
    const timer = timers.get(toast);
    if (timer) clearTimeout(timer);
    timers.delete(toast);
    const key = toast.dataset.toastKey;
    if (key && byKey.get(key) === toast) byKey.delete(key);
    toast.remove();
  }

  function dismissAll() {
    document.querySelectorAll('.toast-region .toast').forEach(dismiss);
  }

  function show(message, options = {}) {
    const text = String(message ?? '').trim();
    if (!text) return null;
    const tone = TONES.has(options.tone) ? options.tone : 'info';
    const key = options.key === undefined || options.key === null
      ? ''
      : String(options.key);
    if (key && byKey.has(key)) dismiss(byKey.get(key));

    const container = region();
    while (container.children.length >= MAX_TOASTS) {
      dismiss(container.firstElementChild);
    }

    const toast = document.createElement('div');
    const messageNode = document.createElement('span');
    const closeButton = document.createElement('button');
    toast.className = `toast ${tone}`;
    toast.setAttribute('role', tone === 'error' ? 'alert' : 'status');
    if (key) {
      toast.dataset.toastKey = key;
      byKey.set(key, toast);
    }
    messageNode.className = 'toast-message';
    messageNode.textContent = text;
    closeButton.type = 'button';
    closeButton.className = 'toast-close';
    closeButton.textContent = '×';
    closeButton.setAttribute('aria-label', options.closeLabel || '关闭提示');
    closeButton.title = options.closeLabel || '关闭提示';
    closeButton.addEventListener('click', () => dismiss(toast));
    toast.append(messageNode, closeButton);
    container.append(toast);

    const configuredDuration = Number(options.duration);
    const duration = Number.isFinite(configuredDuration)
      ? configuredDuration
      : DEFAULT_DURATION[tone];
    if (duration > 0) {
      timers.set(toast, setTimeout(() => dismiss(toast), duration));
    }
    return toast;
  }

  window.LLMGatewayToast = Object.freeze({ show, dismiss, dismissAll });
})();
