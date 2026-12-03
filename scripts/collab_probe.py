"""One-off: which other Vinted brand ids carry our ten brands' shoes?

Collaborations ("Jordan x Dior", "adidas x Gucci") and sub-lines get their own
brand id on Vinted, so the shoe tracker's brand-id search never sees them.
Vinted's brand-search API is gone (404), so this finds them from catalog pages:

  A. text search for each brand's name in each shoe category, newest first,
     three pages: recent listings whose brand label contains the name;
  B. text search for brand + known collaborator ("adidas gucci"), relevance
     order, one page, all categories: older and rarer collaborations;
  C. one item page per distinct brand label found -> its brand_id
     (labels on our own ids, and brand_id 1 = hand-typed, are dropped);
  D. for each new brand id, the tracker's own query per shoe category,
     newest first, page 1: how many shoes it holds and their ids (dated
     later with the id clock).

Writes collab_probe.json and prints a summary. Manual workflow only.
"""
from __future__ import annotations

import collections
import json
import os
import re
import sys
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vinted_track as vt                     # noqa: E402  pacing, session
from vinted_steals import cards               # noqa: E402
from coverage_probe import page, item         # noqa: E402

TOKENS = {"Gucci": ["gucci"], "Chanel": ["chanel"], "Hermes": ["hermes"],
          "Christian Louboutin": ["louboutin"], "Dior": ["dior"], "Prada": ["prada"],
          "Saint Laurent": ["saint laurent", "ysl", "yves saint"],
          "Valentino": ["valentino"], "Golden Goose": ["golden goose", "ggdb"],
          "Bottega Veneta": ["bottega"]}
TEXT_A = ["gucci", "chanel", "hermes", "louboutin", "dior", "prada", "saint laurent",
          "ysl", "valentino", "golden goose", "bottega veneta"]
PAIRS = {
    "Dior": ["jordan", "nike", "birkenstock", "travis scott", "cactus jack", "sacai",
             "stussy", "kaws", "stone island", "converse", "adidas", "vans"],
    "Gucci": ["adidas", "balenciaga", "north face", "palace", "disney", "dapper dan",
              "nike", "vans", "converse", "doraemon"],
    "Prada": ["adidas", "linea rossa", "luna rossa", "sport", "nike", "re-nylon"],
    "Chanel": ["pharrell", "adidas", "nike", "converse"],
    "Hermes": ["nike", "adidas", "apple"],
    "Christian Louboutin": ["disney", "nike", "adidas", "star wars"],
    "Saint Laurent": ["vans", "nike", "birkenstock", "rive gauche", "adidas"],
    "Valentino": ["birkenstock", "undercover", "nike", "adidas", "garavani x"],
    "Golden Goose": ["dr martens", "nike", "adidas", "x"],
    "Bottega Veneta": ["nike", "adidas", "x"],
}
MARK = re.compile(r"\s(x|×|&|for|by|\+)\s|×", re.I)
MAX_ITEMS = int(os.environ.get("CB_MAX_ITEMS", "80"))
MAX_IDS = int(os.environ.get("CB_MAX_IDS", "40"))


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", s.lower()).strip()


def ours(label: str) -> list:
    n = norm(label)
    return [b for b, ts in TOKENS.items() if any(t in n for t in ts)]


def stop() -> bool:
    return vt.PACE.blocked or vt.PACE.spent


def main() -> int:
    brands = json.load(open(vt.SHOE_BRANDS))
    known = {int(x) for ids in brands.values() for x in ids}
    s = vt.session()
    labels = collections.defaultdict(lambda: {"n": 0, "ex": None, "how": set()})

    def take(cs, how):
        for c in cs:
            lab = c.get("brand") or ""
            if ours(lab):
                d = labels[lab]
                d["n"] += 1
                d["how"].add(how)
                if d["ex"] is None:
                    d["ex"] = {"id": c["id"], "url": c["url"]}

    # A - recent listings per shoe category
    for q in TEXT_A:
        for root in vt.ROOTS:
            for p in (1, 2, 3):
                cs = page(s, [("catalog[]", root), ("search_text", q),
                              ("order", "newest_first"), ("page", p)])
                if not cs:
                    break
                take(cs, "A")
                if len(cs) < 48:
                    break
            if stop():
                break
        print(f"  A {q:<15} labels so far {len(labels)}", flush=True)
        if stop():
            break
    # B - brand + collaborator, relevance, all categories
    for b, others in PAIRS.items():
        for o in others:
            if stop():
                break
            q = f"{o} {TOKENS[b][0]}"
            cs = page(s, [("search_text", q), ("page", 1)])
            if cs:
                take(cs, "B")
        print(f"  B {b:<20} labels so far {len(labels)}", flush=True)

    # C - brand id per label; collaborations (x, &, for ...) first, then by count
    order = sorted(labels, key=lambda l: (not MARK.search(l), -labels[l]["n"]))
    found = {}
    for lab in order[:MAX_ITEMS]:
        if stop():
            break
        ex = labels[lab]["ex"]
        d = item(s, ex["id"], ex["url"])
        bid = d.get("brand_id")
        labels[lab]["brand_id"] = bid
        if bid and bid != 1 and bid not in known:
            found.setdefault(bid, {"labels": [], "ours": set()})
            found[bid]["labels"].append(lab)
            found[bid]["ours"].update(ours(lab))
    print(f"\nlabels containing one of our names: {len(labels)}, item pages read: "
          f"{sum(1 for l in labels.values() if 'brand_id' in l)}, new brand ids: {len(found)}",
          flush=True)

    # D - shoes under each new brand id
    ranked = sorted(found, key=lambda b: -sum(labels[l]["n"] for l in found[b]["labels"]))
    for bid in ranked[:MAX_IDS]:
        if stop():
            break
        f = found[bid]
        f["roots"] = {}
        for root in vt.ROOTS:
            cs = page(s, [("catalog[]", root), ("brand_ids[]", bid),
                          ("order", "newest_first"), ("page", 1)])
            if cs is None:
                continue
            f["roots"][root] = sorted({c["id"] for c in cs if not c["promoted"]}, reverse=True)
        shoes = sum(len(v) for v in f["roots"].values())
        print(f"  {bid:>9}  {' / '.join(f['labels'])[:60]:<60} ours={sorted(f['ours'])} "
              f"shoes(page 1, 4 cats)={shoes}", flush=True)

    out = {"labels": {l: {**v, "how": sorted(v["how"])} for l, v in labels.items()},
           "found": {str(b): {**v, "ours": sorted(v["ours"])} for b, v in found.items()},
           "requests": vt.PACE.count}
    json.dump(out, open("collab_probe.json", "w"), indent=1)
    print(f"{vt.PACE.count} requests", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
