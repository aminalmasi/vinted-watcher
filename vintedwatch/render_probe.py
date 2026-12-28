"""Read-only rendered shoe benchmark. No production writes or residential checks."""
import json
import unicodedata
import os
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from pathlib import Path
from statistics import median
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from .oracle_diagnostic import BETA, BASE, inspect_beta, refused
from .inventory import tracker, cards
from .html_adapter import val, condition, listing_id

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
        badge = bool(PROMO.search(badges))
        visible = any(PROMO.fullmatch(t.strip()) for t in card.stripped_strings)
        promo = True if badge or visible else None
        flag = card.get('data-promoted')
        if flag in ('true','false'):
            promo = flag == 'true'
        row = dict(id=iid, url=BASE+u.path, title=parts[0].strip() or None,
                   brand=value('description-title') or fields.get('brand') or fields.get('marca') or fields.get('marchio'),
                   size=fields.get('size') or fields.get('taglia') or (sub[0] if len(sub)>1 else None),
                   condition=fields.get('condition') or fields.get('condizioni') or fields.get('stato') or (sub[-1] if len(sub)>1 else None),
                   price=price(value('price-text')) or price(label), thumbnail=src, promoted=promo, badge=badge, visible=visible, explicit=flag in ("true","false"))
        if iid not in rows or sum(bool(v) for v in row.values()) > sum(bool(v) for v in rows[iid].values()):
            rows[iid] = row
    return rows


def detail(html, row, resolved):
    soup = BeautifulSoup(html, 'html.parser')
    def get(selector):
        return val(soup.select_one(selector))
    url = get('meta[property="og:url"]') or resolved
    if listing_id(url) != row['id'] or listing_id(resolved) != row['id']:
        return {'id':'mismatch'}
    # Limit text fallback to the listing sidebar, before recommendations.
    area = soup.select_one('[data-testid="item-details"], [data-testid="item-sidebar"], aside')
    labels = {"brand":("brand","marca","marchio"), "size":("size","taglia"),
              "condition":("condition","condizioni","stato")}
    def labelled(key):
        for node in (area or soup).find_all(string=True):
            if node.strip().casefold().rstrip(':') not in labels[key]:
                continue
            parent = node.parent
            for _ in range(3):
                if parent is None:
                    break
                values = list(parent.stripped_strings)
                if 2 <= len(values) <= 5 and values[0] == node.strip():
                    return values[1]
                parent = parent.parent
        return None
    title = get('h1') or get('meta[property="og:title"]')
    amount = get('[itemprop="price"], meta[property="product:price:amount"]')
    if amount and re.fullmatch(r'\d+([.,]\d{1,2})?', amount):
        cost = float(amount.replace(',', '.'))
    else:
        cost = price(amount or get('[data-testid="item-price"], [data-testid="item-price-text"]') or '')
    if cost is None:
        raw = get('meta[property="og:price:amount"]') or get('[data-testid="item-price-container"]')
        if raw:
            cost = float(raw.replace(',', '.')) if re.fullmatch(r'\d+([.,]\d+)?',raw) else price(raw)
        if cost is None and soup.find('h1'):
            values = [str(x).strip() for x in soup.h1.find_all_next(string=True, limit=30)
                      if x.parent.name not in ('script','style')]
            cost = next((price(v) for v in values if '€' in v and price(v)), None)
    images = [el.get('src') or el.get('content') or '' for el in soup.select(
        'meta[property="og:image"], img[data-testid^="item-photo-"]')]
    def photo_key(u):
        path = urlsplit(u or '').path
        return path.split('/t/')[-1].split('/')[0] if '/t/' in path else None
    ref = dict(id=row['id'], title=title.removesuffix(' | Vinted') if title else None,
               brand=labelled('brand') or get('[itemprop="brand"] [itemprop="name"]') or get('a[href^="/brand/"]'),
               size=get('[itemprop="size"]') or labelled('size'),
               condition=condition(get('[itemprop="status"]') or labelled('condition')),
               price=cost, thumbnail=photo_key(next((x for x in images if photo_key(x)),'')))
    def norm(v):
        return ' '.join(''.join(c for c in unicodedata.normalize('NFKD',str(v).casefold()) if not unicodedata.combining(c)).split())
    result = {}
    for k,v in ref.items():
        candidate = row[k]
        if k=='condition':
            candidate = condition(candidate)
        if k=='thumbnail':
            candidate = photo_key(candidate)
        result[k] = ('missing' if v is None or candidate is None else
                     'match' if norm(v)==norm(candidate) else 'mismatch')
    return result


