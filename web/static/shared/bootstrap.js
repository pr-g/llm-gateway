(() => {
  const key = "llm-gateway-theme";
  let theme = null;
  try { theme = localStorage.getItem(key); } catch (_) {}
  if (theme !== "light" && theme !== "dark") {
    theme = window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  document.documentElement.dataset.theme = theme;
  const langKey = "llm-gateway-lang";
  let lang = null;
  try { lang = localStorage.getItem(langKey); } catch (_) {}
  if (lang !== "zh" && lang !== "en") {
    const meta = document.querySelector('meta[name="llm-gateway-language"]');
    const configured = String(meta?.content || "en").trim().toLowerCase();
    lang = configured.startsWith("zh") ? "zh" : "en";
  }
  document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
  document.documentElement.dataset.lang = lang;
})();
