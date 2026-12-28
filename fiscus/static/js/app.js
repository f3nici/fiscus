/*
 * Fiscus app shell: service worker registration and the update prompt, the
 * offline banner, flash messages, moving between screens and the menu, the
 * event sheet the calendar opens, and the Auto, Light, Dark setting.
 */
(function () {
  'use strict';

  function toast(message, actionLabel, onAction) {
    const old = document.querySelector('.toast');
    if (old) old.remove();
    const el = document.createElement('div');
    el.className = 'toast';
    el.setAttribute('role', 'status');
    const span = document.createElement('span');
    span.textContent = message;
    el.appendChild(span);
    if (actionLabel) {
      const btn = document.createElement('button');
      btn.className = 'btn btn-primary btn-sm';
      btn.textContent = actionLabel;
      btn.addEventListener('click', onAction);
      el.appendChild(btn);
    } else {
      setTimeout(() => el.remove(), 4000);
    }
    document.body.appendChild(el);
    wrapAmounts(el);
  }
  window.fiscusToast = toast;

  // ---------------------------------------------------------- hide amounts
  // Every money figure is wrapped where it stands, so one class on the page
  // blurs them all (D80). The choice is kept for the device in a cookie the
  // server reads, so a page comes already hidden. Charts mask their own.
  const MONEY = /[-+]?\$\d[\d,]*(?:\.\d+)?(?:[km](?![a-z]))?/g;
  const KEEP = 'script, style, textarea, option, title, svg, .amt, .uplot, .figure';
  function wrapAmounts(root) {
    const base = root && root.nodeType === 1 ? root : document.body;
    if (!base) return;
    const walker = document.createTreeWalker(base, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        const p = node.parentElement;
        if (!p || p.closest(KEEP)) return NodeFilter.FILTER_REJECT;
        MONEY.lastIndex = 0;
        return MONEY.test(node.nodeValue) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP;
      },
    });
    const found = [];
    while (walker.nextNode()) found.push(walker.currentNode);
    found.forEach((node) => {
      const text = node.nodeValue;
      const frag = document.createDocumentFragment();
      let at = 0;
      for (const m of text.matchAll(MONEY)) {
        if (m.index > at) frag.appendChild(document.createTextNode(text.slice(at, m.index)));
        const span = document.createElement('span');
        span.className = 'amt';
        span.textContent = m[0];
        frag.appendChild(span);
        at = m.index + m[0].length;
      }
      if (at < text.length) frag.appendChild(document.createTextNode(text.slice(at)));
      node.parentNode.replaceChild(frag, node);
    });
    document.documentElement.classList.add('amounts-ready');
  }
  function amountsHidden() {
    return document.documentElement.classList.contains('hide-amounts');
  }
  function hideAmounts(on) {
    document.documentElement.classList.toggle('hide-amounts', on);
    // As Settings.hide_amounts_cookie names it: prefixed over HTTPS.
    const https = window.location.protocol === 'https:';
    const name = https ? '__Host-fiscus-hide-amounts' : 'fiscus_hide_amounts';
    document.cookie = name + '=' + (on ? '1; Max-Age=31536000' : '; Max-Age=0') + '; Path=/; SameSite=Lax' + (https ? '; Secure' : '');
    document.querySelectorAll('form[data-amounts] [aria-pressed]').forEach((b) => b.setAttribute('aria-pressed', String(on)));
    document.dispatchEvent(new CustomEvent('fiscus:amounts', { detail: { hidden: on } }));
  }
  document.addEventListener('submit', (e) => {
    if (!e.target.matches || !e.target.matches('form[data-amounts]')) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    hideAmounts(!amountsHidden());
    toast(amountsHidden() ? 'Amounts hidden on this device' : 'Amounts shown');
  }, true);

  // ------------------------------------------------------- service worker
  if ('serviceWorker' in navigator) {
    // Reload only when the person accepted an update. The first install also
    // fires controllerchange (clients.claim), and reloading then would cut
    // across whatever the page was doing, such as finishing a passkey sign-up.
    let updateAccepted = false;
    let reloading = false;
    navigator.serviceWorker.addEventListener('controllerchange', () => {
      if (!updateAccepted || reloading) return;
      reloading = true;
      window.location.reload();
    });
    window.addEventListener('load', () => {
      navigator.serviceWorker.register('/sw.js', { scope: '/' }).then((reg) => {
        const offer = (worker) => {
          toast('A new version of Fiscus is ready.', 'Reload', () => {
            updateAccepted = true;
            worker.postMessage({ type: 'SKIP_WAITING' });
          });
        };
        if (reg.waiting && navigator.serviceWorker.controller) offer(reg.waiting);
        reg.addEventListener('updatefound', () => {
          const worker = reg.installing;
          if (!worker) return;
          worker.addEventListener('statechange', () => {
            if (worker.state === 'installed' && navigator.serviceWorker.controller) offer(worker);
          });
        });
        // Look for a new version when the app comes back to the foreground.
        document.addEventListener('visibilitychange', () => {
          if (document.visibilityState === 'visible') reg.update().catch(() => {});
        });
      }).catch(() => {});
    });
  }

  // --------------------------------------------------------------- offline
  function offlineBanner() {
    let el = document.getElementById('offline-banner');
    if (navigator.onLine) {
      if (el) el.remove();
      return;
    }
    if (!el) {
      el = document.createElement('div');
      el.id = 'offline-banner';
      el.className = 'banner-offline';
      el.textContent = 'You are offline. Figures will not update until you reconnect.';
      document.body.prepend(el);
    }
  }
  window.addEventListener('online', offlineBanner);
  window.addEventListener('offline', offlineBanner);
  document.addEventListener('DOMContentLoaded', offlineBanner);

  // ---------------------------------------------------- between screens
  // A tapped tab lights up at once, a bar runs along the top until the page
  // comes, and the page slides in from the side its tab is on (D67).
  const still = window.matchMedia('(prefers-reduced-motion: reduce)');

  function pathOf(url) {
    try {
      return new URL(url, window.location.href).pathname;
    } catch (_) {
      return null;
    }
  }
  function isOn(link, path) {
    return link.getAttribute('data-nav').split(' ').some((p) => (p === '/' ? path === '/' : path.startsWith(p)));
  }
  function markCurrent(path) {
    document.querySelectorAll('a[data-nav]').forEach((a) => {
      const on = isOn(a, path);
      a.classList.toggle('active', on);
      if (on) a.setAttribute('aria-current', 'page');
      else a.removeAttribute('aria-current');
    });
  }
  // Forward or back: along the bottom tabs when both screens are on them,
  // else along the menu, else further into a screen or back out of it.
  function direction(from, to) {
    const orders = [];
    const tabs = document.querySelector('.bottom-nav');
    if (tabs && tabs.getClientRects().length) orders.push([...tabs.querySelectorAll('a[data-nav]')]);
    orders.push([...document.querySelectorAll('.sidebar a[data-nav]')]);
    for (const links of orders) {
      const i = links.findIndex((a) => isOn(a, from));
      const j = links.findIndex((a) => isOn(a, to));
      if (i >= 0 && j >= 0 && i !== j) return j > i ? 'forward' : 'back';
    }
    return to.split('/').length >= from.split('/').length ? 'forward' : 'back';
  }

  function progress(on) {
    let el = document.getElementById('nav-progress');
    if (on) {
      if (el && el.classList.contains('done')) el.remove();
      else if (el) return;
      el = document.createElement('div');
      el.id = 'nav-progress';
      el.className = 'nav-progress';
      document.body.appendChild(el);
    } else if (el && !el.classList.contains('done')) {
      el.classList.add('done');
      setTimeout(() => el.remove(), 500);
    }
  }

  let going = null; // the screen a tap is on its way to, and which way
  let loading = 0;
  function settled(d) {
    loading = Math.max(0, loading - 1);
    // Failed or never answered. A 204 sending on to the next page (/loans to
    // the loan) is neither, though htmx never marks it successful.
    const status = d.xhr.status;
    if (d.failed || !status || status >= 400) {
      going = null;
      markCurrent(window.location.pathname);
    }
    if (!loading) progress(false);
  }
  document.addEventListener('htmx:beforeRequest', (e) => {
    const d = e.detail;
    if (d.target !== document.body) return;
    loading += 1;
    progress(true);
    // The request's own end: htmx's afterRequest goes to the element that
    // sent it, which a page swapped in first may have taken away.
    d.xhr.addEventListener('loadend', () => settled(d), { once: true });
    const verb = d.requestConfig && d.requestConfig.verb;
    if (d.boosted && verb === 'get') {
      const to = pathOf(d.requestConfig.path);
      const from = window.location.pathname;
      going = to && to !== from ? direction(from, to) : null;
      if (to) markCurrent(to);
    } else if (verb !== 'get') {
      // A save comes back where it was; it does not slide. A GET that is not
      // boosted follows a redirect (/loans to the loan), so keeps its way.
      going = null;
    }
  });
  document.addEventListener('htmx:beforeSwap', (e) => {
    const d = e.detail;
    if (d.target !== document.body || !d.shouldSwap) return;
    // Out of the old page before it is pictured to slide away.
    const bar = document.getElementById('nav-progress');
    if (bar) bar.remove();
    closeDrawer(true);
    if (going && !still.matches && document.startViewTransition) {
      document.documentElement.setAttribute('data-nav-dir', going);
      // As htmx swaps a page, to the top, but for a link to a place on the
      // page (/settings#tabs), which htmx scrolls to.
      const anchor = d.pathInfo && d.pathInfo.anchor;
      d.swapOverride = 'innerHTML transition:true' + (anchor ? '' : ' show:top');
    }
    going = null;
  });

  // -------------------------------------------------------------- the menu
  // A panel from the right. The button is a link to /more, the same menu as
  // a page, for when this script has not run.
  function drawer() {
    return document.getElementById('drawer');
  }
  function expanded(open) {
    document.documentElement.classList.toggle('drawer-open', open);
    document.querySelectorAll('[data-drawer-open]').forEach((b) => b.setAttribute('aria-expanded', String(open)));
  }
  function openDrawer() {
    const d = drawer();
    if (!d || d.open) return;
    d.classList.remove('closing', 'dragging');
    d.style.transform = '';
    d.showModal();
    expanded(true);
  }
  function closeDrawer(now) {
    const d = drawer();
    expanded(false);
    if (!d || !d.open) return;
    d.classList.remove('dragging');
    // From where a swipe left it, if one did.
    d.style.transform = '';
    if (now || still.matches) {
      d.classList.remove('closing');
      d.close();
      return;
    }
    d.classList.add('closing');
    // Its own slide ending, not a pressed button's or link's inside it.
    const shut = (e) => {
      if (e && (e.target !== d || e.propertyName !== 'transform')) return;
      d.removeEventListener('transitionend', shut);
      if (!d.classList.contains('closing')) return;
      d.classList.remove('closing');
      d.close();
    };
    d.addEventListener('transitionend', shut);
    setTimeout(shut, 350);
  }

  // A swipe to the right closes it. The click a swipe ends on goes nowhere.
  let swipe = null;
  let swiped = 0;
  document.addEventListener('pointerdown', (e) => {
    const d = e.target.closest && e.target.closest('dialog.drawer[open]');
    if (!d || e.pointerType === 'mouse') return;
    swipe = { d, x: e.clientX, y: e.clientY, at: e.timeStamp, dx: 0, on: false };
  });
  document.addEventListener('pointermove', (e) => {
    if (!swipe) return;
    const dx = e.clientX - swipe.x;
    const dy = e.clientY - swipe.y;
    if (!swipe.on) {
      if (Math.abs(dy) > 10 && Math.abs(dy) > Math.abs(dx)) swipe = null;
      if (!swipe || Math.abs(dx) < 10) return;
      swipe.on = true;
      swipe.d.classList.add('dragging');
    }
    swipe.dx = Math.max(0, dx);
    swipe.d.style.transform = `translateX(${swipe.dx}px)`;
  });
  function endSwipe(e) {
    if (!swipe) return;
    const { d, dx, on, at } = swipe;
    swipe = null;
    if (!on) return;
    swiped = e.timeStamp;
    if (dx > d.offsetWidth / 3 || dx / Math.max(1, e.timeStamp - at) > 0.5) {
      closeDrawer();
    } else {
      d.classList.remove('dragging');
      d.style.transform = '';
    }
  }
  document.addEventListener('pointerup', endSwipe);
  document.addEventListener('pointercancel', endSwipe);
  document.addEventListener('click', (e) => {
    if (swiped && e.timeStamp - swiped < 500 && e.target.closest('#drawer')) {
      e.preventDefault();
      e.stopPropagation();
    }
    swiped = 0;
  }, true);

  document.addEventListener('click', (e) => {
    if (e.target.closest('[data-drawer-open]')) {
      e.preventDefault();
      openDrawer();
      return;
    }
    const d = drawer();
    if (!d || !d.open) return;
    if (e.target === d) {
      // The backdrop is the dialog's, outside its box.
      if (e.clientX < d.getBoundingClientRect().left) closeDrawer();
    } else if (e.target.closest('[data-drawer-close], #drawer a[href]')) {
      closeDrawer();
    }
  });
  // The menu button is a link playing a button, so Space opens it too.
  document.addEventListener('keydown', (e) => {
    if (e.key !== ' ' || !e.target.closest || !e.target.closest('[data-drawer-open]')) return;
    e.preventDefault();
    openDrawer();
  });
  // Escape: slide it away rather than drop it.
  document.addEventListener('cancel', (e) => {
    if (e.target !== drawer()) return;
    e.preventDefault();
    closeDrawer();
  }, true);
  document.addEventListener('close', (e) => {
    if (e.target === drawer()) expanded(false);
  }, true);

  // ------------------------------------------------------------ the sheet
  function sheet() {
    let d = document.getElementById('sheet');
    if (!d) {
      d = document.createElement('dialog');
      d.id = 'sheet';
      d.className = 'sheet';
      d.innerHTML = '<div class="sheet-body"><button class="btn btn-sm close" type="button" data-close>Close</button><div id="sheet-content"></div></div>';
      d.addEventListener('click', (e) => {
        if (e.target === d || e.target.closest('[data-close]')) d.close();
      });
      document.body.appendChild(d);
    }
    return d;
  }

  document.addEventListener('click', (e) => {
    const trigger = e.target.closest('[data-sheet]');
    if (!trigger) return;
    e.preventDefault();
    const d = sheet();
    const content = d.querySelector('#sheet-content');
    content.textContent = 'Loading…';
    d.showModal();
    window.htmx.ajax('GET', trigger.getAttribute('data-sheet'), { target: '#sheet-content', swap: 'innerHTML' });
  });

  // ------------------------------------------------------ one save at once
  // While a form's request runs its submit buttons are off, and a second
  // submit (a double click, Enter again) is dropped, so nothing saves twice
  // (STANDARDS.md section 10). htmx has read the form's values by
  // htmx:beforeRequest, so the pressed button's value still goes.
  const SUBMITS = 'button:not([type=button]):not([type=reset]), input[type=submit]';
  function busy(form, on) {
    form.toggleAttribute('data-busy', on);
    const buttons = [...form.querySelectorAll(SUBMITS)];
    if (form.id) buttons.push(...document.querySelectorAll(`[form="${CSS.escape(form.id)}"]`));
    buttons.forEach((b) => {
      if (on && !b.disabled) {
        b.disabled = true;
        b.setAttribute('data-busy-off', '');
      } else if (!on && b.hasAttribute('data-busy-off')) {
        b.disabled = false;
        b.removeAttribute('data-busy-off');
      }
    });
  }
  document.addEventListener('submit', (e) => {
    const form = e.target;
    if (form.hasAttribute && form.hasAttribute('data-busy')) {
      e.preventDefault();
      e.stopImmediatePropagation();
    }
  }, true);
  document.addEventListener('htmx:beforeRequest', (e) => {
    const d = e.detail;
    const verb = d.requestConfig && d.requestConfig.verb;
    const form = d.elt && d.elt.closest ? d.elt.closest('form') : null;
    if (!form || !verb || verb === 'get') return;
    busy(form, true);
    d.xhr.addEventListener('loadend', () => busy(form, false), { once: true });
  });
  // A form htmx does not send (hx-boost="false") usually leaves the page.
  // Off until then, but on again after a while, as a download stays put, and
  // when the browser brings the page back from its cache.
  document.addEventListener('submit', (e) => {
    const form = e.target;
    if (e.defaultPrevented || !form.matches || (form.method || '').toLowerCase() !== 'post') return;
    setTimeout(() => busy(form, true), 0);
    setTimeout(() => busy(form, false), 8000);
  });
  window.addEventListener('pageshow', () => {
    document.querySelectorAll('form[data-busy]').forEach((f) => busy(f, false));
  });

  // ------------------------------------------- failed or unreachable saves
  // htmx leaves a 4xx or 5xx answer unswapped. A whole page (a form sent
  // back with its error, the error page) is swapped like any other, so its
  // plain message shows; anything smaller says so in a snackbar.
  document.addEventListener('htmx:beforeSwap', (e) => {
    const d = e.detail;
    const status = d.xhr.status;
    if (status < 400 || d.xhr.getResponseHeader('HX-Redirect')) return;
    if (d.target === document.body) {
      d.shouldSwap = true;
      d.isError = false;
    } else {
      toast('That did not work, so nothing was saved. Try again.');
    }
  });
  document.addEventListener('htmx:sendError', (e) => {
    const verb = e.detail.requestConfig && e.detail.requestConfig.verb;
    if (!verb || verb === 'get') {
      // A boosted navigation that cannot reach the server: show the offline
      // screen rather than leave stale figures on the page.
      window.location.href = '/offline';
      return;
    }
    // A save: the form stays as typed. Reload shows whether it got there
    // before the connection dropped, so it is never sent twice blind.
    toast('Fiscus could not be reached, so this may not have saved.', 'Reload', () => window.location.reload());
  });
  document.addEventListener('htmx:timeout', () => {
    toast('Fiscus is taking too long to answer. Check your connection.', 'Reload', () => window.location.reload());
  });

  // --------------------------------------------------------- confirmations
  document.addEventListener('submit', (e) => {
    const form = e.target;
    const msg = form.getAttribute && form.getAttribute('data-confirm');
    if (msg && !window.confirm(msg)) {
      e.preventDefault();
      e.stopImmediatePropagation();
    }
  }, true);

  // ------------------------------------------------- keep the place on save
  // A save comes back to the page at the #anchor of what it changed, and htmx
  // scrolls that to the top. When it was already on screen, put it back where
  // it was instead, so the page does not jump under the person's finger.
  let place = null;
  document.addEventListener('htmx:beforeRequest', (e) => {
    const elt = e.detail.elt;
    if (!elt || elt.tagName !== 'FORM' || (elt.getAttribute('method') || '').toLowerCase() !== 'post') return;
    // Where each thing was, and whether any of it was on screen: a line with
    // its Edit panel open can be taller than a phone's screen (D83).
    const tops = {};
    document.querySelectorAll('main [id]').forEach((el) => {
      const r = el.getBoundingClientRect();
      if (r.height && r.bottom > 0 && r.top < window.innerHeight) tops[el.id] = r.top;
    });
    place = { tops };
  });
  document.addEventListener('htmx:afterSettle', () => {
    if (!place) return;
    const { tops } = place;
    place = null;
    // After htmx's own scroll to the anchor, which follows this event.
    setTimeout(() => {
      const id = decodeURIComponent(window.location.hash.slice(1));
      const el = id && document.getElementById(id);
      if (!el || !(id in tops)) return;
      const was = tops[id];
      window.scrollBy({ top: el.getBoundingClientRect().top - was, behavior: 'instant' });
    }, 0);
  });

  // ------------------------------------------------------------ the sheets
  // A form over the page (D84): opened by a button naming it, by a link or a
  // save coming back to something inside it, or by the page (data-autoshow).
  function openSheet(d) {
    if (!d || d.open) return;
    document.querySelectorAll('dialog.sheet[open]').forEach((o) => o.close());
    document.querySelectorAll('details.pick[open]').forEach((o) => { o.open = false; });
    d.showModal();
  }
  document.addEventListener('click', (e) => {
    const opener = e.target.closest('[data-open]');
    if (opener) {
      e.preventDefault();
      openSheet(document.getElementById(opener.getAttribute('data-open')));
      return;
    }
    // Its own close button, or a tap on the dimmed page around it.
    const d = e.target.closest && e.target.closest('dialog.sheet');
    if (d && d.open && (e.target === d || e.target.closest('[data-close]'))) d.close();
  });
  function autoshow(root) {
    const d = (root.querySelector ? root : document).querySelector('dialog.sheet[data-autoshow]');
    if (d) openSheet(d);
  }

  // ------------------------------------------------------ searchable lists
  // A list of eight choices or more opens over the page with a search box
  // (D85): type to narrow it, tap to choose. Categories come most used
  // first (the page orders them). The select stays in its form, hidden, so
  // the form posts as it did, and as it does without this script.
  const MANY = 8;
  function chosenText(sel) {
    const o = sel.options[sel.selectedIndex];
    return o ? o.textContent.trim() : '';
  }
  function labelOf(sel) {
    const l = sel.labels && sel.labels[0];
    return ((l && l.textContent) || sel.getAttribute('aria-label') || 'Choose').trim();
  }
  function enhanceSelects(root) {
    const scope = root.querySelectorAll ? root : document;
    scope.querySelectorAll('select.input:not([data-plain]):not([data-picker]):not([multiple])').forEach((sel) => {
      if (sel.options.length < MANY) return;
      sel.dataset.picker = '1';
      sel.tabIndex = -1;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'input picker-btn';
      const text = document.createElement('span');
      btn.appendChild(text);
      const show = () => {
        text.textContent = chosenText(sel);
        btn.setAttribute('aria-label', labelOf(sel) + ': ' + chosenText(sel));
      };
      show();
      sel.addEventListener('change', show);
      btn.addEventListener('click', () => openPicker(sel));
      sel.after(btn);
    });
  }

  let picker = null;
  function pickerSheet() {
    if (picker && picker.isConnected) return picker;
    picker = document.createElement('dialog');
    picker.className = 'sheet picker';
    picker.setAttribute('aria-labelledby', 'picker-title');
    picker.innerHTML = '<div class="sheet-body"><div class="sheet-head"><h2 id="picker-title"></h2>'
      + '<button class="icon-btn" type="button" data-close aria-label="Close"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button>'
      + '<input class="input picker-search" type="search" placeholder="Search" aria-label="Search" autocomplete="off" enterkeyhint="done"></div>'
      + '<ul class="picker-list" role="listbox"></ul><p class="picker-none muted hidden">Nothing matches.</p></div>';
    document.body.appendChild(picker);
    const search = picker.querySelector('.picker-search');
    search.addEventListener('input', () => filterPicker(search.value));
    search.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter') return;
      e.preventDefault();
      const first = picker.querySelector('.picker-option:not(.hidden)');
      if (first) first.click();
    });
    return picker;
  }
  function filterPicker(text) {
    const q = text.trim().toLowerCase();
    let any = false;
    picker.querySelectorAll('.picker-list > li').forEach((li) => {
      if (li.classList.contains('picker-group')) return;
      const on = !q || li.textContent.toLowerCase().includes(q);
      li.classList.toggle('hidden', !on);
      li.querySelector('.picker-option').classList.toggle('hidden', !on);
      any = any || on;
    });
    // A group's heading only while something under it shows.
    picker.querySelectorAll('.picker-group').forEach((g) => {
      let n = g.nextElementSibling;
      let shown = false;
      while (n && !n.classList.contains('picker-group')) {
        if (!n.classList.contains('hidden')) shown = true;
        n = n.nextElementSibling;
      }
      g.classList.toggle('hidden', !shown);
    });
    picker.querySelector('.picker-none').classList.toggle('hidden', any);
  }
  function openPicker(sel) {
    const d = pickerSheet();
    d.querySelector('#picker-title').textContent = labelOf(sel);
    const list = d.querySelector('.picker-list');
    list.textContent = '';
    const add = (o) => {
      const li = document.createElement('li');
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'picker-option';
      b.setAttribute('role', 'option');
      b.setAttribute('aria-selected', String(o.selected));
      b.textContent = o.textContent.trim();
      b.addEventListener('click', () => {
        sel.selectedIndex = o.index;
        sel.dispatchEvent(new Event('change', { bubbles: true }));
        d.close();
      });
      li.appendChild(b);
      list.appendChild(li);
    };
    Array.from(sel.children).forEach((c) => {
      if (c.tagName === 'OPTGROUP') {
        const g = document.createElement('li');
        g.className = 'picker-group';
        g.textContent = c.label;
        list.appendChild(g);
        Array.from(c.children).forEach(add);
      } else if (c.tagName === 'OPTION') {
        add(c);
      }
    });
    const search = d.querySelector('.picker-search');
    search.value = '';
    filterPicker('');
    d.showModal();
    // A keyboard rises only where there is one already: not on a phone.
    if (window.matchMedia('(pointer: fine)').matches) search.focus();
    const on = list.querySelector('[aria-selected="true"]');
    if (on) on.scrollIntoView({ block: 'nearest' });
  }
  // A select's own label opens its list too.
  document.addEventListener('click', (e) => {
    const label = e.target.closest && e.target.closest('label[for]');
    if (!label) return;
    const sel = document.getElementById(label.getAttribute('for'));
    if (!sel || !sel.dataset.picker) return;
    e.preventDefault();
    openPicker(sel);
  });

  // ------------------------------------------------- open what a link is to
  // A part of the page folded away (D83) opens when a link, or a save coming
  // back, goes to something inside it.
  function unfold() {
    const id = decodeURIComponent(window.location.hash.slice(1));
    const el = id && document.getElementById(id);
    if (!el) return;
    const sheet = el.closest('dialog.sheet');
    if (sheet) {
      openSheet(sheet);
      return;
    }
    let shut = false;
    for (let d = el.closest('details'); d; d = d.parentElement && d.parentElement.closest('details')) {
      if (!d.open) {
        d.open = true;
        shut = true;
      }
    }
    if (shut) el.scrollIntoView({ block: 'start' });
  }
  window.addEventListener('hashchange', unfold);
  document.addEventListener('DOMContentLoaded', unfold);
  document.addEventListener('htmx:afterSettle', () => setTimeout(unfold, 0));

  // ------------------------------------------------------------ copy links
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-copy]');
    if (!btn) return;
    const el = document.getElementById(btn.getAttribute('data-copy'));
    if (!el || !navigator.clipboard) return;
    navigator.clipboard.writeText(el.textContent.trim()).then(() => toast('Copied'));
  });

  // ------------------------------------------------- auto-submit selects
  document.addEventListener('change', (e) => {
    const el = e.target;
    if (el.matches && el.matches('select[data-autosubmit], input[data-autosubmit]')) {
      if (el.form) el.form.requestSubmit();
    }
  });

  // ------------------------------------------------------------ pick lists
  // A box ticked in a pick list (the forecast's scenarios, D69) sends its
  // form; the page comes back with the list still open, so another can be
  // ticked. A tap outside it or Escape closes it.
  let picking = null;
  document.addEventListener('change', (e) => {
    const pick = e.target.closest && e.target.closest('details.pick[id]');
    if (pick) picking = { id: pick.id, value: e.target.value };
  });
  document.addEventListener('htmx:afterSettle', () => {
    if (!picking) return;
    const { id, value } = picking;
    picking = null;
    const pick = document.getElementById(id);
    if (!pick || pick.tagName !== 'DETAILS') return;
    pick.open = true;
    const box = [...pick.querySelectorAll('input')].find((i) => i.value === value);
    if (box) box.focus({ preventScroll: true });
  });
  document.addEventListener('click', (e) => {
    document.querySelectorAll('details.pick[open]').forEach((d) => {
      if (!d.contains(e.target)) d.open = false;
    });
  });
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    const d = e.target.closest && e.target.closest('details.pick[open]');
    if (!d) return;
    d.open = false;
    d.querySelector('summary').focus();
  });

  // ------------------------------------- budget import: how often sets the amount
  // The amount is per How often. Changing How often keeps the yearly cost, so
  // $2,097.50 every year is $349.58 every 2 months. Cycles divide 12, so the
  // yearly figure stays in whole cents; only the shown amount is rounded.
  function cents(text) {
    const m = String(text).replace(/[$,\s]/g, '').match(/^(\d*)(?:\.(\d{0,2}))?$/);
    if (!m || (m[1] === '' && !m[2])) return null;
    return Number(m[1] || '0') * 100 + Number(((m[2] || '') + '00').slice(0, 2));
  }
  function plain(c) {
    return Math.floor(c / 100) + '.' + String(c % 100).padStart(2, '0');
  }
  function roundDiv(n, d) {
    return Math.floor((2 * n + d) / (2 * d));
  }
  const aud = new Intl.NumberFormat('en-AU', { style: 'currency', currency: 'AUD' });
  function monthHint(row, yearly, cycle) {
    const hint = row.querySelector('[data-month-hint]');
    if (hint) hint.textContent = cycle > 1 && yearly !== null ? `${aud.format(roundDiv(yearly, 12) / 100)} a month` : '';
  }
  document.addEventListener('change', (e) => {
    const sel = e.target;
    if (!sel.matches || !sel.matches('select[data-cycle-select]')) return;
    const row = sel.closest('[data-budget-line]');
    const input = row.querySelector('input[data-amount-input]');
    const cycle = Number(sel.value);
    let yearly = row.dataset.yearly === '' ? null : Number(row.dataset.yearly);
    if (yearly === null) {
      const typed = cents(input.value);
      if (typed !== null) yearly = typed * (12 / Number(row.dataset.cycle));
    }
    if (yearly !== null) {
      input.value = plain(roundDiv(yearly * cycle, 12));
      row.dataset.yearly = String(yearly);
    }
    row.dataset.cycle = String(cycle);
    monthHint(row, yearly, cycle);
  });
  document.addEventListener('input', (e) => {
    const input = e.target;
    if (!input.matches || !input.matches('input[data-amount-input]')) return;
    const row = input.closest('[data-budget-line]');
    const cycle = Number(row.dataset.cycle);
    const typed = cents(input.value);
    const yearly = typed === null ? null : typed * (12 / cycle);
    row.dataset.yearly = yearly === null ? '' : String(yearly);
    monthHint(row, yearly, cycle);
  });

  // ------------------------------------------------ scenario form switcher
  function showKind(root) {
    root.querySelectorAll('select[data-kind-switch]').forEach((sel) => {
      const form = sel.closest('form');
      const apply = () => {
        form.querySelectorAll('[data-kind]').forEach((el) => {
          const on = el.getAttribute('data-kind').split(' ').includes(sel.value);
          el.classList.toggle('hidden', !on);
          el.querySelectorAll('input, select').forEach((i) => { i.disabled = !on; });
        });
      };
      sel.addEventListener('change', apply);
      apply();
    });
  }

  // ---------------------------------------------------------------- theme
  // Settings' Auto, Light, Dark: shown at once, then saved by its form for
  // this person on every device (theme.js applies it before paint).
  document.addEventListener('click', (e) => {
    const btn = e.target.closest && e.target.closest('[data-theme-choice] button[name="theme"]');
    if (!btn || !window.fiscusTheme) return;
    window.fiscusTheme.set(btn.value);
    btn.closest('[data-theme-choice]').querySelectorAll('button[name="theme"]').forEach((b) => {
      b.setAttribute('aria-pressed', b === btn ? 'true' : 'false');
    });
  });

  function init(root) {
    wrapAmounts(root);
    enhanceSelects(root);
    showKind(root);
    autoshow(root);
    const flash = root.querySelector && root.querySelector('[data-flash]');
    if (flash && flash.textContent.trim()) toast(flash.textContent.trim());
  }

  document.addEventListener('DOMContentLoaded', () => {
    init(document);
    if (window.htmx) window.htmx.onLoad((el) => { if (el !== document.body) init(el); else init(document); });
  });
})();
