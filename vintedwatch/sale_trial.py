"""Bounded Oracle-only experiment with portable listing checkpoints."""
import os
import json
import re
import time
import unicodedata
from collections import Counter, defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from .adaptive_probe import interleave, workers
from .html_adapter import listing_id
from .render_probe import fetch, tracker

WINDOW, LIMIT, DAY = 7200, 2160, 86400
FAST, SWEEP = 180, 1320
RETRY = {'ReadTimeout','ConnectTimeout','ConnectionError','Timeout','no_cards','ChunkedEncodingError'}


def classify_signals(flags,sold,live,reserved):
    if any(len(v)>1 for v in flags.values()):
        return 'conflict'
    reserved |= 'true' in flags['is_reserved']
    live |= 'true' in flags['can_buy']
    sold |= 'true' in flags['is_sold']
    if sold and ('false' in flags['is_sold'] or 'true' in flags['is_hidden'] or 'true' in flags['is_deleted']):
        return 'conflict'
    if live and sold or reserved and sold:
        return 'conflict'
    if reserved:
        return 'reserved'
    if live:
        return 'live'
    if not sold:
        return 'unknown'
    return 'likely_sold'


def verdict(html, resolved, iid, evidence=None):
    soup = BeautifulSoup(html, 'html.parser')
    meta = soup.select_one('meta[property="og:url"]')
    if listing_id(resolved)!=iid or (meta and listing_id(meta.get('content'))!=iid):
        return 'identity_unknown', []
    labels=set()
    for el in soup.select('button, [role=status], [data-testid*="status"], [data-testid*="sold"], [data-testid*="reserved"], [data-testid*="badge"], [data-testid*="banner"]'):
        if el.find_parent('a',href=re.compile('/items/')) or el.find_parent(attrs={'data-testid':re.compile('product-item-id-')}):
            continue
        if el.has_attr('disabled') or el.get('aria-disabled')=='true':
            continue
        labels.add(el.get_text(' ',strip=True).casefold().strip('! .'))
    sold=bool(labels & {'sold','venduto','venduta','item sold','articolo venduto'})
    live=bool(labels & {'buy now','acquista','acquista ora'})
    reserved=bool(labels & {'reserved','prenotato','prenotata','riservato'})
    # If server data exists, use only a single unambiguous item identity.
    text=html.replace(chr(92)+'"', '"')
    ids=set(re.findall(r'"item_id"\s*:\s*"?(\d+)',text))
    # Only use flags directly on an object identifying this listing.
    flags={k:set() for k in ('can_buy','is_reserved','is_sold','is_hidden','is_deleted')}
    for match in re.finditer(r'"item_id"\s*:\s*"?'+str(iid)+r'(?!\d)',text):
        pos=match.start()
        # Decode the innermost matching object, ignoring nested recommendations.
        left=pos
        for _ in range(24):
            left=text.rfind('{',max(0,pos-32768),left)
            if left<0:
                break
            try:
                obj,end=json.JSONDecoder().raw_decode(text,left)
            except (ValueError,RecursionError):
                continue
            if end<=pos:
                continue
            if str(obj.get('item_id'))==str(iid):
                for key in flags:
                    if isinstance(obj.get(key),bool):
                        flags[key].add(str(obj[key]).lower())
            break
    if evidence is not None:
        evidence.update(item_ids=len(ids),matched_id=str(iid) in ids,
                        flags={k:sorted(v) for k,v in flags.items()},
                        sold_label=sold,live_label=live,reserved_label=reserved,
                        page_can_buy=sorted(set(re.findall(r'"can_buy"\s*:\s*(true|false)',text))),
                        in_stock='InStock' in text)
        from datetime import datetime, timezone
        from .html_adapter import age, val
        observed=datetime.now(timezone.utc)
        raw=val(soup.select_one('[itemprop="upload_date"]'))
        ts,unit=age(raw,observed)
        if ts is not None:
            evidence.update(display_age_min=round((observed.timestamp()-ts)/60,1),
                            display_precision=unit)
    if evidence is not None and evidence['matched_id'] and os.getenv('QUICK_GALLERY')=='1':
        evidence['gallery']=gallery(soup)
    state=classify_signals(flags,sold,live,reserved)
    if state!='likely_sold':
        return state,[]
    photos=[]
    for el in soup.select('meta[property="og:image"], img[data-testid^="item-photo-"], [data-testid^="item-photo-"] img'):
        url=el.get('content') or el.get('src') or ''
        if re.match(r'^https://images\d*\.vinted\.net/',url):
            photos.append(url)
    extra=tracker.page_extra(html).get('photos') or []
    photos.extend(u for u in extra if isinstance(u,str) and re.match(r'^https://images\d*\.vinted\.net/',u))
    return 'likely_sold', list(dict.fromkeys(photos))


def norm(name):
    return ''.join(c for c in unicodedata.normalize('NFKD',name.casefold()) if c.isalnum())


def assign(row, root, units):
    if not row.get('brand') or not row.get('price'):
        return None
    name=norm(row['brand'])
    for u in units:
        b,r,low,high=u
        if root!=r or not (low or 0)<=row['price']<(high or float('inf')):
            continue
        aliases=[norm(x) for x in b.split(' / ')]
        if name in aliases or (name=='yvessaintlaurent' and 'saintlaurent' in aliases):
            return u
    return None


def first_miss_mode():
    path=Path('experiments/render-request.txt')
    return (os.getenv('SALE_TRIAL')=='5h' and path.is_file() and
            path.read_text().splitlines()[:2]==['sales-5h-3','first-miss-pilot-v1'])


