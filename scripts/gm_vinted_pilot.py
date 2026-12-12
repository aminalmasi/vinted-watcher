"""Garment-measure dataset: collect Vinted listings (all photos + page details).

Runs on GitHub Actions only, never from the university IP.

Modes
  plan   --out queue.json
         For every (market, category group, arm) cell, read one or two catalog
         pages and pick listings at random from them:
           arm "random"  newest first, organic cards only: an unbiased slice, to
                         measure how common clues and measurements are;
           arm "keyword" a measurement word in the market's language, to collect
                         listings that carry measurements.
  pages  --queue queue.json --shard i --shards k --out pages-i.jsonl
         Read each listing's page: photos (all), description, attributes,
         brand, catalog, price, and a salted hash of the seller id.
  photos --pages DIR --shard i --shards k --out DIR
         Download every photo from the image CDN (no vinted page requests).

Pacing follows the sold-tracker's measured limits: 5-7 s between page
requests on one runner. Vinted refuses requests for all GitHub runners
together, so this must stay gentle enough not to starve the live tracker.
Prints counts only; the workflow encrypts every output (public repository).
"""
from __future__ import annotations

import argparse
import hashlib
import html as htmllib
import json
import os
import random
import re
import sys
import time

import requests

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
MARKETS = {
    "it": ("https://www.vinted.it", "it-IT,it;q=0.9", ["misure", "ascella"]),
    "de": ("https://www.vinted.de", "de-DE,de;q=0.9", ["maße", "achsel"]),
    "fr": ("https://www.vinted.fr", "fr-FR,fr;q=0.9", ["mesures", "aisselle"]),
}
# Category groups for v1 (tops + trousers, men + women). Vinted catalog ids.
GROUPS = {
    "m_tops": 76, "m_knit": 79, "m_outer": 1206, "m_blazer": 1786, "m_jeans": 257, "m_trousers": 34,
    "w_tops": 12, "w_knit": 13, "w_outer": 1037, "w_blazer": 532, "w_jeans": 183, "w_trousers": 9,
}
GAP = (float(os.environ.get("GM_GAP_LO", "5.0")), float(os.environ.get("GM_GAP_HI", "7.0")))
CDN_GAP = (0.15, 0.45)
BUDGET_MIN = float(os.environ.get("GM_BUDGET_MIN", "300"))
SALT = os.environ.get("ARCHIVE_KEY", "")


class Pacer:
    """Fixed gentle gap; on 403/429 back off hard and stop after 5 in a row."""

    def __init__(self) -> None:
        self.count, self.streak, self.refused, self.mult = 0, 0, 0, 1.0

    def get(self, s, url, **kw):
        time.sleep(random.uniform(*GAP) * self.mult)
        self.count += 1
        try:
            r = s.get(url, timeout=60, **kw)
        except requests.RequestException as e:
            print(f"    {type(e).__name__}", flush=True)
            return None
        if r.status_code in (403, 429):
            self.refused += 1
            self.streak += 1
            self.mult = min(4.0, self.mult * 1.8)
            print(f"    HTTP {r.status_code} ({self.streak} in a row), slowing x{self.mult:.1f}", flush=True)
            time.sleep(60)
        else:
            self.streak = 0
        return r

    @property
    def blocked(self) -> bool:
        return self.streak >= 5


PACE = Pacer()


def session(market: str):
    base, lang, _ = MARKETS[market]
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": lang})
    PACE.get(s, base + "/")
    return s


