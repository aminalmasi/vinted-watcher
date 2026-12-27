import os,contextlib,io,tempfile,json
from unittest.mock import patch
from vintedwatch import adaptive_probe as a
from vintedwatch.render_probe import render_options, detail

def test_adaptive():
    assert render_options(False)['instructions'][0]['type']=='wait_for_selector'
    rows={i:{'promoted':False} for i in range(96)}
    assert a.coverage(rows,set(),50,1,False)=='boundary'
    assert a.coverage(rows,set(),20,1,False)=='next'
    assert a.coverage(rows,{1},50,1,False)=='overlap'
    assert a.coverage(rows,set(),50,1,True)=='incomplete'
    assert a.coverage({**rows,96:{'promoted':False}},set(),50,1,False)=='oversized'
    assert a.interleave([('A',1),('A',2),('B',1)])==[('A',1),('B',1),('A',2)]
    h=a.History()
    for current,covered in [({101},True),(set(),True),(set(),False),(set(),True)]:
        h.compare('unit',current,current,covered,100)
    assert not h.candidates
    h.compare('unit',set(),set(),True,100)
    assert h.candidates=={101}
    ref='<h1>Boot</h1><p>€45.00</p><aside><div>Brand<span>Hermès</span></div><div>Size<span>37</span></div><div>Condition<span>Good</span></div></aside>'
    row=dict(id=12345678,brand='Hermes',size='37',price=45.0,condition='Good',thumbnail=None,title='Boot')
    results=detail(ref,row,'https://www.vinted.it/items/12345678-boot')
    assert all(results[k]=='match' for k in ('brand','size','price','condition')),results
    def fake(i,key,task,*args):
        b,ids,n=task
        return dict(brand=b,page=n,worker=i,seconds=1,kind='parsed',count=96),rows if n else {}
    for workers in (3,6):
        keys={f'PROXYRACK_KEY_{i+1}':str(i) for i in range(workers)}
        clock=[0]
        with tempfile.TemporaryDirectory() as d,contextlib.chdir(d),patch.dict(os.environ,keys,clear=True),patch.object(a,'fetch',fake),patch.object(a.tracker,'id_at',return_value=50),patch.object(a.time,'monotonic',side_effect=lambda:clock[0]),patch.object(a.time,'sleep',side_effect=lambda n:clock.__setitem__(0,clock[0]+n)),contextlib.redirect_stdout(io.StringIO()):
            a.main()
            s=json.load(open('render-summary.json'))
            assert s['workers']==workers and s['counts']['new_requests']==20 and s['counts']['hot_requests']==10
            assert s['outcomes']['full_boundary']==s['bands']
if __name__=='__main__':
    test_adaptive()