def observation(rec):
    ev=rec.get('evidence') or {}
    if rec.get('target_http') in (404,410):
        return 'unavailable'
    if rec.get('kind')!='detail' or not ev.get('matched_id'):
        return 'unresolved'
    status=rec.get('verdict','unknown')
    if status!='unknown':
        return status
    flags=ev.get('flags',{})
    if any('true' in flags.get(k,[]) for k in ('is_hidden','is_deleted','is_reserved')):
        return 'other_unavailable'
    return 'possible_sale' if ev.get('page_can_buy')==['false'] else 'matched_unknown'


class Book:
    threshold=2
    def __init__(self):
        self.items={}
        self.pending=deque()
        self.candidates=set()
        self.review={}
        self.first_seen={}
        self.baseline_id=None
        self.anchors=[]
        self.returned=set()
        self.closed=set()
        self.stats=Counter()

    def see(self,row,unit,at):
        i=row['id']
        if i in self.closed:
            self.stats['post_verdict_sightings']+=1
            return
        old=self.items.get(i,{})
        if old.get('last',-1)>at:
            return
        if old.get('miss',0)>=self.threshold:
            self.returned.add(i)
        self.items[i]=dict(row=row,unit=unit or old.get('unit'),last=at,miss=0,
                           promo=bool(row.get('promoted')),checked=old.get('checked',-1))

    def finish(self,unit,started,ended,covered,seen,floor):
        for i,v in list(self.items.items()):
            if i<floor:
                del self.items[i]
                continue
            if v['unit']!=unit or i in seen or v['last']>=started or v['promo']:
                continue
            if not covered:
                self.stats['skipped_missing_uncovered']+=1
                continue
            v['miss']+=1
            if v['miss']==1:
                v['first_miss']=ended
                self.stats['first_miss']+=1
            if self.threshold==1 and v['miss']==2 and i in self.review:
                self.review[i].setdefault('second_miss',ended)
            if v['miss']>=self.threshold and v['checked']<v['first_miss'] and not v.get('queued'):
                self.pending.append((i,v['last']))
                self.candidates.add(i)
                self.review.setdefault(i,dict(url=v['row'].get('url'),first_eligible=ended))
                if self.threshold==1 and v['miss']==1:
                    print('REVIEW',round(ended),f'https://www.vinted.it/items/{i}',flush=True)
                v['queued']=True


def gap_metrics(values,end):
    seq=[0]+values+[end]
    gaps=[round(b-a,1) for a,b in zip(seq,seq[1:])]
    return dict(polls=len(values),max_gap=max(gaps),over_23m=sum(g>1380 for g in gaps))


def checkpoint(book,base):
    tmp=Path('sale-state.tmp')
    tmp.write_text(json.dumps(dict(base=base,items=book.items,closed=sorted(book.closed),review=book.review,returned=sorted(book.returned),anchors=book.anchors,first_seen=book.first_seen,baseline_id=book.baseline_id)))
    tmp.replace('sale-state.json')


def restore(base):
    book=Book()
    path=Path('sale-state.json')
    if not path.exists():
        return book
    data=json.loads(path.read_text())
    shift=data['base']-base
    book.first_seen={int(i):v for i,v in data.get('first_seen',{}).items()}
    book.baseline_id=data.get('baseline_id')
    book.anchors=data.get('anchors',[])
    book.review={int(i):r for i,r in data.get('review',{}).items()}
    for entry in book.review.values():
        entry['first_eligible']+=shift
    book.candidates.update(book.review)
    book.returned.update(data.get('returned',[]))
    book.closed.update(data['closed'])
    for key,v in data['items'].items():
        i=int(key)
        if v['unit']:
            v['unit']=tuple(v['unit'])
        for field in ('last','checked','first_miss'):
            if field in v:
                v[field]+=shift
        if v.get('queued'):
            book.pending.append((i,v['last']))
            book.candidates.add(i)
            book.review.setdefault(i,dict(url=v["row"].get("url"),first_eligible=v["last"]))
        book.items[i]=v
    return book


def cooldown(rec,streak):
    if rec.get('api_http')==429:
        return max(rec.get('retry_after',0),min(300,30*2**min(4,streak)))
    return 30 if rec['kind'] in RETRY and rec['kind']!='no_cards' else 0


def residential(row,proxy):
    import requests
    start=time.monotonic()
    iid=row['id']
    rec=dict(worker=4,provider='DataImpulse',page=0,id=iid,kind='detail',verdict='unknown',body_bytes=0)
    try:
        if not re.fullmatch(r'https://www\.vinted\.it/items/'+str(iid)+r'(?:-[^/?#]+)?(?:\?[^#]*)?',row['url']):
            rec['verdict']='identity_unknown'
            return rec,{}
        with requests.Session() as session:
            session.trust_env=False
            session.proxies={'https':proxy}
            with session.get(row['url'].split('?')[0],headers={'User-Agent':tracker.UA,'Accept-Language':'it-IT,it;q=0.9'},timeout=(6,25),allow_redirects=False,stream=True) as resp:
                rec['target_http']=resp.status_code
                if resp.status_code in (404,410):
                    rec['verdict']='removed'
                    return rec,{}
                if resp.status_code!=200:
                    sample=next(iter(resp.iter_content(8192)),b'').lower()
                    rec['body_bytes']=resp.raw.tell()
                    rec['markers']=[k for k in ('captcha','cloudflare','datadome','dataimpulse','access denied','forbidden','proxy authentication') if k.encode() in sample]
                    rec['challenge']=resp.headers.get('cf-mitigated')=='challenge'
                    rec.update(kind='residential_http',stop=resp.status_code in (401,403,407,429))
                    return rec,{}
                buf=bytearray()
                for chunk in resp.iter_content(65536):
                    rec['body_bytes']=resp.raw.tell()
                    buf.extend(chunk)
                    if len(buf)>6000000:
                        rec['kind']='oversize_detail'
                        return rec,{}
                html=buf.decode('utf8','replace')
                evidence={}
                state,photos=verdict(html,resp.url,iid,evidence)
                rec.update(verdict=state,evidence=evidence,photo_urls=photos)
                # Compare original heuristic separately from explicit sold evidence.
                body=html.replace(chr(92)+'"', '"')
                reserved=set(re.findall(r'"is_reserved"\s*:\s*(true|false)',body))
                rec['legacy_match']=bool(state=='unknown' and evidence.get('matched_id') and
                    evidence['item_ids']==1 and evidence['page_can_buy']==['false'] and
                    reserved=={'false'} and not evidence['in_stock'] and
                    not re.search(r'"(?:is_hidden|is_deleted)"\s*:\s*true|"is_sold"\s*:\s*false',body))
                if rec['legacy_match']:
                    rec.update(verdict='possible_sale',photo_urls=tracker.page_extra(html).get('photos') or [])
    except Exception as exc:
        rec.update(kind='residential_error',error=type(exc).__name__,verdict='unknown')
    finally:
        rec['seconds']=round(time.monotonic()-start,2)
    return rec,{}


