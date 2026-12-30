"""Paired catalog audit. No item checks or sale-state writes."""
import json, os, time, threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from .sale_trial import tracker, fetch, workers, interleave, norm, cooldown
from .adaptive_probe import coverage

BRANDS=('Golden Goose','Gucci')
ROOT='16'
WARM=900
WINDOW=7200


def summarize(pages, elapsed):
    hits={}
    heads=Counter()
    for p in pages:
        if not p['valid']:
            continue
        lane=p['lane']
        if p['sent']<WARM and p['page']==1:
            heads[lane,p['brand']]+=1
        for i,b in p['ids']:
            r=hits.setdefault(i,dict(id=i,brand=b))
            if b in BRANDS:
                r['brand']=b
            r[lane]=min(r.get(lane,p['at']),p['at'])
    result={}
    for b in BRANDS:
        rows=[r for r in hits.values() if r['brand']==b]
        for r in rows:
            r['first']=min(r.get(k,float('inf')) for k in 'ABC')
        baseline=max((r['id'] for r in rows if r['first']<=WARM),default=0)
        ready=bool(baseline and heads['A','all'] and heads['B',b])
        for r in rows:
            r['group']=('baseline' if r['first']<=WARM else 'uncertain' if not ready or r['id']<=baseline
                        else 'recent' if elapsed-r['first']<1380 else 'eligible')
        cohort=[r for r in rows if r['group']=='eligible']
        counts=Counter(''.join(k for k in 'ABC' if k in r) for r in cohort)
        result[b]=dict(baseline_ready=ready,groups=dict(Counter(r['group'] for r in rows)),
                       combinations=dict(counts),union=len(cohort),
                       within_23m={k:sum(r.get(k,float('inf'))-r['first']<=1380 for r in cohort) for k in 'ABC'},
                       missed_by_A=[r['id'] for r in cohort if 'A' not in r])
    Path('discovery-ids.json').write_text(json.dumps([r for r in hits.values() if r['brand'] in BRANDS]))
    return result


def main():
    keys=workers()[:3]
    brands=json.loads(Path(tracker.SHOE_BRANDS).read_text())
    merged=sorted({i for g in brands.values() for i in g}|{1745,639289,9137093})
    units=interleave([tuple(u) for u in tracker.shoe_units(json.loads(Path(tracker.SHOE_BANDS).read_text()),BRANDS) if u[1]==ROOT])
    pts=tracker.clock_points(tracker.load_state())
    start=time.monotonic()
    os.environ['SALE_END_MONOTONIC']=str(start+WINDOW)
    now=lambda:round(time.monotonic()-start,2)
    lock=threading.Lock()
    stop=threading.Event()
    pages=[]
    def lane(n):
        k='ABC'[n]
        tasks=([('all',ROOT,None,None)] if n==0 else [(b,ROOT,None,None) for b in BRANDS] if n==1 else units)
        history={}
        cycle=0
        while not stop.is_set() and now()<WINDOW-20:
            due=now()+(180 if n!=2 else 720)
            cycle+=1
            for b,root,lo,hi in tasks:
                seen=set()
                for page in range(1,2 if n==0 else 11):
                    if stop.is_set() or now()>=WINDOW-20:
                        return
                    sent=now()
                    rec,rows=fetch(n+1,keys[n],(b,merged if n==0 else brands[b],page),root,lo,hi)
                    valid=bool(rows) and len(rows)<=96 and not rec.get('partial_parse')
                    ids={i for i,r in rows.items() if not r.get('promoted')}
                    outcome='invalid'
                    if valid:
                        if n==0:
                            outcome='head'
                        elif n==1:
                            outcome=('overlap_previous' if ids & history.get(b,set()) else
                                     'first_head' if b not in history else
                                     'short' if len(rows)<96 else 'next' if page<10 else 'cap')
                        else:
                            outcome=coverage(rows,seen,tracker.id_at(time.time()-84*3600,pts),page,False)
                        seen.update(ids)
                    p=dict(lane=k,brand=b,low=lo,high=hi,page=page,cycle=cycle,sent=sent,at=now(),
                           kind=rec['kind'],http=rec.get('api_http'),valid=valid,outcome=outcome,
                           ids=[(i,next((name for name in BRANDS if norm(name)==norm(r.get('brand') or '')),None) if n==0 else b) for i,r in rows.items()])
                    with lock:
                        pages.append(p)
                        print(json.dumps(p),file=log,flush=True)
                    if rec.get('stop') and rec.get('api_http') not in (429,500,502,503,504):
                        stop.set()
                        return
                    pause=max(cooldown(rec,1),30 if rec.get('api_http') in (500,502,503,504) else 0)
                    stop.wait(min(pause,max(0,WINDOW-now())))
                    if outcome!='next':
                        break
                if n==1 and seen:
                    history[b]=seen
            stop.wait(max(0,min(due,WINDOW)-now()))
    with open('discovery-pages.jsonl','w') as log, ThreadPoolExecutor(3) as pool:
        list(pool.map(lane,range(3)))
    report=dict(seconds=now(),stopped=stop.is_set(),brands=summarize(pages,now()),
                outcomes=dict(Counter(p['outcome'] for p in pages)))
    Path('discovery-summary.json').write_text(json.dumps(report,indent=2))
    print(report)
    if stop.is_set() or not all(v['baseline_ready'] for v in report['brands'].values()):
        raise SystemExit('Incomplete discovery audit')


def control(ids):
    from .compare_checks import probe
    import requests
    if len(ids)!=300 or len(set(ids))!=300 or not all(i.isdigit() and 8<=len(i)<=14 for i in ids):
        raise ValueError('Expected 300 unique item IDs')
    keys=workers()[:3]
    stop=threading.Event()
    lock=threading.Lock()
    end=time.monotonic()+6600
    results=[]
    def visit(n,key):
        with requests.Session() as session:
            session.trust_env=False
            for iid in ids[n::len(keys)]:
                if stop.is_set() or time.monotonic()>=end:
                    break
                row=dict(id=int(iid),started=time.time(),worker=n+1)
                try:
                    probe(session,'render','https://www.vinted.it/items/'+iid,key,row)
                except Exception as exc:
                    row['error']=type(exc).__name__
                row['finished']=time.time()
                if row.get('stop'):
                    stop.set()
                with lock:
                    results.append(row)
                    with open('discovery-pages.jsonl','a') as f:
                        print(json.dumps(row),file=f)
                if row.get('error') or row.get('api_http')!=200:
                    stop.wait(10)
    Path('discovery-ids.json').write_text(json.dumps(ids))
    Path('discovery-pages.jsonl').write_text('')
    with ThreadPoolExecutor(3) as pool:
        jobs=[pool.submit(visit,n,k) for n,k in enumerate(keys)]
        for job in jobs:
            job.result()
    summary=dict(attempted=len(results),unattempted=300-len(results),stopped=stop.is_set(),
                 strict=dict(Counter(r.get('strict') or 'unknown' for r in results)))
    Path('discovery-summary.json').write_text(json.dumps(summary))
    print(summary)
    if len(results)<300:
        raise SystemExit('Partial control observation')

if __name__=='__main__':
    lines=Path('experiments/render-request.txt').read_text().splitlines()
    if len(lines)>1 and lines[1].startswith('control300-'):
        control(Path('experiments/control300.txt').read_text().splitlines())
    else:
        main()
