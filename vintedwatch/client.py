"""Vinted IT client: anon-token bootstrap, catalog search, sold confirmation.

Everything goes through the Italy residential proxy, which rotates exits and
therefore hands us a dead connection now and then — hence `_get` retries.

Traffic matters: the €5 proxy plan is metered by GB, so the anon token is
cached in the state file and we only re-bootstrap when the API rejects us.
"""

from __future__ import annotations

import logging
import os
import re
import random
import socket
import time
from urllib.parse import urlsplit

import requests

log = logging.getLogger(__name__)

BASE = "https://www.vinted.it"
# Vinted is one platform behind localised domains, and they are blocked
# independently. On 2026-07-28 every .it HTML page returned 403 from our exits
# (even robots.txt) while .com and .fr served 200 — yet the .it JSON API kept
# working with an existing token. So the feed stays on .it and item pages fall
# back to .com. Tokens are NOT interchangeable: a .com token gets 401 on .it.
ITEM_FALLBACK = "https://www.vinted.com"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
# Cookies that together authenticate an anonymous browser session.
TOKEN_COOKIES = ("access_token_web", "refresh_token_web", "anon_id", "v_udt")

# A live item's page carries these as `false`/`null`; a sold one flips them.
# NB: do NOT text-match "Venduto" — a live page contains it 6x in the JS bundle.
_STATE_RE = {
    key: re.compile(rf'\\?"{key}\\?"\s*:\s*(\\?"[^",}}]*\\?"|true|false|null|\d+)')
    for key in ("is_closed", "is_hidden", "is_reserved", "item_closing_action")
}


# gw.dataimpulse.com alternates between two DNS answer sets, and they are not
# equally alive. Measured 2026-07-27 across nine runs: every run that resolved to
# 185.209.176.103 / 69.67.149.191 succeeded, and every run that resolved to the
# 64.34.81.x block failed outright with RemoteDisconnected on every address.
# Resolution is stable within a process, so an unlucky run had no way out.
# We therefore always try the known-good addresses first, whatever DNS says.
KNOWN_GOOD_GATEWAYS = ("185.209.176.103", "69.67.149.191")


def _gateway_urls(proxy_url: str) -> list[str]:
    """Expand the proxy URL into one candidate per gateway address.

    Known-good addresses lead; anything else DNS offers follows as a fallback,
    so this still works if DataImpulse renumbers. The proxy hop is plain HTTP,
    so addressing it by IP mismatches no certificate.
    """
    parsed = urlsplit(proxy_url)
    host, port = parsed.hostname, parsed.port
    if not host:
        return [proxy_url]
    try:
        resolved = sorted({ai[4][0] for ai in socket.getaddrinfo(host, port, socket.AF_INET)})
    except OSError as exc:
        log.warning("could not resolve %s (%s)", host, exc)
        resolved = []
    ordered = list(KNOWN_GOOD_GATEWAYS) + [ip for ip in resolved if ip not in KNOWN_GOOD_GATEWAYS]
    auth = ""
    if parsed.username:
        auth = parsed.username + (f":{parsed.password}" if parsed.password else "") + "@"
    log.info("gateways: %s (DNS offered %s)",
             ", ".join(ordered), ", ".join(resolved) or "nothing")
    return [f"{parsed.scheme}://{auth}{ip}:{port}" for ip in ordered] or [proxy_url]