def card_ids(text: str) -> list[tuple[str, str, bool]]:
    """(id, slug, promoted) for each listing card on a catalog page."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from vinted_steals import cards      # the tracker's structured card parser
    out = []
    for c in cards(text):
        url = c.get("url") or ""
        m = re.search(r"/items/(\d+)-([^/?]+)", url)
        if m:
            out.append((m.group(1), m.group(2), bool(c["promoted"])))
    if not out:                           # fallback: plain links
        seen = set()
        for iid, slug in re.findall(r"/items/(\d{6,12})-([a-z0-9-]{3,80})", text):
            if iid not in seen:
                seen.add(iid)
                out.append((iid, slug, False))
    return out


def mode_plan(out: str, per_cell: int, markets: list[str]) -> int:
    queue, stats = [], {}
    for mk in markets:
        base, _, words = MARKETS[mk]
        s = session(mk)
        for g, cat in GROUPS.items():
            for arm in ("random", "keyword"):
                params = [("catalog[]", cat)]
                if arm == "random":
                    params += [("order", "newest_first")]
                else:
                    params += [("search_text", random.choice(words)), ("order", "relevance")]
                pool = []
                for page in (1, 2):
                    r = PACE.get(s, base + "/catalog", params=params + [("page", page)])
                    if r is None or r.status_code != 200:
                        break
                    got = card_ids(r.text)
                    if arm == "random":
                        got = [x for x in got if not x[2]]   # organic only
                    pool += [x for x in got if x[0] not in {p[0] for p in pool}]
                    if len(pool) >= 3 * per_cell or len(got) < 20:
                        break
                pick = random.sample(pool, min(per_cell, len(pool)))
                for iid, slug, promo in pick:
                    queue.append({"id": iid, "slug": slug, "market": mk, "group": g,
                                  "catalog": cat, "arm": arm, "promoted": promo,
                                  "query": dict(params).get("search_text")})
                stats[f"{mk}/{g}/{arm}"] = [len(pool), len(pick)]
                print(f"  {mk} {g:<11} {arm:<8} pool {len(pool):>3}  picked {len(pick)}", flush=True)
                if PACE.blocked:
                    print("  stopped: blocked", flush=True)
                    break
    random.shuffle(queue)
    json.dump({"queue": queue, "stats": stats, "requests": PACE.count,
               "refused": PACE.refused}, open(out, "w"))
    print(f"plan: {len(queue)} listings, {PACE.count} requests, {PACE.refused} refused", flush=True)
    return 0


SCALE_WORDS = {
    "it": ["misure", "ascella", "lunghezza", "cm"],
    "de": ["maße", "achsel", "länge", "cm"],
    "fr": ["mesures", "aisselle", "longueur", "cm"],
}
MAX_PAGES_PER_QUERY = 6


def mode_plan_scale_v1(out: str, target: int, batch: int, seen_file: str, markets: list[str]) -> int:
    """One scale-up batch: ~90% from measurement-word searches, ~10% newest
    first, never a listing already collected (seen_file: one id per line).

    Words rotate between batches so each word's result pool (Vinted stops at
    ~960 results per query) is used up gradually; within a query, pages are
    read until the cell's quota is filled with unseen listings or
    MAX_PAGES_PER_QUERY is reached.
    """
    seen = set()
    if seen_file and os.path.exists(seen_file):
        seen = {l.strip() for l in open(seen_file) if l.strip()}
    cells = [(mk, g) for mk in markets for g in GROUPS]
    q_kw = max(1, round(0.9 * target / len(cells)))
    q_rand = max(1, round(0.1 * target / len(cells)))
    queue, stats, taken = [], {}, set()
    for ci, (mk, g) in enumerate(cells):
        if ci == 0 or cells[ci - 1][0] != mk:
            s = session(mk)
        base = MARKETS[mk][0]
        words = SCALE_WORDS[mk]
        for arm, quota in (("keyword", q_kw), ("random", q_rand)):
            params = [("catalog[]", GROUPS[g])]
            word = None
            if arm == "keyword":
                word = words[(batch + ci) % len(words)]
                params += [("search_text", word), ("order", "relevance")]
            else:
                params += [("order", "newest_first")]
            got, pages = [], 0
            for page in range(1, MAX_PAGES_PER_QUERY + 1):
                r = PACE.get(s, base + "/catalog", params=params + [("page", page)])
                pages += 1
                if r is None or r.status_code != 200:
                    break
                cards = card_ids(r.text)
                if arm == "random":
                    cards = [c for c in cards if not c[2]]
                fresh = [c for c in cards if c[0] not in seen and c[0] not in taken]
                for c in fresh:
                    if len(got) < quota:
                        got.append(c)
                        taken.add(c[0])
                if len(got) >= quota or len(cards) < 20 or PACE.blocked:
                    break
            for iid, slug, promo in got:
                queue.append({"id": iid, "slug": slug, "market": mk, "group": g,
                              "catalog": GROUPS[g], "arm": arm, "promoted": promo,
                              "query": word, "batch": batch})
            stats[f"{mk}/{g}/{arm}"] = [len(got), pages]
            print(f"  {mk} {g:<11} {arm:<8} {word or '-':<9} took {len(got):>3}/{quota} in {pages} pages", flush=True)
            if PACE.blocked:
                break
        if PACE.blocked:
            print("  stopped: blocked", flush=True)
            break
    random.shuffle(queue)
    json.dump({"queue": queue, "stats": stats, "requests": PACE.count,
               "refused": PACE.refused, "batch": batch}, open(out, "w"))
    print(f"plan-scale batch {batch}: {len(queue)} listings ({len(seen)} already seen), "
          f"{PACE.count} requests, {PACE.refused} refused", flush=True)
    return 0


# --- scale planner v2 (2026-12-12): balance sub-categories, sizes and prices -------------
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SIZE_W = {"XXXS": 3.0, "XXS": 3.0, "XS": 2.0, "S": 1.0, "M": 0.6, "L": 1.0, "XL": 1.6,
          "XXL": 2.6, "XXXL": 3.0, "2XL": 2.6, "3XL": 3.0, "4XL": 3.0, "5XL": 3.0, "6XL": 3.0}
SIZE_RE = re.compile(r"\b(XXXS|XXS|XS|XXXL|XXL|XL|[2-6]XL|S|M|L)\b")
# Share of a batch per group (2026-12-12). Trousers/jeans listings give the
# waist + length pair half as often as tops give chest + length, so they get twice
# the share: about half of each batch.
GROUP_WEIGHT = {g: (2.0 if ("jeans" in g or "trousers" in g) else 1.0) for g in GROUPS}


def card_info(text: str) -> list[dict]:
    """Listing cards with the size/condition line and price shown on the card."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from vinted_steals import cards
    out = []
    for c in cards(text):
        m = re.search(r"/items/(\d+)-([^/?]+)", c.get("url") or "")
        if m:
            out.append({"id": m.group(1), "slug": m.group(2), "promoted": bool(c["promoted"]),
                        "line2": c.get("line2") or "", "price": c.get("price")})
    return out


