/* ============================================================================
   WIKISAVER // ARCHIVE VIEWER
   Sidebar navigation, current-page highlight, fast filter, keyboard shortcuts.
   ============================================================================ */

(function () {
  'use strict';

  // ----- discover slug from the URL -----
  // Pages live at: /archive/<slug>/page/<file>
  // Index at:      /archive/<slug>/[index|search|categories]
  function detectSlug() {
    const m = window.location.pathname.match(/^\/archive\/([^\/]+)\//);
    return m ? m[1] : null;
  }

  function detectCurrentFile() {
    const m = window.location.pathname.match(/^\/archive\/[^\/]+\/page\/(.+)$/);
    return m ? decodeURIComponent(m[1]) : null;
  }

  const SLUG = detectSlug();
  if (!SLUG) return;

  // ----- mark the active nav tab so users see where they are -----
  (function highlightActiveTab() {
    const path = window.location.pathname;
    const m = path.match(/^\/archive\/[^\/]+\/?(\w*)/);
    let tab = m ? m[1] : '';
    // Normalise: gallery / search / categories keep their own value;
    // anything else (including page views and the bare archive root) shows
    // the index tab as active.
    if (path.indexOf('/page/') !== -1) tab = 'index';
    if (!tab) tab = 'index';
    document.querySelectorAll('.ws-frame__nav a[data-tab]').forEach(function (a) {
      if (a.dataset.tab === tab) a.classList.add('is-active');
    });
  })();

  // ----- cohesion polish: drift the organic background with the cursor -----
  (function attachParallax() {
    let pending = 0;
    window.addEventListener('mousemove', function (e) {
      if (pending) return;
      pending = requestAnimationFrame(function () {
        pending = 0;
        const mx = (e.clientX / window.innerWidth - 0.5) * 2;
        const my = (e.clientY / window.innerHeight - 0.5) * 2;
        document.documentElement.style.setProperty('--mx', mx.toFixed(3));
        document.documentElement.style.setProperty('--my', my.toFixed(3));
      });
    }, { passive: true });
  })();

  const sideEl = document.getElementById('ws-side');
  if (!sideEl) return;

  // The Gallery page renders its own grid + lightbox in the main column;
  // we still keep the sidebar populated so navigation feels consistent.

  const currentFile = detectCurrentFile();

  // ----- sidebar scaffold -----
  sideEl.innerHTML = `
    <div class="ws-side__head">
      <span>// ARCHIVE INDEX</span>
      <span class="ws-side__count" id="ws-side-count">--</span>
    </div>
    <div class="ws-side__filter">
      <input type="search" id="ws-side-filter" placeholder="// FILTER (Ctrl+K)" autocomplete="off" spellcheck="false">
    </div>
    <ul class="ws-side__list" id="ws-side-list">
      <li style="padding:10px 12px;color:var(--txt-dim);font-size:11px;letter-spacing:0.1em;">// LOADING\u2026</li>
    </ul>
    <div class="ws-side__footer">SECTION-9 // OFFLINE MIRROR</div>
  `;

  const listEl = sideEl.querySelector('#ws-side-list');
  const filterEl = sideEl.querySelector('#ws-side-filter');
  const countEl = sideEl.querySelector('#ws-side-count');

  // ----- fetch index -----
  let entries = [];

  fetch('/archive/' + encodeURIComponent(SLUG) + '/api/index')
    .then(function (r) {
      if (!r.ok) throw new Error('Index unavailable (' + r.status + ')');
      return r.json();
    })
    .then(function (data) {
      entries = Array.isArray(data) ? data : [];
      renderList(entries);
      countEl.textContent = String(entries.length).padStart(4, '0');
      // Scroll the current entry into view if present
      requestAnimationFrame(function () {
        const cur = listEl.querySelector('li.is-current');
        if (cur && cur.scrollIntoView) {
          cur.scrollIntoView({ block: 'center', behavior: 'instant' in cur.scrollIntoView ? 'instant' : 'auto' });
        }
      });
    })
    .catch(function (err) {
      listEl.innerHTML =
        '<li style="padding:10px 12px;color:var(--err);font-size:11px;letter-spacing:0.1em;">' +
        '// INDEX ERROR //<br><span style="color:var(--txt-dim)">' +
        escapeHtml(err.message || String(err)) +
        '</span></li>';
      countEl.textContent = '!!';
    });

  function renderList(items) {
    if (!items.length) {
      listEl.innerHTML =
        '<li style="padding:10px 12px;color:var(--txt-dim);font-size:11px;">// EMPTY //</li>';
      return;
    }
    // build with DocumentFragment (large lists)
    const frag = document.createDocumentFragment();
    items.forEach(function (it) {
      const li = document.createElement('li');
      li.dataset.haystack = (it.display + ' ' + (it.title || '') + ' ' + (it.ns || '')).toLowerCase();
      const a = document.createElement('a');
      a.href = '/archive/' + encodeURIComponent(SLUG) + '/page/' + encodeURIComponent(it.file);
      a.textContent = it.display || it.title || it.file;
      a.title = (it.ns ? '[' + it.ns + '] ' : '') + (it.display || it.title);
      li.appendChild(a);
      if (currentFile && it.file === currentFile) {
        li.classList.add('is-current');
      }
      frag.appendChild(li);
    });
    listEl.innerHTML = '';
    listEl.appendChild(frag);
  }

  // ----- filter -----
  let filterTimer = null;
  filterEl.addEventListener('input', function () {
    if (filterTimer) clearTimeout(filterTimer);
    filterTimer = setTimeout(applyFilter, 80);
  });

  function applyFilter() {
    const q = filterEl.value.trim().toLowerCase();
    let shown = 0;
    const lis = listEl.querySelectorAll('li');
    lis.forEach(function (li) {
      if (!li.dataset.haystack) return;
      const ok = !q || li.dataset.haystack.indexOf(q) !== -1;
      li.classList.toggle('is-hidden', !ok);
      if (ok) shown++;
    });
    if (q) {
      countEl.textContent = String(shown).padStart(4, '0') + '/' + String(entries.length).padStart(4, '0');
    } else {
      countEl.textContent = String(entries.length).padStart(4, '0');
    }
  }

  // ----- keyboard shortcuts -----
  document.addEventListener('keydown', function (e) {
    // Ctrl+K / Cmd+K -> focus filter
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      filterEl.focus();
      filterEl.select();
      return;
    }
    // Escape clears filter when focused
    if (e.key === 'Escape' && document.activeElement === filterEl) {
      filterEl.value = '';
      applyFilter();
      filterEl.blur();
      return;
    }
    // Enter while focused: jump to first visible match
    if (e.key === 'Enter' && document.activeElement === filterEl) {
      const first = listEl.querySelector('li:not(.is-hidden) a');
      if (first) {
        e.preventDefault();
        window.location.href = first.href;
      }
    }
  });

  // ----- mark broken/missing internal links so users aren't surprised -----
  // Internal archive links live under /archive/<slug>/page/<file>.
  // We can't HEAD-check every link without spamming the server, but we can
  // at least style external links visibly (they already get target=_blank from
  // the crawler) and gracefully handle blob image errors.
  document.querySelectorAll('.ws-content img').forEach(function (img) {
    img.addEventListener('error', function () {
      img.style.opacity = '0.25';
      img.style.outline = '1px dashed var(--err)';
      img.title = 'Image unavailable in archive';
    });
  });

  // ----- wrap oversized tables for horizontal scrolling on narrow screens -----
  document.querySelectorAll('.ws-content table').forEach(function (t) {
    if (t.closest('.ws-table-wrap')) return;
    const w = document.createElement('div');
    w.className = 'ws-table-wrap';
    t.parentNode.insertBefore(w, t);
    w.appendChild(t);
  });

  // ----- "back to top" affordance: clicking the page title scrolls up -----
  const title = document.querySelector('.ws-page-title');
  if (title) {
    title.style.cursor = 'pointer';
    title.title = 'Back to top';
    title.addEventListener('click', function () {
      window.scrollTo({ top: 0, behavior: 'smooth' });
    });
  }

  // ----- helpers -----
  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
    });
  }
})();
