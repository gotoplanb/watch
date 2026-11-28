// Theme before first paint (#75): the saved choice, else the system's. Same rule as the /ui/ pages.
try {
  document.documentElement.dataset.theme = localStorage.getItem('watch-theme') ||
    (matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark');
} catch (e) { /* storage blocked: keep the default */ }
