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
      <img itemprop="image" src="/img/iron.jpg"><img itemprop="image" data-src="/img/side.jpg">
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


@pytest.mark.parametrize('field', ['name', 'description'])
def test_review_nested_inside_text_property_is_not_part_of_its_text(field):
    html = page(product().replace(
        '<div itemprop="description">Ceramic soleplate</div>',
        '<div itemprop="description">Ceramic soleplate <div itemprop="review" itemscope '
        'itemtype="http://schema.org/Review"><span itemprop="author">Jane</span> '
        '<span itemprop="reviewBody">Loved it</span></div> Steam burst</div>')
        .replace('<span itemprop="name">One Temperature Iron</span>',
                 '<span itemprop="name">One Temperature Iron <span itemprop="review" itemscope>'
                 '<span itemprop="author">Jane</span></span></span>'))
    raw = parse(html).products[0]
    assert raw[field] == {'name': 'One Temperature Iron', 'description': 'Ceramic soleplate Steam burst'}[field]
    assert 'Jane' not in str(raw) and 'Loved' not in str(raw)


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


OG = ('<meta property="og:type" content="product"><meta property="og:title" content="OG title">'
      '<meta property="product:price:amount" content="43.49">')


@pytest.mark.parametrize('markup', ['<span itemprop="price">1.299</span> €', '<span itemprop="price">43.49</span>'])
def test_visible_price_text_is_not_a_machine_price(markup):
    html = product().replace('<meta content="43.49" itemprop="price">', markup)
    result = parse(page(html, OG.replace('43.49', '1299.00')))
    assert normalized(result.products[0]).price == Decimal('1299.00')


@pytest.mark.parametrize('price', ['43,49 €', '43,49', 'NaN', 'Infinity', '-1', '0', '0.00'])
def test_unparseable_price_does_not_override_open_graph(price):
    result = parse(page(product(price=price), OG))
    assert normalized(result.products[0]).price == Decimal('43.49')
    assert result.products[0]['og:title'] == 'OG title'


@pytest.mark.parametrize('main', [
    product().replace(offer(), ''),
    product(url=URL + '.alias').replace(offer(), ''),
    product(attrs='itemprop="mainEntity"', url='').replace(offer(), ''),
])
@pytest.mark.parametrize('url', ['https://shop.example/other.9.html', ''])
def test_related_item_is_not_the_page_product_when_main_has_no_price(main, url):
    result = parse(page(main + product('Carousel Steamer', url=url, price='9.99')))
    assert result.products == []
    assert [d['code'] for d in result.diagnostics] == ['ambiguous_microdata']


def test_missing_url_is_not_proof_of_ownership():
    alias = 'https://shop.example/alias.123.html'
    related = product('Carousel Steamer', url='', price='9.99')
    main = product(url=alias, attrs='itemprop="mainEntity"')
    assert [p['name'] for p in parse(page(main + related)).products] == ['One Temperature Iron']
    assert parse(page(product(url=alias) + related)).products == []
    assert [p['name'] for p in parse(page(product() + related)).products] == ['One Temperature Iron']


@pytest.mark.parametrize('href', ['#', '#reviews', ' # '])
def test_fragment_only_url_is_not_the_page_url(href):
    related = product('Carousel Steamer', price='9.99').replace(
        f'<meta itemprop="url" content="{URL}">', f'<a itemprop="url" href="{href}">more</a>')
    result = parse(page(product(url='') + related))
    assert result.products == []
    assert [d['code'] for d in result.diagnostics] == ['ambiguous_microdata']


@pytest.mark.parametrize('stated,expected', [
    ('<span itemprop="availability">In stock</span>', True),
    ('<meta itemprop="availability" content="in_stock">', True),
    ('<meta itemprop="availability" content="InStock">', True),
    ('<span itemprop="availability">Out of stock</span>', False),
    ('<span itemprop="availability">Limited availability</span>', True),
    ('<span itemprop="availability">Online only</span>', True),
    ('<link itemprop="availability" href="http://schema.org/LimitedAvailability">', True),
    ('<link itemprop="availability" href="http://schema.org/OnlineOnly">', True),
])
def test_visible_availability_text_is_understood(stated, expected):
    body = product().replace(offer(), offer(extra=stated))
    assert normalized(parse(page(body)).products[0]).in_stock is expected


