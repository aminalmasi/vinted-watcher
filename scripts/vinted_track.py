"""Track Vinted listings for the ten brands and confirm sales directly.

The previous watcher had to INFER sales: a listing vanished from the feed and a
pile of heuristics then argued about whether that meant sold, hidden, reserved,
deleted, or a seller on holiday. Most of its code was suppression.

That is no longer necessary. The item page states it:
    live  can_buy=true,  availability=InStock
    sold  can_buy=false, availability absent
Validated on 30 known-live (30/30 can_buy=true) and 30 known-sold (25/30
can_buy=false, 3 deleted, 1 unparseable, 1 apparently relisted). No live
listing showed can_buy=false, so the false-positive direction is clean.

Reserved listings are recorded separately rather than counted as sales: none
appeared in the validation sample, so "reserved implies not buyable but not
sold" is untested and must not be silently folded into the sold count.

Discovery uses catalog HTML, not the API - Vinted's /api/v2/ returns 404 to
every IP now, including a datacenter one, so it is gone rather than blocked.
Actions reads these pages unproxied, so this costs no proxy credit.
"""
from __future__ import annotations
import html, json, math, os, random, re, sys, time
import requests

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = os.path.join(REPO, "data", "vinted_track.json")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
BRANDS = ["Gucci", "Chanel", "Hermes", "Christian Louboutin", "Dior", "Prada",
          "Saint Laurent", "Valentino", "Golden Goose", "Bottega Veneta"]
# 10 pages = ~960 listings per brand, which is where Vinted stops paginating
# (page 20 returns nothing). At 3 pages, 93-98% of listings that left the feed
# turned out to be alive - they had simply been pushed past the window by newer
# listings, which is ranking noise, not a sale.
PAGES = int(os.environ.get("VT_PAGES", "10"))
# Measured, not guessed. 400 item fetches at a 1.0s gap came back 21% HTTP 429,
# flat across every bucket - a steady-state rate limit, not a burst that
# tightens. (A 20-request block at 0.4s passed 20/20, which is exactly why that
# test was not trusted: 20 requests fit inside the burst allowance.) At 2.0s,
# 150 consecutive fetches were clean. So the floor is set just above the last
# rate proven clean, and the pacer moves it if reality disagrees.
GAP_FLOOR = float(os.environ.get("VT_GAP", "2.5"))
GAP_CEIL = 20.0
# Two ceilings, and the second one only showed up in production. Rate: 2.0s
# between requests is clean, 1.0s returns 21% HTTP 429. VOLUME: a 2,235-check
# run went clean for ~1,800 requests and was then 403'd for the remaining 448.
# So the cap sits well under that, and the clock budget usually binds first.
MAX_CHECK = int(os.environ.get("VT_MAX_CHECK", "1100"))
# Absence is always checked in full; this is only a runaway guard, set well
# above anything observed (peak 3,080). Rotation is capped separately and
# small, because it converts at ~0% sold and only exists to feed upload dates
# to the 6-month prune.
ABSENT_MAX = int(os.environ.get("VT_ABSENT_MAX", "6000"))
ROTATE_MAX = int(os.environ.get("VT_ROTATE_MAX", "300"))
# The real limit is the clock, not the count: the Actions job is killed at 180
# minutes and a killed job never reaches the state save, losing the whole
# cycle. So checking stops with time to spare and whatever was not reached
# simply leads the queue next cycle - nothing is lost by stopping early.
BUDGET_MIN = float(os.environ.get("VT_BUDGET_MIN", "150"))
# Buckets for "how long had it been gone when we checked it". If deletions are
# really sales that 404'd first, sold% falls and deleted% rises across these.
AGE_BINS = [(0, 2, "<2h"), (2, 6, "2-6h"), (6, 12, "6-12h"),
            (12, 24, "12-24h"), (24, 1e9, ">24h")]
# Consecutive 403/429 before abandoning the cycle. A run that went 448
# refusals deep learned nothing after the first few. 8 -> 2 on 2026-12-26: with
# 35% of requests refused, most jobs were spending all 8 on refusals.
BLOCK_GIVEUP = int(os.environ.get("VT_BLOCK_GIVEUP", "2"))

# ------------------------------------------------------------------ throttle
#
# Since 2026-12-18 Vinted refuses part of almost every cycle. The answer is to
# ask for less until it stops, not to look for another way in. `level` is the
# share of a normal cycle's work, kept in state and moved by apply:
#
#   more than 2% of a cycle's requests refused  -> halve it (never below 1/8)
#   4 cycles in a row under that                -> raise it by half (max 1)
#
# At a lower level discovery sweeps that share of the price bands, taking the
# next ones each cycle, and the check queue is capped in proportion. Bands not
# swept are not "absent" (see covered()), so asking less finds fewer sales but
# never invents one.
THROTTLE_START = 0.25
THROTTLE_MIN = 0.125
THROTTLE_REFUSED = 0.02
THROTTLE_CLEAN = 4
QUEUE_FULL = 500                # a normal cycle's check queue, for scaling


def throttle_level(st: dict) -> float:
    return (st.get("throttle") or {}).get("level", THROTTLE_START)


def next_throttle(th: dict | None, sent: int, refused: int) -> dict:
    th = {"level": THROTTLE_START, "clean": 0, **(th or {})}
    if not sent:
        return th
    if refused / sent > THROTTLE_REFUSED:
        return {"level": max(THROTTLE_MIN, th["level"] / 2), "clean": 0}
    clean = th["clean"] + 1
    if clean >= THROTTLE_CLEAN:
        return {"level": min(1.0, th["level"] * 1.5), "clean": 0}
    return {"level": th["level"], "clean": clean}
# Requests one job may make before stopping voluntarily.
#
# The wall is not sharp. Cycle 13 ran ~1,170 requests clean; cycle 14 was
# refused at roughly the same count; cycle 6 reached ~1,800 before refusal. So
# this sits under the lowest figure that has actually blocked, and jobs are
# sized to fill it rather than to leave it unused - a job that stops early
# wastes coverage, and one that overruns loses a cycle.
MAX_REQ = int(os.environ.get("VT_MAX_REQ", "1000"))
# Price bands swept per cycle per brand; 0 means all of them.
#
# Rotation put a hard ceiling on the whole dataset: sweeping 4 of ~6.2 bands
# means any given listing is only visible in ~65% of cycles, so 35% of items
# were never discovered no matter how long they stayed up. That ceiling
# dominated every other loss, including the sold/deleted ambiguity.
#
# A full sweep measured ~327 requests (4 bands took ~14 min / ~211 requests),
# not the ~600 feared - the earlier attempt blocked because it ran with the
# OLD oversized bands and a 10-page depth. With bands resized to <=593 and
# checks capped at the level proven clean, the whole cycle is ~1,400 requests,
# which cycles 11 and 13 both sustained without a single 403.
BANDS_PER_CYCLE = int(os.environ.get("VT_BANDS_PER_CYCLE", "0"))
# Stop tracking listings older than this. Vinted publishes no absolute date, so
# age is only knowable from the item page - which means a listing is aged out
# when it is next checked, not in a single sweep. Aged-out rows are moved to
# the archive, never discarded: the photo, price and brand are still dataset,
# it is only the sale-watching that stops.
# 60 days.
#
# A cut is still wanted - listings that never sell accumulate and cost a check
# every time they go absent - but 30 days was too aggressive. The corpus fell
# to 4,236 while the feed still carried 11,353 live listings, so 63% of live
# inventory went unwatched, and the clean-cycle sale rate dropped from 2.7 to
# 1.6 sold/h.
#
# That was worse than predicted, and the prediction was wrong for an
# instructive reason. "Only 23% of sales come from listings over 30 days old"
# was measured over sales ALREADY CAPTURED, which counts only old listings
# that sold while we happened to be watching them. It says nothing about the
# ones we stopped watching. The 65%-of-corpus figure was the relevant one.
#
# 60 days tracks ~6,200 (46% more than 30d, ~46% of the feed unwatched) and
# still retires the stale half. Aged-out rows keep photo, price and brand in
# the archive; only the sale-watching stops.
#
# 2026-12-01, owner's decision: only shoes that sell within ~3 days of upload
# matter ("I don't care about the shoes that are not sold after 3 days").
# The watch runs half a day past that, so a sale on day 3 is still seen go
# missing twice and checked before the listing leaves the window. Each sale
# records its upload-to-sale hours from the listing id (sold_h_min/max), so
# "within 3 days" is an exact filter, not this window.
#
# 2026-12-02: widened to 7 days on the owner's request. ~25% more sales (the
# day-4-to-7 tail), ~2x the listings watched (~21k) and search pages per
# sweep; still about a third of the request volume that ran without refusals
# through November.
SALE_WINDOW_DAYS = 7.0
AGE_LIMIT_DAYS = float(os.environ.get("VT_AGE_LIMIT_DAYS", "7.5"))
# Category discovery went live in this cycle with a 60-day floor. Listings it
# admitted that were already past the window when first seen were never
# watched inside it; they are dropped, not archived as history.
CAT_START = 1796158800        # 2026-12-01 21:00 UTC
# Recheck a listing at most this often; absent-from-feed listings jump the queue.
RECHECK_H = float(os.environ.get("VT_RECHECK_H", "18"))

