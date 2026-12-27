from vintedwatch.render_probe import parse, price, fetch
from unittest.mock import patch
import requests,json
def test_render():
    html = '''<div data-testid="product-item-id-12345678" data-promoted="false">
    <img src="https://images1.vinted.net/x.jpg"><a href="/items/12345678-boot?ref=x"
    title="White, leather boots, brand: Prada, condition: Very good, size: 37, 350.00 €, 368.20 €"></a></div>
    <div><a href="/items/12345679-p" title="Shoe, marca: Gucci, condizioni: Buone, taglia: 38, 42,00 €"></a><span>Promoted</span></div>
    <a href="/items/12345680-empty"></a>'''
    x = parse(html)
    assert len(x)==3
    a,b,c=x.values()
    assert a['price']==350 and a['size']=='37' and a['title']=='White, leather boots' and a['thumbnail'] and a['promoted'] is False
    assert b['brand']=='Gucci' and b['price']==42 and b['promoted']
    assert c['promoted'] is None and not c['thumbnail']
    assert price('€1,234.50')==price('1.234,50 €')==1234.5
    for status in (200,403):
        r=requests.Response()
        r.status_code=200
        r._content=json.dumps(dict(status_code=status,body=html,resolved_url='https://www.vinted.it/catalog')).encode()
        with patch('requests.post',return_value=r):
            rec,rows=fetch(1,'fake',('Gucci',[567],1))
            assert (len(rows)==3 if status==200 else rec['stop'])
if __name__=='__main__':
    test_render()

def test_audit():
    from vintedwatch.render_probe import detail, audit_promotions
    url='https://www.vinted.it/items/12345678-boot'
    html=f'<div data-testid="product-item-id-12345678"><a href="{url}" title="Boot, brand: Prada, condition: Good, size: 37, 45.00 €"></a><span>Promoted</span></div>'
    rows=parse(html)
    assert audit_promotions(html,rows)['visible_label']==1
    ref='<h1>Boot</h1><a href="/brand/3573">Prada</a><span itemprop="size">38</span><meta itemprop="price" content="45.00">'
    result=detail(ref,rows[12345678],url)
    assert result['size']=='mismatch' and result['price']=='match' and result['brand']=='match'
    assert result['thumbnail']=='missing'
    assert detail(ref,rows[12345678],url.replace('12345678','12345679'))=={'id':'mismatch'}

if __name__=='__main__':
    test_audit()
