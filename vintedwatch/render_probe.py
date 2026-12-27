"""Read-only rendered shoe benchmark. No production state or item checks."""
import json
import os
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import median
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from .oracle_diagnostic import BETA, BASE, inspect_beta, refused
from .inventory import tracker

FIELDS = 'id title brand price size condition thumbnail promoted url'.split()
LABEL = re.compile(r',\s*(brand|marca|marchio|condition|condizioni|stato|size|taglia):\s*', re.I)
PRICE = re.compile(r'(?:€\s*([\d.,]+)|([\d.,]+)\s*€)')
PROMO = re.compile(r'\b(promoted|sponsored|bumped|in evidenza|sponsorizzato|in cima|bump)\b', re.I)


def price(text):
    m = PRICE.search(text.replace('\xa0',' '))
    if not m:
        return None
    raw = (m[1] or m[2]).strip(',.')
    if re.search(r'[.,]\d\d$', raw):
        raw = re.sub('[.,]', '', raw[:-3]) + '.' + raw[-2:]
    else:
        raw = re.sub('[.,]', '', raw)
    return float(raw) if raw else None


def parse(html):
    soup = BeautifulSoup(html, 'html.parser')
    rows = {}
    for link in soup.select('a[href*="/items/"]'):
        u = urlsplit(urljoin(BASE, link['href']))
        m = re.match(r'^/items/(\d{6,14})(?:-|$)', u.path)
        if not m or u.hostname not in ('www.vinted.it','vinted.it'):
            continue
        iid = int(m[1])
        prefix = f'product-item-id-{iid}'
        card = link.find_parent(attrs={'data-testid':prefix})
        if card is None:
            card = link
            for parent in list(link.parents)[:5]:
                if len(parent.select('a[href*="/items/"]', limit=2)) > 1:
                    break
                card = parent
                if card.find('img'):
                    break
        def value(suffix):
            el = card.find(attrs={'data-testid':prefix+'--'+suffix})
            return el.get_text(' ',strip=True) if el else ''
        img = card.find('img')
        label = link.get('title') or link.get('aria-label') or (img and img.get('alt')) or ''
        parts = LABEL.split(label)
        fields = {}
        for k,v in zip(parts[1::2],parts[2::2]):
            fields[k.lower()] = re.split(r',\s+(?=€|\d+[.,]\d\d\s*€)',v)[0].strip()
        sub = value('description-subtitle').split(' · ')
        src = None
        if img:
            for candidate in [img.get('src'), img.get('data-src'), (img.get('srcset') or '').split(' ')[0]]:
                if candidate and re.match(r'https://images\d*\.vinted\.net/', candidate):
                    src = candidate
                    break
        badges = ' '.join(str(x.get('data-testid',''))+' '+str(x.get('aria-label',''))
                           for x in card.select('[data-testid],button') if x != link)
        promo = True if PROMO.search(badges+' '+card.get_text(' ',strip=True)) else None
        flag = card.get('data-promoted')
        if flag in ('true','false'):
            promo = flag == 'true'
        row = dict(id=iid, url=BASE+u.path, title=parts[0].strip() or None,
                   brand=value('description-title') or fields.get('brand') or fields.get('marca') or fields.get('marchio'),
                   size=fields.get('size') or fields.get('taglia') or (sub[0] if len(sub)>1 else None),
                   condition=fields.get('condition') or fields.get('condizioni') or fields.get('stato') or (sub[-1] if len(sub)>1 else None),
                   price=price(value('price-text')) or price(label), thumbnail=src, promoted=promo)
        if iid not in rows or sum(bool(v) for v in row.values()) > sum(bool(v) for v in rows[iid].values()):
            rows[iid] = row
    return rows


def fetch(worker,key,task):
    name, ids, page = task
    url = requests.Request('GET',BASE+'/catalog',params={'catalog[]':16,'order':'newest_first',
                           'brand_ids[]':ids,'page':page}).prepare().url
    rec = dict(worker=worker,brand=name,page=page)
    start = time.monotonic()
    try:
        r = requests.post(BETA,params={'api_key':key},json={'url':url,'device_type':'desktop',
                          'premium':True,'render':{}},timeout=(6,40),allow_redirects=False)
        rec['api_http'] = r.status_code
        if r.status_code != 200:
            rec.update(kind='api_error',stop=True)
            return rec, {}
        diag = inspect_beta(r,url)
        rec.update(target_http=diag.get('target_http'), links=diag.get('distinct_listing_ids',0),
                   decoded_bytes=diag.get('decoded_bytes',0))
        if refused(diag) or diag.get('envelope_error') or diag.get('target_http') != 200 or not diag.get('same_host') or not diag.get('same_path'):
            rec.update(kind=diag['kind'],stop=True)
            return rec, {}
        rows = parse(r.json()['body'])
        rec.update(kind='parsed' if rows else 'no_cards', count=len(rows),
                   fields={f:sum(v[f] is not None and v[f]!='' for v in rows.values()) for f in FIELDS},
                   promoted_detected=sum(v['promoted'] is True for v in rows.values()))
        return rec, rows
    except Exception as exc:
        rec.update(kind=type(exc).__name__)
        return rec, {}
    finally:
        rec['seconds'] = round(time.monotonic()-start,2)


def main():
    keys = [os.getenv(f'PROXYRACK_KEY_{i}') for i in range(1,4)]
    if not all(keys) or len(set(keys))!=3:
        raise SystemExit('Three distinct keys required')
    brands = json.loads(Path(tracker.SHOE_BRANDS).read_text())
    brands['Miu Miu / Maison Margiela / Ferragamo'] = [1745,639289,9137093]
    tasks = [(b,ids,n) for n in (1,2) for b,ids in brands.items()]
    start = time.monotonic()
    records, seen, fields, previous = [], set(), Counter(), {}
    stop = False
    with ThreadPoolExecutor(3) as pool, open('render-report.jsonl','w') as log:
        while len(records)<270 and time.monotonic()-start<850 and not stop:
            jobs = []
            for i,key in enumerate(keys):
                index = len(records)+i
                task = tasks[index%len(tasks)]
                jobs.append(pool.submit(fetch,i+1,key,task))
            for job in jobs:
                rec, rows = job.result()
                stop |= rec.get('stop',False)
                name = (rec['brand'],rec['page'])
                if rows:
                    if name in previous:
                        rec['repeat_overlap'] = len(previous[name].intersection(rows))
                    if rec['page']==2 and (name[0],1) in previous:
                        rec['page1_overlap'] = len(previous[name[0],1].intersection(rows))
                    previous[name] = set(rows)
                seen.update(rows)
                fields.update(rec.get('fields',{}))
                records.append(rec)
                print(json.dumps(rec),file=log,flush=True)
                print('page',json.dumps(rec),flush=True)
            if not any(r.get('count') for r in records[-3:]) and len(records)>=6 and not any(r.get('count') for r in records[-6:]):
                stop=True
    count = sum(r.get('count',0) for r in records)
    summary = dict(requests=len(records),unique=len(seen),cards=count,fields=dict(fields),
                   elapsed=round(time.monotonic()-start,1),stopped=stop,
                   median_seconds=median(r['seconds'] for r in records),
                   by_worker={i:dict(Counter(r['kind'] for r in records if r['worker']==i)) for i in range(1,4)})
    print('render_summary',json.dumps(summary),flush=True)
    Path('render-summary.json').write_text(json.dumps(summary,indent=2))
    if stop or not count:
        raise SystemExit('Benchmark stopped early. See sanitized page diagnostics.')


if __name__=='__main__':
    main()
