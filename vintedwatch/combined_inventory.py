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
    if len(ids) != 14 or not (q.get("catalog[]") or q.get("catalog_ids[]") or q.get("catalog_ids")):
        raise SystemExit("Select all 14 brand IDs and shoe categories in Vinted first")
    key = os.environ["PROXYRACK_KEY_1"]
    q.pop("time", None)
    q.update(order=["newest_first"], per_page=["96"])
    signatures = {}
    for page in (1, 10, 11, 12, 20):
        q["page"] = [str(page)]
        status, elapsed, html = fetch(key, "https://www.vinted.it/catalog?" + urlencode(q, doseq=True))
        if status in (401, 403, 429):
            print("pagination_probe_stopped", status, flush=True)
            return 1
        try:
            rows = parse_catalog(html) if html else []
        except ValueError:
            rows = []
        signature = tuple(item["id"] for item in rows)
        matches = [p for p, s in signatures.items() if s == signature and signature]
        signatures[page] = signature
        print("pagination_probe", page, "status", status, "items", len(rows),
              "identical_pages", matches, "seconds", round(elapsed, 2),
              "brands", dict(Counter(item.get("brand") or "unknown" for item in rows)), flush=True)
        if rows:
            status, _, detail = fetch(key, rows[-1]["url"])
            if status in (401, 403, 429):
                return 1
            if detail:
                try:
                    now = datetime.now(timezone.utc)
                    d = parse_detail(detail, rows[-1]["id"], now)
                    print("probe_tail", page, d["upload_date_raw"], age_band(d["estimated_upload_ts"], d["upload_time_precision"], now), flush=True)
                except ValueError:
                    print("probe_tail_unknown", page, flush=True)
    if os.getenv("PAGINATION_ONLY", "1") == "1":
        return 0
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
