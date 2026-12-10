"""Garment-measure golden tier G1: vintage shops that measure every one-off item.

Runs on GitHub Actions. Reads a shop's public Shopify product feed
(/products.json, robots.txt checked), keeps every product, flags the ones that
carry garment measurements, and downloads the photos of up to N measured
clothing products from the shop's CDN.

Where each shop keeps its measurements (probe 2026-12-10):
  rokit   tags  ATT|Chest|34 (= pit-to-pit x 2, inches), ATT|Length|, ATT|Sleeve|,
                ATT|Waist|, ATT|Inside leg|, ATT|Size adults|
  taros   body  "MEASUREMENTS (laid flat) Pit to pit: 35-46cm  Length: 53cm
                 Arm length from pit: 46cm  Tag Size: 36"
  frankie body  "Size on tag: XL | Pit to Pit: 20" | Length: 27""
  wyco    body  "Pit 24.5inch ..." (vintage tees only; WyCo's own merch has none)
Parsing into the dataset format happens on the cluster from the raw feed;
the flag here only decides which products get photos.

Output dir: feed.jsonl (every product, raw), photos/<product_id>/<n>.jpg,
summary.json. The workflow seals it before upload.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import random
import re
import sys
import time
import urllib.robotparser

import requests

SHOPS = {
    "rokit": "https://www.rokit.co.uk",
    "taros": "https://www.taros-wish.com",
    "frankie": "https://frankiecollective.ca",
    "wyco": "https://wycovintage.com",
}
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
FEED_GAP = (3.0, 5.0)
CDN_GAP = (0.2, 0.5)
MEAS_TAG = re.compile(r"^ATT\|(Chest|Length|Sleeve|Waist|Inside leg)\|", re.I)
MEAS_TXT = re.compile(r"(pit\s*to\s*pit|p2p|\bpit\b|chest|length|waist|inseam|inside leg|sleeve)"
                      r"[^0-9<]{0,30}\d{1,3}(?:[.,]\d)?\s*(?:-\s*\d{1,3}(?:[.,]\d)?\s*)?(?:cm|\"|”|in\b|inch)", re.I)
NOT_CLOTHING = re.compile(r"ring|necklace|bracelet|earring|chain|bag|hat|cap|beanie|sunglass|wallet|"
                          r"shoe|trainer|boot|sneaker|jewel|belt|scarf|sock|gift|card", re.I)


def has_measurements(p: dict) -> bool:
    if any(MEAS_TAG.match(t) for t in p.get("tags") or []):
        return True
    body = html.unescape(re.sub(r"<[^>]+>", " ", p.get("body_html") or ""))
    return len(MEAS_TXT.findall(body)) >= 1


def is_clothing(p: dict) -> bool:
    kind = " ".join([p.get("product_type") or "", p.get("title") or ""])
    return not NOT_CLOTHING.search(kind)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shop", required=True, choices=list(SHOPS))
    ap.add_argument("--out", required=True)
    ap.add_argument("--max-pages", type=int, default=60)
    ap.add_argument("--max-photo-products", type=int, default=300)
    a = ap.parse_args()
    base = SHOPS[a.shop]
    os.makedirs(os.path.join(a.out, "photos"), exist_ok=True)
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept": "application/json,*/*;q=0.8"})

    rp = urllib.robotparser.RobotFileParser()
    r = s.get(base + "/robots.txt", timeout=30)
    rp.parse(r.text.splitlines() if r.status_code == 200 else [])
    if not rp.can_fetch("*", base + "/products.json"):
        print(f"{a.shop}: robots.txt disallows /products.json - stopping", flush=True)
        return 0

    n_products, flagged = 0, []
    with open(os.path.join(a.out, "feed.jsonl"), "w") as f:
        for page in range(1, a.max_pages + 1):
            time.sleep(random.uniform(*FEED_GAP))
            r = s.get(base + "/products.json", params={"limit": 250, "page": page}, timeout=60)
            if r.status_code != 200:
                print(f"  page {page}: HTTP {r.status_code} - stopping", flush=True)
                break
            ps = r.json().get("products") or []
            if not ps:
                break
            for p in ps:
                f.write(json.dumps(p, ensure_ascii=False) + "\n")
                n_products += 1
                if is_clothing(p) and has_measurements(p):
                    flagged.append(p)
            print(f"  page {page}: {len(ps)} products, {len(flagged)} measured clothing so far", flush=True)

    random.seed(0)
    pick = flagged if len(flagged) <= a.max_photo_products else random.sample(flagged, a.max_photo_products)
    n_img = n_bad = 0
    for p in pick:
        d = os.path.join(a.out, "photos", str(p["id"]))
        os.makedirs(d, exist_ok=True)
        for k, im in enumerate((p.get("images") or [])[:12]):
            src = im.get("src")
            if not src:
                continue
            url = src + ("&" if "?" in src else "?") + "width=1200"
            time.sleep(random.uniform(*CDN_GAP))
            try:
                resp = s.get(url, timeout=40)
            except requests.RequestException:
                resp = None
            if resp is None or resp.status_code != 200 or not resp.content:
                n_bad += 1
                continue
            open(os.path.join(d, f"{k:02d}.jpg"), "wb").write(resp.content)
            n_img += 1
    summary = {"shop": a.shop, "products": n_products, "measured_clothing": len(flagged),
               "photo_products": len(pick), "photos": n_img, "photo_failures": n_bad}
    json.dump(summary, open(os.path.join(a.out, "summary.json"), "w"))
    print(json.dumps(summary), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
