"""Garment-measure probe: fetch a few pages and keep their raw bodies.

Runs on Actions only (never the university IP). Used to learn page structure
and whether a site answers Actions at all, before writing a real crawler.

Input: a text file of URLs, one per line ('#' comments allowed). A Vinted
catalog URL also pulls its first two item pages, so item-page structure can
be read without knowing ids in advance.

Output: probe/NN.html bodies + probe/index.json (url, status, bytes, final
url, content type, seconds). The workflow encrypts the directory: Vinted item
pages carry seller details and the repository is public. Prints status lines
only, never page content.
"""
from __future__ import annotations

import json
import os
import random
import re
import sys
import time

import requests

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
HEAD = {"User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "it-IT,it;q=0.9,en;q=0.8"}
VINTED_GAP = (5.0, 7.0)     # same pacing as the tracker's discovery
OTHER_GAP = (2.0, 3.5)


def main() -> int:
    src, out = sys.argv[1], sys.argv[2]
    os.makedirs(out, exist_ok=True)
    urls = [u.strip() for u in open(src) if u.strip() and not u.startswith("#")]
    s = requests.Session()
    s.headers.update(HEAD)
    index, n, queue = [], 0, list(urls)
    while queue:
        u = queue.pop(0)
        vinted = "vinted." in u
        time.sleep(random.uniform(*(VINTED_GAP if vinted else OTHER_GAP)))
        t0 = time.time()
        try:
            r = s.get(u, timeout=60)
            status, body, final, ctype = r.status_code, r.content, r.url, r.headers.get("content-type", "")
        except requests.RequestException as e:
            status, body, final, ctype = None, b"", u, type(e).__name__
        n += 1
        name = f"{n:02d}.html"
        open(os.path.join(out, name), "wb").write(body)
        index.append({"file": name, "url": u, "status": status, "bytes": len(body),
                      "final": final, "ctype": ctype, "sec": round(time.time() - t0, 1)})
        print(f"{n:02d} {status} {len(body):>9,} B  {u[:110]}", flush=True)
        if vinted and "/catalog" in u and status == 200:
            host = re.match(r"https://[^/]+", u).group(0)
            ids = []
            for iid, slug in re.findall(r"/items/(\d{6,12})-([a-z0-9-]{3,80})", r.text):
                if iid not in [i for i, _ in ids]:
                    ids.append((iid, slug))
            for iid, slug in ids[:2]:
                queue.insert(0, f"{host}/items/{iid}-{slug}")
    json.dump(index, open(os.path.join(out, "index.json"), "w"), indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
