/* ============================================================================
   WIKISAVER FRONTEND // Section 9 Archive Terminal
   ============================================================================ */

(() => {
'use strict';

// ---------------------------------------------------------------------------
// Utility
// ---------------------------------------------------------------------------
const $ = sel => document.querySelector(sel);
const $$ = sel => Array.from(document.querySelectorAll(sel));

function toast(msg, kind = '') {
  const t = $('#toast');
  t.textContent = msg;
  t.className = 'toast show ' + kind;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.remove('show'), 3200);
}

function jsonFetch(url, opts = {}) {
  return fetch(url, {
    headers: { 'Content-Type': 'application/json' },
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  }).then(async r => {
    let data;
    try { data = await r.json(); } catch { data = { ok: false, error: 'invalid response' }; }
    if (!r.ok || data.ok === false) {
      throw new Error(data.error || ('HTTP ' + r.status));
    }
    return data;
  });
}

function confirmDialog(title, msg) {
  return new Promise(resolve => {
    const m = $('#modal');
    $('#modal-title').textContent = title;
    $('#modal-body').textContent = msg;
    m.hidden = false;
    const cancel = () => { cleanup(); resolve(false); };
    const ok = () => { cleanup(); resolve(true); };
    function cleanup() {
      m.hidden = true;
      $('#modal-cancel').removeEventListener('click', cancel);
      $('#modal-confirm').removeEventListener('click', ok);
    }
    $('#modal-cancel').addEventListener('click', cancel);
    $('#modal-confirm').addEventListener('click', ok);
  });
}

// ---------------------------------------------------------------------------
// Clock + vitals
// ---------------------------------------------------------------------------
function tickClock() {
  const d = new Date();
  const pad = n => String(n).padStart(2, '0');
  $('#time-date').textContent =
    d.getFullYear() + '.' + pad(d.getMonth() + 1) + '.' + pad(d.getDate());
  $('#time-clock').textContent =
    pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
  const off = -d.getTimezoneOffset() / 60;
  $('#time-zone').textContent =
    (off >= 0 ? '+' : '') + pad(Math.abs(off)).replace(/^0/, off < 10 && off > -10 ? '0' : '');
}
setInterval(tickClock, 1000);
tickClock();

// ---------------------------------------------------------------------------
// Kana streams
// ---------------------------------------------------------------------------
const KANA_POOL = 'アイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホマミムメモヤユヨラリルレロワヲン零一二三四五六七八九'.split('');
function buildKanaStream(el) {
  let txt = '';
  for (let i = 0; i < 200; i++) {
    txt += KANA_POOL[Math.floor(Math.random() * KANA_POOL.length)];
  }
  el.textContent = txt;
  let p = 0;
  setInterval(() => {
    p = (p + 1) % txt.length;
    // Replace one character every tick to give a flicker feel
    const arr = txt.split('');
    arr[Math.floor(Math.random() * arr.length)] = KANA_POOL[Math.floor(Math.random() * KANA_POOL.length)];
    txt = arr.join('');
    el.textContent = txt;
    el.scrollTop = (el.scrollTop + 13) % el.scrollHeight;
  }, 320);
}
buildKanaStream($('.kana-stream--left'));
buildKanaStream($('.kana-stream--right'));

// ---------------------------------------------------------------------------
// State
// ---------------------------------------------------------------------------
const state = {
  config: null,
  projects: [],
  active: [],
  selectedSlug: null,
  liveSlug: null,        // which thread the live feed is following
  pollHandle: null,
};

// ---------------------------------------------------------------------------
// Config load / save
// ---------------------------------------------------------------------------
async function loadConfig() {
  const data = await jsonFetch('/api/config');
  state.config = data.config;
  applyConfigToUI(state.config);
}

function applyConfigToUI(cfg) {
  $('#cfg-title').value = cfg.branding.header_title || '';
  $('#cfg-sub').value = cfg.branding.header_subtitle || '';
  $('#cfg-footer').value = cfg.branding.footer_text || '';
  $('#cfg-accent').value = cfg.branding.accent_color || '#00d4ff';
  $('#cfg-accent-hex').textContent = $('#cfg-accent').value;
  document.documentElement.style.setProperty('--accent', cfg.branding.accent_color || '#00d4ff');

  $('#cfg-port').value = cfg.network.port;
  setToggle($('#cfg-lan'), !!cfg.network.expose_to_lan);
  setToggle($('#cfg-open'), !!cfg.network.open_browser);
  $('#lan-hint').hidden = !cfg.network.expose_to_lan;

  // crawler defaults populate the deploy form (only if user hasn't typed)
  const setIfEmpty = (id, val) => { if (!$(id).dataset.touched) $(id).value = val; };
  setIfEmpty('#p-delay', cfg.crawler.delay_seconds);
  setIfEmpty('#p-jitter', cfg.crawler.delay_jitter);
  setIfEmpty('#p-timeout', cfg.crawler.request_timeout);
  setIfEmpty('#p-retries', cfg.crawler.max_retries);
  setIfEmpty('#p-max', cfg.crawler.max_pages || 0);
  setToggle($('#p-cats'), cfg.crawler.follow_categories !== false);

  $('#vital-link').textContent = cfg.network.expose_to_lan ? 'LAN' : 'LOCAL';
}

function setToggle(btn, on) {
  btn.classList.toggle('on', !!on);
  btn.setAttribute('aria-pressed', on ? 'true' : 'false');
}
function getToggle(btn) { return btn.classList.contains('on'); }

$$('.toggle').forEach(btn => {
  btn.addEventListener('click', () => setToggle(btn, !getToggle(btn)));
});
['p-delay','p-jitter','p-timeout','p-retries','p-max',
 'in-url','in-slug','cfg-title','cfg-sub','cfg-footer'].forEach(id => {
  const el = document.getElementById(id);
  if (el) el.addEventListener('input', () => el.dataset.touched = '1');
});

$('#cfg-accent').addEventListener('input', e => {
  $('#cfg-accent-hex').textContent = e.target.value;
  document.documentElement.style.setProperty('--accent', e.target.value);
});

// Show LAN hint instantly when toggled
$('#cfg-lan').addEventListener('click', () => {
  $('#lan-hint').hidden = !getToggle($('#cfg-lan'));
  $('#vital-link').textContent = getToggle($('#cfg-lan')) ? 'LAN' : 'LOCAL';
});

$('#btn-save-cfg').addEventListener('click', async () => {
  try {
    const body = {
      branding: {
        header_title: $('#cfg-title').value.trim(),
        header_subtitle: $('#cfg-sub').value.trim(),
        footer_text: $('#cfg-footer').value.trim(),
        accent_color: $('#cfg-accent').value,
      },
      network: {
        port: parseInt($('#cfg-port').value, 10) || 8765,
        expose_to_lan: getToggle($('#cfg-lan')),
        open_browser: getToggle($('#cfg-open')),
      },
      crawler: {
        // also sync these defaults so future deploys inherit
        delay_seconds: parseFloat($('#p-delay').value) || 1.5,
        delay_jitter: parseFloat($('#p-jitter').value) || 0.7,
        request_timeout: parseInt($('#p-timeout').value, 10) || 25,
        max_retries: parseInt($('#p-retries').value, 10) || 4,
        max_pages: parseInt($('#p-max').value, 10) || 0,
        follow_categories: getToggle($('#p-cats')),
      },
    };
    await jsonFetch('/api/config', { method: 'POST', body });
    toast('▣ MATRIX COMMITTED');
    await loadConfig();
  } catch (e) {
    toast('FAULT: ' + e.message, 'err');
  }
});

// ---------------------------------------------------------------------------
// Projects: list, render, poll
// ---------------------------------------------------------------------------
async function loadProjects() {
  const d = await jsonFetch('/api/projects');
  state.projects = d.projects || [];
  state.active = d.active || [];
  renderThreads();
  renderRadar();
  $('#vital-ops').textContent = state.active.length;
  // total pages/imgs across all projects
  const totals = state.projects.reduce((a, p) => {
    a.pages += (p.stats?.pages_completed || 0);
    a.img += (p.stats?.images_completed || 0);
    return a;
  }, { pages: 0, img: 0 });
  $('#vital-pages').textContent = totals.pages;
  $('#vital-img').textContent = totals.img;
}

function renderThreads() {
  const filter = ($('#threads-filter').value || '').toLowerCase();
  const list = $('#threads-list');
  list.innerHTML = '';
  const items = state.projects
    .filter(p => !filter || p.slug.toLowerCase().includes(filter)
                  || (p.wiki_title || '').toLowerCase().includes(filter));
  if (!items.length) {
    list.innerHTML = '<li class="threads-empty">// NO MATCHING OPERATIONS //</li>';
  } else {
    for (const p of items) list.appendChild(renderThread(p));
  }
  $('#threads-count').textContent =
    state.projects.length + ' OPERATION' + (state.projects.length !== 1 ? 'S' : '') + ' LOGGED';

  // also rebuild the live select
  const sel = $('#live-select');
  const prev = sel.value;
  sel.innerHTML = '<option value="">— SELECT THREAD —</option>';
  for (const p of state.projects) {
    const o = document.createElement('option');
    o.value = p.slug;
    o.textContent = p.slug + ' [' + p.status + ']';
    sel.appendChild(o);
  }
  if (state.liveSlug) sel.value = state.liveSlug;
  else if (prev) sel.value = prev;
  // if nothing selected and there's an active op, follow it
  if (!sel.value && state.active.length) {
    sel.value = state.active[0];
    state.liveSlug = sel.value;
  }
}

function renderThread(p) {
  const isActive = state.active.includes(p.slug);
  const status = isActive ? 'running' : (p.status || 'pending');
  const li = document.createElement('li');
  li.className = 'thread-item status-' + status + (state.selectedSlug === p.slug ? ' is-selected' : '')
                 + (isActive ? ' is-active' : '');
  const seen = p.seen_size || 0;
  const queue = p.queue_size || 0;
  const total = seen + queue || 1;
  const pct = Math.round((seen / total) * 100);
  const isCompleted = !isActive && (p.status === 'completed') && (queue === 0);
  li.innerHTML = `
    <div class="thread-item__bullet"></div>
    <div class="thread-item__name">${escapeHtml(p.slug)}</div>
    <div class="thread-item__meta">
      <span>STATUS:<b>${escapeHtml(status.toUpperCase())}</b></span>
      <span>PG:<b>${seen}</b></span>
      <span>Q:<b>${queue}</b></span>
      <span>IMG:<b>${p.stats?.images_completed || 0}</b></span>
    </div>
    <div class="thread-item__bar"><i style="width:${pct}%"></i></div>
    <div class="thread-item__actions">
      <button class="btn btn--mini" data-act="follow">FOLLOW</button>
      ${isActive
        ? '<button class="btn btn--mini" data-act="pause">PAUSE</button>'
          + '<button class="btn btn--mini btn--danger" data-act="stop">STOP</button>'
        : '<button class="btn btn--mini" data-act="resume">RESUME</button>'
          + (isCompleted ? '<button class="btn btn--mini" data-act="recrawl">RECRAWL</button>' : '')}
      <a class="btn btn--mini btn--link" href="/archive/${encodeURIComponent(p.slug)}/" target="_blank">ACCESS</a>
      <button class="btn btn--mini btn--danger" data-act="delete">PURGE</button>
    </div>`;
  li.addEventListener('click', e => {
    if (e.target.closest('button, a')) return;
    state.selectedSlug = p.slug;
    state.liveSlug = p.slug;
    $('#live-select').value = p.slug;
    refreshLive();
    renderThreads();
  });
  li.querySelectorAll('[data-act]').forEach(btn => {
    btn.addEventListener('click', async ev => {
      ev.stopPropagation();
      const act = btn.dataset.act;
      try {
        if (act === 'follow') {
          state.liveSlug = p.slug;
          $('#live-select').value = p.slug;
          await refreshLive();
        } else if (act === 'pause') {
          await jsonFetch('/api/projects/' + p.slug + '/pause', { method: 'POST' });
          toast('▮▮ PAUSED ' + p.slug);
        } else if (act === 'resume') {
          const r = await jsonFetch('/api/projects/' + p.slug + '/resume', { method: 'POST' });
          if (r.note === 'already complete') {
            toast('◇ ' + p.slug + ' ALREADY COMPLETE — USE RECRAWL FOR UPDATE', 'warn');
          } else {
            toast('▶ RESUMED ' + p.slug + (r.requeued ? (' [+' + r.requeued + ' RETRY]') : ''));
          }
          state.liveSlug = p.slug;
        } else if (act === 'recrawl') {
          if (!await confirmDialog('RECRAWL ARCHIVE',
              'Restart crawl for ' + p.slug + '? Saved pages stay on disk and are overwritten as they are re-fetched.')) return;
          await jsonFetch('/api/projects/' + p.slug + '/recrawl', { method: 'POST' });
          toast('↻ RECRAWLING ' + p.slug);
          state.liveSlug = p.slug;
        } else if (act === 'stop') {
          if (!await confirmDialog('TERMINATE OPERATION', 'Stop crawl for ' + p.slug + '?')) return;
          await jsonFetch('/api/projects/' + p.slug + '/stop', { method: 'POST' });
          toast('■ TERMINATED ' + p.slug);
        } else if (act === 'delete') {
          if (!await confirmDialog('PURGE ARCHIVE', 'Permanently delete ' + p.slug + '? This cannot be undone.')) return;
          await jsonFetch('/api/projects/' + p.slug + '/delete', { method: 'POST' });
          if (state.liveSlug === p.slug) state.liveSlug = null;
          if (state.selectedSlug === p.slug) state.selectedSlug = null;
          toast('✕ PURGED ' + p.slug, 'warn');
        }
        await loadProjects();
        await refreshLive();
      } catch (e) {
        toast('FAULT: ' + e.message, 'err');
      }
    });
  });
  return li;
}

function escapeHtml(s) {
  return String(s || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

$('#threads-filter').addEventListener('input', renderThreads);

// ---------------------------------------------------------------------------
// Deploy
// ---------------------------------------------------------------------------
$('#btn-deploy').addEventListener('click', async () => {
  const url = $('#in-url').value.trim();
  if (!url) { toast('TARGET VECTOR REQUIRED', 'err'); $('#in-url').focus(); return; }
  if (!/^https?:\/\/.+\.fandom\.com\//i.test(url) && !/^https?:\/\/.+\//i.test(url)) {
    toast('INVALID URL', 'err'); return;
  }
  const body = {
    url,
    project_slug: $('#in-slug').value.trim(),
    options: {
      delay_seconds: parseFloat($('#p-delay').value) || 1.5,
      delay_jitter: parseFloat($('#p-jitter').value) || 0.7,
      request_timeout: parseInt($('#p-timeout').value, 10) || 25,
      max_retries: parseInt($('#p-retries').value, 10) || 4,
      max_pages: parseInt($('#p-max').value, 10) || 0,
      follow_categories: getToggle($('#p-cats')),
    },
  };
  $('#btn-deploy').disabled = true;
  try {
    const d = await jsonFetch('/api/start', { method: 'POST', body });
    toast(d.resumed ? '▶ RECONNECTED ' + d.slug : '◆ DEPLOYED ' + d.slug);
    state.liveSlug = d.slug;
    state.selectedSlug = d.slug;
    await loadProjects();
    await refreshLive();
  } catch (e) {
    toast('FAULT: ' + e.message, 'err');
  } finally {
    $('#btn-deploy').disabled = false;
  }
});

$('#btn-clear').addEventListener('click', () => {
  $('#in-url').value = ''; $('#in-url').dataset.touched = '';
  $('#in-slug').value = ''; $('#in-slug').dataset.touched = '';
  $('#in-url').focus();
});

// ---------------------------------------------------------------------------
// Live feed
// ---------------------------------------------------------------------------
$('#live-select').addEventListener('change', e => {
  state.liveSlug = e.target.value || null;
  refreshLive();
});

async function refreshLive() {
  const slug = state.liveSlug;
  const view = $('#btn-view');
  view.href = slug ? '/archive/' + encodeURIComponent(slug) + '/' : '#';
  view.style.opacity = slug ? '1' : '0.4';

  if (!slug) {
    $('#prog-fill').style.width = '0%';
    $('#prog-pct').textContent = '--%';
    $('#prog-queue').textContent = '0';
    $('#prog-done').textContent = '0';
    $('#prog-err').textContent = '0';
    $('#prog-img').textContent = '0';
    $('#prog-status').textContent = 'IDLE';
    $('#live-log').innerHTML = '<div class="log-line log-line--meta">// awaiting trace ...</div>';
    setLiveButtons(null);
    return;
  }
  try {
    const d = await jsonFetch('/api/projects/' + slug + '/log');
    const seen = d.seen_size || 0;
    const queue = d.queue_size || 0;
    const total = seen + queue || 1;
    const pct = Math.round((seen / total) * 100);
    $('#prog-fill').style.width = pct + '%';
    $('#prog-pct').textContent = pct + '%';
    $('#prog-queue').textContent = queue;
    $('#prog-done').textContent = d.stats?.pages_completed || 0;
    $('#prog-err').textContent = (d.stats?.pages_failed || 0) + (d.failed_size || 0);
    $('#prog-img').textContent = d.stats?.images_completed || 0;
    $('#prog-status').textContent = (d.status || '?').toUpperCase();
    setLiveButtons(d);

    // append log lines we don't already have
    const log = $('#live-log');
    const existing = log.children.length;
    if (existing && log.firstChild.classList.contains('log-line--meta')
        && log.firstChild.textContent.startsWith('// awaiting')) {
      log.innerHTML = '';
    }
    const lines = d.log || [];
    // Only render the slice we don't have yet (lines come truncated to last 300)
    if (lines.length < log.children.length) {
      log.innerHTML = '';
    }
    const start = Math.max(0, lines.length - log.children.length);
    for (let i = start; i < lines.length; i++) {
      const div = document.createElement('div');
      const line = lines[i];
      let cls = 'log-line';
      if (/\[(FAIL|ERROR|FATAL|GIVEUP)/.test(line)) cls += ' log-line--err';
      else if (/\[(BACKOFF|RETRY|404|HTTP|WARN|IMG-SKIP|IMG-FAIL|SEED-WARN|INDEX-WARN)/.test(line)) cls += ' log-line--warn';
      else if (/\[(LINKS\+|SEED\+)/.test(line)) cls += ' log-line--info';
      else if (/\[(FETCH|SEED)/.test(line)) cls += ' log-line--ok';
      else if (/\[(INIT|DONE|STOP|CONTROL|LIMIT|INDEX)/.test(line)) cls += ' log-line--info';
      div.className = cls;
      div.textContent = line;
      log.appendChild(div);
    }
    // keep DOM size sane
    while (log.children.length > 600) log.removeChild(log.firstChild);
    log.scrollTop = log.scrollHeight;
    $('#live-dot').className = 'dot dot--pulse '
      + (d.active ? 'dot--ok' : (d.status === 'error' ? 'dot--err'
                              : d.status === 'completed' ? 'dot--ok'
                              : 'dot--idle'));
  } catch (e) {
    /* project may have just been deleted */
  }
}

function setLiveButtons(d) {
  const active = d?.active;
  $('#btn-pause').disabled = !active;
  $('#btn-resume').disabled = !d || (active && d.status !== 'paused');
  $('#btn-stop').disabled = !active;
}

$('#btn-pause').addEventListener('click', async () => {
  if (!state.liveSlug) return;
  await jsonFetch('/api/projects/' + state.liveSlug + '/pause', { method: 'POST' });
  toast('▮▮ PAUSED');
  await loadProjects(); await refreshLive();
});
$('#btn-resume').addEventListener('click', async () => {
  if (!state.liveSlug) return;
  await jsonFetch('/api/projects/' + state.liveSlug + '/resume', { method: 'POST' });
  toast('▶ RESUMED');
  await loadProjects(); await refreshLive();
});
$('#btn-stop').addEventListener('click', async () => {
  if (!state.liveSlug) return;
  if (!await confirmDialog('TERMINATE', 'Stop crawl for ' + state.liveSlug + '?')) return;
  await jsonFetch('/api/projects/' + state.liveSlug + '/stop', { method: 'POST' });
  toast('■ TERMINATED');
  await loadProjects(); await refreshLive();
});

// ---------------------------------------------------------------------------
// Radar (right panel decorative blips)
// ---------------------------------------------------------------------------
function renderRadar() {
  const g = document.getElementById('radar-blips');
  if (!g) return;
  g.innerHTML = '';
  const SVG_NS = 'http://www.w3.org/2000/svg';
  state.projects.forEach((p, i) => {
    const angle = (i / Math.max(1, state.projects.length)) * Math.PI * 2 + (i * 1.7);
    const radius = 40 + (i % 3) * 20;
    const x = 100 + Math.cos(angle) * radius;
    const y = 100 + Math.sin(angle) * radius;
    const isAct = state.active.includes(p.slug);
    const cls = isAct ? 'radar-blip' : (p.status === 'error' ? 'radar-blip err' : 'radar-blip idle');
    if (isAct) {
      const halo = document.createElementNS(SVG_NS, 'circle');
      halo.setAttribute('cx', x);
      halo.setAttribute('cy', y);
      halo.setAttribute('r', 4);
      halo.setAttribute('class', 'radar-blip__halo');
      halo.setAttribute('style', 'animation-delay:' + (i * 0.6) + 's');
      g.appendChild(halo);
    }
    const c = document.createElementNS(SVG_NS, 'circle');
    c.setAttribute('cx', x);
    c.setAttribute('cy', y);
    c.setAttribute('r', isAct ? 4 : 2.5);
    c.setAttribute('class', cls);
    c.setAttribute('style', 'animation-delay:' + (i * 0.4) + 's');
    c.setAttribute('data-slug', p.slug);
    // Add a tooltip with the slug + status; clicking selects the thread.
    const t = document.createElementNS(SVG_NS, 'title');
    t.textContent = p.slug + ' [' + (isAct ? 'active' : (p.status || 'pending')) + ']';
    c.appendChild(t);
    c.addEventListener('click', () => {
      state.selectedSlug = p.slug;
      state.liveSlug = p.slug;
      const sel = $('#live-select');
      if (sel) sel.value = p.slug;
      refreshLive();
      renderThreads();
      const row = $$('.thread-item').find(li => li.querySelector('.thread-item__name')?.textContent === p.slug);
      if (row) row.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    });
    g.appendChild(c);
  });
}

// ---------------------------------------------------------------------------
// Parallax: drift backgrounds slightly with the cursor
// ---------------------------------------------------------------------------
let _parRAF = 0;
window.addEventListener('mousemove', e => {
  if (_parRAF) return;
  _parRAF = requestAnimationFrame(() => {
    _parRAF = 0;
    const mx = (e.clientX / window.innerWidth - 0.5) * 2;   // -1..1
    const my = (e.clientY / window.innerHeight - 0.5) * 2;
    document.documentElement.style.setProperty('--mx', mx.toFixed(3));
    document.documentElement.style.setProperty('--my', my.toFixed(3));
  });
});

// ---------------------------------------------------------------------------
// Polling loop
// ---------------------------------------------------------------------------
async function pollAll() {
  try { await loadProjects(); } catch {}
  try { await refreshLive(); } catch {}
}

// ---------------------------------------------------------------------------
// Boot
// ---------------------------------------------------------------------------
(async function init() {
  try {
    await loadConfig();
    await loadProjects();
    await refreshLive();
    state.pollHandle = setInterval(pollAll, 1500);
    $('#vital-core').textContent = 'ONLINE';
    toast('◆ TERMINAL READY');
  } catch (e) {
    $('#vital-core').textContent = 'ERROR';
    toast('BOOT FAULT: ' + e.message, 'err');
  }
})();

})();
