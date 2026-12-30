'use strict';
// Run before stylesheets to restore scheme and mode without a mismatched first frame.
window.EffortTheme = {
  schemes: ['nocturne', 'ember'],
  modes: ['dark', 'light'],
  read(key, allowed, fallback) {
    try { const value = localStorage.getItem(key); return allowed.includes(value) ? value : fallback; }
    catch (_) { return fallback; }
  },
  write(key, value) {
    try { localStorage.setItem(key, value); } catch (_) { /* Storage may be unavailable. */ }
  },
  set(value) {
    const theme = value === 'light' ? 'light' : 'dark';
    document.documentElement.dataset.theme = theme;
    this.write('effort.theme', theme);
  },
  setScheme(value) {
    const scheme = this.schemes.includes(value) ? value : 'nocturne';
    document.documentElement.dataset.scheme = scheme;
    this.write('effort.scheme', scheme);
  }
};
EffortTheme.set(EffortTheme.read('effort.theme', EffortTheme.modes, 'dark'));
EffortTheme.setScheme(EffortTheme.read('effort.scheme', EffortTheme.schemes, 'nocturne'));