def diagnose():
    import requests
    proxy=os.environ.get('PROXY_URL','').strip()
    if not (urlsplit(proxy).hostname or '').endswith('.dataimpulse.com'):
        raise SystemExit('Missing DataImpulse configuration')
    def log(stage,**data):
        print('CHECK',stage,json.dumps(data),flush=True)
    with requests.Session() as session:
        session.trust_env=False
        session.proxies={'https':proxy}
        try:
            r=session.get('https://example.com/',timeout=(6,20),allow_redirects=False)
            log('transport',http=r.status_code,expected='Example Domain' in r.text)
        except Exception as exc:
            log('transport',error=type(exc).__name__)
    brands=json.loads(Path(tracker.SHOE_BRANDS).read_text())
    ids=sorted({i for group in brands.values() for i in group}|{1745,639289,9137093})
    fresh=None
    with ThreadPoolExecutor(3) as pool:
        jobs=[pool.submit(fetch,n,k,('all',ids,1),'16') for n,k in enumerate(workers()[:3],1)]
        for job in jobs:
            rec,rows=job.result()
            log('oracle',worker=rec['worker'],kind=rec['kind'],count=len(rows),partial=rec.get('partial_parse'))
            if rows and not rec.get('partial_parse') and len(rows)<=96:
                fresh=next((v for v in rows.values() if not v.get('promoted') and v.get('url')),fresh)
    prior=dict(id=11342277459,url='https://www.vinted.it/items/11342277459-louboutin-pigalle-beige-100mm')
    for stage,row in [('fresh',fresh),('prior',prior)]:
        if not row:
            continue
        rec,_=residential(row,proxy)
        rec['photos']=len(rec.pop('photo_urls',[]))
        log(stage,**rec)
        if rec.get('stop') or rec['kind']=='residential_error':
            raise SystemExit('Residential verification unavailable')
    if not fresh:
        raise SystemExit('No fresh control')

def export_review(book):
    import csv
    path=Path('manual-review.tmp')
    with path.open('w',newline='') as f:
        writer=csv.writer(f)
        writer.writerow(['id','url','observed_status','notes','pending','reappeared','last_http','last_verdict'])
        for i,row in book.review.items():
            url=row.get('url') or ''
            if not url.startswith('https://www.vinted.it/items/') or listing_id(url)!=i:
                url='https://www.vinted.it/items/'+str(i)
            writer.writerow([i,url,'','',bool(book.items.get(i,{}).get('queued')),
                             i in book.returned,row.get('http'),row.get('status')])
    path.replace('manual-review.csv')


def age_window(i,pts,base,v,now,ev):
    # Relative display ages are rounded down; retain the full uncertainty interval.
    raw=tracker.time_of(i,pts)
    since_seen=now-v['last']
    width={'minute':60,'hour':3600,'day':86400}.get(ev.get('display_precision'))
    if width and 'display_age_min' in ev:
        youngest=ev['display_age_min']*60
        oldest=youngest+width
        if oldest<since_seen:
            return None,None,'display_conflict'
        return max(0,youngest-since_seen),oldest,'display_range'
    if raw is None or raw>base+v['last'] or i>pts[-1][1]:
        return None,None,'uncalibrated'
    return base+v['last']-raw,base+now-raw,'id_estimate'


def daily_counts(book):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    zone=ZoneInfo('Europe/Rome')
    days={}
    for t,b,root,kind in book.first_seen.values():
        dt=datetime.fromtimestamp(t,zone)
        day=days.setdefault(dt.date().isoformat(),dict(baseline=0,older_or_uncertain=0,
                            new_id_estimate=0,by_brand=Counter(),by_root=Counter(),by_hour=Counter()))
        day[kind]+=1
        if kind=='new_id_estimate':
            day['by_brand'][b]+=1
            day['by_root'][root]+=1
            day['by_hour'][dt.strftime('%H%z')]+=1
    return days


