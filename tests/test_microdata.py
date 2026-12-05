"""Product pages that carry only schema.org microdata (issue #120)."""
from decimal import Decimal

import httpx
import pytest

from shopextract._models import Platform
from shopextract._normalize import normalize
from shopextract._structured_html import extract_structured_products

URL = 'https://shop.example/Iron/One-Temperature.123.html'


def offer(price='43.49', extra=''):
    return f'''<div itemprop="offers" itemscope itemtype="http://schema.org/Offer">
      <meta content="{price}" itemprop="price"><meta itemprop="priceCurrency" content="EUR">{extra}</div>'''


def product(name='One Temperature Iron', *, url=URL, price='43.49', attrs='', extra=''):
    return f'''<div itemscope itemtype="http://schema.org/Product" {attrs}>
      <span itemprop="name">{name}</span>
      <meta itemprop="url" content="{url}">
      <meta itemprop="gtin13" content="4008496972029"><meta itemprop="sku" content="36620021723">
      <a itemprop="brand" itemscope itemtype="http://schema.org/Brand" href="https://shop.example/Russell-Hobbs/">
        <meta itemprop="name" content="Russell Hobbs"></a>
      <img itemprop="image" src="/img/iron.jpg"><img itemprop="image" data-srcset="/img/side.jpg 600w">
      <div itemprop="description">Ceramic soleplate</div>
      <div itemprop="review" itemscope itemtype="http://schema.org/Review"><span itemprop="author">Jane</span></div>
      {offer(price)}{extra}</div>'''


def page(body, head=''):
    return f'<html><head>{head}</head><body itemscope itemtype="http://schema.org/WebPage">{body}</body></html>'


def parse(html, url=URL):
    return extract_structured_products(html, url)


def normalized(raw, url=URL):
    item = normalize(raw, platform=Platform.GENERIC, shop_url=url)
    assert item is not None
    return item


def test_microdata_product_is_extracted_with_identity_and_price():
    result = parse(page(product()))
    assert len(result.products) == 1 and result.diagnostics == []
    raw = result.products[0]
    assert raw['name'] == 'One Temperature Iron'
    assert raw['brand']['name'] == 'Russell Hobbs'
    assert raw['image'] == ['https://shop.example/img/iron.jpg', 'https://shop.example/img/side.jpg']
    assert 'review' not in raw and 'Jane' not in str(raw)
    item = normalized(raw)
    assert (item.title, item.price, item.currency) == ('One Temperature Iron', Decimal('43.49'), 'EUR')
    assert (item.gtin, item.sku, item.vendor) == ('4008496972029', '36620021723', 'Russell Hobbs')
    assert item.product_url == URL


def test_missing_availability_is_a_default_not_an_observation():
    item = normalized(parse(page(product())).products[0])
    assert item.in_stock is True
    assert item.trust_view()['/in_stock']['state'] != 'observed'


def test_stated_availability_is_read_from_link_href():
    extra = '<link itemprop="availability" href="http://schema.org/OutOfStock">'
    body = product().replace(offer(), offer(extra=extra))
    assert normalized(parse(page(body)).products[0]).in_stock is False


def test_session_parameter_is_not_retained_in_product_url():
    result = parse(page(product(url=URL + '?force_sid=abc123&varid=7')), URL + '?force_sid=zzz')
    assert result.products[0]['url'] == URL + '?varid=7'


def test_related_item_before_main_product_does_not_win():
    related = product('Carousel Steamer', url='https://shop.example/other.9.html', price='9.99')
    result = parse(page(related + product()))
    assert [p['name'] for p in result.products] == ['One Temperature Iron']


def test_main_entity_wins_when_no_url_matches():
    related = product('Carousel Steamer', url='https://shop.example/other.9.html')
    main = product(url='https://shop.example/alias.123.html', attrs='itemprop="mainEntity"')
    assert [p['name'] for p in parse(page(related + main)).products] == ['One Temperature Iron']


def test_several_products_without_an_owner_are_reported_not_guessed():
    one = product('A', url='https://shop.example/a.html')
    two = product('B', url='https://shop.example/b.html')
    result = parse(page(one + two))
    assert result.products == []
    assert [d['code'] for d in result.diagnostics] == ['ambiguous_microdata']


def test_nested_related_product_is_not_a_candidate():
    nested = product('Accessory', url=URL, attrs='itemprop="isRelatedTo"', price='1.00')
    result = parse(page(product(extra=nested)))
    assert [p['name'] for p in result.products] == ['One Temperature Iron']
    assert normalized(result.products[0]).price == Decimal('43.49')


def test_json_ld_wins_over_microdata():
    ld = ('<script type="application/ld+json">{"@type":"Product","name":"From JSON-LD",'
          '"offers":{"@type":"Offer","price":"50.00","priceCurrency":"EUR"}}</script>')
    assert [p['name'] for p in parse(page(product(), ld)).products] == ['From JSON-LD']


def test_priced_microdata_wins_over_priceless_open_graph():
    og = '<meta property="og:type" content="product"><meta property="og:title" content="OG title">'
    result = parse(page(product(), og))
    assert result.products[0]['name'] == 'One Temperature Iron'
    assert normalized(result.products[0]).price == Decimal('43.49')


def test_decimal_comma_is_never_read_as_thousands():
    raw = parse(page(product(price='43,49'))).products[0]
    item = normalize(raw, platform=Platform.GENERIC, shop_url=URL)
    assert item is None or item.price in (None, Decimal('43.49'), Decimal('0'))


def test_product_without_a_price_is_not_admitted():
    body = product().replace(offer(), '')
    assert parse(page(body)).products == []


@pytest.mark.asyncio
async def test_unified_fast_path_needs_no_browser(monkeypatch):
    from shopextract.extractors.unified import UnifiedCrawlExtractor

    async def forbidden(*args, **kwargs):
        raise AssertionError('browser must not run')

    async def fetched(self, url):
        return page(product())

    monkeypatch.setattr(UnifiedCrawlExtractor, '_fetch_html_httpx', fetched)
    monkeypatch.setattr(UnifiedCrawlExtractor, '_extract_with_browser', forbidden)
    result = await UnifiedCrawlExtractor().extract(URL)
    assert result.complete and result.products[0]['name'] == 'One Temperature Iron'


def test_native_tool_parser_returns_the_microdata_product():
    from shopextract.tools.domain import synchronous
    result = synchronous({'operation': 'parse', 'include_diagnostics': True, 'mode': 'html',
                          'html': page(product()), 'raw': None, 'platform': 'generic', 'url': URL,
                          'origin': 'https://shop.example', 'maximum': 5,
                          'observed_at': '2026-12-05T00:00:00+00:00'})
    assert len(result['products']) == 1
    assert 'One Temperature Iron' in str(result['products'][0])
