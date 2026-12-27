"""Five-hour, in-memory Oracle experiment. Never save production state."""
import json
import os
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import requests
from .benchmark import BASE, fetch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import vinted_track as tracker
from vinted_steals import cards

INTERVAL = 180
DAY = 86400
REFUSED = {401, 403, 407, 429}


def scan(key, units, brands, floor, stop, deadline):
    rows, spans, stats = {}, defaultdict(list), Counter()
    for brand, root, lo, hi in units:
        params = [("catalog[]", root), ("order", "newest_first")]
        params += [("brand_ids[]", b) for b in brands[brand]]
        params += tracker.price_params(lo, hi)
        previous = None
        seen = set()
        for page in range(1, 11):
            if stop.is_set() or time.monotonic() >= deadline:
                return rows, spans, stats
            url = requests.Request("GET", BASE + "/catalog",
                                   params=params + [("page", page)]).prepare().url
            status, _, html = fetch(key, url)
            stats["requests"] += 1
            if status in REFUSED:
                stop.set()
                stats["refused"] += 1
                return rows, spans, stats
            try:
                items = cards(html) if html else []
                organic = sorted({c["id"] for c in items if not c["promoted"] and c["url"]})
            except (ValueError, KeyError, TypeError, IndexError, AttributeError):
                items, organic = [], []
            # Keep positive sightings even when coverage cannot be trusted.
            if not organic:
                stats["empty_or_failed"] += 1
                for c in items:
                    if isinstance(c, dict) and isinstance(c.get("id"), int):
                        rows.setdefault(c["id"], None)
                break
            for c in items:
                iid = c["id"]
                if iid < floor or not c["url"]:
                    continue
                if c["promoted"]:
                    stats["promoted"] += 1
                    rows.setdefault(iid, None)
                    continue
                rows[iid] = dict(brand=brand, root=root, price=c["price"],
                                 slug=c["url"].split("?")[0].rstrip("/").split("/")[-1].partition("-")[2])
            median = organic[len(organic)//2]
            if (previous is not None and median >= previous) or seen.intersection(organic):
                stats["overlap_or_stall"] += 1
                break
            previous = median
            seen.update(organic)
            # Only trust continuous scans reaching the estimated age boundary.
            if len(organic) >= 3 and median <= floor:
                spans[brand].append([root, lo, hi, median])
                stats["boundary"] += 1
                break
            if len(organic) < 48 or page == 10:
                stats["partial"] += 1
                break
    return rows, spans, stats


def reconcile(active, closed, rows, spans, floor):
    for iid, rec in rows.items():
        if iid in closed:
            continue
        if rec:
            active[iid] = dict(rec, misses=0)
        elif iid in active:
            active[iid].update(misses=0, promoted=True)
    queue = []
    for iid, rec in list(active.items()):
        if iid < floor:
            del active[iid]
        elif iid not in rows:
            if not rec.get("promoted") and tracker.covered(rec, spans, iid):
                rec["misses"] += 1
                if rec["misses"] >= 2:
                    queue.append(iid)
            else:
                rec["misses"] = 0
    return sorted(queue, key=lambda i: active[i].get("checked", 0))


def main():
    keys = [os.getenv(f"PROXYRACK_KEY_{i}") for i in range(1, 4)]
    budget = int(os.getenv("RESIDENTIAL_CHECK_LIMIT", "0"))
    if not 0 <= budget <= 20:
        raise SystemExit("Residential limit must be 0..20 per run")
    proxy = os.getenv("PROXY_URL") if budget else None
    if not all(keys) or len(set(keys)) != 3 or (budget and not (proxy or "").strip()):
        raise SystemExit("Require three distinct Oracle keys and PROXY_URL for paid checks")
    print("residential_limit_per_run", budget, flush=True)

    class VerificationSession(requests.Session):
        def get(self, url, **kwargs):
            return super().get(url, allow_redirects=False, **kwargs)

    session = VerificationSession()
    session.trust_env = False
    session.proxies.update(http=proxy, https=proxy)
    totals = Counter(residential_attempts=0, proxy_body_bytes=0)

    def measure(response, **kwargs):
        totals["proxy_body_bytes"] += len(response.content) and response.raw.tell()
        if response.status_code in REFUSED:
            raise SystemExit(f"Verification refused HTTP {response.status_code}")
        return response

    session.hooks["response"].append(measure)
    brands = json.loads(Path(tracker.SHOE_BRANDS).read_text())
    # Remaining IDs from the supplied filter, grouped until individually mapped.
    brands["Miu Miu / Maison Margiela / Ferragamo"] = [1745, 639289, 9137093]
    units = tracker.shoe_units(json.loads(Path(tracker.SHOE_BANDS).read_text()), list(brands))
    points = tracker.clock_points(tracker.load_state())
    if len(points) < 2:
        raise SystemExit("Insufficient ID clock calibration")
    active, closed = {}, set()
    candidates, returned, attempted = set(), set(), set()
    stop = Event()
    deadline = time.monotonic() + 5 * 3600
    print("bands", len(units), "clock_latest", points[-1], flush=True)
    while time.monotonic() < deadline:
        start = time.monotonic()
        floor = tracker.id_at(time.time() - 3.5 * DAY, points)
        rows, spans, stats = {}, defaultdict(list), Counter()
        with ThreadPoolExecutor(3) as pool:
            jobs = [pool.submit(scan, key, units[i::3], brands, floor, stop, deadline)
                    for i, key in enumerate(keys)]
            for job in jobs:
                found, covered, counts = job.result()
                stats.update(counts)
                for brand, ranges in covered.items():
                    spans[brand].extend(ranges)
                for iid, rec in found.items():
                    if rec or iid not in rows:
                        rows[iid] = rec
        if stop.is_set() or not rows:
            raise SystemExit(f"Discovery stopped {dict(stats)}")
        returned.update(candidates.intersection(rows))
        queue = reconcile(active, closed, rows, spans, floor)
        cutoff = tracker.id_at(time.time() - 3 * DAY, points)
        fresh = {i for i in queue if i >= cutoff} - candidates
        candidates.update(fresh)
        totals["unique_candidates_72h"] = len(candidates)
        totals["reappeared_after_two_misses"] = len(returned)
        totals["first_misses"] += sum(r["misses"] == 1 for r in active.values())
        for iid in sorted(fresh - attempted)[:budget - len(attempted)]:

            if time.monotonic() >= deadline:
                break
            attempted.add(iid)
            totals["residential_attempts"] += 1
            rec = active[iid]
            rec["checked"] = time.time()
            state, detail = tracker.check_state(session, iid, rec["slug"])
            if state == "sold" and (detail.get("reserved") is not False
                                    or "instock" in str(detail.get("availability")).lower()):
                state = "unknown"
            if state == "sold":
                state = "likely_sold"
            totals[state] += 1
            if state == "likely_sold":
                age = time.time() - tracker.time_of(iid, points)
                within = 0 <= age <= 3 * DAY
                totals["sold_estimated_72h"] += int(within)
                print("likely_sale", iid, rec["brand"], "estimated_hours_at_check", round(age/3600, 2),
                      "photos", json.dumps(detail["extra"]["photos"]), flush=True)
            if state in ("likely_sold", "deleted"):
                closed.add(iid)
                del active[iid]
            elif state in ("live", "reserved"):
                rec["misses"] = 0
        elapsed = time.monotonic() - start
        cutoff = tracker.id_at(time.time() - 3 * DAY, points)
        print("sweep", dict(stats), "observed_estimated_72h",
              sum(i >= cutoff and bool(r) for i, r in rows.items()),
              "new_candidates_72h", len(fresh), "eligible_including_grace", len(queue), "cumulative", dict(totals),
              "seconds", round(elapsed, 2), "deadline_missed", elapsed > INTERVAL, flush=True)
        time.sleep(max(0, min(INTERVAL - elapsed, deadline - time.monotonic())))


if __name__ == "__main__":
    main()
