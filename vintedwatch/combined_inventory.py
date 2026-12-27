"""One-shot combined-filter assessment using user-validated public catalog URL."""
import os
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import urlsplit, parse_qs, urlencode
from .benchmark import fetch, age_band
from .html_adapter import parse_catalog, parse_detail

def main():
    url = os.environ["COMBINED_CATALOG_URL"]
    p = urlsplit(url)
    if p.scheme != "https" or p.netloc != "www.vinted.it" or p.path != "/catalog":
        raise SystemExit("Supply a public Vinted IT catalog URL")
    q = parse_qs(p.query)
    brands = q.get("brand_ids[]", []) + q.get("brand_ids", [])
    ids = {x for v in brands for x in v.split(",") if x.isdigit()}
    if len(ids) != 13 or not (q.get("catalog[]") or q.get("catalog_ids[]") or q.get("catalog_ids")):
        raise SystemExit("Select all 13 brands and shoe categories in Vinted first")
    key = os.environ["PROXYRACK_KEY_1"]
    q.update(order=["newest_first"], per_page=["96"])
    seen = set()
    counts = Counter()
    by_brand = Counter()
    duplicates = 0
    boundary = False
    for page in range(1, 101):
        q["page"] = [str(page)]
        status, elapsed, html = fetch(key, "https://www.vinted.it/catalog?" + urlencode(q, doseq=True))
        if html is None:
            print("catalog_failure", page, status, flush=True)
            break
        try:
            rows = parse_catalog(html)
        except ValueError:
            print("catalog_parse_failure", page, flush=True)
            break
        bands = []
        for item in rows:
            if item["id"] in seen:
                duplicates += 1
                continue
            seen.add(item["id"])
            status, _, detail = fetch(key, item["url"])
            if status in (401, 403, 429):
                print("stopped_access_or_rate_limit", status, flush=True)
                return 1
            band = "unknown"
            if detail:
                try:
                    now = datetime.now(timezone.utc)
                    d = parse_detail(detail, item["id"], now)
                    band = age_band(d["estimated_upload_ts"], d["upload_time_precision"], now)
                except ValueError:
                    pass
            bands.append(band)
            counts[band] += 1
            if band == "within":
                by_brand[item.get("brand") or "unknown"] += 1
        print("page", page, "slots", len(rows), "catalog_seconds", elapsed,
              "ages", dict(Counter(bands)), flush=True)
        if bands and all(b == "older" for b in bands):
            boundary = True
            break
        if len(rows) < 96:
            break
    print("summary", "pages", page, "unique", len(seen), "duplicates", duplicates,
          "ages", dict(counts), "within_by_brand", dict(by_brand),
          "estimated_boundary", boundary, "exact_coverage_unverified", flush=True)
    return 0 if boundary and not duplicates and not counts["unknown"] else 1

if __name__ == "__main__":
    raise SystemExit(main())
