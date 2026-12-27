"""Bounded read-only trial. Coverage and misses are estimates, never sales."""
import json
import os
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from pathlib import Path
from statistics import median

from .render_probe import fetch, tracker

LIMIT = 270
WINDOW = 900
PERIOD = {'new':180, 'hot':360, 'full':900}


def workers():
    keys = [os.getenv(f'PROXYRACK_KEY_{i}', '').strip() for i in range(1,7)]
    keys = list(dict.fromkeys(k for k in keys if k))
    if len(keys) < 3:
        raise SystemExit('At least three distinct Oracle credentials required')
    return keys


def interleave(units):
    # Avoid starving later brands when a sweep exceeds its time budget.
    groups = {}
    for unit in units:
        groups.setdefault(unit[0], deque()).append(unit)
    result = []
    while any(groups.values()):
        for group in groups.values():
            if group:
                result.append(group.popleft())
    return result


def coverage(rows, seen, floor, page, partial):
    if len(rows)>96:
        return 'oversized'

    ids = sorted(i for i,r in rows.items() if not r['promoted'])
    if partial or not ids:
        return 'incomplete'
    if set(ids).intersection(seen):
        return 'overlap'
    if len(ids)>=3 and median(ids)<=floor:
        return 'boundary'
    if len(rows)<96:
        return 'short_unverified'
    return 'next' if page<10 else 'cap'


class History:
    def __init__(self):
        self.bands = {}
        self.candidates = set()

    def compare(self, unit, current, sightings, covered, floor):
        state = self.bands.setdefault(unit,{})
        for i in list(state):
            if i<floor:
                del state[i]
            elif i in sightings or not covered:
                state[i]=0
            else:
                state[i]+=1
                if state[i]>=2:
                    self.candidates.add(i)
        for i in current:
            if i>=floor:
                state[i]=0


