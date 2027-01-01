import os,json,tempfile,contextlib,io
from unittest.mock import patch
from vintedwatch import sale_trial as s

def test_verdict():
    url='https://www.vinted.it/items/12345678-boot'
    for label,result in [('Sold!','likely_sold'),('Venduto','likely_sold'),('Buy now','live'),('Prenotato','reserved'),('','unknown')]:
        assert s.verdict(f'<span role="status">{label}</span>',url,12345678)[0]==result
    assert s.verdict('<button>Sold</button>',url,99999999)[0]=='identity_unknown'
    assert s.verdict('<button>Sold</button><button>Buy now</button>',url,12345678)[0]=='conflict'
    assert s.verdict('<p>Sold</p>',url,12345678)[0]=='unknown'

    unavailable='<script>{"item_id":12345678,"can_buy":false,"is_reserved":false}</script>'
    assert s.verdict(unavailable,url,12345678)[0]=='unknown'
    assert s.verdict(unavailable+'<button>Venduto</button>',url,12345678)[0]=='likely_sold'

    signals={}
    assert s.verdict('<script>{"item_id":12345678,"is_sold":true}</script>',url,12345678,signals)[0]=='likely_sold'
    assert signals['flags']['is_sold']==['true']
    assert s.verdict('{"item_id":77777777,"is_sold":true}',url,12345678)[0]=='unknown'
    assert s.verdict('{"item_id":12345678,"is_reserved":true,"is_sold":true}',url,12345678)[0]=='conflict'
    assert s.verdict('{"item_id":12345678,"can_buy":true}',url,12345678)[0]=='live'

    nested='{"item_id":12345678,"other":{"item_id":99999999,"is_sold":true},"can_buy":true}'
    assert s.verdict(nested,url,12345678)[0]=='live'

def test_book():
    b=s.Book()
    b.see({'id':100},1,1)
    b.finish(1,2,3,True,set(),90)
    b.finish(1,4,5,False,set(),90)
    assert not b.pending
    b.finish(1,6,7,True,set(),90)
    assert list(b.pending)==[(100,1)]
    b.see({'id':100},1,8)
    assert b.items[100]['miss']==0 and 100 in b.returned
    b.see({'id':100,'promoted':True},1,9)
    b.finish(1,10,11,True,set(),90)
    assert b.items[100]['miss']==0
    assert s.gap_metrics([10,1400],1500)['over_23m']==1

