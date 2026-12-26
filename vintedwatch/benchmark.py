"""Read-only benchmark. No state writes, notifications or sale inference."""
import os
import time
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import urlsplit
import requests
from .html_adapter import parse_catalog, parse_detail, age

D = 3
SEARCHES = ("prada shoes", "miu miu shoes", "maison margiela shoes",
            "christian louboutin shoes", "ferragamo shoes")
PAGES = 10
BASE = "https://www.vinted.it"
ENDPOINT = "https://scrape.proxyrack.net/api/v1/"

def fetch(key, url):
    start = time.monotonic()
    try:
        r = requests.get(ENDPOINT, params={"api_key":key,"url":url,
                         "device_type":"desktop","premium":"true"},
                         timeout=(15,75), allow_redirects=False)
        return r.status_code, time.monotonic()-start, r.text if r.status_code==200 else None
    except requests.RequestException as exc:
        return type(exc).__name__, time.monotonic()-start, None

def worker(index, key, tasks):
    results = []
    for search, page in tasks:
        url = requests.Request("GET", BASE+"/catalog", params={
            "search_text":search,"order":"newest_first","per_page":96,"page":page}).prepare().url
        status, elapsed, html = fetch(key,url)
        rows = None
        if html is not None:
            try:
                rows = parse_catalog(html)
            except ValueError:
                status = "parse_failure"
        print("worker",index,"search",search,"page",page,"status",status,
              "seconds",round(elapsed,2),"rows",len(rows or []),flush=True)
        results.append((search,page,status,elapsed,rows))
        if status in (401,403,429):
            print("worker",index,"stopped on access or rate limit",flush=True)
            break
    return results

def main():
    keys = [os.environ["PROXYRACK_KEY_"+str(i)] for i in range(1,4)]
    if len(set(keys)) != 3:
        raise SystemExit("Three distinct credentials required")
    tasks = [(s,p) for s in SEARCHES for p in range(1,PAGES+1)]
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(worker,i+1,key,tasks[i::3]) for i,key in enumerate(keys)]
        results = [r for f in futures for r in f.result()]
    print("sweep_seconds",round(time.monotonic()-start,2),"attempted",len(results),
          "planned",len(tasks),"statuses",dict(Counter(r[2] for r in results)))
    samples = []
    for search in SEARCHES:
        pages = [r for r in results if r[0]==search and r[4] is not None]
        rows = [item for r in pages for item in r[4]]
        unique = {item["id"]:item for item in rows}
        print("coverage",search,"pages",len(pages),"unique",len(unique),
              "duplicates",len(rows)-len(unique),"complete_planned_window",
              len(pages)==PAGES and len(rows)==len(unique))
        if unique:
            samples.append(next(iter(unique.values())))
    assert age("3 settimane fa",datetime.now(timezone.utc))[1]=="week"
    observed = datetime.now(timezone.utc)
    photos = []
    for item in samples:
        status, elapsed, html = fetch(keys[0],item["url"])
        if html is None:
            print("detail_failure",status)
            continue
        try:
            d = parse_detail(html,item["id"],observed)
        except ValueError:
            print("detail_parse_failure")
            continue
        ts = d["estimated_upload_ts"]
        print("detail", "age_raw",d["upload_date_raw"],"within_D_estimate",
              None if ts is None else 0 <= observed.timestamp()-ts <= D*86400,
              "photo_urls",len(d["photo_urls"]))
        photos.extend(d["photo_urls"])
    sizes = []
    for url in list(dict.fromkeys(photos))[:5]:
        host = urlsplit(url).hostname or ""
        if not (host.endswith(".vinted.net") or host.endswith(".vinted.com") or host.endswith(".vinted.it")):
            print("image_skipped_unverified_host")
            continue
        try:
            with requests.get(url,timeout=(10,30),stream=True,allow_redirects=False) as r:
                if r.status_code!=200 or not r.headers.get("Content-Type","").startswith("image/"):
                    print("image_failure",r.status_code)
                    continue
                size=0
                for chunk in r.iter_content(65536):
                    size+=len(chunk)
                    if size>10_000_000:
                        break
                if size<=10_000_000:
                    sizes.append(size)
                    print("direct_image_bytes",size)
        except requests.RequestException as exc:
            print("image_failure",type(exc).__name__)
    if sizes:
        mean=sum(sizes)/len(sizes)
        print("image_sample_count",len(sizes),"mean_bytes",round(mean),
              "projected_monthly_image_GB",round(mean*105000/1e9,2))
    print("D_days",D,"sale_verification_not_tested","no_state_writes")
    return 0 if len(results)==len(tasks) and all(r[4] is not None for r in results) else 1

if __name__=="__main__":
    raise SystemExit(main())