def main():
    keys=workers()
    brands=json.loads(Path(tracker.SHOE_BRANDS).read_text())
    brands['Miu Miu / Maison Margiela / Ferragamo']=[1745,639289,9137093]
    merged=sorted({i for group in brands.values() for i in group})
    units=[tuple(u) for u in tracker.shoe_units(json.loads(Path(tracker.SHOE_BANDS).read_text()),list(brands))]
    units=interleave(units)
    points=tracker.clock_points(tracker.load_state())
    if len(points)<2:
        raise SystemExit('No ID clock calibration')
    floor=tracker.id_at(time.time()-72*3600,points)
    start=time.monotonic()
    elapsed=lambda: time.monotonic()-start
    print('adaptive_v1',len(keys),'workers',len(units),'bands','clock_age_hours',
          round((time.time()-points[-1][0])/3600,1),flush=True)
    queues={k:deque() for k in ('new','detail','hot','full')}
    due={'new':0,'hot':360,'full':0}
    history=History()
    busy=set()
    score=Counter()
    records=[]
    observed=set()
    sampled=set()
    pending={}
    free=list(range(len(keys)))
    running={}
    issued=0
    stop=False
    failures=0
    outcomes=Counter()
    counts=Counter()
    last_poll={}
    intervals=[]
    def schedule():
        for lane in PERIOD:
            if elapsed()<due[lane]:
                continue
            tick=due[lane]
            due[lane]+=PERIOD[lane]
            if lane=='new':
                batch=[('all',root,None,None) for root in tracker.ROOTS]
            elif lane=='hot':
                batch=[u for u,n in score.most_common() if n>0 and u not in busy][:5]
            else:
                batch=units
            for u in batch:
                if u in busy:
                    counts[lane+'_busy_skipped']+=1
                    continue
                busy.add(u)
                running[u]=[set(),set()]
                queues[lane].append((u,1,tick))
    with ThreadPoolExecutor(len(keys)) as pool, open('render-report.jsonl','w') as log:
        while pending or (not stop and issued<LIMIT and elapsed()<WINDOW-55):
            if not stop and elapsed()<WINDOW-55:
                schedule()
                while free and issued<LIMIT and any(queues.values()):
                    lane=next(k for k,q in queues.items() if q)
                    unit,page,tick=queues[lane].popleft()
                    b,root,lo,hi=unit
                    data=page if lane=='detail' else merged if lane=='new' else brands[b]
                    num=0 if lane=='detail' else page
                    index=free.pop(0)
                    future=pool.submit(fetch,index+1,keys[index],(b,data,num),root,lo,hi)
                    pending[future]=(index,lane,unit,tick,elapsed())
                    issued+=1
            if not pending:
                if stop or issued>=LIMIT or min(due.values())>=WINDOW-55:
                    break
                time.sleep(max(0,min(due.values())-elapsed()))
                continue
            done,_=wait(pending,timeout=1,return_when=FIRST_COMPLETED)
            for future in done:
                index,lane,u,tick,sent=pending.pop(future)
                free.append(index)
                rec,rows=future.result()
                stop |= rec.get('stop',False)
                rec.update(lane=lane,root=u[1],low=u[2],high=u[3],tick=tick,sent=round(sent,2))
                counts[lane+'_requests']+=1
                if len(rows)>96:
                    rec['excluded_oversized_count']=len(rows)
                    counts['oversized_excluded']+=1
                    rec['fields']={}
                    rec['promo_audit']={}
                    rows={}
                if lane!='detail':
                    failures=0 if rows else failures+1
                    stop |= failures>=6
                    if rows:
                        counts[lane+'_parsed']+=1
                    ids,sightings=running[u]
                    positive={i for i,r in rows.items() if r['promoted'] is not True}
                    observed.update(i for i in rows if i>=floor)
                    sightings.update(rows)
                    if lane=='new':
                        result='poll' if rows else 'failed'
                        if rows:
                            if u in last_poll:
                                intervals.append(round(elapsed()-last_poll[u],2))
                            last_poll[u]=elapsed()
                    else:
                        result=coverage(rows,ids,floor,rec['page'],rec.get('partial_parse',False))
                        ids.update(positive)
                        if rows and u[0] not in sampled:
                            sampled.add(u[0])
                            queues['detail'].append((u,rows[sorted(rows)[len(rows)//2]],tick))
                    rec['coverage']=result
                    if result=='next':
                        queues[lane].appendleft((u,rec['page']+1,tick))
                    else:
                        busy.remove(u)
                        del running[u]
                        if lane!='new':
                            outcomes[lane+'_'+result]+=1
                            score[u]=sum(i>=floor for i in ids)
                            history.compare(u,ids,sightings,result=='boundary',floor)
                records.append(rec)
                print(json.dumps(rec),file=log,flush=True)
                print('page',json.dumps(rec),flush=True)
    fields,validation,promo=Counter(),Counter(),Counter()
    for r in records:
        fields.update(r.get('fields',{}))
        validation.update(k+'_'+v for k,v in r.get('checks',{}).items())
        promo.update(r.get('promo_audit',{}))
    counts['full_units_started']=sum(r['lane']=='full' and r['page']==1 for r in records)
    counts['full_units_not_started']=len(units)-counts['full_units_started']
    counts['full_brand_groups_started']=len({r['brand'] for r in records if r['lane']=='full'})
    summary=dict(workers=len(keys),requests=issued,elapsed=round(elapsed(),2),stopped=stop,
                 bands=len(units),outcomes=dict(outcomes),counts=dict(counts),
                 observed_estimated_72h=len(observed),unverified_two_misses=len(history.candidates),
                 fields=dict(fields),validation=dict(validation),promotion=dict(promo),
                 successful_poll_intervals=intervals,
                 median_seconds=median(r['seconds'] for r in records),
                 waits=dict(Counter(r.get('wait_status','unknown') for r in records)),
                 by_worker={i:dict(Counter(r['kind'] for r in records if r['worker']==i))
                            for i in range(1,len(keys)+1)})
    print('adaptive_summary',json.dumps(summary),flush=True)
    Path('render-summary.json').write_text(json.dumps(summary,indent=2))
    if stop or not observed:
        raise SystemExit('Stopped or no recent sightings. Inspect metrics.')


if __name__=='__main__':
    main()
