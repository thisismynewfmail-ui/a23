#!/usr/bin/env python3
"""
WikiSaver - Offline Fandom Wiki Archiver
=========================================
A self-contained system that downloads Fandom wikis into clean, navigable,
ad-free offline backups with a Ghost in the Shell S.A.C. 2002 themed UI.

Run:
    python wikisaver.py

The themed Web UI will open automatically in your default browser.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import socket
import sqlite3
import sys
import threading
import time
import webbrowser
from collections import deque
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from pathlib import Path
from queue import Queue, Empty
from typing import Any
from urllib.parse import urljoin, urlparse, urldefrag, unquote, quote

# --- Third party imports ---------------------------------------------------
try:
    import requests
    from bs4 import BeautifulSoup, Tag, NavigableString
    from flask import (
        Flask,
        Response,
        abort,
        jsonify,
        request,
        send_from_directory,
    )
except ImportError as e:
    sys.stderr.write(
        "\n[WikiSaver] Missing dependency: {}\n".format(e.name)
        + "Install with:  pip install requests beautifulsoup4 flask lxml\n\n"
    )
    sys.exit(1)

# Optional: Brotli decoder. If present, we can advertise br in Accept-Encoding
# and Cloudflare/Fandom will often ship smaller payloads. Without it, we MUST
# avoid asking for br - requests has no built-in decoder, so a br-encoded body
# arrives as raw compressed bytes and silently fails downstream parsing.
try:
    import brotli  # noqa: F401
    _HAS_BROTLI = True
except ImportError:
    try:
        import brotlicffi  # noqa: F401
        _HAS_BROTLI = True
    except ImportError:
        _HAS_BROTLI = False


# ============================================================================
# PATHS & GLOBALS
# ============================================================================

ROOT_DIR = Path(__file__).resolve().parent
PROJECTS_DIR = ROOT_DIR / "projects"
TEMPLATES_DIR = ROOT_DIR / "templates"
CONFIG_PATH = ROOT_DIR / "config.json"
LOG_PATH = ROOT_DIR / "wikisaver.log"

PROJECTS_DIR.mkdir(exist_ok=True)
TEMPLATES_DIR.mkdir(exist_ok=True)


# ============================================================================
# LOGGING
# ============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("wikisaver")
# Quieten noisy loggers
logging.getLogger("werkzeug").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)


# ============================================================================
# DEFAULT CONFIG
# ============================================================================

DEFAULT_CONFIG: dict[str, Any] = {
    "branding": {
        "header_title": "SECTION 9 // PUBLIC SECURITY ARCHIVE",
        "header_subtitle": "OFFLINE INTEL DOSSIER // RESTRICTED ACCESS",
        "footer_text": "ARCHIVED BY WIKISAVER \u2014 STAND-ALONE COMPLEX TERMINAL",
        "accent_color": "#00d4ff",
        "accent_warm": "#ff8c28",
    },
    "crawler": {
        "delay_seconds": 1.5,
        "delay_jitter": 0.7,
        "request_timeout": 25,
        "max_retries": 4,
        "max_pages": 0,           # 0 = unlimited
        "respect_robots": False,  # fandom is generally permissive
        "max_image_bytes": 8 * 1024 * 1024,
        "follow_categories": True,
        "concurrent_workers": 1,  # crawl one at a time by default to stay polite
    },
    "network": {
        "host": "127.0.0.1",
        "port": 8765,
        "open_browser": True,
        "expose_to_lan": False,   # when True the server binds to 0.0.0.0
    },
    "user_agents": [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_4) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.4 Safari/605.1.15",
        "Mozilla/5.0 (X11; Linux x86_64; rv:124.0) Gecko/20100101 Firefox/124.0",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1",
    ],
}


def load_config() -> dict[str, Any]:
    """Load config.json, creating it from defaults if missing.
    Always merge with defaults so new keys are picked up after an update."""
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding="utf-8")
        log.info("Created default config at %s", CONFIG_PATH)
        return json.loads(json.dumps(DEFAULT_CONFIG))

    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception as exc:  # corrupted file
        log.warning("config.json unreadable (%s); restoring defaults", exc)
        backup = CONFIG_PATH.with_suffix(".json.bak")
        try:
            CONFIG_PATH.replace(backup)
        except Exception:
            pass
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding="utf-8")
        return json.loads(json.dumps(DEFAULT_CONFIG))

    # deep merge with defaults
    def _merge(default, override):
        if isinstance(default, dict) and isinstance(override, dict):
            out = dict(default)
            for k, v in override.items():
                out[k] = _merge(default.get(k), v) if k in default else v
            return out
        return override if override is not None else default

    return _merge(DEFAULT_CONFIG, cfg)


def save_config(cfg: dict[str, Any]) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


# ============================================================================
# UTILITIES
# ============================================================================

INVALID_FS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# Wiki page namespaces we DON'T want to follow (Fandom/MediaWiki noise).
SKIP_NAMESPACES = {
    "Special",
    "User",
    "User_talk",
    "Talk",
    "File_talk",
    "Template_talk",
    "Help",
    "Help_talk",
    "Category_talk",
    "Forum",
    "Board",
    "Board_Thread",
    "Thread",
    "Message_Wall",
    "Message_Wall_Greeting",
    "User_blog",
    "User_blog_comment",
    "Blog",
}

# Selectors of garbage we strip from every page.
NOISE_SELECTORS = [
    # --- Fandom global chrome --------------------------------------------
    ".global-navigation",
    ".global-footer",
    ".fandom-community-header",
    ".fandom-community-header__background",
    ".community-header-wrapper",
    ".page-header__actions",
    ".wds-community-header",
    ".community-header",
    ".main-page-tag-rcs",
    ".page-side-tools",
    ".page-side-tools__wrapper",
    ".page-footer",
    ".wiki-tools",
    ".wikia-bar",
    ".wds-global-footer",
    ".global-footer__copyright",
    ".global-explore-navigation",
    ".global-action-button",
    "#WikiaBar",
    "#WikiaFooter",
    "#WikiaPageHeader",
    "#WikiaArticleComments",
    "#articleComments",
    ".article-comments",
    "#WikiaRail",
    ".WikiaRail",
    "#WikiaArticleBottomAd",
    ".sponsored-content",
    # --- ads -------------------------------------------------------------
    ".gpt-ad",
    ".ad-slot",
    ".ad-slot-placeholder",
    ".ad-slot-container",
    ".rail-module--ad-slot",
    ".top-leaderboard",
    ".bottom-leaderboard",
    "[id*=incontent]",
    "[id*='ad-']",
    "[id^='ad_']",
    "[class*='ad-slot']",
    "[class*='ad_unit']",
    "[data-ad-unit]",
    "[data-google-query-id]",
    "iframe[src*='doubleclick']",
    "iframe[src*='googlesyndication']",
    # --- recommendation widgets -----------------------------------------
    ".recirculation",
    ".related-pages",
    ".related-pages-module",
    ".trending-pages",
    ".trending-articles",
    ".article-categories",  # we re-render these manually if needed
    ".categories-render-component",
    ".video-thumbnails",
    ".more-video-modules",
    ".more-articles",
    ".discussions-module",
    ".discussion-module",
    ".follow-discussion",
    ".discussions",
    ".rail-module",
    # --- editor / interface --------------------------------------------
    ".page-header__actions",
    ".page-header__contribution",
    ".page-header__page-subtitle",
    ".page-header__categories",
    ".printfooter",
    ".mw-editsection",
    ".noprint",
    ".reference-tooltip",
    ".article-pin-container",
    ".page-notice",
    ".dismissable-notification",
    ".notifications-placeholder",
    ".oo-ui-windowManager",
    "#mw-page-base",
    "#mw-head-base",
    # --- video players / promotional embeds ----------------------------
    ".video-placeholder",
    ".jwplayer",
    ".video-js",
    ".vjs-poster",
    ".featured-video",
    ".featured-video__player",
    ".jwplayer-mobile",
    ".jw-wrapper",
    ".video-thumbnail-wrap",
    ".article-video",
    ".no-tablet",
    # --- scripts / noscript --------------------------------------------
    "script",
    "noscript",
    "style",
    "link",
    "meta",
    # --- new fandom 2024 chrome ----------------------------------------
    ".community-page-recent-activity",
    ".community-page-rail-section",
    "[data-tracking-label='floor']",
    "[data-tracking-label='global-footer']",
    ".wds-tabs__wrapper",
    "#mixed-content-footer",
    ".article-categories",
    ".license-description",
    # --- 3rd-party / external content blocks (Wikipedia attributions etc.) -
    # Fandom routinely embeds Wikipedia blurbs at the top of articles, plus
    # Creative Commons / external-source attribution boxes. Strip them.
    ".wikipedia-text",
    ".wikipedia-extract",
    ".wikipedia-attrib",
    ".wikipediaArticle",
    ".wikipedia",
    ".from-wikipedia",
    ".cc-attribution",
    ".cc-by-sa",
    ".license",
    ".license-info",
    ".license-description",
    ".source",
    ".external-attribution",
    ".attribution",
    ".external-source",
    "[data-source='wikipedia']",
    "[data-source*='wikipedia']",
    "[data-source*='wikia']",
    ".mbox-Wikipedia",
    ".mbox",            # general "message box"
    ".ambox",           # MediaWiki article-message boxes (often link to Wikipedia)
    ".tmbox",
    ".cmbox",
    ".dmbox",
    ".fmbox",
    ".ombox",
    ".plainlinks",       # bare external URLs presented as plain text
    ".external",         # external link wrappers
    "a.external",
    "a.extiw",           # interwiki external links
    ".extiw",
    ".reference-text-extra",
    ".cite-web",
    ".citation",
    ".citation-needed",
    ".reflist",
    ".references",
    ".mw-references-wrap",
    ".mw-references-columns",
    "ol.references",
    ".reference",         # footnote markers like [1]
    "sup.reference",
    "sup.cite_ref",
    "[id^='cite_note']",
    "[id^='cite_ref']",
    "cite",               # citation tags often hold external sources
    "[href*='wikipedia.org']",
    "[href*='creativecommons.org']",
]

# Substring markers that indicate a node is just a 3rd-party attribution
# blurb. We check the lowercased plain text of small/aside/blockquote nodes
# and prune the entire node if it matches. Conservative -- only fires on
# clearly-attribution wording.
EXTERNAL_BLURB_MARKERS = (
    "from wikipedia",
    "wikipedia, the free encyclopedia",
    "this article uses material from",
    "content is available under cc",
    "creative commons attribution",
    "cc-by-sa",
    "cc by-sa",
    "this page uses content from",
    "originally written by contributors at",
    "the article on wikipedia",
    "see wikipedia for",
    "as published on wikipedia",
    "wikipedia article",
    "the original wikipedia article",
    "released under the gnu",
    "gfdl",
    "available under the creative commons",
)

# External hosts whose content / links we never want to retain in the archive.
# Used as a final scrub when rewriting links: any anchor (or text URL) pointing
# to one of these hosts is stripped of its href, leaving only plain text.
EXTERNAL_DENY_HOSTS = (
    "wikipedia.org",
    "wikimedia.org",
    "wiktionary.org",
    "wikibooks.org",
    "wikiquote.org",
    "wikiversity.org",
    "wikisource.org",
    "wikinews.org",
    "wikidata.org",
    "creativecommons.org",
    "twitter.com",
    "x.com",
    "facebook.com",
    "instagram.com",
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "reddit.com",
    "amazon.",
    "imdb.com",
    "google.com",
    "google.co",
    "bing.com",
    "duckduckgo.com",
)

# Regex for hashing image URLs to deterministic ids
IMG_ID_RE = re.compile(r"[^a-zA-Z0-9]+")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def slugify(text: str, *, allow_unicode: bool = False, lower: bool = True) -> str:
    """Filesystem-safe slug. Used for project folder names."""
    text = text.strip()
    text = unquote(text)
    text = INVALID_FS_CHARS.sub("_", text)
    text = re.sub(r"\s+", "_", text)
    text = re.sub(r"_+", "_", text)
    text = text.strip("._")
    if lower:
        text = text.lower()
    return text or "wiki"


_SITENAME_NOISE = re.compile(
    r"\s*(?:\|\s*Fandom\b.*|-\s*Fandom\b.*|\bFandom\b|\bWiki\b|\bwikia\b)\s*",
    re.IGNORECASE,
)


def _probe_wiki_sitename(base_url: str, timeout: float = 6.0) -> str | None:
    """Best-effort: fetch base_url and pull a clean wiki name from og:site_name
    or <title>. Returns None on any error so callers can fall back."""
    try:
        import requests

        ua = "Mozilla/5.0 (compatible; WikiSaver/1.0; +offline-archiver)"
        r = requests.get(base_url, timeout=timeout, headers={"User-Agent": ua})
        if r.status_code != 200 or not r.text:
            return None
        # og:site_name is the cleanest signal Fandom emits
        m = re.search(
            r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\']([^"\']+)["\']',
            r.text,
            re.IGNORECASE,
        )
        name = m.group(1) if m else None
        if not name:
            m2 = re.search(r"<title[^>]*>([^<]+)</title>", r.text, re.IGNORECASE)
            if m2:
                name = m2.group(1)
        if not name:
            return None
        # Strip "| Fandom", "- Fandom", trailing "Wiki", etc.
        name = _SITENAME_NOISE.sub(" ", name)
        name = re.sub(r"\s+", " ", name).strip(" -|\u2014:")
        return name or None
    except Exception:
        return None


def derive_project_slug(start_url: str, probe: bool = True) -> tuple[str, str]:
    """Return (slug, base_url).

    Strategy, in order:
      1. Probe the wiki's homepage for og:site_name / <title> and slugify that.
         This is the most reliable source for the *wiki* name vs. the article.
      2. If the URL contains /wiki/<Article> for a non-home article, slugify the
         article title.  (Keeps the user's example
         ghostintheshell.fandom.com/wiki/Ghost_in_the_Shell -> ghost_in_the_shell
         working without any network probe.)
      3. Fall back to the subdomain (e.g. avatar.fandom.com -> avatar).
    """
    parsed = urlparse(start_url)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError(f"Invalid URL: {start_url!r}")

    base_url = f"{parsed.scheme}://{parsed.netloc}"

    # Strategy 1: probe the homepage for og:site_name (most reliable)
    if probe:
        name = _probe_wiki_sitename(base_url)
        if name:
            sl = slugify(name)
            if sl and sl not in {"fandom", "wiki", "wikia"}:
                return sl, base_url

    # Strategy 2: article path
    path = parsed.path or ""
    article = ""
    m = re.search(r"/wiki/([^?#]+)", path)
    if m:
        article = m.group(1)
    if article and article.lower() not in {"main_page", "home"}:
        return slugify(article), base_url

    # Strategy 3: subdomain fallback
    host = parsed.netloc.split(":")[0]
    sub = host.split(".")[0]
    # Humanize CamelCase: "ghostInTheShell" -> "ghost_In_The_Shell"
    humanized = re.sub(r"(?<!^)(?=[A-Z])", "_", sub)
    return slugify(humanized), base_url


def safe_filename(title: str, max_len: int = 180) -> str:
    """Convert a wiki title into a filesystem-safe filename (without extension)."""
    title = unquote(title)
    title = INVALID_FS_CHARS.sub("_", title)
    title = title.replace(" ", "_")
    title = re.sub(r"_+", "_", title).strip("._")
    if len(title) > max_len:
        # Keep first chunk; append short hash for uniqueness.
        import hashlib

        h = hashlib.sha1(title.encode("utf-8")).hexdigest()[:8]
        title = title[: max_len - 9] + "_" + h
    return title or "untitled"


def page_filename(article_title: str) -> str:
    return safe_filename(article_title) + ".html"


def url_to_article_title(url: str, base_url: str) -> str | None:
    """Convert https://x.fandom.com/wiki/Foo_Bar -> 'Foo_Bar'.
    Returns None for non-wiki URLs."""
    parsed = urlparse(url)
    base_parsed = urlparse(base_url)
    if parsed.netloc != base_parsed.netloc:
        return None
    m = re.match(r"^/wiki/([^?#]+)$", parsed.path)
    if not m:
        return None
    title = unquote(m.group(1))
    # Skip namespaces we don't want
    ns = title.split(":", 1)[0] if ":" in title else ""
    if ns in SKIP_NAMESPACES:
        return None
    return title


def is_followable(url: str, base_url: str, *, follow_categories: bool) -> bool:
    title = url_to_article_title(url, base_url)
    if title is None:
        return False
    ns = title.split(":", 1)[0] if ":" in title else ""
    if ns == "Category" and not follow_categories:
        return False
    if ns == "File":
        return False
    return True


# ============================================================================
# DATABASE (per-project) - stores image BLOBs + page index
# ============================================================================

DB_INIT_SQL = """
CREATE TABLE IF NOT EXISTS images (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hash TEXT UNIQUE NOT NULL,
    original_url TEXT NOT NULL,
    content_type TEXT,
    bytes BLOB NOT NULL,
    size INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_images_hash ON images(hash);

CREATE TABLE IF NOT EXISTS pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    article_title TEXT UNIQUE NOT NULL,
    file_name TEXT NOT NULL,
    display_title TEXT,
    namespace TEXT,
    summary TEXT,
    word_count INTEGER DEFAULT 0,
    image_count INTEGER DEFAULT 0,
    fetched_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pages_title ON pages(article_title);
CREATE INDEX IF NOT EXISTS idx_pages_ns ON pages(namespace);

CREATE TABLE IF NOT EXISTS links (
    src_title TEXT NOT NULL,
    dst_title TEXT NOT NULL,
    PRIMARY KEY (src_title, dst_title)
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def open_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(DB_INIT_SQL)
    conn.commit()
    return conn


# ============================================================================
# PROJECT MANIFEST
# ============================================================================

@dataclass
class CrawlerStats:
    pages_completed: int = 0
    pages_failed: int = 0
    images_completed: int = 0
    bytes_downloaded: int = 0


@dataclass
class Manifest:
    project_slug: str
    wiki_title: str
    base_url: str
    start_url: str
    status: str = "pending"  # pending | running | paused | completed | error
    started_at: str = field(default_factory=now_iso)
    last_updated: str = field(default_factory=now_iso)
    queue: list[str] = field(default_factory=list)
    seen: list[str] = field(default_factory=list)
    failed: list[dict[str, str]] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=lambda: asdict(CrawlerStats()))
    options: dict[str, Any] = field(default_factory=dict)
    log_lines: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Manifest":
        return Manifest(
            project_slug=d.get("project_slug", "wiki"),
            wiki_title=d.get("wiki_title", ""),
            base_url=d.get("base_url", ""),
            start_url=d.get("start_url", ""),
            status=d.get("status", "pending"),
            started_at=d.get("started_at", now_iso()),
            last_updated=d.get("last_updated", now_iso()),
            queue=list(d.get("queue", [])),
            seen=list(d.get("seen", [])),
            failed=list(d.get("failed", [])),
            stats=dict(d.get("stats", asdict(CrawlerStats()))),
            options=dict(d.get("options", {})),
            log_lines=list(d.get("log_lines", []))[-500:],
        )


def project_dir(slug: str) -> Path:
    return PROJECTS_DIR / slug


def manifest_path(slug: str) -> Path:
    return project_dir(slug) / "manifest.json"


def db_path(slug: str) -> Path:
    return project_dir(slug) / "wiki.db"


def pages_dir(slug: str) -> Path:
    return project_dir(slug) / "pages"


def load_manifest(slug: str) -> Manifest | None:
    p = manifest_path(slug)
    if not p.exists():
        return None
    try:
        return Manifest.from_dict(json.loads(p.read_text(encoding="utf-8")))
    except Exception as exc:
        log.warning("Could not load manifest for %s: %s", slug, exc)
        return None


def save_manifest(m: Manifest) -> None:
    m.last_updated = now_iso()
    pdir = project_dir(m.project_slug)
    pdir.mkdir(parents=True, exist_ok=True)
    tmp = manifest_path(m.project_slug).with_suffix(".tmp")
    tmp.write_text(json.dumps(m.to_dict(), indent=2), encoding="utf-8")
    tmp.replace(manifest_path(m.project_slug))


def list_projects() -> list[dict[str, Any]]:
    out = []
    for p in sorted(PROJECTS_DIR.iterdir()):
        if not p.is_dir():
            continue
        man = load_manifest(p.name)
        if man is None:
            continue
        out.append(
            {
                "slug": man.project_slug,
                "wiki_title": man.wiki_title,
                "base_url": man.base_url,
                "status": man.status,
                "started_at": man.started_at,
                "last_updated": man.last_updated,
                "stats": man.stats,
                "queue_size": len(man.queue),
                "seen_size": len(man.seen),
                "failed_size": len(man.failed),
            }
        )
    return out


# ============================================================================
# WIKI CRAWLER
# ============================================================================

class StopRequested(Exception):
    pass


class WikiCrawler:
    """Single-project crawler. Runs in its own thread.
    Multiple strategies prevent timeouts and blocking:
      * rotating user agents
      * configurable + jittered delay between requests
      * exponential backoff on failure
      * Retry-After header awareness
      * connection-pool reuse via requests.Session
      * fallback content selectors when the primary one yields nothing
    """

    def __init__(self, manifest: Manifest, cfg: dict[str, Any], app_state: "AppState"):
        self.m = manifest
        self.cfg = cfg
        self.app_state = app_state
        self.session = requests.Session()
        # Note: per-request headers (with Sec-Fetch-*, Sec-Ch-Ua, rotated UA)
        # are added by _browser_headers(); we keep the session bare so each
        # request can present a fresh, fully-decorated header set.
        self._stop = threading.Event()
        self._pause = threading.Event()
        self.db = open_db(db_path(self.m.project_slug))
        self.lock = threading.RLock()
        # Anti-bot adaptive state
        self._api_mode: bool = bool(self.m.options.get("api_mode_locked", False))
        self._direct_403_streak: int = 0
        # If too many consecutive direct fetches 403, we lock into API mode
        self._direct_403_threshold: int = 3

    # -- thread control -----------------------------------------------------
    def stop(self) -> None:
        self._stop.set()

    def pause(self) -> None:
        self._pause.set()
        self.m.status = "paused"
        self._log("[CONTROL] PAUSED")
        save_manifest(self.m)

    def resume(self) -> None:
        self._pause.clear()
        # If we were paused, flip the manifest back to running so the UI
        # progress indicator clears immediately rather than waiting for the
        # next disk save deep inside the run loop.
        if self.m.status == "paused":
            self.m.status = "running"
            try:
                save_manifest(self.m)
            except Exception:
                pass

    # -- logging into manifest ---------------------------------------------
    def _log(self, msg: str) -> None:
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        log.info("[%s] %s", self.m.project_slug, msg)
        with self.lock:
            self.m.log_lines.append(line)
            if len(self.m.log_lines) > 1500:
                self.m.log_lines = self.m.log_lines[-1000:]

    # -- HTTP --------------------------------------------------------------
    def _ua(self) -> str:
        return random.choice(self.cfg.get("user_agents") or DEFAULT_CONFIG["user_agents"])

    def _browser_headers(
        self,
        *,
        ua: str | None = None,
        kind: str = "document",  # "document" | "json" | "image"
    ) -> dict[str, str]:
        """Headers that mimic a real Chromium request as closely as we can
        without TLS-fingerprint trickery. Some Fandom subdomains gate naive
        clients with Cloudflare; the Sec-Fetch-* + Sec-Ch-Ua headers materially
        improve pass rate. `kind` adapts the request to its context:
          - 'document' for HTML page navigations
          - 'json' for XHR/api.php calls
          - 'image' for asset fetches from the CDN
        """
        ua = ua or self._ua()
        is_mobile = "Mobile" in ua or "iPhone" in ua or "Android" in ua
        is_firefox = "Firefox/" in ua
        platform = '"Windows"'
        if "Macintosh" in ua:
            platform = '"macOS"'
        elif "Linux" in ua:
            platform = '"Linux"'
        elif "iPhone" in ua or "iPad" in ua:
            platform = '"iOS"'
        elif "Android" in ua:
            platform = '"Android"'

        if kind == "json":
            accept = "application/json, text/javascript, */*; q=0.01"
            sec_dest = "empty"
            sec_mode = "cors"
            sec_site = "same-origin"
        elif kind == "image":
            accept = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"
            sec_dest = "image"
            sec_mode = "no-cors"
            sec_site = "cross-site"
        else:
            accept = (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,image/apng,*/*;q=0.8"
            )
            sec_dest = "document"
            sec_mode = "navigate"
            sec_site = "none"

        h = {
            "User-Agent": ua,
            "Accept": accept,
            "Accept-Language": "en-US,en;q=0.9",
            # Only advertise brotli when we can actually decode it. `requests`
            # ships with gzip/deflate handlers only; advertising br without a
            # decoder produces undecoded bytes that break JSON & HTML parsing.
            "Accept-Encoding": "gzip, deflate, br" if _HAS_BROTLI else "gzip, deflate",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "Sec-Fetch-Dest": sec_dest,
            "Sec-Fetch-Mode": sec_mode,
            "Sec-Fetch-Site": sec_site,
            "Connection": "keep-alive",
        }
        if kind == "document":
            h["Upgrade-Insecure-Requests"] = "1"
            h["Sec-Fetch-User"] = "?1"
        if not is_firefox:
            # Chromium-style client hints
            h["Sec-Ch-Ua"] = (
                '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"'
            )
            h["Sec-Ch-Ua-Mobile"] = "?1" if is_mobile else "?0"
            h["Sec-Ch-Ua-Platform"] = platform
        if kind == "json":
            h["X-Requested-With"] = "XMLHttpRequest"
        return h

    @staticmethod
    def _looks_like_cf_challenge(text: str) -> bool:
        """Cloudflare interstitials sometimes return 200 OK with a challenge
        page. Heuristic: small body + telltale strings."""
        if not text:
            return False
        if len(text) > 50_000:
            return False
        markers = (
            "cf-browser-verification",
            "Just a moment",
            "Checking your browser",
            "challenge-platform",
            "cf-chl-bypass",
            "__cf_chl_",
        )
        return any(m in text for m in markers)

    def _sleep(self) -> None:
        c = self.cfg["crawler"]
        base = float(c.get("delay_seconds", 1.5))
        jitter = float(c.get("delay_jitter", 0.5))
        t = max(0.0, base + random.uniform(-jitter, jitter))
        # Sleep in small slices so we react to stop quickly.
        end = time.time() + t
        while time.time() < end:
            if self._stop.is_set():
                raise StopRequested()
            time.sleep(min(0.2, end - time.time()))

    def _request(self, url: str, *, binary: bool = False) -> requests.Response | None:
        c = self.cfg["crawler"]
        timeout = int(c.get("request_timeout", 25))
        max_retries = int(c.get("max_retries", 4))

        # Track 403s on this URL for adaptive backoff
        had_403 = False

        for attempt in range(1, max_retries + 1):
            if self._stop.is_set():
                raise StopRequested()
            while self._pause.is_set():
                if self._stop.is_set():
                    raise StopRequested()
                time.sleep(0.4)

            ua = self._ua()
            headers = self._browser_headers(ua=ua, kind="image" if binary else "document")
            # When fetching CDN images, set Referer so the request looks like
            # a real <img> load from the wiki page.
            if binary:
                headers["Referer"] = self.m.base_url + "/"
            # On retries after a 403, give Cloudflare a chance to cool off
            if had_403 and attempt > 1:
                cool = min(20.0, (2 ** attempt) + random.uniform(0.5, 2.0))
                self._log(f"[CF-COOLDOWN] {cool:.1f}s before retry of {url}")
                time.sleep(cool)
            try:
                r = self.session.get(
                    url, headers=headers, timeout=timeout, stream=binary
                )
                # 429 / 503 -> respect Retry-After
                if r.status_code in (429, 503):
                    wait = float(r.headers.get("Retry-After", 5)) + random.random()
                    self._log(
                        f"[BACKOFF] {r.status_code} on {url} - waiting {wait:.1f}s"
                    )
                    time.sleep(min(60.0, wait))
                    continue
                if 500 <= r.status_code < 600:
                    raise requests.HTTPError(f"{r.status_code} server error")
                if r.status_code == 404:
                    self._log(f"[404] {url}")
                    return None
                # 403: usually anti-bot. Retry once with a fresh UA + cooldown,
                # but no more than that (don't burn the whole retry budget).
                if r.status_code == 403:
                    had_403 = True
                    if attempt < 2:
                        self._log(f"[403-RETRY] {url} - rotating UA")
                        continue
                    self._log(f"[HTTP 403] {url}")
                    return None
                if r.status_code >= 400:
                    self._log(f"[HTTP {r.status_code}] {url}")
                    return None
                # Detect a Cloudflare interstitial returned with 200
                if not binary and self._looks_like_cf_challenge(r.text):
                    self._log(f"[CF-CHALLENGE] {url} (status 200 but JS challenge)")
                    # treat as 403-equivalent: cool off, retry once
                    had_403 = True
                    if attempt < 2:
                        continue
                    return None
                return r
            except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as e:
                wait = min(60.0, (2 ** attempt) + random.random())
                self._log(
                    f"[RETRY {attempt}/{max_retries}] {url} -> {e!s} (wait {wait:.1f}s)"
                )
                time.sleep(wait)
            except Exception as e:
                self._log(f"[ERROR] {url} -> {e!s}")
                return None
        self._log(f"[GIVEUP] {url}")
        return None

    # -- MediaWiki API fallback -------------------------------------------
    # Direct article URLs sometimes get 403'd (Cloudflare). The MediaWiki
    # API endpoint at /api.php is intended for programmatic access and is
    # consistently reachable on Fandom even when /wiki/<X> is gated.
    def _api_get(self, params: dict[str, Any], *, timeout: int | None = None) -> dict | None:
        """GET /api.php with the given query parameters; return parsed JSON
        or None on any failure."""
        c = self.cfg["crawler"]
        timeout = timeout or int(c.get("request_timeout", 25))
        url = self.m.base_url.rstrip("/") + "/api.php"
        full_params = {"format": "json", "formatversion": "1", **params}
        for attempt in range(1, 4):
            if self._stop.is_set():
                raise StopRequested()
            ua = self._ua()
            headers = self._browser_headers(ua=ua, kind="json")
            # A Referer the API will trust:
            headers["Referer"] = self.m.base_url + "/"
            try:
                r = self.session.get(url, headers=headers, params=full_params, timeout=timeout)
                if r.status_code == 200 and "json" in r.headers.get("Content-Type", ""):
                    return r.json()
                if r.status_code in (429, 503):
                    wait = float(r.headers.get("Retry-After", 4)) + random.random()
                    self._log(f"[API-BACKOFF] {r.status_code} - waiting {wait:.1f}s")
                    time.sleep(min(60.0, wait))
                    continue
                # 403 on /api.php is rare, but if it happens, brief cooldown + retry
                if r.status_code == 403 and attempt < 3:
                    self._log(f"[API-403] retry {attempt}/3")
                    time.sleep(2 ** attempt + random.random())
                    continue
                self._log(f"[API HTTP {r.status_code}] {full_params.get('action')}")
                return None
            except (requests.ConnectionError, requests.Timeout) as e:
                self._log(f"[API-RETRY] {e!s}")
                time.sleep(2 ** attempt + random.random())
            except Exception as e:
                self._log(f"[API-ERROR] {e!s}")
                return None
        return None

    def _seed_via_api(self, max_titles: int = 5000) -> int:
        """Seed the queue from action=query&list=allpages; paginates with
        apcontinue. Returns the number of URLs added."""
        added = 0
        apcontinue: str | None = None
        pages_seen = 0
        # Main namespace by default; could be made configurable
        namespaces = [0]
        for ns in namespaces:
            apcontinue = None
            while True:
                if self._stop.is_set():
                    raise StopRequested()
                if added >= max_titles:
                    break
                params = {
                    "action": "query",
                    "list": "allpages",
                    "aplimit": "500",
                    "apnamespace": str(ns),
                }
                if apcontinue:
                    params["apcontinue"] = apcontinue
                data = self._api_get(params)
                if not data:
                    break
                pages = data.get("query", {}).get("allpages", []) or []
                pages_seen += len(pages)
                for p in pages:
                    title = (p.get("title") or "").replace(" ", "_")
                    if not title:
                        continue
                    href = self.m.base_url + "/wiki/" + quote(title, safe="/_:%")
                    href, _ = urldefrag(href)
                    if href in self.m.seen or href in self.m.queue:
                        continue
                    if not is_followable(
                        href,
                        self.m.base_url,
                        follow_categories=self.cfg["crawler"].get("follow_categories", True),
                    ):
                        continue
                    self.m.queue.append(href)
                    added += 1
                    if added >= max_titles:
                        break
                cont = data.get("continue") or {}
                apcontinue = cont.get("apcontinue")
                if not apcontinue:
                    break
                # tiny pacing on the API too
                time.sleep(0.15)
        if added:
            self._log(f"[API-SEED+] {added} titles via api.php (saw {pages_seen})")
        return added

    def _fetch_page_via_api(self, title: str) -> tuple[str, str] | None:
        """Use action=parse to retrieve a page's rendered HTML. Returns
        (html_string, display_title) or None on failure."""
        data = self._api_get({
            "action": "parse",
            "page": title,
            "prop": "text|displaytitle|categories|sections",
            "redirects": "1",
            "disableeditsection": "1",
        })
        if not data:
            return None
        if "error" in data:
            err = data["error"].get("info") or data["error"].get("code") or "unknown"
            self._log(f"[API-PARSE-ERROR] {title}: {err}")
            return None
        parse = data.get("parse")
        if not parse:
            return None
        text_obj = parse.get("text") or {}
        # formatversion=1 -> {"*": "..."}; formatversion=2 -> string
        html = text_obj.get("*") if isinstance(text_obj, dict) else text_obj
        if not html:
            return None
        # displaytitle may include HTML; let BeautifulSoup unwrap it later
        display = parse.get("displaytitle") or parse.get("title") or title.replace("_", " ")
        return html, display

    # -- main loop ---------------------------------------------------------
    def run(self) -> None:
        try:
            self.m.status = "running"
            self._log(f"[INIT] Crawling {self.m.base_url}")

            # If queue is empty AND we haven't done anything yet, seed it.
            if not self.m.queue and not self.m.seen:
                self.m.queue.append(self.m.start_url)

            # Also try to discover a 'Special:AllPages' style index page once
            # at startup to maximise coverage. We do this only on first run.
            if not self.m.seen:
                self._seed_from_special_pages()

            save_manifest(self.m)

            max_pages = int(self.cfg["crawler"].get("max_pages", 0)) or 0

            while self.m.queue:
                if self._stop.is_set():
                    raise StopRequested()
                while self._pause.is_set():
                    if self._stop.is_set():
                        raise StopRequested()
                    time.sleep(0.4)

                url = self.m.queue.pop(0)
                # Strip fragments + normalise
                url, _ = urldefrag(url)
                if url in self.m.seen:
                    continue

                title = url_to_article_title(url, self.m.base_url)
                if title is None:
                    self.m.seen.append(url)
                    continue

                self._log(f"[FETCH] {title}")
                ok = False
                interrupted = False
                try:
                    ok = self._process_page(url, title)
                except StopRequested:
                    interrupted = True
                    raise
                except Exception as e:
                    self._log(f"[FAIL] {title}: {e!s}")
                    self.m.failed.append({"url": url, "error": str(e)})
                    self.m.stats["pages_failed"] = self.m.stats.get("pages_failed", 0) + 1
                finally:
                    if not interrupted:
                        self.m.seen.append(url)
                        if ok:
                            self.m.stats["pages_completed"] = (
                                self.m.stats.get("pages_completed", 0) + 1
                            )
                    else:
                        # Re-queue so we retry on resume; don't mark as seen
                        if url not in self.m.queue:
                            self.m.queue.insert(0, url)
                    save_manifest(self.m)

                if max_pages and self.m.stats.get("pages_completed", 0) >= max_pages:
                    self._log(f"[LIMIT] reached max_pages={max_pages}")
                    break

                self._sleep()

            self.m.status = "completed"
            self._log("[DONE] Crawl finished")
            save_manifest(self.m)
            # Build the static viewer index after completion
            try:
                build_viewer_index(self.m.project_slug)
                self._log("[INDEX] Static viewer index rebuilt")
            except Exception as e:
                self._log(f"[INDEX-WARN] {e!s}")
            save_manifest(self.m)

        except StopRequested:
            self.m.status = "paused"
            self._log("[STOP] Crawl stopped by user")
            save_manifest(self.m)
        except Exception as e:
            self.m.status = "error"
            self._log(f"[FATAL] {e!s}")
            save_manifest(self.m)
        finally:
            try:
                self.db.close()
            except Exception:
                pass
            with self.app_state.lock:
                self.app_state.active.pop(self.m.project_slug, None)

    # -- seeding ----------------------------------------------------------
    def _seed_from_special_pages(self) -> None:
        """Populate the queue beyond just the start URL. Strategy in order:

          1. MediaWiki API (action=query&list=allpages) - the most reliable
             route on Fandom even when /wiki/* is gated behind Cloudflare.
          2. Scrape Special:AllPages / PopularPages / Local_Sitemap as a
             fallback for non-MediaWiki wikis or unusual configurations.

        This is what fixes the 'only the home page got saved' failure mode."""
        # 1) Try the API first
        api_added = 0
        try:
            api_added = self._seed_via_api()
        except StopRequested:
            raise
        except Exception as e:
            self._log(f"[API-SEED-WARN] {e!s}")

        if api_added > 0:
            # Once the API works for seeding, mark the project as preferring
            # the API for page fetches too. This avoids hammering the gated
            # /wiki/* path for every article only to fall back each time.
            self._api_mode = True
            self.m.options["api_mode_locked"] = True
            return

        # 2) HTML fallback (legacy path)
        candidates = [
            self.m.base_url + "/wiki/Special:AllPages",
            self.m.base_url + "/wiki/Special:Allpages",
            self.m.base_url + "/wiki/Special:PopularPages",
            self.m.base_url + "/wiki/Local_Sitemap",
        ]
        for u in candidates:
            try:
                if self._stop.is_set():
                    return
                self._log(f"[SEED] {u}")
                r = self._request(u)
                if not r or "text/html" not in r.headers.get("Content-Type", ""):
                    continue
                soup = BeautifulSoup(r.text, "lxml")
                count = 0
                for a in soup.find_all("a", href=True):
                    href = urljoin(self.m.base_url, a["href"])
                    href, _ = urldefrag(href)
                    if not is_followable(
                        href,
                        self.m.base_url,
                        follow_categories=self.cfg["crawler"].get("follow_categories", True),
                    ):
                        continue
                    if href not in self.m.seen and href not in self.m.queue:
                        self.m.queue.append(href)
                        count += 1
                if count:
                    self._log(f"[SEED+] {count} links from {u.rsplit('/', 1)[-1]}")
            except StopRequested:
                raise
            except Exception as e:
                self._log(f"[SEED-WARN] {u}: {e!s}")

    # -- per page ---------------------------------------------------------
    def _process_page(self, url: str, title: str) -> bool:
        # Strategy:
        #   - In api_mode (set after seeding via API or after repeated direct
        #     403s), go straight to action=parse and skip the gated /wiki/* URL.
        #   - Otherwise try direct fetch first. If it returns None we look at
        #     the streak: a few 403s in a row and we lock into API mode for
        #     the rest of the crawl, immediately retrying *this* page via API.
        html_text: str | None = None
        display_title: str = title.replace("_", " ")

        if self._api_mode:
            api_result = self._fetch_page_via_api(title)
            if api_result is not None:
                html_text, display_title = api_result
                self._direct_403_streak = 0  # we're not even trying direct
            else:
                return False
        else:
            r = self._request(url)
            if r is None:
                # Direct fetch failed. If recent failures look like blocking
                # (we count any None as suspect since 403 just got logged),
                # try the API as a fallback for this page.
                self._direct_403_streak += 1
                api_result = self._fetch_page_via_api(title)
                if api_result is None:
                    if self._direct_403_streak >= self._direct_403_threshold and not self._api_mode:
                        # Even the API failed — give up on this page
                        return False
                    return False
                html_text, display_title = api_result
                self._log(f"[API-FALLBACK] {title} (direct fetch blocked)")
                # If we've seen enough direct failures in a row, switch to
                # API-mode for the rest of the run so we stop wasting requests.
                if self._direct_403_streak >= self._direct_403_threshold:
                    self._api_mode = True
                    self.m.options["api_mode_locked"] = True
                    self._log(
                        f"[API-MODE] Locked into API mode after "
                        f"{self._direct_403_streak} direct failures"
                    )
            else:
                if "text/html" not in r.headers.get("Content-Type", ""):
                    return False
                html_text = r.text
                self._direct_403_streak = 0  # success resets the streak

        soup = BeautifulSoup(html_text, "lxml")

        # Try to recover the human display title
        h1 = soup.select_one(
            "h1.page-header__title, h1#firstHeading, h1.mw-first-heading"
        )
        if h1:
            display_title = h1.get_text(" ", strip=True) or display_title
        else:
            # API path: displaytitle may itself be HTML; clean it
            display_title = BeautifulSoup(display_title, "lxml").get_text(
                " ", strip=True
            ) or title.replace("_", " ")

        # Extract main content with multiple fallbacks
        content = self._extract_main_content(soup)
        if content is None:
            self._log(f"[CONTENT-EMPTY] {title} (no main parser output)")
            return False

        # 1) discover links BEFORE we strip anchors of namespace/etc
        new_links = self._discover_links(soup, content)
        added = 0
        for href in new_links:
            href, _ = urldefrag(href)
            if href in self.m.seen or href in self.m.queue:
                continue
            if not is_followable(
                href,
                self.m.base_url,
                follow_categories=self.cfg["crawler"].get("follow_categories", True),
            ):
                continue
            self.m.queue.append(href)
            added += 1
        if added:
            self._log(f"[LINKS+] {added} new from {title}")

        # 2) clean junk
        self._strip_noise(content)

        # 3) collect & store images, rewrite src
        img_count = self._process_images(content)

        # 4) rewrite anchors to local files
        self._rewrite_links(content)

        # 5) build summary
        text = content.get_text(" ", strip=True)
        summary = re.sub(r"\s+", " ", text)[:280]
        word_count = len(text.split())

        # 6) save HTML
        page_html = render_page_html(
            display_title=display_title,
            article_title=title,
            content_html=str(content),
            base_url=self.m.base_url,
            wiki_title=self.m.wiki_title,
            project_slug=self.m.project_slug,
            cfg=self.app_state.cfg,
        )
        pdir = pages_dir(self.m.project_slug)
        pdir.mkdir(parents=True, exist_ok=True)
        out_path = pdir / page_filename(title)
        out_path.write_text(page_html, encoding="utf-8")

        # 7) DB record
        ns = title.split(":", 1)[0] if ":" in title else ""
        with self.lock:
            self.db.execute(
                """INSERT INTO pages
                       (article_title, file_name, display_title, namespace,
                        summary, word_count, image_count, fetched_at)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(article_title) DO UPDATE SET
                        file_name=excluded.file_name,
                        display_title=excluded.display_title,
                        namespace=excluded.namespace,
                        summary=excluded.summary,
                        word_count=excluded.word_count,
                        image_count=excluded.image_count,
                        fetched_at=excluded.fetched_at""",
                (
                    title,
                    page_filename(title),
                    display_title,
                    ns,
                    summary,
                    word_count,
                    img_count,
                    now_iso(),
                ),
            )
            self.db.commit()
        return True

    # -- content extraction ----------------------------------------------
    def _extract_main_content(self, soup: BeautifulSoup) -> Tag | None:
        candidates = [
            "div.mw-parser-output",
            "#mw-content-text .mw-parser-output",
            "#mw-content-text",
            "main#content",
            "main.page__main",
            "div.page-content",
            "#WikiaArticle",
            "article",
            "main",
        ]
        for sel in candidates:
            el = soup.select_one(sel)
            if el and el.get_text(strip=True):
                # Wrap in a fresh div so we own it.
                wrapper = soup.new_tag("div", **{"class": "ws-article"})
                for child in list(el.children):
                    wrapper.append(child.extract() if hasattr(child, "extract") else child)
                return wrapper
        return None

    def _strip_noise(self, content: Tag) -> None:
        # Remove every selector in NOISE_SELECTORS
        for sel in NOISE_SELECTORS:
            try:
                for el in content.select(sel):
                    el.decompose()
            except Exception:
                # Some pseudo-selectors may not parse; skip safely.
                continue
        # Remove edit-section links
        for el in content.select("a[href*='action=edit']"):
            el.decompose()
        # Remove fandom-only attributes that bloat html
        for el in content.find_all(True):
            for attr in list(el.attrs.keys()):
                if attr.startswith(("data-tracking", "data-source-pos", "data-uncrawlable")):
                    del el.attrs[attr]
        # Strip comments
        from bs4 import Comment

        for c in content.find_all(string=lambda t: isinstance(t, Comment)):
            c.extract()

        # Strip 3rd-party attribution blurbs (Wikipedia / Creative Commons /
        # "from external source" notes) that Fandom sometimes splices in.
        for tag_name in ("small", "aside", "blockquote", "div", "p", "section", "li"):
            for el in list(content.find_all(tag_name)):
                txt = el.get_text(" ", strip=True).lower()
                if not txt or len(txt) > 1200:
                    continue
                if any(m in txt for m in EXTERNAL_BLURB_MARKERS):
                    el.decompose()

        # Drop any anchor that points to a deny-listed external host. We do
        # this BEFORE _rewrite_links so the anchors are simply gone (text and
        # all) rather than collapsed to bare text -- the user explicitly
        # asked the archive to NOT carry 3rd-party content.
        for a in list(content.find_all("a", href=True)):
            href = (a.get("href") or "").strip().lower()
            try:
                host = urlparse(href).netloc.lower()
            except Exception:
                host = ""
            if not host:
                continue
            if any(h in host for h in EXTERNAL_DENY_HOSTS):
                # If the anchor wraps an image, keep the image (it's already
                # been domain-checked elsewhere) but unwrap the link.
                if a.find("img"):
                    a.unwrap()
                else:
                    a.decompose()

        # Drop entire sections whose heading is "References", "External links",
        # "See also" (frequently nothing but external URLs to Wikipedia and
        # other 3rd-party sites). We walk every heading and decompose the
        # following sibling block until we hit a heading of equal-or-lower
        # depth.
        DROP_HEADINGS = (
            "references", "external links", "see also", "further reading",
            "notes", "footnotes", "bibliography", "sources", "citations",
        )
        for h in list(content.find_all(["h2", "h3"])):
            heading = h.get_text(" ", strip=True).lower()
            heading = re.sub(r"\[.*?\]", "", heading).strip()
            if heading in DROP_HEADINGS:
                level = int(h.name[1])
                # Walk following siblings, decomposing them, until next heading
                # of equal or smaller depth.
                sib = h.find_next_sibling()
                h.decompose()
                while sib is not None:
                    nxt = sib.find_next_sibling()
                    if getattr(sib, "name", None) in ("h1", "h2", "h3"):
                        try:
                            sib_level = int(sib.name[1])
                        except (ValueError, TypeError):
                            sib_level = 99
                        if sib_level <= level:
                            break
                    try:
                        sib.decompose()
                    except Exception:
                        pass
                    sib = nxt

    def _discover_links(self, soup: BeautifulSoup, content: Tag) -> list[str]:
        out: list[str] = []
        # Look both in main content AND in side navigation / infoboxes / TOC
        regions = [content]
        for sel in [
            "aside.portable-infobox",
            "nav",
            ".toc",
            ".navbox",
            ".mw-pages",  # category listings
            "table",
        ]:
            regions.extend(soup.select(sel))

        seen_local: set[str] = set()
        for region in regions:
            for a in region.find_all("a", href=True):
                href = a["href"]
                if href.startswith("#") or href.startswith("javascript:"):
                    continue
                full = urljoin(self.m.base_url, href)
                if full in seen_local:
                    continue
                seen_local.add(full)
                out.append(full)
        return out

    def _process_images(self, content: Tag) -> int:
        # In Fandom, real img URLs live in `data-src` (lazy) more often than `src`.
        # NOTE: `data-image-key` is a *filename*, not a URL — never use it as src.
        count = 0
        for img in content.find_all("img"):
            real_src = (
                img.get("data-src")
                or img.get("data-orig")
                or img.get("src")
            )
            # If still nothing, try the highest-resolution candidate from srcset
            if not real_src:
                srcset = img.get("srcset") or img.get("data-srcset")
                if srcset:
                    # parse "url 1x, url 2x" / "url 320w, url 640w"
                    best = None
                    best_score = -1.0
                    for part in srcset.split(","):
                        part = part.strip()
                        if not part:
                            continue
                        bits = part.split()
                        u = bits[0]
                        score = 1.0
                        if len(bits) > 1:
                            tag = bits[1].strip()
                            try:
                                if tag.endswith("x"):
                                    score = float(tag[:-1])
                                elif tag.endswith("w"):
                                    score = float(tag[:-1]) / 100.0
                            except ValueError:
                                score = 1.0
                        if score > best_score:
                            best_score = score
                            best = u
                    if best:
                        real_src = best
            if not real_src:
                img.decompose()
                continue
            # Skip transparent gifs / sprite placeholders / non-http schemes
            if real_src.startswith(("data:", "javascript:", "blob:", "#")):
                img.decompose()
                continue
            full = urljoin(self.m.base_url, real_src)
            # Sanity check: must be http(s) and end in something image-shaped
            # (allow .png/.jpg/.jpeg/.gif/.webp/.svg, optionally with a query)
            if not full.lower().startswith(("http://", "https://")):
                img.decompose()
                continue
            # Skip 3rd-party / external images. Only fetch from the wiki's
            # own host (and standard Fandom CDN family). This prevents the
            # archive from caching content from unrelated domains.
            try:
                img_host = urlparse(full).netloc.lower()
                base_host = urlparse(self.m.base_url).netloc.lower()
            except Exception:
                img.decompose()
                continue
            allowed = (
                img_host == base_host
                or img_host.endswith(".fandom.com")
                or img_host.endswith(".wikia.com")
                or img_host.endswith(".wikia.nocookie.net")
                or img_host.endswith(".nocookie.net")
            )
            if not allowed:
                img.decompose()
                continue
            blob_id = self._download_image(full)
            if blob_id is None:
                img.decompose()
                continue
            # rewrite src to served BLOB endpoint
            img["src"] = f"/archive/{self.m.project_slug}/blob/{blob_id}"
            for k in (
                "data-src",
                "data-image-key",
                "data-image-name",
                "srcset",
                "data-srcset",
                "data-orig",
                "loading",
            ):
                if k in img.attrs:
                    del img.attrs[k]
            count += 1
            self.m.stats["images_completed"] = self.m.stats.get("images_completed", 0) + 1
        return count

    def _download_image(self, url: str) -> str | None:
        import hashlib

        # Fandom's CDN demands a complete URL: dropping ?cb=… or ?path-prefix=…
        # produces a 404 even though the path is correct. So we don't strip
        # those from the *fetched* URL.  But we DO want to deduplicate
        # references to the same image at different scales (the same picture
        # can appear via /scale-to-width-down/200/, /400/, etc.) so we hash
        # the canonical path alone.
        canon_path = re.sub(r"/scale-to-width(?:-down)?/\d+", "", url)
        # strip the query for the dedup hash only
        canon_path_no_q = canon_path.split("?", 1)[0]
        h = hashlib.sha1(canon_path_no_q.encode("utf-8")).hexdigest()

        # The URL we actually GET from the CDN: drop the scale-to-width path
        # segment (we want the original-size image), but keep the full query
        # string the wiki gave us (cb, path-prefix are required by the CDN).
        fetch_url = canon_path

        with self.lock:
            cur = self.db.execute("SELECT hash FROM images WHERE hash=?", (h,))
            if cur.fetchone():
                return h

        try:
            r = self._request(fetch_url, binary=True)
            if r is None:
                return None
            ct = (r.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
            max_b = int(self.cfg["crawler"].get("max_image_bytes", 8 * 1024 * 1024))
            buf = bytearray()
            for chunk in r.iter_content(chunk_size=32768):
                if not chunk:
                    continue
                buf += chunk
                if len(buf) > max_b:
                    self._log(f"[IMG-SKIP] {fetch_url} > {max_b} bytes")
                    return None
            data = bytes(buf)
            with self.lock:
                self.db.execute(
                    """INSERT OR REPLACE INTO images
                       (hash, original_url, content_type, bytes, size, created_at)
                       VALUES (?,?,?,?,?,?)""",
                    (h, canon_path_no_q, ct, data, len(data), now_iso()),
                )
                self.db.commit()
            self.m.stats["bytes_downloaded"] = (
                self.m.stats.get("bytes_downloaded", 0) + len(data)
            )
            return h
        except StopRequested:
            raise
        except Exception as e:
            self._log(f"[IMG-FAIL] {fetch_url}: {e!s}")
            return None

    def _rewrite_links(self, content: Tag) -> None:
        """Rewrite anchors. Internal wiki links -> local viewer. External
        anchors are flattened to plain text (the external address is dropped
        entirely so the archive cannot be used to fingerprint or reach 3rd
        parties)."""
        slug = self.m.project_slug
        for a in content.find_all("a", href=True):
            href = a["href"]
            if href.startswith("#"):
                # Same-page anchor: keep as-is (TOC etc.)
                continue
            full = urljoin(self.m.base_url, href)
            title = url_to_article_title(full, self.m.base_url)
            if title is not None:
                # Internal article link -> point to local viewer
                a["href"] = f"/archive/{slug}/page/{quote(safe_filename(title))}"
                a["data-internal"] = "1"
                # Drop attributes that would otherwise leak the source URL
                for k in ("title",):
                    if k in a.attrs and a.attrs[k].startswith(("http://", "https://")):
                        del a.attrs[k]
            else:
                # NOT an internal wiki link -> we never persist external
                # addresses. Replace the anchor with its visible text only.
                txt = a.get_text(" ", strip=True)
                if txt:
                    a.replace_with(NavigableString(txt))
                else:
                    a.decompose()

        # Also scrub any literal external URLs that survive in plain text.
        # We only rewrite obvious "http(s)://..." substrings, and only when
        # they don't match the wiki's own base domain.
        try:
            base_host = urlparse(self.m.base_url).netloc.lower()
        except Exception:
            base_host = ""
        url_re = re.compile(r"https?://[^\s<>\"'()]+", re.IGNORECASE)

        def _scrub(text: str) -> str:
            def _sub(m):
                u = m.group(0)
                try:
                    h = urlparse(u).netloc.lower()
                except Exception:
                    h = ""
                if base_host and h.endswith(base_host):
                    return u  # internal address, leave it
                return "[external]"
            return url_re.sub(_sub, text)

        for txt in list(content.find_all(string=True)):
            if isinstance(txt, NavigableString) and url_re.search(str(txt)):
                new = _scrub(str(txt))
                if new != str(txt):
                    txt.replace_with(NavigableString(new))


# ============================================================================
# PAGE TEMPLATING (the cleaned-page HTML wrapper)
# ============================================================================

PAGE_TEMPLATE = """\
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{display_title} \u2014 {wiki_title}</title>
  <link rel="stylesheet" href="/archive/{slug}/static/viewer.css">
</head>
<body class="ws-viewer">
<div class="ws-paper-noise" aria-hidden="true"></div>
<div class="ws-paper-holes" aria-hidden="true"></div>
<svg class="ws-organic" viewBox="0 0 1200 800" preserveAspectRatio="xMidYMid slice" aria-hidden="true">
  <defs>
    <radialGradient id="wsOrgA" cx="20%" cy="30%" r="60%">
      <stop offset="0%" stop-color="rgba(0,212,255,0.08)"/>
      <stop offset="100%" stop-color="rgba(0,0,0,0)"/>
    </radialGradient>
    <radialGradient id="wsOrgB" cx="80%" cy="80%" r="55%">
      <stop offset="0%" stop-color="rgba(255,140,40,0.06)"/>
      <stop offset="100%" stop-color="rgba(0,0,0,0)"/>
    </radialGradient>
    <pattern id="wsHex" x="0" y="0" width="60" height="69.3" patternUnits="userSpaceOnUse">
      <polygon points="30,2 58,18 58,52 30,68 2,52 2,18"
               fill="none" stroke="rgba(0,212,255,0.07)" stroke-width="0.6"/>
    </pattern>
  </defs>
  <rect width="1200" height="800" fill="url(#wsOrgA)"/>
  <rect width="1200" height="800" fill="url(#wsOrgB)"/>
  <rect width="1200" height="800" fill="url(#wsHex)" opacity="0.55"/>
</svg>
<svg class="ws-hud-scope" viewBox="0 0 120 120" aria-hidden="true">
  <g class="ws-hud-scope__outer">
    <circle cx="60" cy="60" r="55" fill="none" stroke="rgba(0,212,255,0.35)" stroke-width="0.8" stroke-dasharray="3 4"/>
  </g>
  <g class="ws-hud-scope__mid">
    <circle cx="60" cy="60" r="40" fill="none" stroke="rgba(255,140,40,0.5)" stroke-width="0.8" stroke-dasharray="10 4"/>
    <polygon points="60,16 66,26 54,26" fill="rgba(255,140,40,0.85)"/>
  </g>
  <g class="ws-hud-scope__inner">
    <circle cx="60" cy="60" r="24" fill="none" stroke="rgba(0,255,208,0.55)" stroke-width="0.8"/>
    <circle cx="60" cy="34" r="2.4" fill="rgba(0,255,208,0.85)"/>
  </g>
  <line x1="2" y1="60" x2="22" y2="60" stroke="rgba(0,212,255,0.55)" stroke-width="0.6"/>
  <line x1="98" y1="60" x2="118" y2="60" stroke="rgba(0,212,255,0.55)" stroke-width="0.6"/>
  <line x1="60" y1="2" x2="60" y2="22" stroke="rgba(0,212,255,0.55)" stroke-width="0.6"/>
  <line x1="60" y1="98" x2="60" y2="118" stroke="rgba(0,212,255,0.55)" stroke-width="0.6"/>
  <circle cx="60" cy="60" r="2" fill="rgba(0,255,208,0.9)"/>
</svg>
<div class="ws-frame">
  <header class="ws-frame__header">
    <div class="ws-brand">
      <span class="ws-brand__sigil">\u25C6</span>
      <span class="ws-brand__title">{header_title}</span>
      <span class="ws-brand__sub">{header_subtitle}</span>
    </div>
    <div class="ws-stamp">
      <span class="ws-stamp__row">PRODUCT CODE \u25B8 <b>{slug_upper}/01</b></span>
      <span class="ws-stamp__row">SECTION 9 \u00B7 OFFLINE INTEL DOSSIER</span>
    </div>
    <nav class="ws-frame__nav">
      <a href="/archive/{slug}/" data-tab="index">\u25B8 INDEX</a>
      <a href="/archive/{slug}/search" data-tab="search">\u25B8 SEARCH</a>
      <a href="/archive/{slug}/categories" data-tab="categories">\u25B8 CATEGORIES</a>
      <a href="/archive/{slug}/gallery" data-tab="gallery">\u25B8 GALLERY</a>
      <a href="/" data-tab="terminal">\u25B8 TERMINAL</a>
    </nav>
  </header>
  <div class="ws-frame__body">
    <aside class="ws-side" id="ws-side"></aside>
    <main class="ws-main">
      <h1 class="ws-page-title">{display_title}</h1>
      <div class="ws-article-source">
        DESIGNATION \u25B8 <span class="ws-article-source__id">{article_id}</span>
        <span class="ws-article-source__sep">//</span>
        ARCHIVE \u25B8 <span class="ws-article-source__id">{wiki_title}</span>
      </div>
      <article class="ws-content">
        {content}
      </article>
    </main>
  </div>
  <footer class="ws-frame__footer">{footer_text}</footer>
</div>
<script src="/archive/{slug}/static/viewer.js" defer></script>
</body>
</html>
"""


def render_page_html(
    *,
    display_title: str,
    article_title: str,
    content_html: str,
    base_url: str,
    wiki_title: str,
    project_slug: str,
    cfg: dict[str, Any],
) -> str:
    branding = cfg.get("branding", {})
    # `base_url` retained as a parameter so callers don't need updating; we
    # intentionally do not surface it in the rendered output anymore.
    _ = base_url
    return PAGE_TEMPLATE.format(
        display_title=html_escape(display_title),
        wiki_title=html_escape(wiki_title),
        slug=project_slug,
        slug_upper=html_escape(project_slug.upper()),
        article_id=html_escape(article_title.replace("_", " ")),
        header_title=html_escape(branding.get("header_title", "")),
        header_subtitle=html_escape(branding.get("header_subtitle", "")),
        footer_text=html_escape(branding.get("footer_text", "")),
        content=content_html,
    )


def html_escape(s: str) -> str:
    return (
        (s or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


# ============================================================================
# STATIC VIEWER INDEX (built after crawl, served live too)
# ============================================================================

def build_viewer_index(slug: str) -> None:
    """Generate /projects/<slug>/index.json containing the searchable list."""
    db = open_db(db_path(slug))
    rows = db.execute(
        "SELECT article_title, file_name, display_title, namespace, summary "
        "FROM pages ORDER BY display_title COLLATE NOCASE"
    ).fetchall()
    out = [
        {
            "title": r[0],
            "file": r[1],
            "display": r[2] or r[0].replace("_", " "),
            "ns": r[3] or "",
            "summary": r[4] or "",
        }
        for r in rows
    ]
    (project_dir(slug) / "index.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    db.close()


# ============================================================================
# APP STATE
# ============================================================================

class AppState:
    def __init__(self):
        self.cfg = load_config()
        self.lock = threading.RLock()
        self.active: dict[str, tuple[WikiCrawler, threading.Thread]] = {}

    def reload_config(self):
        with self.lock:
            self.cfg = load_config()

    def is_active(self, slug: str) -> bool:
        with self.lock:
            return slug in self.active

    def start(self, manifest: Manifest, options: dict[str, Any]) -> bool:
        with self.lock:
            if manifest.project_slug in self.active:
                return False
            # apply options into config copy
            cfg_copy = json.loads(json.dumps(self.cfg))
            cfg_copy["crawler"].update({
                k: v for k, v in options.items()
                if k in {"delay_seconds", "delay_jitter", "request_timeout",
                         "max_retries", "max_pages", "follow_categories",
                         "max_image_bytes"}
            })
            manifest.options = options
            crawler = WikiCrawler(manifest, cfg_copy, self)
            t = threading.Thread(target=crawler.run, name=f"crawl-{manifest.project_slug}",
                                 daemon=True)
            self.active[manifest.project_slug] = (crawler, t)
            t.start()
            return True

    def stop(self, slug: str) -> bool:
        with self.lock:
            entry = self.active.get(slug)
            if not entry:
                return False
            entry[0].stop()
        return True

    def pause(self, slug: str) -> bool:
        with self.lock:
            entry = self.active.get(slug)
            if not entry:
                return False
            entry[0].pause()
        return True


STATE = AppState()


# ============================================================================
# FLASK APP
# ============================================================================

# Templates / static files for the BACKEND UI live in ./templates
# but we serve them ourselves to keep everything in one process.

app = Flask(__name__, static_folder=None, template_folder=None)


# -- helpers ---------------------------------------------------------------
def json_error(msg: str, code: int = 400):
    return jsonify({"ok": False, "error": msg}), code


# -- backend UI assets -----------------------------------------------------
@app.route("/")
def root():
    return _serve_template("index.html")


@app.route("/static/<path:fname>")
def backend_static(fname):
    return send_from_directory(TEMPLATES_DIR / "static", fname)


def _serve_template(name: str):
    p = TEMPLATES_DIR / name
    if not p.exists():
        abort(404)
    return Response(p.read_text(encoding="utf-8"), mimetype="text/html")


# -- API: config -----------------------------------------------------------
@app.route("/api/config", methods=["GET"])
def api_config_get():
    return jsonify({"ok": True, "config": STATE.cfg})


@app.route("/api/config", methods=["POST"])
def api_config_set():
    data = request.get_json(force=True, silent=True) or {}
    cfg = STATE.cfg
    # only allow known top-level groups
    for group in ("branding", "crawler", "network"):
        if group in data and isinstance(data[group], dict):
            cfg[group].update(data[group])
    if "user_agents" in data and isinstance(data["user_agents"], list):
        cfg["user_agents"] = [str(x) for x in data["user_agents"] if str(x).strip()]
    save_config(cfg)
    STATE.reload_config()
    return jsonify({"ok": True, "config": STATE.cfg})


# -- API: projects ---------------------------------------------------------
@app.route("/api/projects", methods=["GET"])
def api_projects():
    return jsonify({"ok": True, "projects": list_projects(),
                    "active": list(STATE.active.keys())})


@app.route("/api/projects/<slug>", methods=["GET"])
def api_project(slug):
    m = load_manifest(slug)
    if m is None:
        return json_error("project not found", 404)
    return jsonify({"ok": True, "manifest": m.to_dict(),
                    "active": STATE.is_active(slug)})


@app.route("/api/projects/<slug>/log", methods=["GET"])
def api_project_log(slug):
    m = load_manifest(slug)
    if m is None:
        return json_error("project not found", 404)
    return jsonify({"ok": True, "log": m.log_lines[-300:],
                    "stats": m.stats, "status": m.status,
                    "queue_size": len(m.queue),
                    "seen_size": len(m.seen),
                    "failed_size": len(m.failed),
                    "active": STATE.is_active(slug)})


@app.route("/api/projects/<slug>/delete", methods=["POST"])
def api_project_delete(slug):
    if STATE.is_active(slug):
        return json_error("cannot delete an active project; stop it first", 400)
    pdir = project_dir(slug)
    if not pdir.exists():
        return json_error("project not found", 404)
    import shutil

    shutil.rmtree(pdir, ignore_errors=True)
    return jsonify({"ok": True})


@app.route("/api/start", methods=["POST"])
def api_start():
    data = request.get_json(force=True, silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return json_error("url required")

    try:
        slug, base_url = derive_project_slug(url)
    except ValueError as e:
        return json_error(str(e))

    custom_slug = (data.get("project_slug") or "").strip()
    if custom_slug:
        slug = slugify(custom_slug)

    options = data.get("options") or {}

    # Resume existing project if folder exists
    existing = load_manifest(slug)
    if existing is not None:
        # update options & re-enqueue if requested
        if data.get("reset_queue"):
            existing.queue = [existing.start_url]
            existing.seen = []
            existing.failed = []
            existing.stats = asdict(CrawlerStats())
        else:
            # Re-queue any URLs that previously failed so the retry budget
            # isn't lost across server restarts.
            for f in list(existing.failed or []):
                u = f.get("url") if isinstance(f, dict) else None
                if u and u not in existing.queue and u in existing.seen:
                    try:
                        existing.seen.remove(u)
                    except ValueError:
                        pass
                if u and u not in existing.queue:
                    existing.queue.append(u)
            existing.failed = []
        if not existing.queue:
            # Completed -> nothing left to do unless seed URL hasn't been seen
            # (which can happen if the user wiped pages on disk).
            if existing.start_url not in existing.seen:
                existing.queue = [existing.start_url]
        # Preserve manifest options when caller didn't supply any -- otherwise
        # a "RESUME" with an empty body would silently reset the dive params.
        merged_options = dict(existing.options or {})
        if options:
            merged_options.update(options)
        ok = STATE.start(existing, merged_options)
        if not ok:
            return json_error("project already running", 409)
        return jsonify({"ok": True, "slug": slug, "resumed": True})

    # New project
    wiki_title = data.get("wiki_title") or _probe_wiki_title(base_url) or slug.replace("_", " ").title()
    m = Manifest(
        project_slug=slug,
        wiki_title=wiki_title,
        base_url=base_url,
        start_url=url,
        queue=[url],
        seen=[],
        failed=[],
    )
    save_manifest(m)
    ok = STATE.start(m, options)
    if not ok:
        return json_error("failed to start crawler", 500)
    return jsonify({"ok": True, "slug": slug, "resumed": False})


@app.route("/api/projects/<slug>/stop", methods=["POST"])
def api_stop(slug):
    if STATE.stop(slug):
        return jsonify({"ok": True})
    return json_error("project not running", 404)


@app.route("/api/projects/<slug>/pause", methods=["POST"])
def api_pause(slug):
    if STATE.pause(slug):
        return jsonify({"ok": True})
    return json_error("project not running", 404)


@app.route("/api/projects/<slug>/resume", methods=["POST"])
def api_resume(slug):
    """Resume a crawl. Three cases:

    1. Crawler thread is alive (paused by user): just lift the pause flag.
    2. Crawler thread is gone but queue has work: spawn a new thread, keep
       all manifest state (seen, options, stats) intact.
    3. Crawler completed and queue is empty: re-queue any failed URLs so the
       retry budget survives a server restart, then spawn a new thread. If
       there is nothing to do, return success without spinning up a thread
       so the UI doesn't show a spurious 'completed -> running -> completed'
       flash.
    """
    m = load_manifest(slug)
    if m is None:
        return json_error("project not found", 404)
    if STATE.is_active(slug):
        with STATE.lock:
            STATE.active[slug][0].resume()
        # Make sure the manifest reflects the lifted pause too.
        if m.status == "paused":
            m.status = "running"
            save_manifest(m)
        return jsonify({"ok": True, "resumed": True})

    # Re-queue failed URLs (let the user retry without losing the retry
    # budget). Drop them from `seen` first so they aren't skipped again.
    requeued = 0
    for f in list(m.failed or []):
        u = f.get("url") if isinstance(f, dict) else None
        if not u:
            continue
        try:
            m.seen.remove(u)
        except ValueError:
            pass
        if u not in m.queue:
            m.queue.append(u)
            requeued += 1
    m.failed = []

    if not m.queue:
        # Already complete and nothing failed -- don't spin up a no-op thread
        m.status = "completed"
        save_manifest(m)
        return jsonify({"ok": True, "resumed": False, "note": "already complete"})

    save_manifest(m)
    ok = STATE.start(m, m.options or {})
    if not ok:
        return json_error("could not resume", 500)
    return jsonify({"ok": True, "resumed": True, "requeued": requeued})


@app.route("/api/projects/<slug>/recrawl", methods=["POST"])
def api_recrawl(slug):
    """Wipe seen/failed/stats but keep saved pages -- useful for picking up
    new content on a wiki you've already mirrored. Always re-seeds via the
    MediaWiki API path the next run starts."""
    m = load_manifest(slug)
    if m is None:
        return json_error("project not found", 404)
    if STATE.is_active(slug):
        return json_error("stop the crawler before recrawling", 409)
    m.queue = [m.start_url]
    m.seen = []
    m.failed = []
    m.stats = asdict(CrawlerStats())
    m.status = "pending"
    save_manifest(m)
    ok = STATE.start(m, m.options or {})
    if not ok:
        return json_error("could not start recrawl", 500)
    return jsonify({"ok": True})


# -- archive viewer --------------------------------------------------------
@app.route("/archive/<slug>/")
@app.route("/archive/<slug>/index")
def archive_index(slug):
    return _render_archive_index(slug)


@app.route("/archive/<slug>/page/<path:fname>")
def archive_page(slug, fname):
    pdir = pages_dir(slug)
    if not pdir.exists():
        abort(404)
    if not fname.endswith(".html"):
        fname = fname + ".html"
    full = pdir / fname
    if not full.exists():
        # try forgiving lookup by slug
        m = load_manifest(slug)
        if m:
            db = open_db(db_path(slug))
            row = db.execute(
                "SELECT file_name FROM pages WHERE article_title=? OR display_title=?",
                (fname.replace(".html", ""), fname.replace(".html", "").replace("_", " ")),
            ).fetchone()
            db.close()
            if row:
                full = pdir / row[0]
        if not full.exists():
            abort(404)
    return Response(full.read_text(encoding="utf-8"), mimetype="text/html")


@app.route("/archive/<slug>/blob/<imghash>")
def archive_blob(slug, imghash):
    p = db_path(slug)
    if not p.exists():
        abort(404)
    db = open_db(p)
    row = db.execute(
        "SELECT content_type, bytes FROM images WHERE hash=?", (imghash,)
    ).fetchone()
    db.close()
    if not row:
        abort(404)
    ct, data = row
    return Response(
        data,
        mimetype=ct or "application/octet-stream",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@app.route("/archive/<slug>/static/<fname>")
def archive_static(slug, fname):
    return send_from_directory(TEMPLATES_DIR / "viewer", fname)


@app.route("/archive/<slug>/search")
def archive_search(slug):
    return _render_archive_search(slug)


@app.route("/archive/<slug>/categories")
def archive_categories(slug):
    return _render_archive_categories(slug)


@app.route("/archive/<slug>/gallery")
def archive_gallery(slug):
    return _render_archive_gallery(slug)


@app.route("/archive/<slug>/api/gallery")
def archive_api_gallery(slug):
    """Return JSON list of all images currently saved in this archive's
    SQLite store. Each entry includes the hash (used as the blob URL),
    the byte-size, and the content-type."""
    p = db_path(slug)
    if not p.exists():
        return jsonify([])
    db = open_db(p)
    rows = db.execute(
        "SELECT hash, content_type, size, created_at "
        "FROM images ORDER BY created_at DESC"
    ).fetchall()
    db.close()
    return jsonify([
        {
            "hash": r[0],
            "ct": r[1] or "image/*",
            "size": int(r[2] or 0),
            "ts": r[3] or "",
        }
        for r in rows
    ])


@app.route("/archive/<slug>/api/index")
def archive_api_index(slug):
    p = project_dir(slug) / "index.json"
    if not p.exists():
        try:
            build_viewer_index(slug)
        except Exception:
            return jsonify([])
    if not p.exists():
        return jsonify([])
    return Response(p.read_text(encoding="utf-8"), mimetype="application/json")


# -- archive renderers (frame around stored page) --------------------------
def _archive_frame(slug: str, body: str, page_title: str = "Archive") -> str:
    cfg = STATE.cfg
    branding = cfg["branding"]
    m = load_manifest(slug)
    return PAGE_TEMPLATE.format(
        display_title=html_escape(page_title),
        wiki_title=html_escape(m.wiki_title if m else slug),
        slug=slug,
        slug_upper=html_escape(slug.upper()),
        article_id=html_escape(page_title),
        header_title=html_escape(branding["header_title"]),
        header_subtitle=html_escape(branding["header_subtitle"]),
        footer_text=html_escape(branding["footer_text"]),
        content=body,
    )


def _render_archive_index(slug: str) -> Response:
    m = load_manifest(slug)
    if m is None:
        abort(404)
    body = """
    <p class="ws-lead">SELECT A NODE TO INTERFACE.</p>
    <input id="ws-search-box" type="search" placeholder="// FILTER NODES" autocomplete="off">
    <ul id="ws-index-list" class="ws-index-list"></ul>
    <script>
      (async () => {
        const slug = %r;
        const r = await fetch('/archive/' + slug + '/api/index');
        const items = await r.json();
        const list = document.getElementById('ws-index-list');
        const search = document.getElementById('ws-search-box');
        function render(filter) {
          const f = (filter||'').toLowerCase();
          list.innerHTML = '';
          let n = 0;
          for (const it of items) {
            if (f && !it.display.toLowerCase().includes(f) && !it.title.toLowerCase().includes(f)) continue;
            const li = document.createElement('li');
            const a = document.createElement('a');
            a.href = '/archive/' + slug + '/page/' + encodeURIComponent(it.file);
            a.textContent = it.display;
            li.appendChild(a);
            if (it.ns) {
              const tag = document.createElement('span');
              tag.className = 'ws-tag';
              tag.textContent = it.ns;
              li.appendChild(tag);
            }
            list.appendChild(li);
            n++;
            if (n > 1500) break;
          }
        }
        render('');
        search.addEventListener('input', e => render(e.target.value));
      })();
    </script>
    """ % (slug,)
    return Response(_archive_frame(slug, body, "Index"), mimetype="text/html")


def _render_archive_search(slug: str) -> Response:
    body = """
    <h2>FULL TEXT SEARCH</h2>
    <input id="ws-search-box" type="search" placeholder="// QUERY" autocomplete="off" autofocus>
    <div id="ws-search-results"></div>
    <script>
      (async () => {
        const slug = %r;
        const r = await fetch('/archive/' + slug + '/api/index');
        const items = await r.json();
        const out = document.getElementById('ws-search-results');
        const inp = document.getElementById('ws-search-box');
        function render(q) {
          q = (q||'').toLowerCase().trim();
          out.innerHTML = '';
          if (!q) return;
          let hits = 0;
          for (const it of items) {
            const hay = (it.display + ' ' + it.title + ' ' + (it.summary||'')).toLowerCase();
            if (hay.includes(q)) {
              const div = document.createElement('div');
              div.className = 'ws-hit';
              const a = document.createElement('a');
              a.href = '/archive/' + slug + '/page/' + encodeURIComponent(it.file);
              a.textContent = it.display;
              div.appendChild(a);
              if (it.summary) {
                const p = document.createElement('p');
                p.textContent = it.summary;
                div.appendChild(p);
              }
              out.appendChild(div);
              hits++;
              if (hits > 200) break;
            }
          }
          if (!hits) out.innerHTML = '<p class="ws-empty">// NO MATCHES //</p>';
        }
        inp.addEventListener('input', e => render(e.target.value));
      })();
    </script>
    """ % (slug,)
    return Response(_archive_frame(slug, body, "Search"), mimetype="text/html")


def _render_archive_gallery(slug: str) -> Response:
    body = """
    <h2 class="ws-gallery__title">VISUAL DOSSIER</h2>
    <p class="ws-lead">// ALL ARCHIVED OPTICAL DATA // CACHED LOCAL BLOB STORE //</p>
    <div class="ws-gallery__bar">
      <input id="ws-gallery-filter" type="search" placeholder="// filter by hash / mime / size" autocomplete="off">
      <span class="ws-gallery__count" id="ws-gallery-count">--</span>
    </div>
    <div id="ws-gallery-grid" class="ws-gallery"></div>
    <div id="ws-gallery-lightbox" class="ws-lightbox" hidden>
      <button class="ws-lightbox__close" id="ws-lightbox-close" aria-label="close">[ X ]</button>
      <figure>
        <img id="ws-lightbox-img" alt="">
        <figcaption id="ws-lightbox-cap"></figcaption>
      </figure>
    </div>
    <script>
      (async () => {
        const slug = %r;
        const r = await fetch('/archive/' + slug + '/api/gallery');
        const items = await r.json();
        const grid = document.getElementById('ws-gallery-grid');
        const filter = document.getElementById('ws-gallery-filter');
        const counter = document.getElementById('ws-gallery-count');
        const lb = document.getElementById('ws-gallery-lightbox');
        const lbImg = document.getElementById('ws-lightbox-img');
        const lbCap = document.getElementById('ws-lightbox-cap');
        const lbClose = document.getElementById('ws-lightbox-close');
        function fmt(b) {
          if (b < 1024) return b + ' B';
          if (b < 1024*1024) return (b/1024).toFixed(1) + ' KB';
          return (b/1024/1024).toFixed(2) + ' MB';
        }
        function render(q) {
          q = (q||'').toLowerCase().trim();
          grid.innerHTML = '';
          let n = 0;
          for (const it of items) {
            const hay = (it.hash + ' ' + it.ct + ' ' + fmt(it.size)).toLowerCase();
            if (q && hay.indexOf(q) === -1) continue;
            const fig = document.createElement('figure');
            fig.className = 'ws-gallery__cell';
            fig.tabIndex = 0;
            // stagger fade-in (capped so huge archives don't take ages)
            fig.style.setProperty('--d', String(Math.min(n, 80)));
            const img = document.createElement('img');
            img.loading = 'lazy';
            img.src = '/archive/' + slug + '/blob/' + it.hash;
            img.alt = it.hash;
            img.addEventListener('error', () => {
              fig.classList.add('is-bad');
              img.alt = '[unavailable]';
            });
            const cap = document.createElement('figcaption');
            cap.innerHTML = '<span class="hash">' + it.hash.slice(0,10) + '</span>'
                          + '<span class="mime">' + it.ct + '</span>'
                          + '<span class="size">' + fmt(it.size) + '</span>';
            fig.appendChild(img);
            fig.appendChild(cap);
            const open = () => {
              lbImg.src = img.src;
              lbCap.textContent = it.hash + ' · ' + it.ct + ' · ' + fmt(it.size);
              lb.hidden = false;
            };
            fig.addEventListener('click', open);
            fig.addEventListener('keydown', (ev) => {
              if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); open(); }
            });
            grid.appendChild(fig);
            n++;
          }
          counter.textContent = String(n).padStart(4,'0') + '/' + String(items.length).padStart(4,'0');
          if (!n) grid.innerHTML = '<p class="ws-empty">// NO OPTICAL DATA //</p>';
        }
        function close() { lb.hidden = true; lbImg.src = ''; }
        lbClose.addEventListener('click', close);
        lb.addEventListener('click', e => { if (e.target === lb) close(); });
        document.addEventListener('keydown', e => { if (e.key === 'Escape') close(); });
        filter.addEventListener('input', e => render(e.target.value));
        render('');
      })();
    </script>
    """ % (slug,)
    return Response(_archive_frame(slug, body, "Gallery"), mimetype="text/html")


def _render_archive_categories(slug: str) -> Response:
    body = """
    <h2>NAMESPACES</h2>
    <div id="ws-cat-cols"></div>
    <script>
      (async () => {
        const slug = %r;
        const r = await fetch('/archive/' + slug + '/api/index');
        const items = await r.json();
        const buckets = {};
        for (const it of items) {
          const k = it.ns || 'Article';
          (buckets[k] = buckets[k] || []).push(it);
        }
        const root = document.getElementById('ws-cat-cols');
        for (const k of Object.keys(buckets).sort()) {
          const col = document.createElement('section');
          col.className = 'ws-cat';
          const h = document.createElement('h3');
          h.textContent = k + '  [' + buckets[k].length + ']';
          col.appendChild(h);
          const ul = document.createElement('ul');
          for (const it of buckets[k]) {
            const li = document.createElement('li');
            const a = document.createElement('a');
            a.href = '/archive/' + slug + '/page/' + encodeURIComponent(it.file);
            a.textContent = it.display;
            li.appendChild(a);
            ul.appendChild(li);
          }
          col.appendChild(ul);
          root.appendChild(col);
        }
      })();
    </script>
    """ % (slug,)
    return Response(_archive_frame(slug, body, "Categories"), mimetype="text/html")


# ============================================================================
# Misc helpers
# ============================================================================

def _probe_wiki_title(base_url: str) -> str | None:
    try:
        r = requests.get(
            base_url + "/wiki/Special:Version",
            timeout=10,
            headers={"User-Agent": DEFAULT_CONFIG["user_agents"][0]},
        )
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "lxml")
            t = soup.find("title")
            if t:
                txt = t.get_text(" ", strip=True)
                # "Special:Version - X Wiki | Fandom"
                m = re.search(r"-\s*([^|]+)\|", txt)
                if m:
                    return m.group(1).strip()
        # Fall back to fetching the home page
        r = requests.get(base_url, timeout=10,
                         headers={"User-Agent": DEFAULT_CONFIG["user_agents"][0]})
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "lxml")
            t = soup.find("title")
            if t:
                txt = t.get_text(" ", strip=True)
                m = re.match(r"^([^|]+)\|", txt)
                if m:
                    return m.group(1).strip()
    except Exception:
        pass
    return None


def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


# ============================================================================
# ENTRY POINT
# ============================================================================

def ensure_templates():
    """Verify the front-end assets exist next to the script."""
    required = [
        TEMPLATES_DIR / "index.html",
        TEMPLATES_DIR / "static" / "style.css",
        TEMPLATES_DIR / "static" / "app.js",
        TEMPLATES_DIR / "viewer" / "viewer.css",
        TEMPLATES_DIR / "viewer" / "viewer.js",
    ]
    missing = [p for p in required if not p.exists()]
    if missing:
        log.error("Missing template files: %s",
                  [str(p.relative_to(ROOT_DIR)) for p in missing])
        sys.stderr.write(
            "\n[WikiSaver] Required template files are missing:\n  - "
            + "\n  - ".join(str(p.relative_to(ROOT_DIR)) for p in missing)
            + "\n\nRe-extract the WikiSaver project to restore them.\n\n"
        )
        sys.exit(1)


def main():
    log.info("WikiSaver starting up")
    ensure_templates()

    cfg = STATE.cfg
    port = int(cfg["network"].get("port", 8765))
    expose = bool(cfg["network"].get("expose_to_lan", False))
    host = "0.0.0.0" if expose else cfg["network"].get("host", "127.0.0.1")
    open_browser = bool(cfg["network"].get("open_browser", True))

    local_url = f"http://127.0.0.1:{port}/"
    lan_url = f"http://{get_lan_ip()}:{port}/" if expose else None

    print("=" * 64)
    print(" WikiSaver \u2014 Section 9 Archive Terminal")
    print("=" * 64)
    print(f" Local URL : {local_url}")
    if lan_url:
        print(f" LAN URL   : {lan_url}  (expose_to_lan = true)")
    print(f" Projects  : {PROJECTS_DIR}")
    print(f" Config    : {CONFIG_PATH}")
    print(f" Log       : {LOG_PATH}")
    print(f" Brotli    : {'enabled' if _HAS_BROTLI else 'off (pip install brotli for smaller fetches)'}")
    print("=" * 64)

    if open_browser:
        threading.Timer(0.7, lambda: webbrowser.open(local_url)).start()

    try:
        app.run(host=host, port=port, debug=False, use_reloader=False, threaded=True)
    except KeyboardInterrupt:
        print("\nShutting down.")


if __name__ == "__main__":
    main()