def test_trial(blocked=False):
    n=[0]
    checks=[]
    calls=[]
    other=[]
    clock=[0]
    def elapsed():
        clock[0]+=0.01
        return clock[0]
    def fake(worker,key,task,root,lo,hi):
        name,data,page=task
        r=dict(worker=worker,page=page,kind='parsed')
        if not page:
            assert data['verify_sale']
            if data.get('source'):
                return dict(r,kind='detail',verdict='live',photo_urls=[]),{}
            checks.append(data['id'])
            if len(checks)==1:
                return dict(r,kind='detail',verdict='unknown'),{}
            return dict(r,kind='detail',verdict='likely_sold',photo_urls=[]),{}
        ids=[11,12,13,14]
        if name=='all':
            other.append((worker,clock[0]))
        if name!='all':
            calls.append((worker,clock[0]))
            n[0]+=1
            if n[0]==1:
                return dict(r,kind='ReadTimeout'),{}
            if n[0]==2:
                return dict(r,kind='api_error',api_http=429,retry_after=55,stop=True),{}
            if n[0]==3:
                ids.append(101)
            if n[0]==4:
                return dict(r,kind='api_error',api_http=500,stop=True),{}
        return r,{i:dict(id=i,brand='Gucci',promoted=False,price=25,url='https://www.vinted.it/items/12345678-item') for i in ids}
    with tempfile.TemporaryDirectory() as d,contextlib.chdir(d),patch.object(s,'FAST',15),patch.object(s,'workers',return_value=['1','2','3']),patch.object(s,'fetch',fake),patch.object(s.tracker,'shoe_units',return_value=[('Gucci','16',0,None)]),patch.object(s.tracker,'id_at',return_value=90),patch.object(s.tracker,'time_of',return_value=s.time.time()-3600),patch.object(s.time,'monotonic',elapsed),patch.object(s.time,'sleep',side_effect=lambda n:clock.__setitem__(0,clock[0]+n)),contextlib.redirect_stdout(io.StringIO()):
        if blocked:
            try:
                s.main()
            except SystemExit as exc:
                assert 'Residential verification paused' in str(exc)
            else:
                raise AssertionError('verification failure hidden')
            result=json.load(open('sale-summary.json'))
            assert result['stats']['paid_attempts']==1 and result['seconds']>=17980
            assert result['stats']['sweeps_finished']>=3
            assert s.restore(s.time.time()).pending[0][0]==101
            return
        s.main()
        report=json.load(open('sale-summary.json'))
        if os.getenv('SALE_TRIAL')=='preflight':
            assert report['stats']['sweeps_finished']==2
            assert report['stats']['overnight_live']==8 and report['stats']['fresh_live']==len(s.tracker.ROOTS)
            assert not report['states']
            return
        if os.getenv('SALE_TRIAL')=='hybrid5h':
            assert not checks and report['stats']['paid_attempts']==2 and report['states']=={'unknown':1,'likely_sold':1}
            return
        assert report['states']=={'unknown':1,'likely_sold':1} and checks==[101,101] and report['stats']['retry_completed']==2 and report['stats']['api_5xx']==1 and report['stats']['api_429']==1 and not report['stopped'],report
        assert report['stats']['sold_last_seen_after_23m']==1
        assert calls[0][0]==calls[1][0]==calls[2][0]
        assert calls[1][1]-calls[0][1]>=30 and calls[2][1]-calls[1][1]>=55
        assert any(w!=calls[0][0] and calls[0][1]<t<calls[2][1] for w,t in other)
        assert 101 in s.restore(s.time.time()).closed
        b=s.Book()
        b.see({'id':101},('Gucci','16',0,None),5)
        s.checkpoint(b,100)
        assert s.restore(110).items[101]['last']==-5
if __name__=='__main__':
    test_verdict()
    test_book()
    test_trial()
    with patch.dict(os.environ,SALE_TRIAL='preflight',PREFLIGHT_END=str(int(s.time.time())+3600)):
        test_trial()





def test_residential():
    from unittest.mock import MagicMock
    url='https://www.vinted.it/items/12345678-boot'
    row={'id':12345678,'url':url}
    proxy='http://gw.dataimpulse.com:823'
    with patch('requests.Session') as factory:
        sess=factory.return_value.__enter__.return_value
        resp=sess.get.return_value.__enter__.return_value
        resp.status_code=200
        resp.url=url
        resp.raw.tell.return_value=85
        for body,state in [(b'<button>Venduto</button>','likely_sold'),(b'{"item_id":12345678,"can_buy":false,"is_reserved":false}','possible_sale'),(b'<button>Acquista</button>','live')]:
            resp.iter_content.return_value=[body]
            assert s.residential(row,proxy)[0]['verdict']==state
        assert sess.proxies=={'https':proxy} and sess.trust_env is False
        assert not sess.get.call_args.kwargs['allow_redirects']
        resp.status_code=407
        assert s.residential(row,proxy)[0]['stop']
    def simulated(row,proxy):
        return dict(kind='detail',body_bytes=10,verdict='unknown' if simulated.first else 'likely_sold'),{}
    def run(row,proxy):
        result=simulated(row,proxy)
        simulated.first=False
        return result
    simulated.first=True
    with patch.dict(os.environ,SALE_TRIAL='hybrid5h',PROXY_URL=proxy),patch.object(s,'residential',side_effect=run) as paid:
        test_trial()
        assert paid.call_count==2

if __name__=='__main__':
    test_residential()


