import os, io, json, tempfile, contextlib
from unittest.mock import patch
from requests import Response
from vintedwatch import oracle_diagnostic as d

def response(text):
    r = Response()
    r.status_code = 200
    r._content = text.encode()
    r.encoding = 'utf-8'
    return r

neutral = '<html><title>Example Domain</title></html>'
shell = '<html><title>Loading content</title><body><script src="/challenge-platform"></script></body></html>'
catalog = 'self.__next_f.push([1,' + json.dumps('{"id":12345678,"productItem":{"id":12345678,"url":"/items/12345678-boot"}}') + '])'
def beta(url, body, status=200):
    return response(json.dumps(dict(body=body, status_code=status, resolved_url=url,
        headers=[dict(name='Set-Cookie',value='hiddenvalue')],render={'xhr':[{'status_code':200}]})))

def test_rows():
    r = response(shell)
    row = d.describe(r)
    assert row['title']=='Loading content' and row['kind']=='sparse_html' and not d.refused(row)
    r.headers['cf-mitigated']='challenge'
    assert d.refused(d.describe(r))
    row=d.inspect_beta(beta(d.CATALOG,shell,403),d.CATALOG)
    assert row['target_http']==403 and d.refused(row) and 'hiddenvalue' not in str(row)
    assert d.describe(response(catalog))['organic']==1
    assert 'mail@domain' not in d.readable('mail@domain.org')

def test_matrix():
    def get(endpoint,params,**kwargs):
        return response(neutral if params['url']==d.CONTROL else shell)
    def post(endpoint,params,json,**kwargs):
        url=json['url']
        assert ('render' in json) != ('http' in json)
        return beta(url,neutral if url==d.CONTROL else (shell if 'http' in json else catalog))
    with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp), patch.dict(os.environ,
            {f'PROXYRACK_KEY_{i}':f'FAKE_KEY_{i}' for i in range(1,4)}), patch.object(
            d.requests,'get',get), patch.object(d.requests,'post',post),contextlib.redirect_stdout(io.StringIO()):
        d.main()
        log=d.Path('oracle-diagnostic.jsonl').read_text()
        assert 'FAKE_KEY' not in log and 'hiddenvalue' not in log
        rows=[json.loads(line) for line in log.splitlines()]
        assert len(rows)==18 and sum(x['kind']=='catalog' for x in rows)==3
if __name__=='__main__':
    test_rows()
    test_matrix()
    print('passed')
