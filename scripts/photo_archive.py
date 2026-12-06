"""Photo archive for the sold-shoe dataset. Runs on Actions, never the cluster.

Each cycle, after apply:
  * every NEW listing: its first photo, shrunk to 400 px - enough to spot a
    relist or a duplicate later, and the only photo we keep if it never sells;
  * every listing confirmed SOLD (or reserved) this cycle: ALL its photos at
    full size, plus the page details the check already read (title,
    description, condition, size, colour, material, brand_id, catalog_id).

No vinted.it page is requested here: the photo links of sold listings come
from the page the sale check had already loaded (extra-*.json), and new
listings' first photo link from discovery (new.json). Only the image CDN is
fetched, which carries no listing data and serves anyone.

Writes a directory for tar + encryption by the workflow:
  pack/thumbs/<id>.webp
  pack/sold/<id>/<n>.<ext>
  pack/meta.jsonl            one line per listing (kind = new | sold | reserved)
The repository and its artifacts are public, so the workflow encrypts the
pack before upload, and this prints counts only.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import random
import sys
import time

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vinted_track as vt                     # noqa: E402  state, UA

try:
    from PIL import Image
except ImportError:                           # keep the original bytes then
    Image = None

THUMB_PX = 400
GAP = (0.15, 0.45)                            # seconds between CDN requests
MAX_IMAGES = int(os.environ.get("PA_MAX_IMAGES", "2500"))
DEADLINE_MIN = float(os.environ.get("PA_DEADLINE_MIN", "15"))


def fetch(s, url):
    time.sleep(random.uniform(*GAP))
    try:
        r = s.get(url, timeout=40)
    except requests.RequestException:
        return None
    if r.status_code != 200 or not r.content:
        return None
    return r.content


def shrink(b: bytes) -> bytes:
    if Image is None:
        return b
    try:
        im = Image.open(io.BytesIO(b)).convert("RGB")
        im.thumbnail((THUMB_PX, THUMB_PX))
        out = io.BytesIO()
        im.save(out, "WEBP", quality=80)
        return out.getvalue()
    except Exception:                         # a corrupt file: keep as-is
        return b


def ext_of(url: str) -> str:
    path = url.split("?")[0].lower()
    return ".webp" if path.endswith(".webp") else (".png" if path.endswith(".png") else ".jpg")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--new", default="new.json")
    ap.add_argument("--extras", default="extras", help="dir of decrypted extra-*.json")
    ap.add_argument("--out", default="pack")
    a = ap.parse_args()

    st = vt.load_state()
    s = requests.Session()
    s.headers.update({"User-Agent": vt.UA, "Referer": "https://www.vinted.it/"})
    os.makedirs(os.path.join(a.out, "thumbs"), exist_ok=True)
    os.makedirs(os.path.join(a.out, "sold"), exist_ok=True)
    meta = open(os.path.join(a.out, "meta.jsonl"), "w", encoding="utf-8")
    deadline = time.time() + DEADLINE_MIN * 60
    n_img = n_fail = 0

    def budget_left() -> bool:
        return n_img < MAX_IMAGES and time.time() < deadline

    # Sold first: their photos vanish soonest and matter most.
    extras = {}
    if os.path.isdir(a.extras):
        for fn in sorted(os.listdir(a.extras)):
            if fn.endswith(".json"):
                try:
                    extras.update(json.load(open(os.path.join(a.extras, fn))))
                except (OSError, ValueError):
                    pass
    # This cycle's apply time: a listing whose photos_at is older was already
    # photographed in an earlier pack, so only its page details and timing go
    # into the meta row (the sold row carries the time-to-sale) - no CDN fetch.
    this_cycle = (st.get("events") or [{}])[-1].get("at") or 0
    n_sold = n_repeat = 0
    for iid, x in extras.items():
        if not budget_left():
            break
        rec = st.get("sold", {}).get(iid) or st.get("tracked", {}).get(iid) or {}
        repeat = bool(rec.get("photos_at")) and rec["photos_at"] < this_cycle - 1
        n_repeat += repeat
        saved = []
        d = os.path.join(a.out, "sold", iid)
        if not repeat:
            os.makedirs(d, exist_ok=True)
        for i, u in enumerate([] if repeat else (x.get("photos") or []), 1):
            if not budget_left():
                break
            b = fetch(s, u)
            n_img += 1
            if b is None:
                n_fail += 1
                continue
            name = f"{i}{ext_of(u)}"
            open(os.path.join(d, name), "wb").write(b)
            saved.append(name)
        n_sold += 1
        row = {"id": iid, "kind": x.get("v", "sold"), "at": int(time.time()),
               "files": saved, **({"photos_earlier": True} if repeat else {}),
               **{k: v for k, v in x.items() if k not in ("v",)},
               **{k: rec.get(k) for k in ("brand", "root", "price", "slug", "first_seen",
                                          "up_t", "sold_seen", "sold_h_min", "sold_h_max",
                                          "promo_at", "photos_at") if rec.get(k) is not None}}
        meta.write(json.dumps(row, ensure_ascii=False) + "\n")

    n_new = 0
    rows = []
    if os.path.exists(a.new):
        try:
            rows = json.load(open(a.new))
        except ValueError:
            rows = []
    tried = 0
    for r in rows:
        if not budget_left():
            break
        tried += 1
        b = fetch(s, r["img"])
        n_img += 1
        if b is None:
            n_fail += 1
            continue
        open(os.path.join(a.out, "thumbs", f"{r['id']}.webp"), "wb").write(shrink(b))
        n_new += 1
        rec = st.get("tracked", {}).get(r["id"]) or {}
        meta.write(json.dumps({"id": r["id"], "kind": "new", "at": int(time.time()),
                               "img": r["img"],
                               **{k: rec.get(k) for k in ("brand", "root", "price", "slug",
                                                          "first_seen", "promo_at")
                                  if rec.get(k) is not None}},
                              ensure_ascii=False) + "\n")
    meta.close()
    left = len(rows) - tried
    print(f"photo archive: {n_sold} sold/reserved listings ({n_repeat} already photographed), "
          f"{n_new} new-listing thumbnails, "
          f"{n_img} image requests, {n_fail} failed"
          + (f", {left} new listings not reached" if left > 0 else ""), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
