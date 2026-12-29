// Unfold's Alpine Persist reads adminTheme as JSON during initialization.
// Repair plain-text preferences before the deferred Alpine script runs.
(() => {
  const key = "adminTheme";
  const themes = ["auto", "light", "dark"];
  try {
    const saved = localStorage.getItem(key);
    if (saved === null || themes.some(theme => saved === JSON.stringify(theme))) return;

    if (themes.includes(saved)) {
      localStorage.setItem(key, JSON.stringify(saved));
    } else {
      localStorage.removeItem(key);
    }
  } catch {
    // Storage can be disabled by the browser.
  }
})();