def test_unrecognised_availability_is_not_an_observation():
    body = product().replace(offer(), offer(extra='<span itemprop="availability">Ask us</span>'))
    item = normalized(parse(page(body)).products[0])
    assert item.in_stock is True
    assert item.trust_view()['/in_stock']['state'] != 'observed'


@pytest.mark.parametrize('bad', [
    product(url='http://[bad', attrs='itemprop="mainEntity"'),
    '<link rel="canonical" href="http://[bad">' + product(),
    product(extra='<img itemprop="image" src="http://[bad">'),
    product() + '<div itemscope itemtype="http://[bad"></div>',
])
def test_malformed_url_does_not_abort_the_parse(bad):
    assert [p['name'] for p in parse(page(bad)).products] == ['One Temperature Iron']


@pytest.mark.asyncio
async def test_ambiguous_microdata_still_reaches_the_browser(monkeypatch):
    from shopextract._structured_html import StructuredHTMLResult
    from shopextract.extractors import unified

    async def fetched(self, url):
        return page(product('A', url='/a.html') + product('B', url='/b.html'))

    async def rendered(self, url, include_diagnostics=False):
        return StructuredHTMLResult([{'name': 'Rendered'}], [{'code': 'ambiguous_microdata'}])

    monkeypatch.setattr(unified, 'browser_allowed', lambda: True)
    monkeypatch.setattr(unified.UnifiedCrawlExtractor, '_fetch_html_httpx', fetched)
    monkeypatch.setattr(unified.UnifiedCrawlExtractor, '_extract_with_browser', rendered)
    result = await unified.UnifiedCrawlExtractor().extract(URL)
    assert result.complete and result.products == [{'name': 'Rendered'}]


@pytest.mark.parametrize('browser', [False, True])
@pytest.mark.asyncio
async def test_ambiguous_microdata_names_its_cause_when_nothing_is_found(monkeypatch, browser):
    from shopextract._structured_html import StructuredHTMLResult
    from shopextract.extractors import unified

    async def fetched(self, url):
        return page(product('A', url='/a.html') + product('B', url='/b.html'))

    async def rendered(self, url, include_diagnostics=False):
        return StructuredHTMLResult([], [])

    monkeypatch.setattr(unified, 'browser_allowed', lambda: browser)
    monkeypatch.setattr(unified.UnifiedCrawlExtractor, '_fetch_html_httpx', fetched)
    monkeypatch.setattr(unified.UnifiedCrawlExtractor, '_extract_with_browser', rendered)
    result = await unified.UnifiedCrawlExtractor().extract(URL)
    assert result.products == [] and not result.complete
    assert 'ambiguous_microdata' in result.error


def test_unidentified_lone_item_yields_to_another_source():
    carousel = product('Carousel Steamer', url='https://shop.example/other.9.html', price='9.99')
    result = parse(page(carousel, OG))
    assert normalized(result.products[0]).price == Decimal('43.49')
    assert result.products[0]['og:title'] == 'OG title' and result.diagnostics == []
    alone = parse(page(carousel))
    assert alone.products == [] and [d['code'] for d in alone.diagnostics] == ['ambiguous_microdata']


def test_item_list_tile_is_not_the_page_product():
    tile = f'<div itemscope itemtype="http://schema.org/ItemList">{product()}</div>'
    assert parse(page(tile)).products == []


def test_url_match_respects_the_query_string():
    shop = 'https://shop.example/index.php?cl=details&anid=1'
    main = product(url='/iron-1.html', attrs='itemprop="mainEntity"')
    related = product('Carousel Steamer', url='/index.php?cl=details&anid=2', price='9.99')
    assert [p['name'] for p in parse(page(main + related), shop).products] == ['One Temperature Iron']


def test_declared_query_key_missing_from_page_url_is_not_a_match():
    shop = 'https://shop.example/iron.html'
    main = product().replace(f'<meta itemprop="url" content="{URL}">', '').replace(
        'itemtype="http://schema.org/Product"', 'itemtype="http://schema.org/Product" itemprop="mainEntity"', 1)
    variant = product('Red Iron', url='/iron.html?color=red', price='9.99')
    assert [p['name'] for p in parse(page(main + variant), shop).products] == ['One Temperature Iron']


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