class DirectCheck:
    """One sequential direct verifier, isolated from catalog workers."""
    def __init__(self):
        import requests
        self.session=requests.Session()
        self.session.trust_env=False
        self.session.headers.update({'User-Agent':tracker.UA,'Accept-Language':'it-IT,it;q=0.9'})

    def __call__(self,row,unused=None):
        from .oracle_diagnostic import refused, describe
        from unittest.mock import patch
        started=time.monotonic()
        iid,url=row['id'],row['url']
        rec=dict(worker=4,provider='direct',id=iid,kind='direct_error',
                 verdict='unknown',body_bytes=0)
        try:
            if not url.startswith('https://www.vinted.it/items/') or listing_id(url)!=iid:
                rec['verdict']='identity_unknown'
                return rec,{}
            with self.session.get(url,timeout=(6,30),allow_redirects=False,stream=True) as r:
                rec['target_http']=r.status_code
                if r.status_code in (401,403,407,429) or r.headers.get('cf-mitigated')=='challenge':
                    rec.update(stop=True,kind='direct_refused',
                               challenge=r.headers.get('cf-mitigated')=='challenge',
                               retry_after_seconds=int(r.headers['Retry-After']) if r.headers.get('Retry-After','').isdigit() else None)
                    return rec,{}
                if r.status_code in (404,410):
                    rec.update(kind='detail',verdict='unavailable')
                    return rec,{}
                if r.status_code!=200:
                    return rec,{}
                data=bytearray()
                for chunk in r.iter_content(65536):
                    data.extend(chunk)
                    if len(data)>6000000:
                        return rec,{}
                rec['body_bytes']=len(data)
                r._content=bytes(data)
                if refused(describe(r)):
                    rec.update(stop=True,kind='direct_refused')
                    return rec,{}
                ev={}
                strict,photos=verdict(r.text,r.url,iid,ev)
                with patch.object(tracker,'get',return_value=r):
                    legacy,det=tracker.check_state(None,iid,'')
                rec.update(kind='detail',legacy=legacy,strict=strict,evidence=ev)
                if not ev.get('matched_id') or ev.get('item_ids')!=1:
                    rec['verdict']='identity_unknown'
                elif strict=='conflict' or any('true' in ev['flags'][k] for k in ('is_deleted','is_hidden')):
                    rec['verdict']='conflict'
                elif strict=='reserved' or legacy=='reserved':
                    rec['verdict']='reserved'
                elif strict=='live' or legacy=='live':
                    rec['verdict']='live' if legacy!='sold' and strict!='likely_sold' else 'conflict'
                elif strict=='likely_sold':
                    rec.update(verdict=strict,photo_urls=photos or det.get('extra',{}).get('photos',[]))
                elif (legacy=='sold' and ev['page_can_buy']==['false'] and not ev['in_stock']
                      and 'false' not in ev['flags']['is_sold']):
                    rec.update(verdict='possible_sale',photo_urls=det.get('extra',{}).get('photos',[]))
            return rec,{}
        except Exception as exc:
            rec['error']=type(exc).__name__
            return rec,{}
        finally:
            rec['seconds']=round(time.monotonic()-started,2)


def review_mode():
    path=Path('experiments/render-request.txt')
    return (os.getenv('SALE_TRIAL')=='5h' and path.is_file() and
            path.read_text().splitlines()[:2]==['sales-5h-3','quick-review-v2'])


def shadow(rec):
    ev=rec.get('evidence') or {}
    if rec.get('target_http') in (404,410):
        return 'unavailable'
    if rec.get('target_http')!=200 or rec.get('kind')!='detail' or not ev.get('matched_id'):
        return 'unresolved'
    if rec.get('verdict','unknown')!='unknown':
        return rec['verdict']
    flags=ev.get('flags',{})
    if any('true' in flags.get(k,[]) for k in ('is_reserved','is_hidden','is_deleted')):
        return 'other_unavailable'
    if 'false' in flags.get('is_sold',[]) or ev.get('in_stock'):
        return 'matched_unknown'
    return observation(rec)


def gallery(soup):
    urls=[]
    slots=soup.select('img[data-testid^="item-photo-"], [data-testid^="item-photo-"] img')
    for img in slots:
        if img.find_parent('a',href=re.compile('/items/')):
            continue
        url=img.get('data-src') or img.get('src') or ''
        if re.match(r'^https://images[0-9]*[.]vinted[.]net/',url) and url not in urls:
            urls.append(url)
    return dict(visible_slots=len(slots),urls=urls)


