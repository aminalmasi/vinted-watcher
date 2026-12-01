"""Live shoe STOCK per brand x category (all ages), by price-band bisection.

Not used by the tracker: its bands are sized by listings under the age limit
and size themselves (vinted_track.split_bands). Sizing by total stock, as
below, gives ~10x too many bands - Gucci women's shoes alone is ~95k live
listings, ~85% of them older than 60 days. Kept as a stock counter.

Discovery searches each brand (by its Vinted brand ids) in each shoe category,
one price band at a time, and must read a band to the end: Vinted serves at
most 960 results of any search, so a band holding more hides the rest. This
splits every brand x category into bands of under TARGET live listings, by
asking only page one of each range - its reported total (exact below 960,
"960" meaning 960 or more) and its 96 prices, which say where to cut.

TARGET leaves room to grow; the tracker splits a band itself when one fills.

Writes data/shoe_bands.json: {brand: {category: [edge, ..., null]}}, edges in
EUR, a band being [edge_i, edge_i+1] (both ends inclusive on Vinted's side,
so a price on an edge is seen twice and deduplicated). Plus "_counts" with
each band's total, which is the live stock of shoes per brand.
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vinted_track as vt                     # noqa: E402  pacing, session
from vinted_steals import cards               # noqa: E402  card parser

TARGET = int(os.environ.get("SB_TARGET", "700"))
OUT = os.path.join(vt.REPO, os.environ.get("SB_OUT", "data/shoe_bands.json"))


def total(html: str) -> int | None:
    m = re.search(r'\\?"total_entries\\?":(\d+)', html)
    return int(m.group(1)) if m else None


def page_one(s, ids, root, lo, hi):
    par = [("catalog[]", root)] + [("brand_ids[]", b) for b in ids] + \
        [("order", "newest_first")] + vt.price_params(lo, hi)
    r = vt.get(s, "https://www.vinted.it/catalog", params=par)
    if r is None or r.status_code != 200:
        return None, []
    cs = [c for c in cards(r.text) if not c["promoted"]]
    n = total(r.text)
    return (n if n is not None else len(cs)), [c["price"] for c in cs if c["price"]]


def cuts(lo, hi, prices, k):
    """k-1 cut points inside (lo, hi) at the sample's quantiles."""
    xs = sorted(p for p in prices if p > lo and (hi is None or p < hi))
    if not xs:
        return []
    out = []
    for j in range(1, k):
        c = int(round(xs[min(len(xs) - 1, len(xs) * j // k)]))
        if c > lo and (hi is None or c < hi) and c not in out:
            out.append(c)
    return sorted(out)


def calibrate(s, ids, root, lo=0, hi=None, depth=0) -> list:
    n, prices = page_one(s, ids, root, lo, hi)
    if n is None:
        return [(lo, hi, None)]
    if n < TARGET or depth >= 8:
        return [(lo, hi, n)]
    k = 3 if n >= 960 else math.ceil(n / TARGET)
    cs = cuts(lo, hi, prices, k)
    if not cs and hi is None:
        cs = [int(max(prices or [lo]) + 1)] if prices else []
    if not cs:
        return [(lo, hi, n)]                 # one price, cannot split further
    edges = [lo] + cs + [hi]
    out = []
    for a, b in zip(edges, edges[1:]):
        out += calibrate(s, ids, root, a, b, depth + 1)
        if vt.PACE.blocked or vt.PACE.spent:
            break
    return out


def main() -> int:
    brands = json.load(open(vt.SHOE_BRANDS))
    s = vt.session()
    res, counts = {}, {}
    t0 = time.time()
    for brand, ids in brands.items():
        res[brand], counts[brand] = {}, {}
        for root in vt.ROOTS:
            bands = calibrate(s, ids, root)
            res[brand][root] = [b[0] for b in bands] + [None]
            counts[brand][root] = [b[2] for b in bands]
            known = [c for c in counts[brand][root] if c is not None]
            print(f"  {brand:<20} {root:>5}  {len(bands):>2} bands  "
                  f"{sum(known):>6} listings  ({vt.PACE.count} requests)", flush=True)
            if vt.PACE.blocked or vt.PACE.spent:
                print("STOPPED - blocked or out of budget; nothing written", flush=True)
                return 1
    res["_counts"] = counts
    res["_at"] = int(time.time())
    json.dump(res, open(OUT, "w"), indent=1)
    allc = [c for b in counts.values() for r in b.values() for c in r if c is not None]
    print(f"done: {len(allc)} bands, {sum(allc):,} live shoe listings, "
          f"{vt.PACE.count} requests, {(time.time()-t0)/60:.0f} min", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