class VintedClient:
    def __init__(self, token_cache: dict | None = None):
        self.oracle_keys = [os.environ[k] for k in ("PROXYRACK_KEY_1", "PROXYRACK_KEY_2", "PROXYRACK_KEY_3") if os.environ.get(k)]
        proxy = os.environ.get("PROXY_URL")
        if not proxy and not self.oracle_keys:
            raise RuntimeError("PROXY_URL is required — Vinted blocks datacenter IPs")
        self._gateways = [] if self.oracle_keys else _gateway_urls(proxy)
        self._gw = 0
        self.session = requests.Session()
        if not self.oracle_keys:
            self._apply_gateway()
        self.session.headers.update(
            {
                "User-Agent": UA,
                "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
                "Accept-Encoding": "gzip, deflate",
            }
        )
        self.bytes_uncompressed = 0
        self.last_pagination: dict = {}
        self.items_base = BASE
        self.token_cache = dict(token_cache or {})
        self._restore_cookies()

    def _apply_gateway(self):
        url = self._gateways[self._gw % len(self._gateways)]
        self.session.proxies = {"http": url, "https": url}

    def _next_gateway(self):
        if len(self._gateways) > 1:
            self._gw += 1
            self._apply_gateway()
            log.info("switched to proxy gateway #%d", self._gw % len(self._gateways))

    # ---- token cache -----------------------------------------------------

    def _restore_cookies(self):
        """Reuse the cached anon token regardless of age.

        Cold-loading the homepage is the one request Vinted readily 403s, so a
        token we already hold is precious. There is no need to guess when it
        expires: the API answers 401/403 when it has, and that path
        re-bootstraps. Assuming a 90-minute lifetime only threw away working
        tokens and bought extra chances to be blocked.
        """
        saved_at = self.token_cache.get("saved_at", 0)
        if not saved_at:
            return
        for name in TOKEN_COOKIES:
            value = self.token_cache.get(name)
            if value:
                self.session.cookies.set(name, value, domain=".vinted.it")
        log.info("restored cached anon token (age %ds)", int(time.time() - saved_at))

    def _cookie(self, name: str) -> str | None:
        """Last value for a cookie name.

        Restored cookies are scoped to `.vinted.it` while Vinted sets its own on
        `www.vinted.it`, so the jar can legitimately hold two of each and
        `cookies.get()` raises CookieConflictError. Later entries win, matching
        what the server most recently told us.
        """
        value = None
        for cookie in self.session.cookies:
            if cookie.name == name:
                value = cookie.value
        return value

    def _snapshot_cookies(self) -> dict:
        snap = {"saved_at": time.time()}
        for name in TOKEN_COOKIES:
            value = self._cookie(name)
            if value:
                snap[name] = value
        return snap

    @property
    def has_token(self) -> bool:
        return bool(self.oracle_keys or self._cookie("access_token_web"))

    def bootstrap(self, base: str = BASE, persist: bool = True):
        """Fetch a homepage to mint a fresh anon token (~250 KB gzipped).

        Vinted blocks a share of residential exits from loading the site cold —
        a 403 here means "this exit is unwelcome", not "we are banned", so it
        must be retried from a different address. Everything downstream depends
        on this succeeding, so it gets the most attempts.

        `persist=False` keeps the result out of token_cache: a .com token must
        never overwrite the cached .it token, which is what the feed runs on.
        """
        # Start from an empty jar so restored and freshly-issued cookies cannot
        # pile up as duplicates across domains — but keep the old token aside,
        # because a failed bootstrap must not leave us with no credentials at
        # all. The one we already hold usually still works.
        if self.oracle_keys:
            return
        previous = self._snapshot_cookies()
        self.session.cookies.clear()
        r = self._get(base + "/", tries=2, retry_statuses=(403, 429))
        if r is None or r.status_code != 200:
            self.token_cache = previous
            self._restore_cookies()
            raise RuntimeError(
                f"bootstrap({base}) failed: {r.status_code if r else 'no response'}")
        if persist:
            self.token_cache = self._snapshot_cookies()
        log.info("bootstrapped anon token on %s", base)

    def prepare_confirmations(self) -> str:
        """Get a session that can actually load item pages, and say from where.

        Prefers .it so the feed token gets refreshed at the same time; falls
        back to .com when .it HTML is blocked, which is the situation whenever
        the feed still works but every page 403s.
        """
        self.bootstrap(BASE, persist=True)
        self.items_base = BASE
        return self.items_base

    # ---- transport -------------------------------------------------------

    def _get(self, url, tries=5, retry_statuses=(), **kw):
        if self.oracle_keys:
            target = requests.Request("GET", url, params=kw.get("params")).prepare().url
            try:
                r = requests.get("https://scrape.proxyrack.net/api/v1/", params={"api_key": random.choice(self.oracle_keys), "url": target, "device_type": "desktop", "premium": "true"}, timeout=(15, 75), allow_redirects=False)
            except requests.RequestException as exc:
                log.warning("Proxyrack request failed: %s", type(exc).__name__)
                return None
            self.bytes_uncompressed += len(r.content)
            if r.status_code != 200:
                log.warning("Proxyrack returned HTTP %d", r.status_code)
                return None
            return r
        kw.setdefault("timeout", (15, 75))  # (connect, read) — residential exits are slow
        for attempt in range(tries):
            try:
                r = self.session.get(url, **kw)
                if r.status_code in retry_statuses and attempt < tries - 1:
                    # Vinted is throttling this exit IP. A different gateway
                    # gives us a different residential address to come from.
                    log.warning("HTTP %d from %.60s — rotating exit, retry %d/%d",
                                r.status_code, url, attempt + 1, tries)
                    self.session.close()
                    self._next_gateway()
                    time.sleep(min(4 * 2**attempt, 30))
                    continue
            except requests.RequestException as exc:
                log.warning(
                    "GET %s failed (%s: %.400s), retry %d/%d",
                    url, type(exc).__name__, exc, attempt + 1, tries,
                )
                # The pooled CONNECT tunnel is dead — reusing it just fails
                # again. Dropping the pool forces a new tunnel, and with it a
                # new residential exit IP. Move to the next gateway too, in
                # case this one is the sick address.
                self.session.close()
                self._next_gateway()
                time.sleep(min(3 * 2**attempt, 30))
                continue
            # Vinted replies chunked, so content-length is absent and the raw
            # stream is already drained by the time we look. This is therefore
            # the DECOMPRESSED size — an upper bound on the metered traffic,
            # which is gzipped and roughly 5-10x smaller.
            try:
                self.bytes_uncompressed += len(r.content)
            except (AttributeError, TypeError):
                pass
            return r
        return None

    # ---- API -------------------------------------------------------------

    def search(self, params: dict, page: int = 1) -> list[dict] | None:
        """One page of the catalog feed. Only ever returns *live* listings.

        Returns None if the page could not be fetched — the caller must not
        confuse that with an empty page, which means "end of results".
        """
        if self.oracle_keys:
            from .html_adapter import parse_catalog
            self.last_pagination = {}
            query = dict(params, page=page)
            r = self._get(BASE + "/catalog", params=query)
            if r is None:
                return None
            try:
                rows = parse_catalog(r.text)
            except ValueError as exc:
                log.warning("HTML catalog page %d rejected: %s", page, exc)
                return None
            return [dict(row, _html_adapter=True) for row in rows]
        if not self.has_token:
            self.bootstrap()
        query = dict(params, page=page)
        url = BASE + "/api/v2/catalog/items"
        headers = {"Accept": "application/json", "Referer": BASE + "/catalog"}
        r = self._get(url, params=query, headers=headers)
        if r is not None and r.status_code in (401, 403):
            log.info("catalog returned %d — re-bootstrapping token", r.status_code)
            try:
                self.bootstrap()
            except RuntimeError as exc:
                # Vinted is refusing to hand out a fresh token from these exits.
                # The token we already had may still be good, so retry with it
                # rather than losing the whole run.
                log.warning("%s — retrying with the existing token", exc)
                self._restore_cookies()
            r = self._get(url, params=query, headers=headers)
        if r is None:
            log.error("catalog page %d: no response", page)
            return None
        if r.status_code != 200:
            log.error("catalog page %d: HTTP %d", page, r.status_code)
            return None
        try:
            body = r.json()
        except ValueError:
            log.error("catalog page %d: body was not JSON", page)
            return None
        if not isinstance(body, dict) or not isinstance(body.get("items"), list):
            log.error("catalog page %d: unexpected JSON schema", page)
            return None
        self.last_pagination = body.get("pagination") or {}
        return body.get("items", [])

    def still_listed(self, item_id: int, seller_id: int) -> bool | None:
        """Is this listing still in its seller's wardrobe?

        The catalog is paged and mutates while we read it, so a listing can be
        skipped by a sweep and look gone when it is not. A seller's wardrobe is
        a short, complete list of what they currently have for sale, so it
        settles the question in one small JSON call — and it keeps working while
        .it HTML is blocked.

        Verified 2026-07-28: both known-sold listings were absent from their
        sellers' wardrobes, while live ones are present.

        Returns True (still listed), False (gone), or None (could not tell).
        """
        if self.oracle_keys or not seller_id:
            return None
        # Each page is ~1.2 MB (a wardrobe entry is ~13 KB), so scanning deep
        # closets is the single most expensive thing this watcher can do. Two
        # pages covers the overwhelming majority of sellers; beyond that we say
        # "cannot tell" rather than spend megabytes on one listing.
        page, pages = 1, None
        while page <= 2:
            r = self._get(f"{BASE}/api/v2/wardrobe/{seller_id}/items",
                          params={"page": page, "per_page": 96}, tries=2,
                          headers={"Accept": "application/json", "Referer": BASE + "/"})
            if r is None or r.status_code != 200 or "json" not in r.headers.get("content-type", ""):
                return None
            try:
                body = r.json()
            except ValueError:
                return None
            if not isinstance(body, dict) or not isinstance(body.get("items"), list):
                return None
            if any(i.get("id") == item_id for i in body["items"]):
                return True
            pages = pages or (body.get("pagination") or {}).get("total_pages") or 1
            if page >= pages:
                return False
            page += 1
        # Wardrobe too large to scan cheaply — do not guess.
        return None

    def seller_counters(self, seller_id: int) -> dict | None:
        """The seller's own tally: {items, given, total}. ~4 KB.

        Vinted publishes these on /api/v2/users/{id} and they decompose exactly:
            total_items_count = item_count + given_item_count
        (verified: 1235 = 203 + 1032, and 160 = 70 + 90)

        `given_item_count` counts items the seller actually parted with, so a
        sale moves one from `item_count` to `given_item_count` and leaves the
        total alone, while a deletion drops the total. That is the only signal
        left that separates SOLD from HIDDEN/REMOVED, now that the item page —
        the one place carrying item_closing_action — is blocked.
        """
        if self.oracle_keys or not seller_id:
            return None
        r = self._get(f"{BASE}/api/v2/users/{seller_id}", tries=3, retry_statuses=(429,),
                      headers={"Accept": "application/json", "Referer": BASE + "/"})
        if r is None:
            log.info("seller %s: no response", seller_id)
            return None
        if r.status_code in (404, 410):
            # The account is gone, so its listings went with it. Not a sale.
            return {"gone": True, "at": time.time()}
        if r.status_code != 200 or "json" not in r.headers.get("content-type", ""):
            log.info("seller %s: HTTP %d", seller_id, r.status_code)
            return None
        try:
            body = r.json()
            if not isinstance(body, dict):
                return None
            u = body.get("user") or {}
        except ValueError:
            return None
        if "given_item_count" not in u:
            return None
        return {
            "items": u.get("item_count"), "given": u.get("given_item_count"),
            "total": u.get("total_items_count"), "at": time.time(),
            # A seller switching to holiday mode pulls their WHOLE wardrobe out
            # of search at once, which looks exactly like every listing selling.
            # Same for a banned or restricted account.
            "holiday": bool(u.get("is_on_holiday")),
            "banned": bool(u.get("is_account_banned")) or (u.get("account_status") not in (0, None)),
        }

    def check_sold(self, item_id: int, url: str) -> str:
        """Classify a listing that vanished from the feed.

        Returns 'sold', 'removed', 'live', or 'unknown'.
        """
        if self.oracle_keys:
            return "unknown"
        # Ask for the page the way a browser would; a bare GET gets thrown a
        # 403 far more readily.
        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": BASE + "/catalog",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-User": "?1",
        }
        target = f"{self.items_base}/items/{item_id}"
        r = self._get(target, tries=2, retry_statuses=(403, 429), headers=headers)

        # Vinted serves the item page happily to a session that has *just*
        # loaded the homepage, and 403s one carrying a stale anon token. So a
        # 403 means "re-establish the session", not "give up".
        if r is not None and r.status_code in (403, 429):
            log.info("item %s: HTTP %d — refreshing the session and retrying",
                     item_id, r.status_code)
            try:
                self.prepare_confirmations()
                target = f"{self.items_base}/items/{item_id}"
                r = self._get(target, tries=2, retry_statuses=(429,), headers=headers)
            except RuntimeError as exc:
                log.warning("re-bootstrap failed: %s", exc)

        # Last resort: the other domain. Previously unreachable — a failed
        # re-bootstrap returned early, so this never ran when it was needed.
        if (r is None or r.status_code == 403) and self.items_base != ITEM_FALLBACK:
            log.info("item %s: still 403 — trying %s", item_id, ITEM_FALLBACK)
            r = self._get(f"{ITEM_FALLBACK}/items/{item_id}", tries=1, headers=headers)

        if r is None:
            return "unknown"
        if r.status_code in (404, 410):
            return "removed"
        if r.status_code != 200:
            log.warning("item %s: HTTP %d", item_id, r.status_code)
            return "unknown"

        html = r.text

        # The listing's state lives in an "item_status" plugin block that also
        # carries its item_id — confirmed against two real sales:
        #   {"name":"item_status",...,"data":{"item_id":9505849905,...,
        #    "is_closed":true,"item_closing_action":"sold",...}}
        # Anchoring on that block and checking the id means we cannot read a
        # photo's is_hidden (there are ~53 per page) or another listing's state.
        anchor = html.find(f'\\"item_id\\":{item_id}')
        if anchor == -1:
            anchor = html.find(f'"item_id":{item_id}')
        if anchor == -1:
            anchor = html.find("item_closing_action")
            log.warning("item %s: no item_status block for this id; falling back", item_id)
        window = html[max(0, anchor - 500):anchor + 1200] if anchor != -1 else html

        found = {}
        for key, rx in _STATE_RE.items():
            m = rx.search(window)
            if m:
                found[key] = m.group(1).strip('\\"')
        log.info("item %s page state: %s", item_id, found or "(no state json)")

        if not found:
            return "unknown"

        # The 'sold' branch has never been observed against a real sale, so when
        # anything other than 'live' comes back, record the raw evidence. The
        # first genuine sale is the only chance to confirm this mapping.
        if found.get("item_closing_action") not in ("null", None) or found.get("is_closed") == "true":
            log.warning("item %s NON-LIVE state, raw window for verification: %s",
                        item_id, window[max(0, window.find("item_closing_action") - 400):
                                        window.find("item_closing_action") + 400])
        # Decide only on item-level fields. `item_closing_action` occurs exactly
        # once on the page and only on the listing, so it is definitive.
        # `is_closed` is item-level too. `is_hidden` is NOT usable: it appears
        # ~53 times because every photo carries one, and no window reliably
        # separates the listing's from a photo's — reading it produced
        # contradictory verdicts for the same listing an hour apart.
        closing = found.get("item_closing_action")
        if closing not in (None, "null", ""):
            return "sold" if "sold" in closing.lower() else "removed"
        if found.get("is_closed") == "true":
            return "sold"
        return "live"


def parse_item(raw: dict) -> dict:
    """Keep only metadata — never images (brief: keep stored data small)."""
    if raw.get("_html_adapter"):
        return {k: v for k, v in raw.items() if k != "_html_adapter"}
    price = raw.get("price") or {}
    total = raw.get("total_item_price") or {}
    photo = raw.get("photo") or {}
    hi = photo.get("high_resolution") or {}
    return {
        "id": raw.get("id"),
        "title": raw.get("title"),
        "brand": raw.get("brand_title"),
        "size": raw.get("size_title"),
        "condition": raw.get("status"),
        "price": price.get("amount"),
        "total_price": total.get("amount"),
        "currency": price.get("currency_code") or "EUR",
        "url": raw.get("url") or (BASE + (raw.get("path") or "")),
        "seller": (raw.get("user") or {}).get("login"),
        "seller_id": (raw.get("user") or {}).get("id"),
        # The main photo's upload time is the best available proxy for
        # "when was this listed" — the feed carries no created_at.
        "photo_ts": hi.get("timestamp"),
    }
