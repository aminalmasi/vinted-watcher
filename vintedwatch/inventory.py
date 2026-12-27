"""One-hour, in-memory Oracle experiment. Never save production state."""
import json
from ipaddress import ip_address
import os
import re
from queue import Empty, SimpleQueue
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


def catalog_page(key, url, stats, stop):
    status, _, html = fetch(key, url)
    stats["requests"] += 1
    stats[f"http_{status}" if isinstance(status, int) else f"transport_{status}"] += 1
    if status in REFUSED:
        stop.set()
        stats["refused"] += 1
    if status != 200:
        return [], []
    if not html or not html.strip():
        stats["empty_body"] += 1
        return [], []
    try:
        items = cards(html)
        organic = sorted({c["id"] for c in items if not c["promoted"] and c["url"]})
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        stats["parser_exception"] += 1
        return [], []
    if not items:
        if re.search(r"nessun risultato|no results found|no items found", html, re.I):
            stats["empty_catalog_marker"] += 1
        elif "productItem" in html or "/items/" in html:
            stats["unparsed_listing_markers"] += 1
        else:
            stats["unrecognized_body"] += 1
    elif not organic:
        stats["no_organic_cards"] += 1
    else:
        stats["parsed_pages"] += 1
    return items, organic


def probe(key, stop):
    stats = Counter()
    url = BASE + "/catalog?catalog[]=16&brand_ids[]=567&order=newest_first&page=1"
    _, ids = catalog_page(key, url, stats, stop)
    return dict(stats, organic=len(ids))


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
            items, organic = catalog_page(key, url, stats, stop)
            if not organic:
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


def paid_limit():
    # Reuse the existing manual watch inputs. Never charge scheduled runs or reruns.
    if (os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or os.getenv("GITHUB_REF") != "refs/heads/feature/proxyrack-oracle"
            or os.getenv("GITHUB_RUN_ATTEMPT") != "1"):
        return 0
    inputs = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()).get("inputs") or {}
    if str(inputs.get("force")).lower() != "true" or str(inputs.get("dry_run")).lower() != "false":
        return 0
    return 60


def remaining(work):
    while True:
        try:
            yield work.get_nowait()
        except Empty:
            return