# ---------------------------------------------------------- category discovery
#
# Until 2026-12-02 discovery typed "<brand> shoes" into the search box, sorted
# by relevance. That favoured listings with English shoe words in the title
# (67% of what was tracked, but only 25% of the shoes that actually sell - the
# rest say "scarpe", "escarpins", "Damen Sneakers"), and relevance order hides
# fresh listings. Checked against the steals tracker, which saw every new
# listing of the same brands: of the 200-300 shoes a day that sold within 24h
# of upload, the tracker had seen ~5%.
#
# So discovery now asks by brand ID in each shoe CATEGORY, newest first, one
# price band at a time (data/shoe_bands.json), and reads each band down to the
# age limit. Categories are queried one at a time: combining several in one
# search was probed to LOSE listings.
#
# Bands are sized by YOUNG listings, not by stock. Vinted serves 960 results
# of a search, but a newest-first read stops at the age floor anyway, so a
# band only has to hold fewer than ~960 listings under AGE_LIMIT_DAYS old. A
# first calibration sized bands by total live stock (Gucci women's shoes alone
# is ~95k, ~85% of it older than 60 days) and would have cost ~800 bands, i.e.
# ~800 requests a cycle spent on band overhead. So every brand x category
# starts as ONE band; a band that hits 10 pages before the floor estimates its
# young count from how far back its 960 results reached in ids, and splits
# into that many parts at once.
ROOTS = ["16", "1231", "2985", "2990"]   # women, men, designer women, designer men
SHOE_BRANDS = os.path.join(REPO, "data", "shoe_brands.json")
SHOE_BANDS = os.path.join(REPO, "data", "shoe_bands.json")
ID_CLOCK_SEED = os.path.join(REPO, "data", "id_clock_seed.json")
DISCOVERY = os.environ.get("VT_DISCOVERY") or ("category" if os.path.exists(SHOE_BANDS) else "text")
# Reading a newest-first feed while it changes can skip a listing: a sale
# shifts everything below it up, across a page already read (measured 1.3%
# per read). So a listing must be missing from two sweeps in a row before it
# is checked - at ~50k tracked, single misses would waste ~700 checks a cycle.
MISSES_TO_CHECK = int(os.environ.get("VT_MISSES", "2"))
# A listing checked LIVE while absent twice is outside what discovery can see
# (another category, a brand id we do not search); it drops to rotation.
OUTSIDE_AFTER = 2
# A split aims for this many young listings per band: room to grow before
# the 960 ceiling, and bumped old listings also take up result slots.
SPLIT_TARGET = int(os.environ.get("VT_SPLIT_TARGET", "600"))
MAX_SPLIT = 24
# PROMOTED listings (probe 2026-12-02): a listing a seller pays to promote is
# taken OUT of the organic results and shown only in promoted slots - 60 of
# 60 sampled were our brand and a shoe category, 0 of 60 appeared organically
# even when the search was narrowed to their exact price, and 82% were under
# 7.5 days old by id. Skipping promoted cards made them invisible. So they
# count as seen; but promoted slots rotate, so a promoted listing's absence
# from a sweep means nothing - it is checked directly instead, every
# PROMO_CHECK_H hours that no sweep has shown it.
PROMO_CHECK_H = float(os.environ.get("VT_PROMO_CHECK_H", "2"))
PROMO_MAX = int(os.environ.get("VT_PROMO_MAX", "300"))
# A discovery shard stops starting new bands after this many minutes, so it
# writes what it read before the job's own timeout kills it with nothing.
DISCOVER_MIN = float(os.environ.get("VT_DISCOVER_MIN", "20"))


def price_params(lo, hi) -> list:
    out = [("currency", "EUR")] if (lo or hi) else []
    if lo:
        out.append(("price_from", lo))
    if hi:
        out.append(("price_to", hi))
    return out


# Vinted ids are one site-wide counter handed out at upload, so an id dates a
# listing. Points [unix time, id] come from the steals tracker's listings whose
# upload was pinned within an hour (data/id_clock_seed.json, Oct 19 - Dec 1
# 2026, ~0.58M ids/hour on average), plus one point per cycle from here on.
def clock_points(st: dict) -> list:
    try:
        seed = json.load(open(ID_CLOCK_SEED))
    except (OSError, ValueError):
        seed = []
    return sorted({tuple(p) for p in seed + (st.get("id_clock") or [])})


def id_at(t: float, pts: list) -> int:
    """The site's id counter at time t (interpolated; extrapolated at the
    average rate outside the known span)."""
    if len(pts) < 2:
        return 0
    (t0, i0), (t1, i1) = pts[0], pts[-1]
    rate = (i1 - i0) / max(1, t1 - t0)
    if t <= t0:
        return int(i0 - (t0 - t) * rate)
    if t >= t1:
        return int(i1 + (t - t1) * rate)
    for (a, ia), (b, ib) in zip(pts, pts[1:]):
        if a <= t <= b:
            return int(ia + (t - a) * (ib - ia) / max(1, b - a))
    return int(i1)


def time_of(iid: int, pts: list) -> float | None:
    if len(pts) < 2:
        return None
    (t0, i0), (t1, i1) = pts[0], pts[-1]
    rate = (i1 - i0) / max(1, t1 - t0)
    if iid <= i0:
        return t0 - (i0 - iid) / rate
    if iid >= i1:
        return t1 + (iid - i1) / rate
    for (a, ia), (b, ib) in zip(pts, pts[1:]):
        if ia <= iid <= ib:
            return a + (iid - ia) * (b - a) / max(1, ib - ia)
    return None


def age_floor(st: dict, now: float) -> int:
    """Lowest id still inside the age limit."""
    return id_at(now - AGE_LIMIT_DAYS * 86400, clock_points(st))


def shoe_units(bands: dict, brands: list) -> list:
    """Every [brand, category, lo, hi] band, grouped by brand, so dealing
    them out round-robin gives each shard a share of every brand."""
    units = []
    for b in brands:
        for root in ROOTS:
            edges = (bands.get(b) or {}).get(root) or [0, None]
            units += [[b, root, lo, hi] for lo, hi in zip(edges, edges[1:])]
    return units


def unit_key(brand: str, root: str, lo) -> str:
    return f"{brand}|{root}|{lo}"


def deal(units: list, pages: dict, shards: int) -> list:
    """Split the bands into `shards` lists of near-equal work.

    Work is the pages each band took last cycle (2 if unknown, e.g. just
    split). Heaviest first, each to the least-loaded shard: every shard runs
    this same deterministic deal and keeps its own list. Dealing in turn
    instead left the busiest runner with twice the average.
    """
    cost = [pages.get(unit_key(*u[:3]), 2) or 1 for u in units]
    out, load = [[] for _ in range(shards)], [0] * shards
    for i in sorted(range(len(units)), key=lambda i: (-cost[i], i)):
        k = min(range(shards), key=lambda j: (load[j], j))
        load[k] += cost[i]
        out[k].append(units[i])
    return out