SOURCES = {
    'nothing': '',
    'priceless Open Graph product': '<meta property="og:type" content="product"><meta property="og:title" content="OG title">',
    'priced Open Graph product': OG,
    'Open Graph website': '<meta property="og:type" content="website"><meta property="og:title" content="Shop">',
    'SFRA view': ('<div class="product-detail" data-pid="123"><h1 class="product-name">SFRA Iron</h1>'
                  '<div class="prices"><span class="sales"><span class="value" content="50.00"></span></span></div></div>'),
}
CANDIDATES = {
    'url match': product('Microdata'),
    'main entity': product('Microdata', url='/alias.html', attrs='itemprop="mainEntity"'),
    'canonical match': '<link rel="canonical" href="/alias.html">' + product('Microdata', url='/alias.html'),
    'lone item naming another url': product('Microdata', url='/other.9.html'),
    'lone item without url': product('Microdata', url=''),
}
OTHER_WINNER = {'priceless Open Graph product': 'OG title', 'priced Open Graph product': 'OG title',
                'SFRA view': 'SFRA Iron'}


@pytest.mark.parametrize('source', SOURCES)
@pytest.mark.parametrize('candidate', CANDIDATES)
def test_source_precedence(candidate, source):
    """Only an identified microdata item may displace another product source."""
    expected = ['Microdata']
    if candidate.startswith('lone item'):
        expected = [OTHER_WINNER[source]] if source in OTHER_WINNER else []
    html = SOURCES[source] + page(CANDIDATES[candidate])
    result = parse(html)
    assert [p.get('name') or p.get('og:title') for p in result.products] == expected


TILE = product('Carousel Steamer', url='/other.9.html', price='9.99')


def test_incomplete_sfra_view_is_not_replaced_by_a_tile():
    view = '<div class="product-detail" data-pid="123"><h1 class="product-name">SFRA Iron</h1></div>'
    result = parse(view + page(TILE))
    assert result.products == []
    assert 'sfra_product_incomplete' in [d['code'] for d in result.diagnostics]


@pytest.mark.parametrize('declared', [
    '{"@type":"Product","name":"LD Iron","offers":{"@type":"Offer","price":"50.00"}}',
    '{"@type":"Product","name":"LD Iron"}',
    '{"@type":"Product","offers":{"@type":"Offer","price":"50.00"}}',
    '{"@type":"Product","name":"LD Iron",',
])
def test_tile_is_not_returned_beside_a_declared_json_ld_product(declared):
    result = parse(page(TILE, f'<script type="application/ld+json">{declared}</script>'))
    assert 'Carousel Steamer' not in [p.get('name') for p in result.products]


NO_CURRENCY = product().replace('<meta itemprop="priceCurrency" content="EUR">', '')
OG_CURRENCY = OG + '<meta property="product:price:currency" content="{}">'


def test_missing_microdata_currency_is_filled_from_agreeing_open_graph():
    result = parse(page(NO_CURRENCY, OG_CURRENCY.format('EUR')))
    item = normalized(result.products[0])
    assert (item.price, item.currency) == (Decimal('43.49'), 'EUR')
    contract = item.evidence_contract
    ids = next(o for o in contract.observations if o.field_path == '/currency').evidence_ids
    sources = [e for e in contract.evidence if e.evidence_id in ids]
    assert sources and all(e.retained_data['source_pointer'] == '/product:price:currency' for e in sources)


def test_missing_microdata_currency_is_not_filled_when_open_graph_price_differs():
    result = parse(page(NO_CURRENCY, OG_CURRENCY.format('EUR').replace('43.49', '40.00')))
    assert not normalized(result.products[0]).currency


def test_stated_microdata_currency_beats_open_graph():
    result = parse(page(product(), OG_CURRENCY.format('USD')))
    assert normalized(result.products[0]).currency == 'EUR'


@pytest.mark.parametrize('declared', ['', '<a itemprop="url" href="#">more</a>'])
def test_lone_item_without_identity_is_admitted_only_when_the_page_title_names_it(declared):
    def lone(title):
        html = product(url='')
        if declared:
            html = html.replace('<meta itemprop="url" content="">', declared)
        return parse(page(html, f'<meta property="og:title" content="{title}">'))
    assert [p['name'] for p in lone('One Temperature Iron | Shop').products] == ['One Temperature Iron']
    other = lone('Carousel Steamer | Shop')
    assert other.products == [] and [d['code'] for d in other.diagnostics] == ['ambiguous_microdata']


