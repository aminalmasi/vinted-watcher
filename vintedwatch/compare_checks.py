"""Read-only comparison. Never persist HTML, credentials or seller details."""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Lock, Event
from unittest.mock import patch

import requests
from .detail_audit import URLS
from .sale_trial import tracker, workers, verdict
from .render_probe import render_options, listing_id
from .oracle_diagnostic import BETA, BASE, describe, inspect_beta, refused

# First-pass failures with unsuccessful retries in benchmark 13.
FAILED = {11328544360, 11317998432, 11342151542, 11343913435, 11343666188, 11343875240, 11344511422}
FOLLOWUP = os.getenv('ITEM_COMPARISON') == 'paired'
lock = Lock()
oracle_stop = Event()


def compare(r, iid):
    evidence = {}
    strict, photos = verdict(r.text, r.url, iid, evidence)
    # Replay the response through the actual original code without another GET.
    with lock, patch.object(tracker, 'get', return_value=r):
        legacy, details = tracker.check_state(None, iid, '')
    return dict(legacy=legacy, strict=strict, evidence=evidence,
                legacy_photos=len(details.get('extra', {}).get('photos', [])),
                strict_photos=len(photos))


def probe(s, mode, url, key, out):
    if key:
        payload = dict(url=url, premium=True, device_type='desktop')
        payload[mode] = render_options(True) if mode == 'render' else {'method': 'GET'}
        if mode == 'default_render':
            payload = dict(url=url, premium=True, device_type='desktop', render={})
        api = s.post(BETA, params={'api_key': key}, json=payload,
                     timeout=(6, 180), allow_redirects=False)
        out['api_http'] = api.status_code
        if api.status_code != 200:
            import hashlib
            out['error_bytes'] = len(api.content)
            out['error_hash'] = hashlib.sha256(api.content).hexdigest()[:16]
            body = api.text[:4000].lower()
            out['error_terms'] = [w for w in ('timeout','timed out','gateway','upstream',
                'internal server error','quota','render','connection','proxy','browser')
                if w in body]
            out['stop'] = api.status_code < 500 or refused(describe(api))
            return
        diag = inspect_beta(api, url)
        out['target_http'] = diag.get('target_http')
        if refused(diag) or diag.get('envelope_error') or not diag.get('same_host'):
            out.update(stop=True, reason=diag.get('kind'))
            return
        doc = api.json()
        steps = (doc.get('render') or {}).get('steps') or []
        out['steps'] = len(steps)
        out['step_errors'] = sum(bool(t.get('error') or t.get('success') is False)
                                 for t in steps if isinstance(t, dict))
        r = requests.Response()
        r.url = doc['resolved_url']
        r.status_code = diag['target_http']
        r._content = doc['body'].encode()
        r.encoding = 'utf-8'
    else:
        with s.get(url, timeout=(6, 45), stream=True, allow_redirects=False) as r:
            out['target_http'] = r.status_code
            out['challenge'] = r.headers.get('cf-mitigated') == 'challenge'
            if out['challenge'] or r.status_code in (401,403,407,429):
                out.update(reason='refused', stop=True)
                return
            buf = bytearray()
            for chunk in r.iter_content(65536):
                buf.extend(chunk)
                if len(buf) > 6000000:
                    out.update(reason='oversize', stop=True)
                    return
            r._content = bytes(buf)
            if refused(describe(r)):
                out.update(stop=True, reason='refused')
                return
    out['bytes'] = len(r.content)
    if r.status_code == 200 and url != BASE + '/':
        out.update(compare(r, listing_id(url)))
    elif r.status_code in (404, 410):
        out.update(legacy='deleted', strict='removed')


def lane(tasks, key=None, number=0):
    with requests.Session() as s:
        s.trust_env = False
        if not key:
            s.headers.update({'User-Agent': tracker.UA, 'Accept-Language': 'it-IT,it;q=0.9'})
            if number:
                s.proxies = {'https': os.environ['PROXY_URL']}
        for mode, url, attempt in tasks:
            if key and oracle_stop.is_set():
                break
            start = time.monotonic()
            out = dict(mode=mode, worker=number, id=listing_id(url), attempt=attempt)
            if FOLLOWUP:
                out['previous'] = 'failed' if listing_id(url) in FAILED else 'matched'
            try:
                probe(s, mode, url, key, out)
            except Exception as exc:
                out['error'] = type(exc).__name__
                if isinstance(exc, requests.exceptions.ProxyError):
                    out['stop'] = True
            out['seconds'] = round(time.monotonic()-start, 2)
            with lock:
                line = json.dumps(out)
                print(line, flush=True)
                with open('render-report.jsonl', 'a') as f:
                    print(line, file=f)
            if out.get('stop'):
                if key:
                    oracle_stop.set()
                break
            transient = ((out.get('api_http') or 0) >= 500 or
                         (out.get('target_http') or 0) >= 500 or
                         out.get('error') in ('ReadTimeout','ConnectTimeout','ConnectionError'))
            if not FOLLOWUP and key and transient and attempt == 1:
                tasks.append((mode, url, 2))
            time.sleep(30 if transient else 2.5)


def main():
    keys = workers()[:3]
    assert len(URLS) == len(set(map(listing_id, URLS))) == 18
    assert all(u.startswith('https://www.vinted.it/items/') and listing_id(u) for u in URLS)
    if FOLLOWUP:
        assert FAILED <= set(map(listing_id, URLS))
    with ThreadPoolExecutor(5) as pool:
        jobs = []
        for n, mode in enumerate(('direct', 'dataimpulse')):
            if n and not os.getenv('PROXY_URL'):
                print('DataImpulse skipped: missing PROXY_URL')
                continue
            targets = [BASE+'/'] + URLS
            if FOLLOWUP:
                targets = sorted(URLS, key=lambda u: listing_id(u) in FAILED)
            jobs.append(pool.submit(lane, [(mode,u,1) for u in targets], None, n))
        for i, key in enumerate(keys):
            tasks = [(m,u,1) for j,u in enumerate(URLS[i::3])
                     for m in (('http','render') if j%2 else ('render','http'))]
            if FOLLOWUP:
                # Keep the original key per listing, alternate order and separate
                # repeated observations by one pass over the worker's cohort.
                modes = ('render', 'default_render')
                tasks = [(modes[(j+i+phase)%2], u, 1)
                         for phase in range(2) for j,u in enumerate(URLS[i::3])]
            jobs.append(pool.submit(lane, tasks, key, i+1))
        for job in jobs:
            job.result()


if __name__ == '__main__':
    main()
