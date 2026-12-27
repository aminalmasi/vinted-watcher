"""Read-only inventory experiment; uncertain coverage is never a sale."""
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from collections import Counter
import requests
from .benchmark import fetch, age_band, BASE
from .html_adapter import parse_catalog, parse_detail

BRANDS = ("Prada", "Miu Miu", "Maison Margiela", "Christian Louboutin",
          "Ferragamo", "Gucci", "Golden Goose", "Valentino", "Bottega Veneta",
          "Dior", "Chanel", "Saint Laurent", "Hermès")
INTERVAL = 180
MAX_PAGES = 20

def scan(key, brand):
    rows = {}
    counts = Counter()
    duplicates = 0
    boundary = False
    for page in range(1, MAX_PAGES + 1):
        url = requests.Request("GET", BASE + "/catalog", params={
            "search_text": brand + " shoes", "order": "newest_first",
            "per_page": 96, "page": page}).prepare().url
        status, _, html = fetch(key, url)
        if status in (401, 403, 429):
            return brand, rows, False, True
        if html is None:
            break
        try:
            items = parse_catalog(html)
        except ValueError:
            break
        duplicates += sum(item["id"] in rows for item in items)
        for item in items:
            rows[item["id"]] = item
        # Boundary sampling is an estimate, not proof of chronological order.
        bands = []
        for item in items[-3:]:
            status, _, detail = fetch(key, item["url"])
            if status in (401, 403, 429):
                return brand, rows, False, True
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
        print("page", brand, page, "items", len(items), "tail_age", bands, flush=True)
        if bands and all(b == "older" for b in bands):
            boundary = True
            break
        if len(items) < 96:
            break
    print("inventory", brand, "unique_slots", len(rows), "pages", page,
          "duplicates", duplicates, "sample_ages", dict(counts),
          "estimated_boundary", boundary, "exact_72h_count_unverified", flush=True)
    return brand, rows, boundary and not duplicates, False

def group(key, brands):
    results = []
    for brand in brands:
        result = scan(key, brand)
        results.append(result)
        if result[3]:
            break
    return results

def main():
    keys = [os.environ["PROXYRACK_KEY_" + str(i)] for i in range(1, 4)]
    if not all(keys) or len(set(keys)) != 3:
        raise SystemExit("Three distinct oracle credentials required")
    print("residential_proxy_configured", bool(os.getenv("PROXY_URL")),
          "brand_filter_keyword_only", flush=True)
    deadline = time.monotonic() + 5 * 3600
    previous = {}
    sweep = 0
    while time.monotonic() < deadline:
        start = time.monotonic()
        sweep += 1
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(group, k, BRANDS[i::3]) for i, k in enumerate(keys)]
            results = [r for f in futures for r in f.result()]
        for brand, rows, estimated_complete, blocked in results:
            old = previous.get(brand, set())
            current = set(rows)
            print("comparison", brand, "new", len(current-old), "absent", len(old-current),
                  "estimated_boundary", estimated_complete, "sales_unverified", flush=True)
            previous[brand] = current
        elapsed = time.monotonic() - start
        print("sweep", sweep, "seconds", round(elapsed, 2),
              "deadline_missed", elapsed > INTERVAL, flush=True)
        if any(r[3] for r in results):
            return 1
        time.sleep(max(0, min(INTERVAL-elapsed, deadline-time.monotonic())))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