def band_sweep(s, ids: list, root: str, lo, hi, floor_id: int):
    """One brand's shoes in one category and price band, down to floor_id.

    Read newest first until the page MEDIAN id is below the age floor (never
    the page's low end: newest-first feeds mix in old listings sellers bumped
    back to the top, 3-27% of a page), or until the feed ends. A band still
    above the floor after 10 pages is overfull: its listings below the last
    median were not reached, so it is only counted as swept down to where it
    got, and reported with an estimate of its young count for a split.

    Returns (found, span or None, overfull entry or None).
    """
    from vinted_steals import cards       # structured card parser
    base = [("catalog[]", root)] + [("brand_ids[]", b) for b in ids] + \
        [("order", "newest_first")] + price_params(lo, hi)
    found, seen, prices = {}, set(), []
    floor, complete, top = None, False, 0
    for page in range(1, PAGES + 1):
        r = get(s, "https://www.vinted.it/catalog", params=base + [("page", page)])
        if r is None or r.status_code != 200:
            break
        found["_pages"] = page
        cs = cards(r.text)
        organic = sorted((c["id"] for c in cs if not c["promoted"]), reverse=True)
        for c in cs:
            if not c.get("url"):
                continue
            if c["promoted"] and str(c["id"]) in found:
                continue                 # an organic sighting outranks a promoted one
            slug = c["url"].rstrip("/").rsplit("/", 1)[-1].split("-", 1)
            found[str(c["id"])] = {
                "slug": slug[1] if len(slug) > 1 else "",
                "price": None if c["price"] is None else f"{c['price']:.2f}",
                "img": c.get("photo"), "root": root,
                "title": c.get("title"), "likes": c.get("likes"),
                "promo": bool(c["promoted"])}
            if c["promoted"]:
                continue                 # out of order: no part in floors or estimates
            seen.add(c["id"])
            if c["price"]:
                prices.append(c["price"])
        if organic:
            top = max(top, organic[0])
        if len(organic) < 48:            # the feed ran out
            floor, complete = 0, True
            break
        floor = organic[len(organic) // 2]
        if floor < floor_id:
            complete = True
            break
    if floor is None:
        return found, None, None
    # [category, lo, hi, lowest id the sweep is known to have passed]
    span = [root, lo, hi, floor]
    if complete:
        return found, span, None
    # 960 results reached back from `top` to `floor` in ids; the band's young
    # listings reach back to floor_id. Ids are a clock, so scale.
    est = int(len(seen) * (top - floor_id) / max(1, top - floor)) if top > floor else 2 * len(seen)
    return found, span, [root, lo, hi, sorted(prices), est]


def split_bands(bands: dict, brand: str, over: list) -> int:
    """Split each overfull band into enough parts for its estimated young
    count, cutting at the quantiles of the prices it showed."""
    n = 0
    for root, lo, hi, prices, est in over:
        edges = bands.setdefault(brand, {}).setdefault(root, [0, None])
        if lo not in edges:
            continue
        i = edges.index(lo)
        if i + 1 >= len(edges) or edges[i + 1] != hi:
            continue                     # the band changed since it was swept
        k = min(MAX_SPLIT, max(2, math.ceil(est / SPLIT_TARGET)))
        xs = sorted(p for p in prices if p > (lo or 0) and (hi is None or p < hi))
        cs = []
        for j in range(1, k):
            if not xs:
                break
            c = int(round(xs[min(len(xs) - 1, len(xs) * j // k)]))
            if c > (lo or 0) and (hi is None or c < hi) and c not in cs:
                cs.append(c)
        if not cs:
            print(f"    {brand} {root} [{lo}, {hi}] overfull but cannot split "
                  f"(one price)", flush=True)
            continue
        edges[i + 1:i + 1] = sorted(cs)
        n += len(cs)
    return n


class Pacer:
    """Self-correcting request spacing.

    The clean gap was measured over 150 requests; a full cycle is ~20x longer,
    so the limit could refill more slowly than that sample could show. Rather
    than bet the cycle on one number, back off hard on a 429 and drift back
    down only after sustained success. If 2.5s turns out to be too fast the
    watcher slows itself down instead of burning its budget on rejections.
    """

    def __init__(self, gap: float = GAP_FLOOR) -> None:
        self.gap = gap
        self.ok_streak = 0
        self.throttled = 0
        self.streak = 0          # consecutive blocks
        self.count = 0           # requests made by this job

    @property
    def blocked(self) -> bool:
        """Give up for this cycle once it is clearly not a transient refusal.

        Once the cumulative ceiling is hit, every further request is refused;
        continuing would spend the whole budget learning that repeatedly, and
        would keep hammering a host that has already said no. Whatever is not
        checked simply leads the queue next cycle.
        """
        return self.streak >= BLOCK_GIVEUP

    @property
    def spent(self) -> bool:
        """This job has used its share of the per-IP allowance."""
        return self.count >= MAX_REQ

    def wait(self) -> None:
        self.count += 1
        time.sleep(random.uniform(self.gap, self.gap * 1.4))

    def saw(self, status: int | None) -> None:
        # 403 counts as a block, not an error. A 2,235-check run stayed clean
        # for ~1,800 requests and then returned 448 consecutive 403s - a
        # CUMULATIVE volume ceiling, which no fixed gap avoids and which a
        # short rate probe cannot see. Because only 429 was handled, the run
        # sailed through every one of them without slowing down.
        if status in (429, 403):
            self.throttled += 1
            self.ok_streak = 0
            self.streak += 1
            self.gap = min(GAP_CEIL, self.gap * 1.8)
            print(f"    HTTP {status} - slowing to {self.gap:.1f}s "
                  f"({self.streak} in a row)", flush=True)
            time.sleep(30)
        elif status == 200:
            self.ok_streak += 1
            self.streak = 0
            # Only creep back down after a long clean run, and never below the
            # rate that was actually proven clean.
            if self.ok_streak >= 50 and self.gap > GAP_FLOOR:
                self.gap = max(GAP_FLOOR, self.gap * 0.9)
                self.ok_streak = 0


PACE = Pacer()


def get(s, url, **kw):
    PACE.wait()
    try:
        r = s.get(url, timeout=60, **kw)
    except requests.RequestException as e:
        print(f"    {type(e).__name__}", flush=True)
        return None
    PACE.saw(r.status_code)
    return r


def _parse(t, found):
    """Pull ids, prices and one image each out of a catalog page."""
    ids = re.findall(r"/items/(\d{6,12})-([a-z0-9-]{3,60})", t)
    pmap = dict(re.findall(
        r'\\?"id\\?":(\d{6,12}),.{0,400}?\\?"amount\\?":\\?"([\d.]+)', t))
    imgs = dict(re.findall(
        r'\\?"id\\?":(\d{6,12}),.{0,3000}?(https://images\d*\.vinted\.net/[^"\\\s]+/f800/[^"\\\s]+)', t))
    fresh = 0
    for iid, slug in ids:
        if iid not in found:
            found[iid] = {"slug": slug, "price": pmap.get(iid),
                          "img": imgs.get(iid)}
            fresh += 1
    return len(ids), fresh


def covered(rec: dict, swept: dict, iid: int | str = 0) -> bool:
    """Was this listing inside a price band we actually searched this cycle?

    Absence only means something within a span that was searched. A listing
    priced EUR 300 is not "gone" because we only swept the 0-100 band - it was
    never looked for. Treating those as absent floods the check queue with
    listings that are plainly alive: one cycle marked 6,382 absent, of which
    98.2% came back live.
    """
    spans = swept.get(rec.get("brand"))
    if not spans:
        return False
    if spans == [(None, None)]:          # unbanded sweep covers everything
        return True
    try:
        p = float(rec.get("price") or 0)
    except (TypeError, ValueError):
        return False
    if p <= 0:
        return False
    if len(spans[0]) == 4:
        # Category discovery: [category, lo, hi, floor id]. A listing is
        # covered where a swept band holds its price and the sweep got below
        # its id. One found by the old text search has no category on record,
        # so it counts as covered only if EVERY shoe category was swept there.
        iid = int(iid or 0)

        def hit(root):
            return any(r == root and (lo or 0) <= p <= (hi if hi is not None else 1e12)
                       and f <= iid for r, lo, hi, f in spans)
        roots = [rec["root"]] if rec.get("root") else ROOTS
        return all(hit(r) for r in roots)
    return any(lo <= p <= hi for lo, hi in spans)


def sweep(s, brand, bands=None, cycle=0):
    """One brand's current listings: id -> price, image, title.

    Vinted stops paginating at ~960 results, so a single query per brand has a
    hard ceiling no number of pages can lift. Price bands each get their own
    depth, which is how the corpus grows past it; a probe confirmed the price
    filter is honoured exactly, so the bands really do partition.

    Bands overlap slightly at their shared edges (Vinted treats both ends as
    inclusive, and prices cluster on round numbers like exactly 45 or 60), so
    ids are deduplicated across bands - measured at 6-14% duplication, which
    costs a little budget but loses nothing.
    """
    found = {}
    spans = [(b, bands[i + 1]) for i, b in enumerate(bands[:-1])] if bands \
        else [(None, None)]
    # Sweeping every band every hour would spend ~600 requests on discovery,
    # and those come out of the SAME per-IP ceiling that the state checks do -
    # so full band coverage each cycle would starve the checks that actually
    # find sales. Bands are rotated instead: a price band does not turn over
    # much in an hour, and every band is still visited within a few cycles.
    if bands and 0 < BANDS_PER_CYCLE < len(spans):
        start = (cycle * BANDS_PER_CYCLE) % len(spans)
        spans = [spans[(start + k) % len(spans)] for k in range(BANDS_PER_CYCLE)]
    # Only spans that actually came back count as swept. Cycle 9 recorded
    # every planned span, was then blocked partway, and two brands returned
    # nothing at all - so 10,506 listings were marked "absent from the feed"
    # when the feed had simply never been read. A failed sweep must look like
    # no sweep, not like an empty one.
    done = []
    for lo, hi in spans:
        got_any = False
        for page in range(1, PAGES + 1):
            par = {"search_text": f"{brand} shoes", "page": page}
            if lo is not None:
                par["currency"] = "EUR"
                if lo:
                    par["price_from"] = lo
                if hi and hi < 100000:
                    par["price_to"] = hi
            r = get(s, "https://www.vinted.it/catalog", params=par)
            if r is None or r.status_code != 200:
                break
            got_any = True
            n, fresh = _parse(r.text, found)
            # Stop as soon as a page adds nothing new: a band shallower than
            # PAGES otherwise burns a full page request per empty page, and
            # with ten brands times six bands that waste is the whole budget.
            if n == 0 or fresh == 0:
                break
        if got_any:
            done.append((lo, hi))
        if PACE.blocked or PACE.spent:
            why = "blocked" if PACE.blocked else "request budget"
            print(f"    {brand}: {why}, {len(spans)-len(done)} bands unswept",
                  flush=True)
            break
    return found, done


UNITS_IT = {"minut": 1 / 1440, "ora": 1 / 24, "ore": 1 / 24, "giorn": 1,
            "settiman": 7, "mes": 30.4, "ann": 365}
# Anchored on Vinted's own field, NOT on a bare "N giorni fa" match. Every item
# page also carries "più di 90 giorni fa" in wallet boilerplate and "Ultima
# visita N ore fa" for the seller's last login; pruning on either would age out
# the whole corpus at once.
UPLOAD_RE = re.compile(
    r'\\?"code\\?":\\?"upload_date\\?".{0,120}?\\?"value\\?":\\?"([^"\\]{2,40})')


def parse_age_days(text: str) -> float | None:
    """Days since upload, from Vinted's Italian relative date."""
    m = UPLOAD_RE.search(text)
    if not m:
        return None
    v = m.group(1).strip().lower()
    num = re.search(r"(\d+)", v)
    # "un mese fa" / "una settimana fa" carry no digit but mean one.
    n = int(num.group(1)) if num else 1
    for stem, days in UNITS_IT.items():
        if stem in v:
            return round(n * days, 2)
    return None


def _attributes(html: str) -> dict:
    """The attribute block: Condizioni, Taglia, Colore, Materiale, Caricato."""
    out = {}
    for m in re.finditer(r'data-testid="item-attributes-([a-z_]+)"', html):
        start = html.find(">", m.end()) + 1
        seg = html[start:start + 900]
        parts = [x.strip() for x in re.sub(r"<[^>]+>", "|", seg).split("|") if x.strip()]
        if len(parts) >= 2:
            out[m.group(1)] = parts[1]
    return out


def page_extra(raw: str) -> dict:
    """What a sold listing's page still shows, for the photo dataset.

    Read off the page the sale check already loaded, so it costs no request.
    The FIRST "photos":[ array is the listing's own; later ones belong to the
    seller's other items and "similar" suggestions (a regex over every f800
    URL on the page, as archive_sold.py did, mixes them in). Parser shared
    with vinted-assistant's detail().
    """
    t = raw.replace('\\"', '"')

    def num(key, cast=int):
        m = re.search(r'"' + key + r'":"?([\d.]+)', t)
        try:
            return cast(m.group(1)) if m else None
        except ValueError:
            return None

    photos = []
    m = re.search(r'"photos":\[', t)
    if m:
        try:
            arr, _ = json.JSONDecoder().raw_decode(t, m.end() - 1)
            photos = [p["url"] for p in arr if isinstance(p, dict) and p.get("url")]
        except ValueError:
            pass
    desc = None
    m = re.search(r'"description":"((?:[^"\\]|\\.){0,4000})"', t)
    if m:
        try:
            desc = json.loads('"' + m.group(1) + '"')
        except ValueError:
            desc = m.group(1)
    # The first "title" key in the page JSON can belong to anything; the
    # og:title meta tag is the listing's own.
    m = re.search(r'<meta\s+property="og:title"\s+content="([^"]*)"', raw)
    title = html.unescape(m.group(1)) if m else None
    a = _attributes(raw)
    return {"photos": photos[:20], "title": title, "description": desc,
            "brand_id": num("brand_id"), "catalog_id": num("catalog_id"),
            "likes": num("favourite_count"), "condition": a.get("status"),
            "size": a.get("size"), "color": a.get("color"),
            "material": a.get("material")}


def check_state(s, iid, slug):
    """Direct read of the listing's state - no inference."""
    r = get(s, f"https://www.vinted.it/items/{iid}-{slug}")
    if r is None:
        return "error", {}
    if r.status_code in (404, 410):
        return "deleted", {}
    if r.status_code != 200:
        return f"http_{r.status_code}", {}
    t = r.text
    can = re.search(r'\\?"can_buy\\?":\s*(true|false)', t)
    res = re.search(r'\\?"is_reserved\\?":\s*(true|false)', t)
    av = re.search(r'"availability":"([^"]+)"', t)
    det = {"reserved": (res.group(1) == "true") if res else None,
           "availability": av.group(1) if av else None,
           # Free: we already have the page. Vinted publishes no absolute date
           # anywhere, so this relative string is the only way to know a
           # listing's age at all.
           "age_days": parse_age_days(t)}
    if can is None:
        # Vinted answers a removed listing with HTTP 200 and its generic app
        # shell, not a 404 - so these were falling through to "unknown",
        # staying tracked, staying absent, and piling up at the head of the
        # queue until 858 listings had been missing over a week and fresh
        # absences were being starved of check budget.
        #
        # A shell carries no item data at all. Verified against a live control
        # group: 8 of 8 listings seen in the feed within the hour returned real
        # item pages, and the shell appeared only among the long-absent - so
        # this cannot retire a live listing. Shells run ~1,700 KB against
        # ~1,950 KB for a real page.
        #
        # Labelled "gone" rather than folded into "deleted" so the two remain
        # distinguishable: a hard 404 and a soft one may not mean the same
        # thing, and merging them would hide that.
        if not re.search(r'\\?"item_id\\?"', t):
            return "gone", det
        return "unknown", det
    if can.group(1) == "true":
        return "live", det
    det["extra"] = page_extra(t)
    return ("reserved" if det["reserved"] else "sold"), det


def load_state() -> dict:
    try:
        st = json.load(open(STATE))
    except (OSError, ValueError):
        st = {"cycle": 0, "tracked": {}, "sold": {}, "events": []}
    # Every listing ever discovered, with the state it ended in. This is the
    # dataset; tracked/ is only the working set.
    st.setdefault("archive", {})
    return st


def save_state(st: dict) -> None:
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    json.dump(st, open(tmp, "w"), separators=(",", ":"))
    os.replace(tmp, STATE)


def public_ip(s) -> str:
    """Which runner IP this job drew.

    Blocks look like a property of the IP, not of our load: in one cycle a
    check shard ran 1,000 requests clean while its sibling was refused after
    101, at the same time with the same code. GitHub's runner pool is shared,
    so some addresses arrive already in bad standing with Vinted through no
    action of ours. Logging the IP is what turns that from a guess into
    something checkable.
    """
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            r = s.get(url, timeout=15)
            if r.status_code == 200:
                return r.text.strip()
        except requests.RequestException:
            pass
    return "?"


def session():
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "it-IT,it;q=0.9"})
    ip = public_ip(s)
    print(f"runner ip: {ip}", flush=True)
    s.get("https://www.vinted.it/", timeout=45)
    return s


def load_bands() -> dict:
    if os.environ.get("VT_BANDS", "1") == "0":
        return {}
    try:
        return json.load(open(os.path.join(REPO, "data", "vinted_bands.json")))
    except (OSError, ValueError):
        print("  no band file - falling back to unbanded search", flush=True)
        return {}


# --------------------------------------------------------------- shard modes
#
# One job doing everything cannot be split, because it reads and writes state
# in the same process. These four modes separate the work that can run in
# parallel (sweeping, checking - neither touches state) from the work that
# must not (planning, applying - single writer, so shards never conflict).


def mode_discover(shard: int, shards: int, out: str) -> int:
    """Sweep this shard's brands. Touches no state, so shards cannot collide."""
    mine = [b for i, b in enumerate(BRANDS) if i % shards == shard]
    # Rotate the order each cycle. When a sweep is blocked partway it always
    # loses whatever comes LAST, so a fixed order means the same brands are
    # sacrificed every time - one blocked cycle took out Louboutin, Dior,
    # Prada, Saint Laurent, Valentino, Golden Goose and Bottega while Gucci
    # and Chanel were fine. Rotating spreads that loss instead of compounding
    # it into a permanent blind spot for the tail of the list.
    cyc = load_state().get("cycle", 0) + 1
    if mine:
        off = cyc % len(mine)
        mine = mine[off:] + mine[:off]
    if DISCOVERY == "category":
        return discover_category(shard, shards, out, cyc)
    print(f"discover shard {shard}/{shards}: {mine} ({DISCOVERY})", flush=True)
    s, bands, found = session(), load_bands(), {}
    cycle = cyc
    swept = {}
    for b in mine:
        f, spans = sweep(s, b, bands.get(b), cycle)
        swept[b] = spans
        for iid, v in f.items():
            v["brand"] = b
            found[iid] = v
        print(f"  {b:<20} {len(f):>5} listings"
              f"{'' if b in bands else '  (unbanded)'}", flush=True)
    # The swept spans travel with the listings so plan/ can tell a genuine
    # disappearance from a band that was simply not searched this cycle.
    json.dump({"found": found, "swept": swept}, open(out, "w"),
              separators=(",", ":"))
    print(f"shard {shard}: {len(found):,} listings in {PACE.count} requests "
          f"-> {out}", flush=True)
    return 0


def discover_category(shard: int, shards: int, out: str, cyc: int) -> int:
    """Sweep this shard's share of every brand's bands. Touches no state.

    Bands are dealt out one by one, not brand by brand: Gucci alone has more
    young shoes than several other brands together, so brand shards would
    leave one runner doing most of the work. The order rotates each cycle so
    a shard stopped partway does not always lose the same bands.
    """
    st = load_state()
    floor_id = age_floor(st, time.time())
    ids_of = json.load(open(SHOE_BRANDS))
    bands = json.load(open(SHOE_BANDS))
    units = deal(shoe_units(bands, list(ids_of)), bands.get("_pages", {}), shards)[shard]
    level = throttle_level(st)
    if units:
        # Step by the number taken, so a reduced share walks through every
        # band in turn instead of overlapping last cycle's.
        take = max(1, math.ceil(len(units) * level))
        off = (cyc * take if take < len(units) else cyc) % len(units)
        units = (units[off:] + units[:off])[:take]
    print(f"discover shard {shard}/{shards}: {len(units)} bands (category), "
          f"level {level:.2f}, "
          f"age floor id {floor_id}", flush=True)
    s, found, swept, over, pages = session(), {}, {}, {}, {}
    deadline, done, t0 = time.time() + DISCOVER_MIN * 60, 0, time.time()
    for b, root, lo, hi in units:
        if time.time() > deadline:
            print(f"  time limit: {len(units) - done} bands left for next cycle", flush=True)
            break
        f, span, ov = band_sweep(s, ids_of[b], root, lo, hi, floor_id)
        pages[unit_key(b, root, lo)] = f.pop("_pages", 0)
        for iid, v in f.items():
            if v.get("promo") and iid in found:
                continue
            v["brand"] = b
            found[iid] = v
        if span:
            swept.setdefault(b, []).append(span)
        if ov:
            over.setdefault(b, []).append(ov)
            print(f"  {b:<20} {root:>5} [{lo}, {hi}] overfull, ~{ov[4]:,} young", flush=True)
        done += 1
        if PACE.blocked or PACE.spent:
            print(f"  stopped: {'blocked' if PACE.blocked else 'request budget'}, "
                  f"{len(units) - done} bands left", flush=True)
            break
    json.dump({"found": found, "swept": swept, "overfull": over, "pages": pages,
               "floor_id": floor_id, "requests": PACE.count,
               "throttled": PACE.throttled}, open(out, "w"), separators=(",", ":"))
    print(f"shard {shard}: {len(found):,} listings, {done}/{len(units)} bands, "
          f"{sum(len(v) for v in over.values())} overfull, {PACE.count} requests, "
          f"{(time.time() - t0) / 60:.0f} min -> {out}", flush=True)
    return 0


def mode_plan(indir: str, out: str) -> int:
    """Merge shard discoveries into state and decide what to check."""
    st, now = load_state(), int(time.time())
    st["cycle"] += 1
    seen_now, swept, overfull, pages = {}, {}, {}, {}
    sent = refused = 0
    for fn in sorted(os.listdir(indir)):
        if fn.endswith(".json"):
            d = json.load(open(os.path.join(indir, fn)))
            for iid, v in d.get("found", {}).items():
                if not (v.get("promo") and iid in seen_now):
                    seen_now[iid] = v
            # Category shards share brands, so spans are pooled, not replaced.
            for b, v in d.get("swept", {}).items():
                swept.setdefault(b, []).extend(v)
            for b, v in d.get("overfull", {}).items():
                overfull.setdefault(b, []).extend(v)
            pages.update(d.get("pages", {}))
            sent += d.get("requests", 0)
            refused += d.get("throttled", 0)
    print(f"total distinct discovered: {len(seen_now):,}", flush=True)
    cat = any(v and len(v[0]) == 4 for v in swept.values())
    floor_id, aged, split = 0, 0, 0

    if not cat:
        absent_set = {i for i in st["tracked"]
                      if i not in seen_now and covered(st["tracked"][i], swept, i)}
    else:
        pts = clock_points(st)
        floor_id = age_floor(st, now)
        absent_set = set()
        for i, rec in st["tracked"].items():
            if i in seen_now or rec.get("outside") or rec.get("promo_at"):
                continue
            if covered(rec, swept, i):
                rec["miss"] = rec.get("miss", 0) + 1
                if rec["miss"] >= MISSES_TO_CHECK:
                    absent_set.add(i)
        # Older than the age limit by its id: retired without a check. Absent
        # ones are checked first, and so is one already missed once: below the
        # floor it is no longer swept, so its second miss would never come.
        dropped = 0
        for i in [i for i in st["tracked"] if int(i) < floor_id and i not in absent_set]:
            rec = st["tracked"][i]
            if rec.get("miss", 0) >= 1 and not rec.get("outside"):
                absent_set.add(i)
                continue
            st["tracked"].pop(i)
            t = time_of(int(i), pts)
            if t and rec.get("first_seen", 0) >= CAT_START and \
                    rec["first_seen"] - t > AGE_LIMIT_DAYS * 86400:
                dropped += 1               # never watched inside the window
                continue
            st["archive"][i] = {**rec, "final": "aged_out", "at": now, "aged_by": "id",
                                "age_days": round((now - t) / 86400, 1) if t else None}
            aged += 1
        # A band that filled past what Vinted will serve splits itself; every
        # band's page count is kept so discovery can share the work evenly.
        bands = json.load(open(SHOE_BANDS))
        if any(overfull.values()):
            split = sum(split_bands(bands, b, ov) for b, ov in overfull.items())
        if pages:
            bands["_pages"] = {**bands.get("_pages", {}), **pages}
        if split or pages:
            json.dump(bands, open(SHOE_BANDS, "w"), indent=1)
        if seen_now:
            top = max(int(i) for i in seen_now)
            st["id_clock"] = (st.get("id_clock") or [])[-300:] + [[now, top]]
        print(f"category discovery: age floor id {floor_id}, aged out by id {aged}, "
              f"dropped (admitted past the window) {dropped}, "
              f"{sum(len(v) for v in overfull.values())} bands overfull, "
              f"{split} new band edges", flush=True)
        per = {}
        for v in seen_now.values():
            per[v.get("brand")] = per.get(v.get("brand"), 0) + 1
        est = {b: sum(o[4] for o in ov) for b, ov in overfull.items()}
        for b in sorted(per, key=lambda x: -per[x]):
            print(f"  {b:<20} {per[b]:>6} seen" +
                  (f"  (+ overfull bands, ~{est[b]:,} young there)" if est.get(b) else ""),
                  flush=True)

    # The queue is absence-driven, with rotation only as a bounded tail.
    #
    # It used to be due[:MAX_CHECK] - absent first, then rotation padding up to
    # the cap - which had two bad consequences. Absence above the cap was
    # silently dropped (3,080 absent against a 2,600 cap), AND every cycle did
    # a full 2,600 checks even when absence was small, because rotation filled
    # the rest. Rotation converts at roughly 0% sold, so that padding cost 33
    # minutes a cycle and bought almost nothing - and it meant the pipeline
    # could never get shorter, which is what keeps the sweep interval high.
    #
    # Rotation is still worth a little: it is how listings get their upload
    # date read and so how the 6-month prune finds them. Hence a small fixed
    # tail rather than zero.
    absent_q = sorted(absent_set,
                      key=lambda i: -(now - st["tracked"][i].get("last_seen", now)))
    # Under category discovery a listing the sweep just saw is known live, so
    # rotation is only for the ones discovery cannot see ("outside").
    rot = [i for i in st["tracked"]
           if i not in absent_set
           and (not cat or st["tracked"][i].get("outside"))
           and now - st["tracked"][i].get("last_check", 0) > RECHECK_H * 3600]
    rot.sort(key=lambda i: st["tracked"][i].get("last_check", 0))
    # Promoted listings no sweep showed this cycle: a direct check stands in
    # for the absence rule, every PROMO_CHECK_H hours.
    def known_live(r):
        return max(r.get("last_seen", 0), r.get("live_at", 0))
    promo_q = [i for i, r in st["tracked"].items()
               if r.get("promo_at") and i not in seen_now and i not in absent_set
               and now - max(known_live(r), r.get("last_check", 0)) >= PROMO_CHECK_H * 3600]
    promo_q.sort(key=lambda i: known_live(st["tracked"][i]))
    promo_q = promo_q[:PROMO_MAX]
    pq = set(promo_q)
    rot = [i for i in rot if i not in pq]
    picked = absent_q[:ABSENT_MAX] + promo_q + rot[:ROTATE_MAX]
    level = throttle_level(st)
    if refused and not seen_now:
        # Every search was refused. Following up with item pages would only
        # keep asking a site that has just said no.
        print(f"  discovery fully refused - no checks this cycle ({len(picked)} skipped)",
              flush=True)
        picked = []
    elif level < 1:
        cap = max(40, int(QUEUE_FULL * level))
        if len(picked) > cap:
            print(f"  level {level:.2f}: checking {cap} of {len(picked)}, absent first",
                  flush=True)
            picked = picked[:cap]
    if len(absent_set) > ABSENT_MAX:
        print(f"  WARNING {len(absent_set) - ABSENT_MAX} absent listings over "
              f"the safety cap - raise VT_ABSENT_MAX", flush=True)

    queue = [{"id": i, "slug": st["tracked"][i].get("slug", ""),
              "absent": i in absent_set,
              "gone_h": round((now - st["tracked"][i].get("last_seen", now))
                              / 3600, 1) if i in absent_set else 0.0}
             for i in picked]

    promo_seen = 0
    new_rows = []                              # first photo of each new listing
    for iid, v in seen_now.items():
        v.pop("title", None)
        v.pop("likes", None)                   # state size: ~50k tracked rows
        promo = v.pop("promo", False)
        promo_seen += promo
        if iid in st["tracked"]:
            rec = st["tracked"][iid]
            rec["last_seen"] = now
            if cat:
                rec.update(miss=0, live_absent=0, outside=False, root=v.get("root"))
                if v.get("price"):
                    rec["price"] = v["price"]
                if promo:
                    rec["promo_at"] = now
                else:
                    rec.pop("promo_at", None)  # back in the organic results
        elif cat and int(iid) < floor_id:
            continue                           # bumped old listing, past the age limit
        elif iid not in st["sold"]:
            # A listing returning from the aged-out archive keeps the date we
            # first saw it, so time-on-market stays honest.
            prior = st["archive"].get(iid) or {}
            v["first_seen"] = prior.get("first_seen") or now
            v["last_seen"] = now
            v["last_check"] = 0
            if promo:
                v["promo_at"] = now
            st["tracked"][iid] = v
            if not prior and v.get("img"):
                new_rows.append({"id": iid, "img": v["img"]})

    st["age_limit_days"] = AGE_LIMIT_DAYS
    st["pending"] = {"at": now, "seen": len(seen_now),
                     "requests": sent, "refused": refused,
                     "absent": len(absent_set), "due": len(picked),
                     "promo_seen": promo_seen, "promo_checks": len(promo_q)}
    if cat:
        st["pending"].update(discovery="category", aged_by_id=aged, bands_split=split,
                             dropped_late=dropped,
                             overfull=sum(len(v) for v in overfull.values()))
    save_state(st)
    json.dump(queue, open(out, "w"), separators=(",", ":"))
    # For the photo archive job: new listings' first photo. Ids and CDN links
    # only, the same as the public state already holds.
    json.dump(new_rows, open(os.path.join(os.path.dirname(out) or ".", "new.json"), "w"),
              separators=(",", ":"))
    print(f"tracking {len(st['tracked']):,}, absent {len(absent_set):,} "
          f"(all queued), promoted seen {promo_seen:,}, promoted checks {len(promo_q):,}, "
          f"rotation {min(len(rot), ROTATE_MAX):,}, "
          f"queued {len(queue):,}, new {len(new_rows):,}", flush=True)
    return 0


def _run_checks(items: list, label: str, out: str) -> int:
    """Check a list of queue entries. Writes verdicts only - never state."""
    if not items:
        json.dump({}, open(out, "w"))
        print(f"{label}: nothing to check", flush=True)
        return 0
    s = session()
    ip = public_ip(s)
    started, deadline = time.time(), time.time() + BUDGET_MIN * 60
    res, extra = {}, {}
    for n, item in enumerate(items):
        if time.time() > deadline:
            print(f"  budget reached - {len(items) - n} deferred", flush=True)
            break
        if PACE.blocked or PACE.spent:
            why = f"blocked after {PACE.throttled} refusals" \
                if PACE.blocked else f"request budget ({PACE.count})"
            print(f"  {why} - {len(items) - n} deferred", flush=True)
            break
        v, det = check_state(s, item["id"], item["slug"])
        res[item["id"]] = {"v": v, "absent": item["absent"],
                           "gone_h": item.get("gone_h", 0.0),
                           "age_days": det.get("age_days"),
                           "availability": det.get("availability")}
        x = det.get("extra")
        if x:
            # ids only in the public verdicts; photos and seller text go to a
            # separate file the workflow encrypts before it leaves the runner.
            res[item["id"]].update({k: x.get(k) for k in ("brand_id", "catalog_id", "likes")})
            extra[item["id"]] = {"v": v, **x}
    json.dump({"_meta": {"ip": ip, "requests": PACE.count,
                         "throttled": PACE.throttled}, **res},
              open(out, "w"), separators=(",", ":"))
    if extra:
        d, b = os.path.split(out)
        xout = os.path.join(d, "extra-" + b.replace("verdicts-", "", 1))
        json.dump(extra, open(xout, "w"), ensure_ascii=False, separators=(",", ":"))
    print(f"{label}: {len(res)} checked in {(time.time()-started)/60:.0f} min, "
          f"{PACE.count} requests, final gap {PACE.gap:.1f}s, "
          f"{PACE.throttled} throttled, ip={ip}", flush=True)
    return 0


def checked_ids(indir: str) -> set:
    """Every listing id some shard already returned a verdict for."""
    done = set()
    for fn in sorted(os.listdir(indir)):
        if not fn.endswith(".json"):
            continue
        for iid in json.load(open(os.path.join(indir, fn))):
            if iid != "_meta":
                done.add(iid)
    return done


def mode_check(queue_file: str, shard: int, shards: int, out: str) -> int:
    q = json.load(open(queue_file))
    mine = [x for i, x in enumerate(q) if i % shards == shard]
    print(f"check shard {shard}/{shards}: {len(mine)} listings", flush=True)
    return _run_checks(mine, f"shard {shard}", out)


def mode_rescue(queue_file: str, indir: str, out: str) -> int:
    """Pick up whatever the check shards did not reach.

    A shard that draws a bad address is refused after ~100 requests and defers
    the rest of its slice to the next cycle - which, at a ~25% block rate,
    quietly costs a quarter of the queue every time. This job runs afterwards
    on its OWN runner, so it draws its own address, and retries exactly the
    entries no shard returned a verdict for. If it also draws badly it gives
    up cheaply and nothing is worse than before.
    """
    q = json.load(open(queue_file))
    # Not after a refusal. A fresh runner means a fresh address, and using one
    # to carry on where Vinted just refused is what the throttle replaces. The
    # entries left behind lead the queue in a later cycle.
    hit = sum(json.load(open(os.path.join(indir, fn))).get("_meta", {}).get("throttled", 0)
              for fn in os.listdir(indir) if fn.endswith(".json"))
    if hit:
        json.dump({}, open(out, "w"))
        print(f"rescue: skipped, {hit} refusals in the check shards", flush=True)
        return 0
    done = checked_ids(indir)
    missing = [x for x in q if x["id"] not in done]
    print(f"rescue: {len(done)} of {len(q)} already checked, "
          f"{len(missing)} left behind", flush=True)
    if not missing:
        json.dump({}, open(out, "w"))
        print("rescue: nothing to do", flush=True)
        return 0
    # absent listings are where the sales are, so they go first
    missing.sort(key=lambda x: (not x.get("absent"), -x.get("gone_h", 0.0)))
    return _run_checks(missing, "rescue", out)


def mode_apply(indir: str) -> int:
    """Fold every shard's verdicts into state. Single writer again."""
    st, now = load_state(), int(time.time())
    pts, floor_id = clock_points(st), age_floor(st, now)
    verdicts, split = {}, {"absent": {}, "rotation": {}}
    age_buckets: dict[str, dict] = {}
    sent = refused = 0
    for fn in sorted(os.listdir(indir)):
        if not fn.endswith(".json"):
            continue
        for iid, r in json.load(open(os.path.join(indir, fn))).items():
            if iid == "_meta":
                sent += r.get("requests") or 0
                refused += r.get("throttled") or 0
                print(f"  shard ip={r.get('ip')} requests={r.get('requests')} "
                      f"throttled={r.get('throttled')}", flush=True)
                continue
            v = r["v"]
            verdicts[v] = verdicts.get(v, 0) + 1
            o = "absent" if r.get("absent") else "rotation"
            split[o][v] = split[o].get(v, 0) + 1
            if r.get("absent"):
                g = r.get("gone_h", 0.0)
                for lo, hi, lab in AGE_BINS:
                    if lo <= g < hi:
                        age_buckets.setdefault(lab, {})
                        age_buckets[lab][v] = age_buckets[lab].get(v, 0) + 1
                        break
            rec = st["tracked"].get(iid)
            if rec is None:
                continue
            rec["last_check"] = now
            if v == "live":
                rec["live_at"] = now          # a lower bound for a later sale time
            if v == "live" and r.get("absent"):
                # Live, yet not in any feed we read: outside what discovery
                # sees (another category, an unsearched brand id). After
                # OUTSIDE_AFTER of these it is left to the 18h rotation
                # instead of being re-checked every cycle.
                # One found by the old text search has no category on record
                # and was only counted absent once ALL four shoe categories
                # were swept past it, so one live check is proof enough.
                rec["live_absent"] = rec.get("live_absent", 0) + 1
                if rec["live_absent"] >= (OUTSIDE_AFTER if rec.get("root") else 1):
                    rec["outside"] = True
            if v in ("sold", "reserved") and not rec.get("photos_at"):
                # The photo archive fetches a listing's photos once: on the
                # first cycle that finds it reserved or sold. A reserved
                # listing stays tracked and is re-checked every cycle, and
                # without this mark its photos were fetched again each time
                # (876 photo sets for 303 listings on the first day).
                rec["photos_at"] = now
            if v == "sold":
                # age_days is read off the very page that confirmed the sale,
                # so it is days-from-upload-to-sold: the actual time to sell,
                # accurate to one cycle. first_seen only says when WE noticed
                # the listing, which is bounded by our own cadence and says
                # nothing about how long it really took.
                # Upload time from the id; the sale fell between the last
                # sweep that saw it and this check.
                t = time_of(int(iid), pts)
                timing = {} if not t else {
                    "up_t": int(t),
                    "sold_h_min": round(max(0, max(rec.get("last_seen", 0),
                                                   rec.get("live_at", 0)) - t) / 3600, 1),
                    "sold_h_max": round((now - t) / 3600, 1)}
                st["sold"][iid] = {**rec, "sold_seen": now,
                                   "age_at_sale": r.get("age_days"),
                                   "availability": r.get("availability"),
                                   "was_absent": bool(r.get("absent")), **timing,
                                   # which brand id it was filed under: plain
                                   # Valentino vs Garavani, collaborations
                                   **{k: r[k] for k in ("brand_id", "catalog_id", "likes")
                                      if r.get(k) is not None}}
                st["archive"][iid] = {**rec, "final": "sold", "at": now}
                st["tracked"].pop(iid, None)
            elif v == "deleted":
                # A 404 is not nothing. Deletions run about 1:1 with confirmed
                # sales, and a listing that sells and is then removed by the
                # seller 404s before we reach it - so an unknown share of these
                # ARE sales. Either way the brand, price and photo were already
                # captured at discovery, and discarding them threw away usable
                # dataset rows to save nothing.
                st["archive"][iid] = {**rec, "final": "deleted", "at": now,
                                      "age_at_end": r.get("age_days")}
                st["tracked"].pop(iid, None)
            elif v == "gone":
                st["archive"][iid] = {**rec, "final": "gone", "at": now,
                                      "age_at_end": r.get("age_days")}
                st["tracked"].pop(iid, None)
            elif (r.get("age_days") or 0) > AGE_LIMIT_DAYS or \
                    (v == "live" and floor_id and int(iid) < floor_id):
                st["archive"][iid] = {**rec, "final": "aged_out", "at": now,
                                      "age_days": r.get("age_days")}
                st["tracked"].pop(iid, None)
            elif r.get("age_days") is not None:
                rec["age_days"] = r["age_days"]

    p = st.pop("pending", {})
    sent += p.get("requests", 0)
    refused += p.get("refused", 0)
    used = throttle_level(st)
    st["throttle"] = next_throttle(st.get("throttle"), sent, refused)
    print(f"requests: {sent} sent, {refused} refused, level {used:.2f} -> "
          f"{st['throttle']['level']:.2f}", flush=True)
    st["events"].append({"at": now, "cycle": st["cycle"], "sharded": True,
                         "seen": p.get("seen"), "absent": p.get("absent"),
                         "checked": sum(verdicts.values()),
                         "requests": sent, "refused": refused, "level": used,
                         "verdicts": verdicts, "split": split,
                         **{k: p[k] for k in ("discovery", "aged_by_id", "bands_split",
                                              "overfull", "dropped_late", "promo_seen",
                                              "promo_checks") if k in p}})
    save_state(st)
    print("verdicts:", verdicts, flush=True)
    for o in ("absent", "rotation"):
        n = sum(split[o].values())
        if n:
            sold = split[o].get("sold", 0)
            print(f"  {o:<9} {n:>5} checked -> {sold} sold "
                  f"({100*sold/n:.1f}%)  {split[o]}", flush=True)
    if age_buckets:
        print("\nverdict by how long the listing had been gone:", flush=True)
        for lo, hi, lab in AGE_BINS:
            b = age_buckets.get(lab)
            if not b:
                continue
            n = sum(b.values())
            print(f"  gone {lab:<8} n={n:>5}  "
                  f"sold {100*b.get('sold',0)/n:>5.1f}%  "
                  f"deleted {100*b.get('deleted',0)/n:>5.1f}%  "
                  f"live {100*b.get('live',0)/n:>5.1f}%", flush=True)
    print(f"cycle {st['cycle']}: tracking {len(st['tracked']):,}, "
          f"confirmed sold so far {len(st['sold']):,}", flush=True)
    return 0


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["discover", "plan", "check", "rescue",
                                       "apply"])
    ap.add_argument("--shard", type=int, default=0)
    ap.add_argument("--shards", type=int, default=1)
    ap.add_argument("--queue")
    ap.add_argument("--in", dest="indir")
    ap.add_argument("--out")
    a = ap.parse_args()
    if a.mode == "discover":
        return mode_discover(a.shard, a.shards, a.out)
    if a.mode == "plan":
        return mode_plan(a.indir, a.out)
    if a.mode == "check":
        return mode_check(a.queue, a.shard, a.shards, a.out)
    if a.mode == "rescue":
        return mode_rescue(a.queue, a.indir, a.out)
    if a.mode == "apply":
        return mode_apply(a.indir)
    return main_single()


def main_single() -> int:
    """The original one-job cycle, kept working for manual runs."""
    st = load_state()
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "it-IT,it;q=0.9"})
    print(f"runner ip: {public_ip(s)}", flush=True)
    s.get("https://www.vinted.it/", timeout=45)
    started = time.time()
    now = int(time.time())
    st["cycle"] += 1

    bands = {}
    if os.environ.get("VT_BANDS", "1") != "0":
        try:
            bands = json.load(open(os.path.join(REPO, "data", "vinted_bands.json")))
        except (OSError, ValueError):
            print("  no band file - falling back to unbanded search", flush=True)

    seen_now = {}
    swept: dict[str, list] = {}
    for b in BRANDS:
        f, spans = sweep(s, b, bands.get(b), st["cycle"])
        swept[b] = spans
        for iid, v in f.items():
            v["brand"] = b
            seen_now[iid] = v
        print(f"  {b:<20} {len(f):>5} listings"
              f"{'' if b in bands else '  (unbanded)'}", flush=True)
    print(f"total distinct: {len(seen_now):,}", flush=True)

    absent = [i for i in st["tracked"]
              if i not in seen_now and covered(st["tracked"][i], swept, i)]
    uncovered = len(st["tracked"]) - len(seen_now & st["tracked"].keys()) \
        - len(absent)
    print(f"\ntracked {len(st['tracked']):,}, absent from a band we actually "
          f"swept {len(absent):,} ({uncovered:,} in unswept bands, not absent)",
          flush=True)

    # State is now READ, not inferred. Disappearance is only a priority hint:
    # absent listings are likelier to have sold, but presence proves nothing
    # either - a listing can sell while still sitting in a cached feed page.
    # So every tracked listing is rechecked on rotation, absent ones first,
    # then whichever has gone longest without a check.
    def priority(i):
        r = st["tracked"][i]
        return (0 if i in absent_set else 1, r.get("last_check", 0))
    absent_set = set(absent)
    due = [i for i in st["tracked"]
           if i in absent_set
           or now - st["tracked"][i].get("last_check", 0) > RECHECK_H * 3600]
    due.sort(key=priority)
    batch = due[:MAX_CHECK]
    print(f"due for a state check: {len(due):,}, checking {len(batch)}", flush=True)

    # Split verdicts by WHY the listing was checked. Rotation is what makes a
    # full pass take days; if listings still present in the feed essentially
    # never come back sold, then rotation is buying nothing and the budget
    # belongs entirely to absent listings. That is a question about the data,
    # not a matter of opinion, so record it rather than assume either way.
    verdicts = {}
    split = {"absent": {}, "rotation": {}}
    age_buckets: dict[str, dict] = {}
    aged = 0
    deadline = started + BUDGET_MIN * 60
    stopped_early = 0
    for n_done, iid in enumerate(batch):
        if time.time() > deadline:
            stopped_early = len(batch) - n_done
            print(f"  budget reached - {stopped_early} checks deferred to "
                  f"next cycle", flush=True)
            break
        if PACE.blocked:
            stopped_early = len(batch) - n_done
            print(f"  blocked after {PACE.throttled} refusals - "
                  f"{stopped_early} deferred to next cycle", flush=True)
            break
        rec = st["tracked"][iid]
        v, det = check_state(s, iid, rec.get("slug", ""))
        verdicts[v] = verdicts.get(v, 0) + 1
        origin = "absent" if iid in absent_set else "rotation"
        split[origin][v] = split[origin].get(v, 0) + 1
        if origin == "absent":
            gone_h = (now - rec.get("last_seen", now)) / 3600
            for lo, hi, lab in AGE_BINS:
                if lo <= gone_h < hi:
                    age_buckets.setdefault(lab, {})
                    age_buckets[lab][v] = age_buckets[lab].get(v, 0) + 1
                    break
        rec["last_check"] = now
        if v == "sold":
            st["sold"][iid] = {**rec, "sold_seen": now,
                               "age_at_sale": det.get("age_days"),
                               "availability": det.get("availability"),
                               "was_absent": iid in absent_set}
            st["archive"][iid] = {**rec, "final": "sold", "at": now}
            st["tracked"].pop(iid, None)          # terminal
        elif v == "deleted":
            # Keep the row: deletions run ~1:1 with sales and an unknown share
            # of them ARE sales that 404'd before we got there.
            st["archive"][iid] = {**rec, "final": "deleted", "at": now}
            st["tracked"].pop(iid, None)          # terminal
        elif v == "gone":
            st["archive"][iid] = {**rec, "final": "gone", "at": now,
                                  "age_at_end": det.get("age_days")}
            st["tracked"].pop(iid, None)
        elif (det.get("age_days") or 0) > AGE_LIMIT_DAYS:
            aged += 1
            st["archive"][iid] = {**rec, "final": "aged_out", "at": now,
                                  "age_days": det["age_days"]}
            st["tracked"].pop(iid, None)
        elif det.get("age_days") is not None:
            rec["age_days"] = det["age_days"]
    if aged:
        print(f"  aged out (>{AGE_LIMIT_DAYS:.0f}d since upload): {aged}",
              flush=True)
    if verdicts:
        print("  verdicts:", verdicts, flush=True)
        for o in ("absent", "rotation"):
            n = sum(split[o].values())
            if n:
                sold = split[o].get("sold", 0)
                print(f"    {o:<9} {n:>4} checked -> {sold} sold "
                      f"({100*sold/n:.1f}%)  {split[o]}", flush=True)
        if age_buckets:
            print("  verdict by how long the listing had been gone:", flush=True)
            for lo, hi, lab in AGE_BINS:
                b = age_buckets.get(lab)
                if not b:
                    continue
                n = sum(b.values())
                print(f"    gone {lab:<8} n={n:>5}  "
                      f"sold {100*b.get('sold',0)/n:>5.1f}%  "
                      f"deleted {100*b.get('deleted',0)/n:>5.1f}%  "
                      f"live {100*b.get('live',0)/n:>5.1f}%", flush=True)

    for iid, v in seen_now.items():
        if iid in st["tracked"]:
            # Refresh last_seen so absence age stays meaningful: without this
            # every listing looks like it has been gone since first discovery.
            st["tracked"][iid]["last_seen"] = now
        elif iid not in st["sold"]:
            # A listing returning from the aged-out archive keeps the date we
            # first saw it, so time-on-market stays honest.
            prior = st["archive"].get(iid) or {}
            v["first_seen"] = prior.get("first_seen") or now
            v["last_seen"] = now
            v["last_check"] = 0
            st["tracked"][iid] = v

    st["age_limit_days"] = AGE_LIMIT_DAYS
    st["events"].append({"at": now, "cycle": st["cycle"],
                         "seen": len(seen_now), "absent": len(absent),
                         "checked": len(batch), "verdicts": verdicts,
                         "split": split, "gap": round(PACE.gap, 2),
                         "throttled": PACE.throttled,
                         "deferred": stopped_early, "age": age_buckets,
                         "mins": round((time.time() - started) / 60, 1)})
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    json.dump(st, open(STATE, "w"), separators=(",", ":"))
    print(f"\ncycle {st['cycle']}: tracking {len(st['tracked']):,}, "
          f"confirmed sold so far {len(st['sold']):,}", flush=True)
    print(f"pacing: final gap {PACE.gap:.1f}s, {PACE.throttled} throttled, "
          f"{(time.time() - started)/60:.0f} min used", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