if __name__=='__main__':
    with patch.dict(os.environ,SALE_TRIAL='hybrid5h',PROXY_URL='http://gw.dataimpulse.com:823'),patch.object(s,'residential',return_value=(dict(kind='residential_http',target_http=403,body_bytes=0,stop=True),{})):
        test_trial(blocked=True)
    photo='https://images1.vinted.net/t/abc/test.jpg'
    assert s.verdict('<button>Venduto</button><meta property="og:image" content="'+photo+'">','https://www.vinted.it/items/12345678-boot',12345678)==('likely_sold',[photo])


if __name__=='__main__':
    ev={}
    assert s.verdict('<span itemprop="upload_date">3 ore fa</span>','https://www.vinted.it/items/12345678-boot',12345678,ev)[0]=='unknown'
    assert ev['display_age_min']==180 and ev['display_precision']=='hour'

def test_direct_review():
    import csv
    from unittest.mock import MagicMock
    b=s.Book()
    for i in (101,102):
        b.see(dict(id=i,url=f'https://www.vinted.it/items/{i}-shoe'),('G','16',0,None),1)
    for n in (2,4):
        b.finish(('G','16',0,None),n,n+1,True,set(),0)
    b.see(dict(id=101),None,6)
    b.anchors=[(100,101)]
    with tempfile.TemporaryDirectory() as d,contextlib.chdir(d):
        s.checkpoint(b,100)
        restored=s.restore(110)
        s.export_review(restored)
        with open('manual-review.csv') as f:
            rows={int(r['id']):r for r in csv.DictReader(f)}
        assert set(rows)=={101,102} and rows[101]['reappeared']=='True'
        assert rows[102]['pending']=='True' and list(restored.pending)==[(102,-9)]
        assert restored.anchors==[[100,101]]
    pts=[(0,100),(100,200)]
    v={'last':0}
    assert s.age_window(300,pts,100,v,60,{})[0] is None
    assert s.age_window(170,pts,100,v,60,{})==(30,90,'id_estimate')
    assert s.age_window(300,pts,100,v,60,dict(display_age_min=2,display_precision='minute'))==(60,180,'display_range')
    check=s.DirectCheck()
    check.session=MagicMock()
    resp=check.session.get.return_value.__enter__.return_value
    resp.status_code=403
    resp.headers={'cf-mitigated':'challenge'}
    rec,_=check(dict(id=12345678,url='https://www.vinted.it/items/12345678-test'))
    assert rec['stop'] and rec['challenge'] and rec['verdict']=='unknown'

if __name__=='__main__':
    test_direct_review()


def test_quick_review():
    r=dict(kind='detail',target_http=200,evidence=dict(matched_id=True,page_can_buy=['false']))
    assert s.shadow(r)=='possible_sale'
    for k in ['is_reserved','is_hidden','is_deleted']:
        assert s.shadow(dict(r,evidence=dict(r['evidence'],flags={k:['true']})))=='other_unavailable'
    assert s.shadow(dict(r,target_http=404))=='unavailable'
    assert s.shadow(dict(r,kind='ReadTimeout'))=='unresolved'
    assert s.shadow(dict(r,evidence={}))=='unresolved'
    assert s.cooldown(dict(api_http=429,retry_after=160),1)==160
    with patch.dict(os.environ,QUICK_GALLERY='1'):
        ev={}
        html='<script>{"item_id":12345678,"can_buy":false}</script>'+''.join(
            f'<img data-testid="item-photo-{i}" src="https://images1.vinted.net/{i}">' for i in [1,2,2])
        html+='<a href="/items/33333333"><img data-testid="item-photo-3" src="https://images1.vinted.net/3"></a>'
        assert s.verdict(html,'https://www.vinted.it/items/12345678',12345678,ev)[0]=='unknown'
        assert ev['gallery']['urls']==['https://images1.vinted.net/1','https://images1.vinted.net/2']

if __name__=='__main__':
    test_quick_review()
