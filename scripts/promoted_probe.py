"""One-off check: are promoted listings invisible to the shoe tracker?

The tracker reads newest-first catalog pages and skips promoted cards
(isPromoted / search_promoted_items), assuming each is a copy of a listing
that also appears in its organic place. coverage_probe found 650 promoted
cards on brand-id pages, 624 of them never among the organic results read.

For each brand x shoe category this reads pages 1-3 of the tracker's own
query and records every promoted card. Then, for a sample spread across
brands, it reads:
  - the item page: brand_id, catalog_id, upload age, live or not - is it
    really one of our brands in a shoe category, and how new is it?
  - the same query narrowed to the listing's exact price, newest first:
    does it show up organically there (only displaced on the big pages) or
    only ever as promoted?

Writes promoted_probe.json and prints a summary.
"""
from __future__ import annotations

import collections
import json
import math
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vinted_track as vt                                  # noqa: E402
import coverage_probe as cp                                 # noqa: E402

SAMPLE = int(os.environ.get("PP_SAMPLE", "60"))


def main() -> int:
    brands = json.load(open(vt.SHOE_BRANDS))
    cats = json.load(open(os.path.join(vt.REPO, "data", "catalogs.json")))
    tree = {r: cp.subtree(cats, int(r)) for r in vt.ROOTS}
    s = vt.session()
    promos, per_unit = [], {}
    for b, ids in brands.items():
        for root in vt.ROOTS:
            q = [("catalog[]", root)] + [("brand_ids[]", x) for x in ids] + [("order", "newest_first")]
            org, pro, floor = set(), [], None
            for p in (1, 2, 3):
                cs = cp.page(s, q + [("page", p)])
                if cs is None:
                    break
                o = sorted((c["id"] for c in cs if not c["promoted"]), reverse=True)
                org |= set(o)
                pro += [{**{k: c.get(k) for k in ("id", "url", "price", "title", "brand")},
                         "unit_brand": b, "root": root, "page": p, "slot": i}
                        for i, c in enumerate(cs) if c["promoted"]]
                if len(o) < 48:
                    floor = 0
                    break
                floor = o[len(o) // 2]
            seen = set()
            for x in pro:
                x["organic_here"] = x["id"] in org
                x["above_floor"] = floor is not None and x["id"] >= floor
                if x["id"] not in seen:
                    seen.add(x["id"])
                    promos.append(x)
            per_unit[f"{b}|{root}"] = {"organic": len(org), "promoted_cards": len(pro),
                                       "promoted_unique": len(seen)}
            print(f"  {b:<20} {root:>5}  organic {len(org):>3}, promoted cards {len(pro):>3} "
                  f"({len(seen)} unique, {sum(1 for x in pro if x['organic_here'])} also organic)",
                  flush=True)
            if vt.PACE.blocked or vt.PACE.spent:
                break
        if vt.PACE.blocked or vt.PACE.spent:
            break

    # sample across brands
    by = collections.defaultdict(list)
    for x in promos:
        if not x["organic_here"]:
            by[x["unit_brand"]].append(x)
    sample = []
    while len(sample) < SAMPLE and any(by.values()):
        for b in list(by):
            if by[b] and len(sample) < SAMPLE:
                sample.append(by[b].pop(0))
    for x in sample:
        if vt.PACE.blocked or vt.PACE.spent:
            break
        r = vt.get(s, f"https://www.vinted.it{x['url']}")
        if r is None or r.status_code != 200:
            x["state"] = "error" if r is None else f"http_{r.status_code}"
            continue
        t = r.text.replace('\\"', '"')

        def num(key):
            m = re.search(r'"' + key + r'":"?(\d+)', t)
            return int(m.group(1)) if m else None
        can = re.search(r'"can_buy":(true|false)', t)
        d = {"state": "live" if can and can.group(1) == "true" else
             ("sold_or_reserved" if can else "gone"),
             "brand_id": num("brand_id"), "catalog_id": num("catalog_id")}
        x.update(d)
        x["age_days"] = vt.parse_age_days(r.text)
        x["our_brand"] = d.get("brand_id") in {int(i) for i in brands[x["unit_brand"]]}
        x["in_category"] = d.get("catalog_id") in tree[x["root"]]
        # does it appear organically when the query is narrowed to its price?
        if x["price"]:
            q = [("catalog[]", x["root"])] + [("brand_ids[]", i) for i in brands[x["unit_brand"]]] + \
                [("order", "newest_first")] + vt.price_params(math.floor(x["price"]), math.ceil(x["price"]))
            found_org = found_pro = False
            for p in (1, 2):
                cs = cp.page(s, q + [("page", p)])
                if not cs:
                    break
                found_org |= any(c["id"] == x["id"] and not c["promoted"] for c in cs)
                found_pro |= any(c["id"] == x["id"] and c["promoted"] for c in cs)
                if found_org or len(cs) < 48:
                    break
            x["organic_at_its_price"] = found_org
            x["promoted_at_its_price"] = found_pro
        print(f"    {x['unit_brand']:<20} {x['root']:>5} {x['id']}  brand_id {x.get('brand_id')} "
              f"ours={x['our_brand']} shoe_cat={x['in_category']} {x.get('state')} "
              f"age {x.get('age_days')}d  organic at its price: {x.get('organic_at_its_price')}",
              flush=True)

    done = [x for x in sample if "our_brand" in x]
    ours = [x for x in done if x["our_brand"] and x["in_category"]]
    print(f"\npromoted listings (unique): {len(promos)}, never organic on pages 1-3: "
          f"{sum(1 for x in promos if not x['organic_here'])}", flush=True)
    print(f"sampled {len(done)}: our brand + shoe category {len(ours)}; "
          f"of those organic at their own price {sum(1 for x in ours if x.get('organic_at_its_price'))}, "
          f"only promoted {sum(1 for x in ours if not x.get('organic_at_its_price'))}", flush=True)
    ages = sorted(x["age_days"] for x in ours if x.get("age_days") is not None)
    if ages:
        print(f"age of those (days): min {ages[0]}, median {ages[len(ages)//2]}, max {ages[-1]}, "
              f"<=7d {sum(a <= 7 for a in ages)}", flush=True)
    json.dump({"units": per_unit, "promos": promos, "sample": sample,
               "requests": vt.PACE.count}, open("promoted_probe.json", "w"), indent=1)
    print(f"{vt.PACE.count} requests", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