def main():
    request=Path('experiments/render-request.txt')
    if os.getenv('SALE_TRIAL')=='5h' and request.exists() and request.read_text().splitlines()==['sales-5h-3','prada-only-11384839220']:
        os.environ['QUICK_GALLERY']='1'
        row=dict.fromkeys(('title','price','size','condition','thumbnail'))
        row.update(id=11384839220,brand='Prada',verify_sale=True,
                   url='https://www.vinted.it/items/11384839220-bottes-prada-linea-rossa-vintage-90s-00s-cuir-leather-vera-pelle-stivali')
        rec,_=fetch(1,workers()[0],('Prada',row,0))
        rec.update(item_id=row['id'],alternative=shadow(rec))
        Path('sale-events.jsonl').write_text(json.dumps(rec)+'\n')
        print('single item',rec['kind'],rec.get('target_http'),rec.get('verdict'),rec['alternative'],len(rec.get('evidence',{}).get('gallery',{}).get('urls',[])))
        return
    direct=os.getenv('SALE_TRIAL')=='direct5h'
    next_check=0
    verifier=DirectCheck() if direct else residential
    prefix='direct' if direct else 'paid'
    paid=os.getenv('SALE_TRIAL')=='hybrid5h'
    proxy=os.getenv('PROXY_URL','').strip()
    if paid:
        parsed=urlsplit(proxy)
        if parsed.scheme not in ('http','https') or not (parsed.hostname or '').endswith('.dataimpulse.com'):
            raise SystemExit('Missing or unsupported DataImpulse PROXY_URL')
    paid_disabled=False
    bad_paid=0
    keys=workers()[:3]
    brands=json.loads(Path(tracker.SHOE_BRANDS).read_text())
    brands['Miu Miu / Maison Margiela / Ferragamo']=[1745,639289,9137093]
    merged=sorted({i for group in brands.values() for i in group})
    units=interleave([tuple(u) for u in tracker.shoe_units(json.loads(Path(tracker.SHOE_BANDS).read_text()),list(brands))])
    pts=tracker.clock_points(tracker.load_state())
    if len(pts)<2:
        raise SystemExit('Missing clock calibration')
    base=time.time()
    start=time.monotonic()
    elapsed=lambda:time.monotonic()-start
    print('sale_trial_v2',len(keys),'workers',len(units),'bands','clock_age_hours',round((base-pts[-1][0])/3600,1),flush=True)
    stats,states=Counter(),Counter()
    segment=int(os.getenv('DIRECT_SEGMENT','0')) if direct else 0
    if segment>1 and not Path('sale-state.json').exists():
        raise SystemExit('Missing handoff checkpoint')
    extended_review=(os.getenv('SALE_TRIAL')=='5h' and request.is_file() and
                     request.read_text().splitlines()==['sales-5h-3','first-miss-3h-20270101'])
    quick=extended_review or review_mode()
    pilot=quick or first_miss_mode()
    if quick:
        os.environ['QUICK_GALLERY']='1'
        print('Three Oracle workers, review minutes',180 if extended_review else 75,flush=True)
    book=Book() if pilot else restore(base)
    follow=[]
    sampled=set()
    if pilot:
        book.threshold=1
        if not quick: print('FIRST_MISS_PILOT 9000 seconds',flush=True)
    if segment>1:
        previous=json.loads(Path('sale-summary.json').read_text())
        if previous.get('segment')!=segment-1 or previous.get('verification_paused') or previous.get('stopped'):
            raise SystemExit('Invalid or paused previous segment')
        stats['handoff_gap_seconds']=round(base-previous['checkpoint_epoch'],2)
        stats['restored_candidates']=len(book.candidates)
        stats['restored_pending']=len(book.pending)
    if direct:
        for t,i in book.anchors:
            if t>pts[-1][0] and i>pts[-1][1]:
                pts.append((t,i))
    preflight=os.getenv('SALE_TRIAL')=='preflight'
    extended=preflight and os.getenv('CONTINUOUS_SWEEPS')=='1'
    short=preflight or os.getenv('SALE_TRIAL')=='45m'
    probes=deque()
    controls=set()
    if preflight:
        for url in ['https://www.vinted.it/items/11319717760-pumps-von-saint-laurent-orginal', 'https://www.vinted.it/items/11322877149-golden-goose-femme', 'https://www.vinted.it/items/11332175164-bottega-veneta-sneakers-orbit-flash-sea-salt-black-taile-47-eu', 'https://www.vinted.it/items/11337067198-maison-margiela-gats', 'https://www.vinted.it/items/11337638541-prada-cup', 'https://www.vinted.it/items/11339286362-prada-boots', 'https://www.vinted.it/items/11339406617-neuf-38', 'https://www.vinted.it/items/11339603590-maison-margielagats-size-39']:
            probes.append(dict.fromkeys(('title','brand','condition','size','price','thumbnail')) |
                          dict(id=listing_id(url),url=url,verify_sale=True,source='overnight'))
    window,limit=(2700,810) if short else (WINDOW,LIMIT)
    stress=direct or paid or os.getenv('SALE_TRIAL')=='5h'
    if stress:
        window,limit=(14400,4320) if segment==5 else (18000,5400)
    if preflight:
        window,limit=int(os.environ['PREFLIGHT_END'])-int(base),2400
        if window<60:
            raise SystemExit('Preflight window closed')
    rescanned=set()
    if pilot:
        window,limit=9000,2700
    if quick:
        window,limit=(10800,3240) if extended_review else (4500,1350)
    deadline=window-20
    if short or stress:
        os.environ['SALE_END_MONOTONIC']=str(start+window-10)
    ready=[0]*3
    streak=[0]*4
    fast,full,retry=deque(),deque(),deque()
    active={}
    jobs={}
    idle=list(range(3))
    polls=defaultdict(list)
    covered=defaultdict(list)
    last_head={}
    tick=next_full=issued=failures=0
    stop=False
    def report():
        if pilot:
            stats['followup_remaining']=len(follow)
            stats['sampled']=len(sampled)
            export_review(book)
        checkpoint(book,base)
        end=elapsed()
        gaps=[gap_metrics(covered[u],end) for u in units]
        data=dict(tracked=len(book.items),clock_age_hours=round((base+end-pts[-1][0])/3600,2),
                  newest_age_minutes=round((base+end-tracker.time_of(max(book.items),pts))/60,1) if book.items else None,
                  target_sweeps=2 if short and not extended else None,retries_pending=len(retry),seconds=round(end,1),requests=issued,stopped=stop,stats=dict(stats),
                  bands=len(units),ever_covered=sum(g['polls']>0 for g in gaps),
                  bands_covered_twice=sum(g['polls']>=2 for g in gaps),
                  bands_gap_over_23m=sum(g['over_23m']>0 for g in gaps),
                  fast_gaps={r:gap_metrics(polls[r],end) for r in tracker.ROOTS},
                  candidates=len(book.candidates),reappeared=len(book.returned),
                  tracking=dict(book.stats),states=dict(states),pending=len(book.pending),
                  eligible_pending=sum(v['queued'] for v in book.items.values() if v.get('queued')),
                  currently_unmapped=sum(v['unit'] is None for v in book.items.values()))
        if direct:
            data.update(segment=segment,checkpoint_epoch=base+end,verification='direct',verification_paused=paid_disabled,
                        review_rows=len(book.review),clock_samples=len(book.anchors))
            if data['newest_age_minutes'] is not None and (data['newest_age_minutes']<0 or max(book.items)>pts[-1][1]):
                data['newest_age_minutes']=None
            export_review(book)
            data['daily_uploads']=daily_counts(book)
        Path('sale-summary.json').write_text(json.dumps(data,indent=2))
        print('sale_summary',json.dumps(data),flush=True)

    def push(worker,lane,u,page,attempt,record=None):
        nonlocal issued
        b,root,lo,hi=u
        arg=record if page==0 else merged if lane=='fast' else brands[b]
        f=pool.submit(fetch,worker+1,keys[worker],(b,arg,page),root,lo,hi)
        jobs[f]=(worker,lane,u,page,attempt,record,elapsed())
        issued+=1

    with ThreadPoolExecutor(4 if paid or direct else 3) as pool, open('sale-pages.jsonl','w') as log, open('sale-events.jsonl','w') as events:
        while jobs or (not stop and issued<limit and elapsed()<deadline):
            now=elapsed()
            # Reserve the final five minutes and 30 requests for outstanding checks.
            draining=extended_review and (now>=window-300 or issued>=limit-30)
            if draining and not jobs and not book.pending and not follow:
                break
            if quick and not extended_review and book.review:
                oldest=min(x['first_eligible'] for x in book.review.values())
                if now-oldest>=480 or stats['verify_requests']>=6:
                    deadline=min(deadline,now)
            if not draining and now<deadline and now>=tick:
                fast.extend((('all',r,None,None),1) for r in tracker.ROOTS)
                tick+=FAST
            if not draining and now<deadline and now>=next_full and not full and not active and (extended or not short or stats['sweeps_started']<2):
                rescanned.clear()
                full.extend((u,1) for u in units)
                stats['sweeps_started']+=1
                next_full=now+(0 if quick else SWEEP)
            if (paid or direct) and now>=next_check and not paid_disabled and not stop and now<deadline and issued<limit and not any(a[1]=='verify' for a in jobs.values()):
                while book.pending:
                    iid,last=book.pending.popleft()
                    v=book.items.get(iid)
                    if not v or v['last']!=last or v['miss']<book.threshold:
                        continue
                    if not direct and stats['paid_attempts']>=300:
                        book.pending.appendleft((iid,last))
                        paid_disabled=True
                        stats["paid_cap"]=1
                        break
                    v['checked']=now
                    stats[prefix+'_attempts']+=1
                    jobs[pool.submit(verifier,v['row'],proxy)]=(3,'verify',v['unit'],0,0,v['row'],now)
                    issued+=1
                    break
            while idle and not stop and issued<limit and elapsed()<deadline:
                idle.sort(key=lambda w:ready[w],reverse=True)
                if ready[idle[-1]]>elapsed():
                    break
                due=next((x for x in retry if x[0]<=elapsed() and (x[1] is None or x[1] in idle)),None)
                urgent=quick and book.pending and not any(a[1] in ('verify','probe') for a in jobs.values())
                if not draining and due and not fast and not urgent and (due[1] is None or ready[due[1]]<=elapsed()):
                    retry.remove(due)
                    w=idle.pop() if due[1] is None else due[1]
                    if due[1] is not None:
                        idle.remove(w)
                    push(w,*due[2:])
                elif fast and not draining and not (extended_review and urgent):
                    u,page=fast.popleft()
                    push(idle.pop(), 'fast',u,page,0)
                elif pilot and not urgent and follow and follow[0][0]<=elapsed() and not any(a[1] in ('verify','probe') for a in jobs.values()):
                    _,record=follow.pop(0)
                    push(idle.pop(),'probe',('followup','diagnostic',None,None),0,0,record)
                elif not (paid or direct) and book.pending and not any(args[1]=='verify' or (pilot and args[1]=='probe') for args in jobs.values()):
                    iid,last=book.pending.popleft()
                    v=book.items.get(iid)
                    if not v or v['last']!=last or v['miss']<book.threshold:
                        continue
                    v['checked']=elapsed()
                    v['row']['verify_sale']=True
                    push(idle.pop(),'verify',v['unit'],0,0,v['row'])
                elif probes and not any(args[1] in ('probe','verify') for args in jobs.values()):
                    record=probes.popleft()
                    push(idle.pop(),'probe',(record['source'],'diagnostic',None,None),0,0,record)
                elif full and not draining:
                    u,page=full.popleft()
                    if page==1:
                        active[u]=[elapsed(),set(),set()]
                    push(idle.pop(),'full',u,page,0)
                else:
                    break
            if not jobs:
                if not stop and issued<limit and elapsed()<deadline:
                    time.sleep(1)
                continue
            done,_=wait(jobs,timeout=1,return_when=FIRST_COMPLETED)
            for future in done:
                worker,lane,u,page,attempt,record,sent=jobs.pop(future)
                if worker!=3: idle.append(worker)
                rec,rows=future.result()
                now=elapsed()
                limited=rec.get('api_http')==429
                server_error=rec.get('api_http') in (500,502,503,504)
                pause=cooldown(rec,streak[worker])
                if server_error:
                    rec['stop']=False
                    pause=30*(attempt+1)
                    stats['api_5xx']+=1
                if quick and limited:
                    # Respect the rate limit across the entire pool, including in-flight completions.
                    ready=[max(t,now+pause) for t in ready]
                if worker!=3: streak[worker]=streak[worker]+1 if limited else 0
                if worker!=3:
                    ready[worker]=max(ready[worker],now+pause)
                else:
                    next_check=now+(2.5 if rec['kind']=='detail' else 30) if direct else now
                    stats[prefix+'_body_bytes']+=rec['body_bytes']
                    bad_paid=bad_paid+1 if rec['kind']!='detail' else 0
                    if rec.get('stop') or bad_paid>=3:
                        paid_disabled=True
                        stats[prefix+'_disabled']=1
                        rec['verification_paused']=True
                        rec['stop']=False
                if pause:
                    rec['cooldown_seconds']=pause
                    stats['cooldowns']+=1
                if limited:
                    stats['api_429']+=1
                    rec['stop']=False
                stop |= rec.get('stop',False)
                stats[lane+'_requests']+=1
                stats[rec['kind']]+=1
                rec.update(lane=lane,root=u[1],low=u[2],high=u[3],sent=round(sent,2),attempt=attempt)
                if pilot and lane in ('verify','probe'):
                    rec.update(item_id=record['id'],finished=now,signal=observation(rec))
                    if lane=='probe':
                        rec.update(offset_min=record['offset'],reference=record['reference'])
                incomplete=lane!='verify' and (rec.get('partial_parse') or len(rows)>96)
                transient=server_error or limited or incomplete or rec['kind'] in RETRY or rec.get('target_http') in (500,502,503,504)
                if worker==3: transient=False
                failures=failures+1 if transient and not pause and not incomplete else 0
                stop |= failures>=6
                if lane=='verify' and rec.get('evidence',{}).get('page_can_buy')==['false']:
                    stats['legacy_unbuyable_pages']+=1
                if transient and not (pilot and page==0) and not stop and attempt<(2 if limited or server_error else 1):
                    print(json.dumps(rec),file=log,flush=True)
                    retry.append((now+pause,worker if limited or pause else None,lane,u,page,attempt+1,record))
                    stats['retry_queued']+=1
                    continue
                if attempt:
                    stats['retry_failed' if transient or rec['kind'] not in ('parsed','detail') else 'retry_completed']+=1
                if direct and lane=='fast' and rows and not incomplete:
                    top=max((i for i,r in rows.items() if not r.get('promoted')),default=0)
                    if top>pts[-1][1] and base+now>pts[-1][0]:
                        pts.append((base+now,top))
                        book.anchors.append(pts[-1])
                floor=tracker.id_at(base+now-72*3600,pts)
                grace=tracker.id_at(base+now-84*3600,pts)
                if lane=='probe':
                    status=rec.get('verdict',rec['kind'])
                    stats[record['source']+'_'+status]+=1
                    rec.update(probe_id=record['id'],photo_count=len(rec.pop('photo_urls',[])))
                elif lane=='verify':
                    i=record['id']
                    v=book.items.get(i)
                    status=rec.get('verdict','removed' if rec.get('target_http') in (404,410) else 'unknown')
                    if quick and status=='removed':
                        status='unknown'
                    if pilot:
                        entry=book.review[i]
                        entry.update(status=status,http=rec.get('target_http'))
                        entry.setdefault('checks',[]).append(dict(sent=sent,finished=now,signal=observation(rec)))
                        if quick and observation(rec)=='unresolved' and now+120<deadline and not rec.get('stop'):
                            follow.append((now+max(120,pause),dict(record,source='retry5',offset=max(120,pause)/60,reference=now)))
                            follow.sort(key=lambda x:x[0])
                        if not quick and observation(rec)=='unresolved' and len(entry['checks'])==1 and now+300<deadline:
                            follow.append((now+300,dict(record,source='retry5',offset=5,reference=now)))
                            follow.sort(key=lambda x:x[0])
                        if not quick and i not in sampled and len(sampled)<8 and now+3600<deadline:
                            sampled.add(i)
                            for delay in (15,30,60):
                                follow.append((now+60*delay,dict(record,source='followup',offset=delay,reference=now)))
                            follow.sort(key=lambda x:x[0])
                    if direct:
                        book.review[i].update(http=rec.get('target_http'),status=status)
                        print('direct_check',i,status,rec.get('target_http'),flush=True)
                        if paid_disabled:
                            print('::warning::Direct verification paused. Pending IDs remain in manual-review.csv.',flush=True)
                    if pilot and (not v or v['row'] is not record):
                        rec['stale']=True
                        print(json.dumps(rec),file=log,flush=True)
                    if not v or v['row'] is not record:
                        stats['stale_check']+=1
                        continue
                    states[status]+=1
                    v['queued']=False
                    age=base-tracker.time_of(i,pts)
                    low,high=age+v['last'],age+now
                    event=dict(id=i,status=status,last_seen_age_min=round(low/60,1),
                               first_missing_age_min=round((age+v['first_miss'])/60,1),
                               verified_age_min=round(high/60,1),brand=record['brand'])
                    event['evidence']=rec.get('evidence',{})
                    event['request_kind']=rec['kind']
                    if quick:
                        event.update(alternative=shadow(rec),detected_epoch=base+v['first_miss'],
                                     sent_epoch=base+sent,finished_epoch=base+now,
                                     queue_seconds=round(sent-v['first_miss'],2),
                                     http=rec.get('target_http'),api_http=rec.get('api_http'))
                        if status=='removed':
                            event['status']='unknown'
                        stats['shadow_'+event['alternative']]+=1
                    if direct:
                        event.update(url=record['url'],legacy=rec.get('legacy'),strict=rec.get('strict'),http=rec.get('target_http'))
                        stats['direct_http_'+str(rec.get('target_http'))]+=1
                    if 'display_age_min' in event['evidence']:
                        event['id_age_minus_display_min']=round(high/60-event['evidence']['display_age_min'],1)
                    if direct:
                        low,high,source=age_window(i,pts,base,v,now,event['evidence'])
                        event['age_source']=source
                        stats[source]+=1
                        if source!='id_estimate':
                            for k in ('last_seen_age_min','first_missing_age_min','verified_age_min'):
                                event[k]=None
                            if low is not None:
                                event.update(last_seen_min_age_bound=round(low/60,1),
                                             verified_max_age_bound=round(high/60,1))
                        if low is None:
                            low,high=-1,-1
                    if status=='possible_sale':
                        stats['possible_sale_photos']+=len(rec.get('photo_urls',[]))
                        stats['possible_estimated_72h']+=int(0<=low<=high<=72*3600)
                        event.update(photos=rec.pop('photo_urls',[]),listing=record)
                    if status=='likely_sold':
                        event.update(photos=rec.pop('photo_urls',[]),listing=record)
                        stats['sold_estimated_72h']+=int(0<=low<=high<=72*3600)
                        stats['sold_last_seen_after_23m']+=int(low>=1380)
                        stats['photo_urls']+=len(event['photos'])
                    print(json.dumps(event),file=events,flush=True)
                    if pilot:
                        print(json.dumps(rec),file=log,flush=True)
                        # Keep observing the catalogue even after a verdict for paired comparison.
                        continue
                    if status in ('likely_sold','removed'):
                        book.closed.add(i)
                        del book.items[i]
                    elif status in ('live','reserved'):
                        v.update(miss=0,last=now)
                    elif direct and rec['kind']=='direct_error' and not paid_disabled and not v.get('transport_retry'):
                        v.update(queued=True,transport_retry=True)
                        book.pending.append((i,v['last']))
                        stats['direct_retry_queued']+=1
                    elif paid_disabled:
                        v['queued']=True
                        book.pending.append((i,v['last']))
                    elif direct and status=='possible_sale':
                        pass  # Keep open so reappearances can invalidate the prediction.
                    elif v.get('rechecks',0)<1:
                        # Allow one more check only after another covered miss.
                        v['rechecks']=1
                        v['checked']=v['first_miss']-1
                        stats['deferred_checks']+=1
                else:
                    valid=bool(rows) and len(rows)<=96 and not rec.get('partial_parse')
                    if len(rows)>96:
                        stats['oversized']+=1
                    if valid:
                        stats[lane+'_usable']+=1
                        if preflight and lane=='fast' and u[1] not in controls:
                            control=next((r for r in rows.values() if r.get('url') and not r.get('promoted')),None)
                            if control:
                                controls.add(u[1])
                                probes.append(dict(control,verify_sale=True,source='fresh'))
                    for i,row in rows.items():
                        if i<floor and i not in book.items:
                            continue
                        unit=assign(row,u[1],units) if lane=='fast' or not valid else u
                        if valid or i in book.items:
                            if (direct or pilot) and valid and i not in book.first_seen:
                                kind=('baseline' if book.baseline_id is None else
                                      'new_id_estimate' if i>book.baseline_id else 'older_or_uncertain')
                                if pilot and kind=='new_id_estimate' and (lane!='fast' or not polls[u[1]] or now-polls[u[1]][-1]>360):
                                    kind='older_or_uncertain'
                                book.first_seen[i]=(base+now,row.get('brand') or 'Unknown',u[1],kind)
                            book.see(row,unit,sent)
                    if lane=='fast':
                        if valid:
                            polls[u[1]].append(now)
                            if u[1] in last_head and not last_head[u[1]].intersection(rows):
                                stats['head_no_overlap']+=1
                            last_head[u[1]]=set(rows)
                    else:
                        begun,seen,organic=active[u]
                        ids={i for i,r in rows.items() if not r['promoted']}
                        overlap=bool(organic.intersection(ids))
                        seen.update(rows)
                        organic.update(ids)
                        if valid and not overlap and len(ids)>=3 and median(ids)<=grace:
                            outcome='boundary'
                            covered[u].append(now)
                        elif not valid or overlap or page>=10 or len(rows)<96:
                            outcome='overlap' if overlap else 'uncovered'
                        else:
                            outcome='next'
                            full.appendleft((u,page+1))
                        stats[outcome]+=1
                        rec['outcome']=outcome
                        if outcome!='next':
                            if (stress or preflight) and outcome=='overlap' and u not in rescanned and len(rescanned)<6:
                                # Restart from page one without counting this pass as a miss.
                                rescanned.add(u)
                                full.append((u,1))
                                stats['overlap_rescans']+=1
                            elif u in rescanned and outcome=='boundary':
                                stats['overlap_recovered']+=1
                            book.finish(u,begun,now,outcome=='boundary',seen,grace)
                            if extended_review and book.pending:
                                export_review(book)
                            del active[u]
                            if not active and not full:
                                stats['sweeps_finished']+=1
                                if (direct or pilot) and book.baseline_id is None and book.first_seen:
                                    book.baseline_id=max(book.first_seen)
                                report()
                print(json.dumps(rec),file=log,flush=True)
                if sum(stats[k+'_requests'] for k in ('fast','full','verify'))%25==0:
                    report()
    report()
    if paid_disabled:
        raise SystemExit(('Direct' if direct else 'Residential')+' verification paused, see saved candidate queue')
    if extended_review:
        print('REVIEW_END',len(book.review),'pending',len(book.pending),'followups',len(follow),flush=True)
        if elapsed()<window-301 and issued<limit-30:
            raise SystemExit('Early review stop')
    if quick and not book.review:
        raise SystemExit("No covered disappearance observed")
    if stress and not quick and (stats['sweeps_finished']<3 or elapsed()<deadline):
        raise SystemExit('Stress trial incomplete')
    if short and stats['sweeps_finished']<2:
        raise SystemExit('Incomplete: fewer than two sweeps finished')
    if stop or not stats['boundary']:
        raise SystemExit('Trial stopped or no reliable boundaries')

if __name__=='__main__':
    main()