def leaves_of(root: int) -> list[int]:
    cats = json.load(open(os.path.join(REPO, "data", "catalogs.json")))
    kids = {}
    for c in cats:
        kids.setdefault(c["parentId"], []).append(c["id"])
    out, stack = [], [root]
    while stack:
        x = stack.pop()
        ch = kids.get(x, [])
        if ch:
            stack.extend(ch)
        else:
            out.append(x)
    return sorted(out)


def card_weight(c: dict) -> float:
    m = SIZE_RE.search((c.get("line2") or "").upper())
    w = SIZE_W.get(m.group(1), 1.0) if m else 1.0
    p = c.get("price")
    if p is not None:
        w *= 0.7 if p < 5 else 1.0 if p < 20 else 1.6 if p < 50 else 2.2
    return w


def weighted_take(pool: list[dict], k: int) -> list[dict]:
    """k cards without replacement, favouring rare sizes and higher prices."""
    keyed = sorted(pool, key=lambda c: random.random() ** (1.0 / card_weight(c)), reverse=True)
    return keyed[:k]


def mode_plan_scale(out: str, target: int, batch: int, seen_file: str, markets: list[str]) -> int:
    """Scale batch, v2. Keyword arm per SUB-CATEGORY (leaf), a third of each group's
    leaves per batch (rotating, so every leaf is visited every 3 batches); random arm
    per parent group. Within a query, cards are picked favouring rare sizes and
    higher prices (both are on the card: no extra request). Quota a thin leaf cannot
    fill is moved to leaves with spare candidates already fetched.
    v2.1 (2026-12-12): the keyword quota is split per GROUP by GROUP_WEIGHT, then over
    the group's leaves (v2 split it per leaf, so groups with many leaves, like outerwear,
    took most of a batch and trousers fell from 33% to 22%)."""
    seen = set()
    if seen_file and os.path.exists(seen_file):
        seen = {l.strip() for l in open(seen_file) if l.strip()}
    chosen = {}
    for g, root in GROUPS.items():
        lv = leaves_of(root)
        pick = [x for i, x in enumerate(lv) if i % 3 == batch % 3] or [lv[batch % len(lv)]]
        chosen[g] = pick
    kw_cells = [(mk, g, leaf) for mk in markets for g in GROUPS for leaf in chosen[g]]
    rd_cells = [(mk, g) for mk in markets for g in GROUPS]
    kw_target = round(0.9 * target)
    wsum = sum(GROUP_WEIGHT[g] for g in GROUPS) * len(markets)
    q_cell = {(mk, g, leaf): max(1, -(-round(kw_target * GROUP_WEIGHT[g] / wsum) // len(chosen[g])))
              for mk, g, leaf in kw_cells}
    q_rand = max(1, round(0.1 * target / len(rd_cells)))
    queue, stats, taken, spare = [], {}, set(), []
    sessions = {}

    def sess(mk):
        if mk not in sessions:
            sessions[mk] = session(mk)
        return sessions[mk]

    def add(c, mk, g, leaf, arm, word):
        taken.add(c["id"])
        queue.append({"id": c["id"], "slug": c["slug"], "market": mk, "group": g, "catalog": leaf,
                      "arm": arm, "promoted": c["promoted"], "query": word, "batch": batch,
                      "card_line2": c["line2"], "card_price": c["price"]})

    for ci, (mk, g, leaf) in enumerate(kw_cells):
        if PACE.blocked:
            break
        q_kw = q_cell[(mk, g, leaf)]
        word = SCALE_WORDS[mk][(batch + ci) % len(SCALE_WORDS[mk])]
        params = [("catalog[]", leaf), ("search_text", word), ("order", "relevance")]
        pool, pages = [], 0
        for page in range(1, 4):
            r = PACE.get(sess(mk), MARKETS[mk][0] + "/catalog", params=params + [("page", page)])
            pages += 1
            if r is None or r.status_code != 200:
                break
            cards = card_info(r.text)
            pool += [c for c in cards if c["id"] not in seen and c["id"] not in taken
                     and c["id"] not in {x["id"] for x in pool}]
            if len(pool) >= 2 * q_kw or len(cards) < 20:
                break
        got = weighted_take(pool, q_kw)
        for c in got:
            add(c, mk, g, leaf, "keyword", word)
        spare += [(c, mk, g, leaf, word) for c in pool if c["id"] not in taken]
        stats[f"{mk}/{g}/{leaf}"] = [len(got), len(pool), pages]
        print(f"  {mk} {g:<11} {leaf:>5} {word:<9} took {len(got):>3}/{q_kw} (pool {len(pool)}, {pages} p)", flush=True)

    short = kw_target - sum(1 for q in queue if q["arm"] == "keyword")
    if short > 0 and spare:
        random.shuffle(spare)
        extra = sorted(spare, key=lambda t: random.random() ** (1.0 / (card_weight(t[0]) * GROUP_WEIGHT[t[2]])),
                       reverse=True)
        n = 0
        for c, mk, g, leaf, word in extra:
            if n >= short:
                break
            if c["id"] not in taken:
                add(c, mk, g, leaf, "keyword", word)
                n += 1
        print(f"  moved {n} of {short} unfilled slots to leaves with spare candidates", flush=True)

    for mk, g in rd_cells:
        if PACE.blocked:
            break
        r = PACE.get(sess(mk), MARKETS[mk][0] + "/catalog",
                     params=[("catalog[]", GROUPS[g]), ("order", "newest_first")])
        if r is None or r.status_code != 200:
            continue
        pool = [c for c in card_info(r.text) if not c["promoted"] and c["id"] not in seen and c["id"] not in taken]
        for c in random.sample(pool, min(q_rand, len(pool))):
            add(c, mk, g, GROUPS[g], "random", None)

    random.shuffle(queue)
    json.dump({"queue": queue, "stats": stats, "requests": PACE.count, "refused": PACE.refused,
               "batch": batch, "leaves": chosen}, open(out, "w"))
    print(f"plan-scale v2 batch {batch}: {len(queue)} listings over {len(kw_cells)} leaf cells "
          f"({len(seen)} already seen), {PACE.count} requests, {PACE.refused} refused", flush=True)
    return 0


def _json_after(t: str, key: str):
    m = re.search(r'"' + key + r'":', t)
    if not m:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(t, m.end())
        return obj
    except ValueError:
        return None


def _attributes(t: str) -> dict:
    """The attribute blocks: {"code":"brand"|"size"|"size_familiar"|"status"|
    "color"|"material"|"upload_date","data":{"id":..,"title":..,"value":..}}.
    Checked on IT, DE and FR pages (probe 2026-12-10)."""
    out, dec = {}, json.JSONDecoder()
    for m in re.finditer(r'\{"code":"([a-z_]+)","data":\{', t):
        if m.group(1) in out:
            continue
        try:
            obj, _ = dec.raw_decode(t, m.start())
        except ValueError:
            continue
        d = obj.get("data") or {}
        out[m.group(1)] = {"value": d.get("value"), "id": d.get("id")}
    return out


def parse_item(raw: str) -> dict:
    """Listing fields from an item page. The FIRST "photos":[ array is the
    listing's own; later ones belong to the seller's other items. Photos are
    served at most 800 px on the long side (f800); width/height are the
    uploaded original's."""
    t = raw.replace('\\"', '"')
    photos = []
    arr = _json_after(t, "photos")
    if isinstance(arr, list):
        for p in arr:
            if isinstance(p, dict) and p.get("url"):
                photos.append({"url": p["url"], "w": p.get("width"), "h": p.get("height"),
                               "main": p.get("is_main")})
    desc = None
    m = re.search(r'"description":"((?:[^"\\]|\\.){0,6000})"', t)
    if m:
        try:
            desc = json.loads('"' + m.group(1) + '"')
        except ValueError:
            desc = m.group(1)
    m = re.search(r'<meta\s+property="og:title"\s+content="([^"]*)"', raw)
    title = htmllib.unescape(m.group(1)) if m else None

    mm = re.search(r'"catalog_id":"?(\d+)', t)
    catalog_id = int(mm.group(1)) if mm else None
    mm = re.search(r'"price":\{"amount":"([\d.]+)","currency_code":"([A-Z]{3})"', t)
    price = (float(mm.group(1)), mm.group(2)) if mm else (None, None)
    mm = re.search(r'"sellerId":(\d+)', t) or re.search(r'"seller_id":"(\d+)"', t)
    # Never the raw id: a salted hash is enough to split by seller.
    seller = hashlib.sha256((SALT + ":" + mm.group(1)).encode()).hexdigest()[:16] if mm else None
    a = _attributes(t)
    size = (a.get("size") or a.get("size_familiar") or {}).get("value")
    return {"title": title, "description": desc, "photos": photos[:20],
            "catalog_id": catalog_id, "price": price[0], "currency": price[1],
            "brand": (a.get("brand") or {}).get("value"), "brand_id": (a.get("brand") or {}).get("id"),
            "size": size, "condition": (a.get("status") or {}).get("value"),
            "color": (a.get("color") or {}).get("value"),
            "material": (a.get("material") or {}).get("value"),
            "uploaded": (a.get("upload_date") or {}).get("value"),
            "seller": seller}


def mode_pages(queue_file: str, shard: int, shards: int, out: str) -> int:
    q = json.load(open(queue_file))["queue"]
    mine = [x for i, x in enumerate(q) if i % shards == shard]
    deadline = time.time() + BUDGET_MIN * 60
    sessions, done, fails = {}, 0, {}
    with open(out, "w") as f:
        for x in mine:
            if time.time() > deadline or PACE.blocked:
                print(f"  stopped ({'blocked' if PACE.blocked else 'time'}): {len(mine) - done} left", flush=True)
                break
            mk = x["market"]
            if mk not in sessions:
                sessions[mk] = session(mk)
            r = PACE.get(sessions[mk], f"{MARKETS[mk][0]}/items/{x['id']}-{x['slug']}")
            done += 1
            st = None if r is None else r.status_code
            if st != 200:
                fails[str(st)] = fails.get(str(st), 0) + 1
                f.write(json.dumps({**x, "status": st}) + "\n")
                continue
            rec = {**x, "status": 200, "fetched_at": int(time.time()), **parse_item(r.text)}
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if done % 100 == 0:
                print(f"  {done}/{len(mine)} pages, {PACE.refused} refused", flush=True)
    print(f"pages shard {shard}: {done}/{len(mine)} fetched, failures {fails}, "
          f"{PACE.count} requests, {PACE.refused} refused", flush=True)
    return 0


def mode_photos(pages_dir: str, shard: int, shards: int, out: str) -> int:
    recs = []
    for fn in sorted(os.listdir(pages_dir)):
        if fn.endswith(".jsonl"):
            recs += [json.loads(l) for l in open(os.path.join(pages_dir, fn))]
    recs = [r for r in recs if r.get("status") == 200]
    mine = [r for i, r in enumerate(recs) if i % shards == shard]
    s = requests.Session()
    s.headers.update({"User-Agent": UA})
    n_ok = n_bad = 0
    for r in mine:
        d = os.path.join(out, str(r["id"]))
        os.makedirs(d, exist_ok=True)
        for k, p in enumerate(r.get("photos") or []):
            url = p.get("url")
            time.sleep(random.uniform(*CDN_GAP))
            try:
                resp = s.get(url, timeout=40)
            except requests.RequestException:
                resp = None
            if resp is None or resp.status_code != 200 or not resp.content:
                n_bad += 1
                continue
            ext = ".webp" if ".webp" in url.split("?")[0] else ".jpg"
            open(os.path.join(d, f"{k:02d}{ext}"), "wb").write(resp.content)
            n_ok += 1
    print(f"photos shard {shard}: {len(mine)} listings, {n_ok} photos, {n_bad} failed", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True, choices=["plan", "plan-scale", "pages", "photos"])
    ap.add_argument("--target", type=int, default=2500)
    ap.add_argument("--batch", type=int, default=1)
    ap.add_argument("--seen")
    ap.add_argument("--out", required=True)
    ap.add_argument("--queue")
    ap.add_argument("--pages")
    ap.add_argument("--shard", type=int, default=0)
    ap.add_argument("--shards", type=int, default=1)
    ap.add_argument("--per-cell", type=int, default=28)
    ap.add_argument("--markets", default="it,de,fr")
    a = ap.parse_args()
    if a.mode == "plan":
        return mode_plan(a.out, a.per_cell, a.markets.split(","))
    if a.mode == "plan-scale":
        return mode_plan_scale(a.out, a.target, a.batch, a.seen, a.markets.split(","))
    if a.mode == "pages":
        return mode_pages(a.queue, a.shard, a.shards, a.out)
    return mode_photos(a.pages, a.shard, a.shards, a.out)


if __name__ == "__main__":
    sys.exit(main())
