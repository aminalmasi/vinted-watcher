import io, contextlib, requests, os, json
from unittest.mock import patch
from collections import Counter
import vintedwatch.inventory as inv
from vintedwatch.inventory import tracker

def simulate(coverage, status, expected, budget=60, probe_status=200):
    calls=[]
    sweeps=[]
    def scan(*args):
        index=len(sweeps)
        sweeps.append(index)
        rec=dict(brand='A',root='16',price=50,slug='shoe')
        rows={101:rec}
        if index<3: rows.update({i:rec for i in range(110,190)})
        return rows,{'A':[['16',0,None,90]]},Counter(boundary=coverage[index//3] if index%3==0 else 0)
    def sleep(*args):
        if len(sweeps)>=15: raise StopIteration
    def fake(self,url,**kw):
        assert kw['allow_redirects']==False and self.proxies['https']=='http://invalid'
        calls.append(url)
        probe='ipify' in url
        x=requests.Response()
        x.status_code=probe_status if probe else status
        x._content=b'192.0.2.1' if probe else json.dumps(dict(item_id=int(url.split('/')[-1].split('-')[0]),can_buy=True,is_reserved=False)).encode()
        x.raw=io.BytesIO(x.content)
        x.raw.read()
        return self.hooks['response'][0](x)
    env={f'PROXYRACK_KEY_{i}':str(i) for i in range(1,4)}
    env['PROXY_URL']='http://invalid'
    out=io.StringIO()
    with patch.object(tracker,"shoe_units",return_value=list(range(109))),patch.dict(os.environ,env,clear=True),patch.object(inv,'paid_limit',return_value=budget),patch.object(inv,'fetch',return_value=(200,0,'')) as fetch,patch.object(inv,'scan',scan),patch.object(tracker,'id_at',return_value=90),patch.object(inv.time,'sleep',sleep),patch.object(tracker.PACE,'wait'),patch.object(requests.Session,'get',fake),contextlib.redirect_stdout(out):
        try: inv.main()
        except StopIteration: pass
    assert len(calls)==expected and len(sweeps)==15,(len(calls),out.getvalue()[-650:])
    assert sorted(c.args[0] for c in fetch.call_args_list)==['1','2','3']
    print(coverage,status,len(calls),'OK')
simulate([10]*5,200,1)
simulate([87]*5,200,1)
simulate([88]*5,200,60)
simulate([100]*5,403,2)
simulate([100]*5,200,1,probe_status=407)
simulate([100]*5,200,0,budget=0)
simulate([100,100,10,100,10],200,1)
for status,body,field in [(502,None,'http_502'),('Timeout',None,'transport_Timeout'),(200,'','empty_body'),(200,'No results found','empty_catalog_marker'),(200,'productItem','unparsed_listing_markers'),(200,'other','unrecognized_body')]:
    with patch.object(inv,'fetch',return_value=(status,0,body)):
        assert inv.probe('key',inv.Event())[field]==1
print('diagnostics OK')