def test_a_title_does_not_choose_between_two_priced_items_without_identity():
    result = parse(page(product(url='') + product('Carousel Steamer', url='', price='9.99'),
                        '<meta property="og:title" content="One Temperature Iron">'))
    assert result.products == []


def test_image_wrapper_yields_its_picture_never_its_text():
    html = product().replace('<img itemprop="image" src="/img/iron.jpg">',
                             '<div itemprop="image"><img src="/img/iron.jpg"><span>Zoom</span></div>')
    assert parse(page(html)).products[0]['image'][0] == 'https://shop.example/img/iron.jpg'
    text_only = product().replace('<img itemprop="image" src="/img/iron.jpg">', '<div itemprop="image">Zoom</div>')
    assert all('Zoom' not in image for image in parse(page(text_only)).products[0]['image'])


def test_a_price_range_is_not_a_price():
    html = product().replace(offer(), '''<div itemprop="offers" itemscope itemtype="http://schema.org/AggregateOffer">
      <meta itemprop="lowPrice" content="10"><meta itemprop="highPrice" content="20"><meta itemprop="priceCurrency" content="EUR"></div>''')
    assert parse(page(html)).products == []


@pytest.mark.parametrize('href', ['?', ' ?x', '#top'])
def test_query_or_fragment_only_url_names_no_product(href):
    related = product('Carousel Steamer', price='9.99').replace(
        f'<meta itemprop="url" content="{URL}">', f'<a itemprop="url" href="{href}">more</a>')
    assert parse(page(product(url='') + related)).products == []


def test_unpriced_main_item_competes_with_a_priced_variant():
    main = product(attrs='itemprop="mainEntity"', url='').replace(offer(), '')
    variant = product('Variant', url='/iron.html?color=red', price='9.99')
    result = parse(page(main + variant), 'https://shop.example/iron.html')
    assert result.products == [] and [d['code'] for d in result.diagnostics] == ['ambiguous_microdata']


def test_microdata_walk_that_stops_early_says_so():
    filler = '<span></span>' * 2100
    html = f'<div itemscope itemtype="http://schema.org/Product"><span itemprop="name">Iron</span>{filler}{offer()}</div>'
    result = parse(page(html))
    assert result.products == [] and [d['code'] for d in result.diagnostics] == ['microdata_truncated']


@pytest.mark.asyncio
async def test_browser_only_ambiguity_names_its_cause_beside_coverage_codes(monkeypatch):
    from shopextract._structured_html import StructuredHTMLResult
    from shopextract.extractors import unified

    async def fetched(self, url):
        return None

    async def rendered(self, url, include_diagnostics=False):
        return StructuredHTMLResult([], [{'code': 'ambiguous_microdata'}, {'code': 'sfra_product_incomplete'}])

    monkeypatch.setattr(unified, 'browser_allowed', lambda: True)
    monkeypatch.setattr(unified.UnifiedCrawlExtractor, '_fetch_html_httpx', fetched)
    monkeypatch.setattr(unified.UnifiedCrawlExtractor, '_extract_with_browser', rendered)
    result = await unified.UnifiedCrawlExtractor().extract(URL)
    assert not result.complete and result.error == 'ambiguous_microdata; sfra_product_incomplete'


@pytest.mark.asyncio
async def test_extract_one_logs_the_cause_of_an_empty_result(monkeypatch, caplog):
    from shopextract import _extract
    from shopextract._models import ExtractorResult
    from shopextract.extractors import unified

    async def empty(self, url):
        return ExtractorResult(products=[], complete=False, error='ambiguous_microdata')

    monkeypatch.setattr(unified.UnifiedCrawlExtractor, 'extract', empty)
    with caplog.at_level('WARNING'):
        assert await _extract.extract_one(URL) == {}
    assert 'ambiguous_microdata' in caplog.text


CONFLICT_SFRA_OG = ('<meta property="og:type" content="product"><meta property="og:price:amount" content="43.49">'
                    '<meta property="og:price:currency" content="USD"><meta property="product:price:amount" content="43.49">'
                    '<meta property="product:price:currency" content="EUR">')


def test_open_graph_currency_comes_from_one_namespace_and_never_overrides_a_conflict():
    html = page(product().replace('<meta itemprop="priceCurrency" content="EUR">', ''), CONFLICT_SFRA_OG)
    assert normalized(parse(html).products[0]).currency == 'USD'  # og: pair first, as in normalization
