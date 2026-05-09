# WikiSaver

Offline backup tool for Fandom wikis. Strips Fandom branding, navigation, and
ads, stores images as SQLite BLOBs, preserves internal links so the archive is
fully navigable, and ships with a Ghost in the Shell: S.A.C.-themed terminal UI.

```
ghostintheshell.fandom.com/wiki/Ghost_in_the_Shell
        ↓
 projects/ghost_in_the_shell/
        ↓
 your own clean, link-rewritten, image-embedded mirror
```

## Install

Python 3.10+ recommended.

```
pip install requests beautifulsoup4 flask lxml
```

## Run

```
python wikisaver.py
```

The terminal UI opens automatically in your default browser at
`http://127.0.0.1:8765/`.  The console prints both the local and the LAN URL
on startup. To skip auto-opening, set `WIKISAVER_NO_BROWSER=1` in the
environment.

## Using it

1. Paste a Fandom URL into **TARGET VECTOR**, e.g.
   `https://ghostintheshell.fandom.com/wiki/Ghost_in_the_Shell`.
2. (Optional) Override the folder name in **OPERATION DESIGNATION**. By default
   the slug is derived from the wiki's own name (so the example above produces
   `projects/ghost_in_the_shell/`).
3. Tune **DIVE PARAMETERS** if you want — request rhythm, jitter, retries,
   page ceiling, follow-categories toggle.
4. Press **INITIATE DIVE**. Live progress appears in the LIVE FEED panel.
5. When you want to read what was saved, click **ACCESS** on a thread or open
   `http://127.0.0.1:8765/archive/<slug>/` directly.

The crawler **resumes** automatically. If you stop or close the script and
later run `python wikisaver.py` again, every previous project shows up in the
left panel; clicking **RESUME** picks up exactly where it left off using the
on-disk manifest.

## Config

`config.json` is created on first run next to `wikisaver.py`. The PARAMETER
MATRIX panel edits the same file. Notable fields:

```jsonc
{
  "branding": {
    "header_title":    "SECTION 9 // PUBLIC SECURITY ARCHIVE",
    "header_subtitle": "OFFLINE INTEL // RESTRICTED ACCESS",
    "footer_text":     "Archived by WikiSaver",
    "accent_color":    "#00d4ff"
  },
  "network": {
    "port":          8765,
    "expose_lan":    false,   // true => bind 0.0.0.0 instead of 127.0.0.1
    "auto_open":     true
  },
  "crawler": {
    "delay":             1.0, // seconds between requests
    "jitter":            0.6, // randomized extra delay
    "timeout":           20,  // per-request timeout
    "retries":           4,
    "ceiling":           0,   // 0 = no page-count limit
    "follow_categories": true
  },
  "user_agents": [ /* rotated automatically */ ]
}
```

`branding.*` is what is stamped onto every archived page — change it to make
each archive feel like a different in-universe terminal.

## Project layout

```
projects/<slug>/
    manifest.json     # queue, seen, failed, stats, options, log -- the resume state
    wiki.db           # SQLite: pages, images (as BLOB), links, meta
    pages/            # cleaned per-article HTML (one file per page)
    index.json        # generated for the in-archive search/index pages
```

Images live as BLOBs in `wiki.db` and are served on demand at
`/archive/<slug>/blob/<sha1>` — that is why pages render correctly only while
`wikisaver.py` is running.  This is by design: keeping bytes inside SQLite
makes archives compact, deduplicates identical files automatically, and avoids
filesystem-cap issues on huge wikis.

## What gets stripped

The crawler removes Fandom global navigation, sticky headers, recommendation
rails, "Trending", recirculation widgets, GPT/programmatic ads, video players,
edit-section links, cookie banners, and ~40 other selectors before saving the
page. Internal links are rewritten to point at other archived pages
(`/archive/<slug>/page/<file>.html`); external links are marked
`target="_blank"` so they open in a new tab.

## Avoiding blocks / timeouts

WikiSaver layers several strategies and falls through automatically:

- **MediaWiki API fallback.** When direct `/wiki/<Article>` URLs get 403'd
  (some Fandom subdomains are gated behind Cloudflare's anti-bot challenge),
  the crawler transparently switches to `api.php?action=parse` to fetch
  rendered article HTML, and seeds the queue from
  `api.php?action=query&list=allpages` instead of scraping
  `Special:AllPages`. This typically pulls the entire wiki catalogue in a
  single paginated round-trip.
- **Realistic browser headers.** Each request advertises full Chromium
  client hints (`Sec-Fetch-*`, `Sec-Ch-Ua`, `Sec-Ch-Ua-Platform`) and a
  rotated User-Agent, adapted per request kind (page navigation vs. API
  XHR vs. image load).
- **403 / Cloudflare 200-with-challenge handling.** A single 403 triggers
  UA rotation + cooldown before retrying, and HTML bodies that look like
  a Cloudflare interstitial (`Just a moment...`, `cf-chl-bypass`, etc.)
  are treated as 403-equivalent.
- **Adaptive lock-in.** Once the API path proves reliable for a given
  wiki, the project pins `api_mode_locked = true` in its manifest so
  resumes go straight to the API instead of re-probing the gated path.
- **Random delay + jitter** between requests, configurable.
- **Exponential backoff** on 429 / 503 / 5xx, honoring `Retry-After`.
- **Bounded retry budget** per URL.
- **Multiple content-extractor fallbacks** (`.mw-parser-output` →
  `#mw-content-text` → `<main>` → `<article>`) so theme variations don't
  break extraction.

### Optional: install `brotli` for smaller fetches

WikiSaver auto-detects whether the optional `brotli` package is installed.
If it is, requests advertise `Accept-Encoding: gzip, deflate, br` and
Fandom returns smaller payloads. Without it, only gzip/deflate are
advertised (since the standard `requests` library has no built-in Brotli
decoder, and asking for a format we can't decode silently breaks
parsing). Either mode works; brotli just saves bandwidth:

```
pip install brotli
```

The startup banner shows whether brotli is enabled.

## Network exposure

Set `network.expose_lan` to `true` (or use the LAN toggle in the UI and click
**COMMIT MATRIX**) and restart. The server then binds `0.0.0.0`. The console
prints the reachable LAN address. There is no auth — only enable this on
networks you trust.

## Keyboard shortcuts (in the archive viewer)

- **Ctrl/Cmd + K** — focus the sidebar filter
- **Esc** in the filter — clear it
- **Enter** in the filter — jump to the first matching page
- Click the page title — scroll back to top

## Reset / clean state

- Delete a single project: **PURGE** button on its row, or remove
  `projects/<slug>/`.
- Reset the global config: delete `config.json`; defaults are recreated on the
  next run.