def main():
    keys = [os.getenv(f"PROXYRACK_KEY_{i}") for i in range(1, 4)]
    budget = paid_limit()
    if not 0 <= budget <= 60:
        raise SystemExit("Residential limit must be 0..60 per run")
    proxy = os.getenv("PROXY_URL") if budget else None
    if not all(keys) or len(set(keys)) != 3:
        raise SystemExit("Require three distinct Oracle keys")
    print("residential_limit_per_run", budget, flush=True)

    disabled = Event()

    def disable(reason):
        if not disabled.is_set():
            disabled.set()
            totals["verification_disabled"] = 1
            print("residential_disabled", reason, "discovery_continues", flush=True)

    class VerificationSession(requests.Session):
        def get(self, url, **kwargs):
            if disabled.is_set() or totals["residential_attempts"] >= budget or time.monotonic() >= deadline:
                raise requests.RequestException("Verification window closed")
            totals["residential_attempts"] += 1
            try:
                response = super().get(url, allow_redirects=False, **kwargs)
            except (requests.RequestException, ValueError, OSError) as exc:
                disable(type(exc).__name__)
                raise requests.RequestException("Residential request failed") from None
            if response.status_code == 200:
                body = response.text.replace(chr(92) + '"', '"')
                identity = re.search(r'"item_id"\s*:\s*"?(\d+)', body)
                expected = url.rsplit("/", 1)[-1].partition("-")[0]
                self.matches = bool(identity and identity[1] == expected)
                self.in_stock = bool(re.search(r'"availability"\s*:\s*"[^"]*InStock"', body, re.I))
            return response

    session = VerificationSession()
    session.trust_env = False
    session.proxies.update(http=proxy, https=proxy)
    totals = Counter(residential_attempts=0, proxy_body_bytes=0)

    def measure(response, **kwargs):
        try:
            _ = response.content
        finally:
            totals["proxy_body_bytes"] += response.raw.tell() or 0
        totals[f"residential_http_{response.status_code}"] += 1
        if response.status_code not in (200, 404, 410):
            disable(f"HTTP_{response.status_code}")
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
    deadline = time.monotonic() + 3600
    print("bands", len(units), "clock_latest", points[-1], flush=True)
    with ThreadPoolExecutor(3) as pool:
        probes = [pool.submit(probe, key, stop) for key in keys]
        for index, job in enumerate(probes, 1):
            print("oracle_probe", index, job.result(), flush=True)
    if stop.is_set():
        raise SystemExit("Oracle probe refused, discovery stopped")
    if budget:
        if not (proxy or "").strip():
            disable("missing_proxy")
        else:
            # One independent transport test, included in the 60-request cap.
            try:
                response = session.get("https://api.ipify.org", timeout=(10, 15))
                if response.status_code != 200:
                    disable(f"probe_http_{response.status_code}")
                else:
                    ip_address(response.text.strip())
                    print("residential_connectivity_ok", flush=True)
            except (requests.RequestException, ValueError):
                disable("probe_failed")
    while time.monotonic() < deadline:
        start = time.monotonic()
        start_wall = time.time()
        floor = tracker.id_at(time.time() - 3.5 * DAY, points)
        rows, spans, stats = {}, defaultdict(list), Counter()
        work = SimpleQueue()
        for unit in units:
            work.put(unit)
        with ThreadPoolExecutor(3) as pool:
            jobs = [pool.submit(scan, key, remaining(work), brands, floor, stop, deadline)
                    for key in keys]
            for index, job in enumerate(jobs, 1):
                found, covered, counts = job.result()
                print("oracle_worker", index, dict(counts), flush=True)
                stats.update(counts)
                for brand, ranges in covered.items():
                    spans[brand].extend(ranges)
                for iid, rec in found.items():
                    if rec or iid not in rows:
                        rows[iid] = rec
        if not stop.is_set() and time.monotonic() >= deadline:
            print("excluded_deadline_sweep", dict(stats), flush=True)
            break
        if stop.is_set():
            raise SystemExit(f"Discovery stopped {dict(stats)}")
        returned.update(candidates.intersection(rows))
        now = time.time()
        healthy = 5 * stats["boundary"] >= 4 * len(units)
        print("coverage_pct", round(100 * stats["boundary"] / len(units), 2),
              "coverage_gate", healthy, flush=True)
        if not healthy:
            totals["low_coverage_sweeps"] += 1
            # Keep positive sightings, reset consecutive misses across coverage gaps.
            spans.clear()
        queue = reconcile(active, closed, rows, spans, floor)
        for iid in rows.keys() & active.keys():
            active[iid]["last_seen"] = start_wall
        for rec in active.values():
            if rec["misses"] == 1:
                rec["first_missing"] = now
        cutoff = tracker.id_at(time.time() - 3 * DAY, points)
        fresh = {i for i in queue if i >= cutoff} - candidates
        candidates.update(fresh)
        totals["unique_candidates_72h"] = len(candidates)
        totals["reappeared_after_two_misses"] = len(returned)
        totals["first_misses"] += sum(r["misses"] == 1 for r in active.values())
        for iid in sorted(fresh - attempted)[:budget - len(attempted)]:

            if not healthy or disabled.is_set() or time.monotonic() >= deadline:
                break
            attempted.add(iid)
            session.matches = session.in_stock = False
            rec = active[iid]
            rec["checked"] = time.time()
            try:
                state, detail = tracker.check_state(session, iid, rec["slug"])
            except (ValueError, KeyError, TypeError, AttributeError, IndexError):
                disable("verification_parse_error")
                break
            if state == "error" or state.startswith("http_"):
                disable(state)
            if state in ("sold", "live", "reserved") and not session.matches:
                state = "identity_unverified"
            if state == "sold" and (session.in_stock or detail.get("reserved") is not False
                                    or "instock" in str(detail.get("availability")).lower()):
                state = "unknown"
            if state == "sold":
                state = "likely_sold"
            totals[state] += 1
            if state == "likely_sold":
                uploaded = tracker.time_of(iid, points)
                lower = (rec["last_seen"] - uploaded) / 3600
                upper = (rec["first_missing"] - uploaded) / 3600
                photos = list(dict.fromkeys(u for u in detail["extra"]["photos"]
                                            if isinstance(u, str) and u.startswith("https://")))
                totals["sold_estimated_72h"] += int(0 <= lower <= upper <= 72)
                totals["with_photo_urls"] += bool(photos)
                totals["photo_urls"] += len(photos)
                totals["at_photo_parser_limit"] += len(photos) >= 20
                print("likely_sale", iid, rec["brand"], "estimated_hours_last_seen_to_first_miss",
                      round(lower, 2), round(upper, 2), "photo_count", len(photos),
                      "photos", json.dumps(photos), flush=True)
            if state in ("likely_sold", "deleted"):
                closed.add(iid)
                del active[iid]
            elif state in ("live", "reserved"):
                rec["misses"] = 0
            if state in ("unknown", "identity_unverified", "gone"):
                totals["inconclusive_checks"] += 1
                if totals["inconclusive_checks"] >= 3:
                    disable("three_inconclusive_checks")
        totals["complete_sweeps"] += 1
        elapsed = time.monotonic() - start
        cutoff = tracker.id_at(time.time() - 3 * DAY, points)
        print("sweep", dict(stats), "observed_estimated_72h",
              sum(i >= cutoff and bool(r) for i, r in rows.items()),
              "new_candidates_72h", len(fresh), "eligible_including_grace", len(queue), "cumulative", dict(totals),
              "seconds", round(elapsed, 2), "deadline_missed", elapsed > INTERVAL, flush=True)
        time.sleep(max(0, min(INTERVAL - elapsed, deadline - time.monotonic())))


    print("final_summary", json.dumps(dict(totals), sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
