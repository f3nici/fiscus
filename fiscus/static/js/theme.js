/*
 * Auto, Light or Dark (STANDARDS.md section 3), before the page paints.
 *
 * Loaded in <head> without defer, so it runs before the stylesheets apply.
 * A signed-in page carries the person's choice in data-theme-pref; it is
 * kept in localStorage too, so the sign-in page and the offline screen
 * match. Light or dark sets data-theme on <html>; Auto removes it and the
 * CSS follows the device. window.fiscusTheme lets Settings change it live.
 */
(function () {
  'use strict';
  const KEY = 'fiscus-theme';
  const CHOICES = ['auto', 'light', 'dark'];
  const root = document.documentElement;
  const BARS = { light: '#f2f4f7', dark: '#0c0c0d' };

  function stored() {
    try { return localStorage.getItem(KEY); } catch (e) { return null; }
  }

  function apply(choice) {
    const theme = CHOICES.indexOf(choice) >= 0 ? choice : 'auto';
    try { localStorage.setItem(KEY, theme); } catch (e) { /* private mode */ }
    if (theme === 'auto') root.removeAttribute('data-theme');
    else root.setAttribute('data-theme', theme);
    // The browser's bar follows the choice, not only the device.
    document.querySelectorAll('meta[name="theme-color"]').forEach((m) => {
      const scheme = (m.getAttribute('data-scheme') || m.getAttribute('media') || '').indexOf('dark') >= 0 ? 'dark' : 'light';
      if (!m.hasAttribute('data-scheme')) m.setAttribute('data-scheme', scheme);
      if (theme === 'auto') {
        m.setAttribute('media', '(prefers-color-scheme: ' + scheme + ')');
        m.setAttribute('content', BARS[scheme]);
      } else {
        m.removeAttribute('media');
        m.setAttribute('content', BARS[theme]);
      }
    });
    return theme;
  }

  window.fiscusTheme = {
    get() { return root.getAttribute('data-theme') || 'auto'; },
    set(choice) {
      const theme = apply(choice);
      document.dispatchEvent(new CustomEvent('fiscus:theme', { detail: { theme } }));
      return theme;
    },
  };

  apply(root.getAttribute('data-theme-pref') || stored() || 'auto');
})();