def audit_promotions(html, rows):
    counts = Counter()
    try:
        labels = {c['id']:c['promoted'] for c in cards(html)}
    except (ValueError,TypeError,KeyError,AttributeError,IndexError):
        labels = {}
    for iid,row in rows.items():
        counts['badge' if row['badge'] else 'no_badge'] += 1
        counts['visible_label'] += int(row['visible'])
        counts['both'] += int(row['visible'] and row['badge'])
        counts['unknown'] += int(row['promoted'] is None)
        truth = labels.get(iid)
        if truth is None and row['explicit']:
            truth = row['promoted']
        if truth is not None:
            counts['reference'] += 1
            counts[('true_' if truth == (row['badge'] or row['visible']) else 'false_')
                   + ('positive' if row['badge'] or row['visible'] else 'negative')] += 1
    return dict(counts)


# https://help.proxyrack.com/en/articles/17692447-scrapingapi-browser-instructions
def render_options(detail_page):
    selector = ('[itemprop="size"], [itemprop="status"], [data-testid="item-price"], a[href^="/brand/"]'
                if detail_page else 'a[href*="/items/"][title], a[href*="/items/"][aria-label], [data-testid$="--overlay-link"]')
    return {"instructions":[{"type":"wait_for_selector", "selector":{"css":selector},
                             "state":"visible","timeout":8,"may_fail":True},
                            {"type":"wait","seconds":1}]}


