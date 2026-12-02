"""One-off check: does brand-id search miss shoes that a text search finds?

For each brand x shoe category, newest first:
  1. text search for the brand's name (two pages, ~190 newest matches);
  2. the tracker's own query (brand ids + category) over the same id span;
  3. every listing the text search found inside that span but the brand-id
     query did not gets its item page read: its real brand_id and catalog_id
     say WHY it was missed (another brand id, another category, or sold in
     between the two requests).

Also counts promoted cards on the brand-id pages and whether each promoted
listing also appears organically: the tracker skips promoted cards, which is
only safe if they are copies.

Writes coverage_probe.json (the gaps, for reading) and prints a summary.
"""
from __future__ import annotations

import collections
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vinted_track as vt                     # noqa: E402  pacing, session
from vinted_steals import cards               # noqa: E402

TEXT = {"Gucci": "gucci", "Chanel": "chanel", "Hermes": "hermes",
        "Christian Louboutin": "louboutin", "Dior": "dior", "Prada": "prada",
        "Saint Laurent": "saint laurent", "Valentino": "valentino garavani",
        "Golden Goose": "golden goose", "Bottega Veneta": "bottega veneta"}
MAX_ITEMS = int(os.environ.get("CP_MAX_ITEMS", "90"))


def subtree(cats: list, root: int) -> set:
    kids = collections.defaultdict(list)
    for c in cats:
        kids[c["parentId"]].append(c["id"])
    out, st = set(), [root]
    while st:
        x = st.pop()
        out.add(x)
        st += kids[x]
    return out


def page(s, params):
    r = vt.get(s, "https://www.vinted.it/catalog", params=params)
    if r is None or r.status_code != 200:
        return None
    return cards(r.text)


def item(s, iid, url):
    r = vt.get(s, f"https://www.vinted.it{url}")
    if r is None:
        return {"state": "error"}
    if r.status_code in (404, 410):
        return {"state": "deleted"}
    if r.status_code != 200:
        return {"state": f"http_{r.status_code}"}
    t = r.text.replace('\\"', '"')

    def num(key):
        m = re.search(r'"' + key + r'":"?(\d+)', t)
        return int(m.group(1)) if m else None
    can = re.search(r'"can_buy":(true|false)', t)
    return {"state": "live" if can and can.group(1) == "true" else
            ("sold_or_reserved" if can else "gone"),
            "brand_id": num("brand_id"), "catalog_id": num("catalog_id")}


def main() -> int:
    brands = json.load(open(vt.SHOE_BRANDS))
    cats = json.load(open(os.path.join(vt.REPO, "data", "catalogs.json")))
    tree = {r: subtree(cats, int(r)) for r in vt.ROOTS}
    title = {c["id"]: c["title"] for c in cats}
    s = vt.session()
    report, gaps = {}, []
    promo_total = promo_only = 0
    for b, ids in brands.items():
        for root in vt.ROOTS:
            txt = []
            for p in (1, 2):
                cs = page(s, [("catalog[]", root), ("search_text", TEXT[b]),
                              ("order", "newest_first"), ("page", p)])
                if not cs:
                    break
                txt += [c for c in cs if not c["promoted"]]
                if len(cs) < 48:
                    break
            if not txt:
                report[f"{b}|{root}"] = {"text": 0}
                continue
            lo = min(c["id"] for c in txt)
            got, promo, floor = set(), set(), None
            for p in range(1, 11):
                cs = page(s, [("catalog[]", root)] + [("brand_ids[]", x) for x in ids] +
                          [("order", "newest_first"), ("page", p)])
                if cs is None:
                    break
                org = sorted((c["id"] for c in cs if not c["promoted"]), reverse=True)
                got |= set(org)
                promo |= {c["id"] for c in cs if c["promoted"]}
                if len(org) < 48:
                    floor = 0
                    break
                floor = org[len(org) // 2]
                if floor < lo:
                    break
            if floor is None:
                continue
            span_lo = max(lo, floor)
            inside = [c for c in txt if c["id"] >= span_lo]
            miss = [c for c in inside if c["id"] not in got and c["id"] not in promo]
            promo_total += len(promo)
            # A promoted copy of an OLD listing has its organic place further
            # down; only a young one that never shows organically is a miss.
            young_only = {x for x in promo - got if x >= span_lo}
            promo_only += len(young_only)
            report[f"{b}|{root}"] = {"text_in_span": len(inside), "missed": len(miss),
                                     "brand_id_pages_floor": floor,
                                     "promoted": len(promo), "promoted_young_not_organic": len(young_only)}
            for c in miss:
                gaps.append({"brand": b, "root": root, "id": c["id"], "url": c["url"],
                             "brand_line": c.get("brand"), "title": c.get("title"),
                             "price": c.get("price")})
            print(f"  {b:<20} {root:>5}  text {len(inside):>3} in span, "
                  f"missed by brand id {len(miss):>3}, promoted {len(promo)} "
                  f"({len(young_only)} young and never organic)", flush=True)
            if vt.PACE.blocked or vt.PACE.spent:
                print("STOPPED - blocked or out of budget", flush=True)
                break
        if vt.PACE.blocked or vt.PACE.spent:
            break

    # Why was each one missed? Read its page - a sample dealt evenly across
    # brands, so one big brand cannot use up the whole allowance.
    by = collections.defaultdict(list)
    for g in gaps:
        by[g["brand"]].append(g)
    sample = []
    while len(sample) < MAX_ITEMS and any(by.values()):
        for b in list(by):
            if by[b] and len(sample) < MAX_ITEMS:
                sample.append(by[b].pop(0))
    why = collections.Counter()
    for g in sample:
        if vt.PACE.blocked or vt.PACE.spent:
            break
        d = item(s, g["id"], g["url"])
        g.update(d)
        ours = d.get("brand_id") in {int(x) for x in brands[g["brand"]]}
        incat = d.get("catalog_id") in tree[g["root"]]
        if d["state"] != "live":
            g["why"] = f"not live now ({d['state']})"
        elif not ours:
            g["why"] = f"other brand id {d.get('brand_id')}"
        elif not incat:
            g["why"] = f"other category {d.get('catalog_id')} {title.get(d.get('catalog_id'), '')}"
        else:
            g["why"] = "OUR brand id and category - should have been found"
        why[g["why"].split(" (")[0] if g["why"].startswith("not live") else
            ("other brand id" if g["why"].startswith("other brand") else
             ("other category" if g["why"].startswith("other cat") else g["why"]))] += 1

    tot_in = sum(v.get("text_in_span", 0) for v in report.values())
    tot_miss = sum(v.get("missed", 0) for v in report.values())
    print(f"\ntext matches inside the brand-id span: {tot_in}, not found by brand id: "
          f"{tot_miss} ({100 * tot_miss / max(1, tot_in):.1f}%)", flush=True)
    print(f"promoted cards on brand-id pages: {promo_total}, young and never organic: {promo_only}",
          flush=True)
    print("why missed (item pages read):", dict(why), flush=True)
    bid = collections.Counter((g["brand"], g.get("brand_id"), g.get("brand_line"))
                              for g in gaps if str(g.get("why", "")).startswith("other brand"))
    for (b, x, line), n in bid.most_common(25):
        print(f"  {b:<20} brand_id {x}  shown as {line!r}: {n}", flush=True)
    json.dump({"report": report, "gaps": gaps, "why": why,
               "requests": vt.PACE.count}, open("coverage_probe.json", "w"), indent=1)
    print(f"{vt.PACE.count} requests", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
