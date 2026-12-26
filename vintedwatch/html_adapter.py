"""Parse public HTML snapshots; never infer sales from missing data."""
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urljoin, urlsplit
from bs4 import BeautifulSoup

BASE = "https://www.vinted.it"
CONDITIONS = {"ottime":"Very good", "buone":"Good", "discrete":"Satisfactory",
              "nuovo con cartellino":"New with tags", "nuovo senza cartellino":"New without tags",
              "very good":"Very good", "good":"Good", "satisfactory":"Satisfactory",
              "new with tags":"New with tags", "new without tags":"New without tags"}

def condition(value):
    return CONDITIONS.get(value.casefold(), value) if value else None

def amount(value):
    if not value:
        return None
    m = re.fullmatch(r"\s*€?\s*(\d+(?:[.,]\d{2})?)\s*€?\s*", value)
    return str(Decimal(m[1].replace(",", "."))) if m else None

def age(value, observed):
    """Estimate displayed age, not verified publication time."""
    value = re.sub(r"^(?:an?|un)\s+", "1 ", (value or "").casefold())
    value = re.sub(r"^un[’\x27]ora", "1 ora", value)
    m = re.fullmatch(r"(\d+)\s*(min(?:ute?s?)?|hours?|days?|weeks?|months?|years?|or[ae]|giorn[oi]|minut[oi]|settiman[ae]|mes[ei]|ann[oi])\s*(ago|fa)", (value or "").casefold())
    if not m:
        return None, None
    unit = m[2]
    precision = "minute" if unit.startswith("min") else "hour" if unit.startswith(("hour","or")) else "day"
    if unit.startswith(("week", "settiman")):
        precision = "week"
    elif unit.startswith(("month", "mes")):
        precision = "month"
    elif unit.startswith(("year", "ann")):
        precision = "year"
    seconds = int(m[1]) * {"minute":60,"hour":3600,"day":86400,"week":604800,"month":2592000,"year":31536000}[precision]
    return int(observed.timestamp()) - seconds, precision

def val(node):
    return (node.get("content") or node.get_text(" ", strip=True) or None) if node is not None else None

def image(node):
    if node is None:
        return None
    url = node.get("src") or node.get("data-src") or ""
    return url if urlsplit(url).scheme == "https" and urlsplit(url).hostname else None

def listing_id(url):
    u = urlsplit(urljoin(BASE, url or ""))
    m = re.match(r"/items/(\d+)(?:-|/|$)", u.path)
    return int(m[1]) if u.hostname == "www.vinted.it" and m else None

def parse_catalog(html):
    soup = BeautifulSoup(html, "html.parser")
    rows = {}
    for card in soup.select('[data-testid^="product-item-id-"]'):
        prefix = card.get("data-testid", "")
        m = re.fullmatch(r"product-item-id-(\d+)", prefix)
        if not m:
            continue
        def get(suffix):
            return card.find(attrs={"data-testid":prefix+suffix})
        a = get("--overlay-link")
        url = urljoin(BASE, a.get("href","")) if a else ""
        i = int(m[1])
        if listing_id(url) != i:
            raise ValueError("Catalog ID mismatch")
        brand = val(get("--description-title"))
        subtitle = (val(get("--description-subtitle")) or "").split(" · ")
        price = amount(val(get("--price-text")))
        total = amount(val(card.find(attrs={"data-testid":"total-combined-price"})))
        if price is None or total is None or Decimal(total) < Decimal(price):
            raise ValueError("Invalid catalog price")
        rows[i] = dict(id=i,title=None,brand=brand,size=subtitle[0] or None,
                       condition=condition(subtitle[1]) if len(subtitle)==2 else None,
                       price=price,total_price=total,currency="EUR",url=url,
                       seller=None,seller_id=None,photo_ts=None,
                       photo_urls=[p] if (p:=image(get("--image--img"))) else [])
    if not rows:
        raise ValueError("No verified catalog cards")
    return list(rows.values())

def parse_detail(html, expected_id, observed=None):
    soup = BeautifulSoup(html, "html.parser")
    def meta(key):
        return val(soup.find("meta", attrs={"property":key}))
    def prop(key):
        return val(soup.find(attrs={"itemprop":key}))
    if listing_id(meta("og:url")) != expected_id:
        raise ValueError("Item ID mismatch")
    raw = prop("upload_date")
    estimate, precision = age(raw, observed or datetime.now(timezone.utc))
    photos = list(dict.fromkeys(p for node in soup.select('img[data-testid^="item-photo-"]') if (p:=image(node))))
    title = meta("og:title")
    return dict(id=expected_id,title=title.removesuffix(" | Vinted") if title else None,
                brand=prop("name"),size=prop("size"),condition=condition(prop("status")),
                description=prop("description"),color=prop("color"),photo_urls=photos,
                photo_ts=None,upload_date_raw=raw,estimated_upload_ts=estimate,
                upload_time_precision=precision,seller=None,seller_id=None)