def fetch(worker,key,task,root="16",lo=None,hi=None):
    name, ids, page = task
    url = ids['url'] if page==0 else requests.Request('GET',BASE+'/catalog',params={'catalog[]':root,'order':'newest_first',
                           'brand_ids[]':ids,'page':page,**dict(tracker.price_params(lo,hi))}).prepare().url
    rec = dict(worker=worker,brand=name,page=page)
    start = time.monotonic()
    try:
        read_timeout=180 if os.getenv('SALE_TRIAL')=='detail-audit' else 120 if os.getenv('SALE_TRIAL') else 40
        if os.getenv('SALE_END_MONOTONIC'):
            read_timeout=max(1,min(read_timeout,float(os.environ['SALE_END_MONOTONIC'])-start-6))
        r = requests.post(BETA,params={'api_key':key},json={'url':url,'device_type':'desktop',
                          'premium':True,'render':render_options(page==0)},timeout=(6,read_timeout),allow_redirects=False)
        rec['api_http'] = r.status_code
        if r.status_code == 429:
            from email.utils import parsedate_to_datetime
            value=r.headers.get('Retry-After','').strip()
            try:
                rec['retry_after']=int(value) if value.isdecimal() else max(0,parsedate_to_datetime(value).timestamp()-time.time())
            except (TypeError,ValueError,OverflowError):
                pass
        if r.status_code == 400:
            rec['bad_instruction'] = [k for k in ('selector','instructions','timeout','state','may_fail','render')
                                      if k in r.text.lower()]
        if r.status_code != 200:
            rec.update(kind='api_error',stop=True)
            return rec, {}
        diag = inspect_beta(r,url)
        rec.update(target_http=diag.get('target_http'), links=diag.get('distinct_listing_ids',0),
                   decoded_bytes=diag.get('decoded_bytes',0))
        if refused(diag) or diag.get('envelope_error') or not diag.get('same_host'):
            rec.update(kind=diag['kind'],stop=True)
            return rec, {}
        if diag.get('target_http') != 200:
            rec.update(kind='target_error')
            return rec, {}
        doc = r.json()
        steps = (doc.get('render') or {}).get('steps') or []
        rec['wait_status'] = ('unreported' if not steps else 'failed' if steps[0].get('error') or steps[0].get('success') is False else 'completed')
        html = doc['body']
        if page==0:
            if ids.get('verify_sale'):
                from .sale_trial import verdict
                rec['verdict'],rec['photo_urls']=verdict(html,doc['resolved_url'],ids['id'],rec.setdefault('evidence',{}))
            rec.update(kind='detail',checks=detail(html,ids,doc['resolved_url']))
            return rec, {}
        rows = parse(html) if diag.get('same_path') else {}
        rec['body_present'] = '<body' in html.lower()
        rec['listing_links'] = len(set(re.findall(r'/items/(\d{6,14})', html)))
        rec['partial_parse'] = len(rows) < rec['listing_links']
        if not rows:
            rec['empty'] = {k:diag.get(k) for k in ('kind','same_path','structure','xhr_status_counts',
                'body_text_chars_in_sample','script_markers','product_markers','fingerprint')}
            rec['empty']['loading_marker'] = bool(re.search(r'aria-busy="true"|skeleton-loader|loading-spinner',html,re.I))
        else:
            rec['promo_audit'] = audit_promotions(html,rows)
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
    # Keep one request in flight per key. A slow worker no longer stalls its peers.
    pending, samples, sampled = {}, [], set()
    catalog_index = issued = 0
    with ThreadPoolExecutor(3) as pool, open('render-report.jsonl','w') as log:
        def submit(i):
            nonlocal issued, catalog_index
            if issued>=270 or time.monotonic()-start>=845 or stop:
                return
            if samples:
                task = samples.pop(0)
            else:
                task = tasks[catalog_index%len(tasks)]
                catalog_index += 1
            issued += 1
            pending[pool.submit(fetch,i,keys[i-1],task)] = i
        for i in range(1,4):
            submit(i)
        while pending:
            done,_ = wait(pending,return_when=FIRST_COMPLETED)
            idle=[]
            for job in done:
                idle.append(pending.pop(job))
                rec,rows = job.result()
                stop |= rec.get('stop',False)
                name = (rec['brand'],rec['page'])
                if rows:
                    if name in previous:
                        rec['repeat_overlap'] = len(previous[name].intersection(rows))
                    if rec['page']==2 and (name[0],1) in previous:
                        rec['page1_overlap'] = len(previous[name[0],1].intersection(rows))
                    previous[name] = set(rows)
                    if rec['brand'] not in sampled:
                        sampled.add(rec['brand'])
                        ordered = sorted(rows)
                        samples.append((rec['brand'],rows[ordered[len(ordered)//2]],0))
                seen.update(rows)
                fields.update(rec.get('fields',{}))
                records.append(rec)
                print(json.dumps(rec),file=log,flush=True)
                print('page',json.dumps(rec),flush=True)
            recent = [r for r in records if r['page']][-6:]
            if len(recent)==6 and not any(r.get('count') for r in recent):
                stop=True
            for i in idle:
                submit(i)
    count = sum(r.get('count',0) for r in records)
    summary = dict(requests=len(records),unique=len(seen),cards=count,fields=dict(fields),
                   elapsed=round(time.monotonic()-start,1),stopped=stop,
                   median_seconds=median(r['seconds'] for r in records),
                   by_worker={i:dict(Counter(r['kind'] for r in records if r['worker']==i)) for i in range(1,4)})
    summary['validation'] = dict(Counter(k+'_'+v for r in records for k,v in r.get('checks',{}).items()))
    promo = Counter()
    for r in records:
        promo.update(r.get('promo_audit',{}))
    summary['promotion'] = dict(promo)
    summary['catalog_requests'] = catalog_index
    summary['usable_pages'] = sum(bool(r.get('count')) for r in records)
    print('render_summary',json.dumps(summary),flush=True)
    Path('render-summary.json').write_text(json.dumps(summary,indent=2))
    if stop or not count:
        raise SystemExit('Benchmark stopped early. See sanitized page diagnostics.')


if __name__=='__main__':
    main()


