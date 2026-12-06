"""schema.org microdata Product items, projected to the JSON-LD product shape."""
from __future__ import annotations

from decimal import Decimal
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from .._capture import capture

_PRODUCT = ('Product',)
_OFFER = ('Offer', 'AggregateOffer')
# Only commercial facts are read; reviews, authors and ratings never leave the page.
_TEXT_FIELDS = ('name', 'description', 'sku', 'mpn', 'productID',
                'gtin', 'gtin8', 'gtin12', 'gtin13', 'gtin14', 'isbn')
_OFFER_FIELDS = ('price', 'priceCurrency', 'availability', 'itemCondition')
_SESSION_PARAMETERS = frozenset({'force_sid', 'sid', 'phpsessid', 'jsessionid'})
_VALUE_ATTRIBUTE = {'meta': 'content', 'a': 'href', 'link': 'href', 'area': 'href',
                    'data': 'value', 'meter': 'value', 'time': 'datetime'}
# Visible or schema.org availability, keyed without spaces; unknown text stays unstated.
_AVAILABILITY = {name.lower(): name for name in (
    'InStock OutOfStock SoldOut PreOrder PreSale BackOrder Discontinued LimitedAvailability '
    'OnlineOnly InStoreOnly MadeToOrder Reserved').split()} | {'available': 'InStock', 'unavailable': 'OutOfStock'}
_MAX_PROPERTIES = 2048
_MAX_VALUE = 20000


def _join(base: str, value: str) -> str:
    """Absolute URL, or '' for page text that is not a URL."""
    try:
        return urljoin(base, value)
    except ValueError:
        return ''


def _is_type(node, names) -> bool:
    for token in (node.get('itemtype') or '').split():
        try:
            parts = urlsplit(token)
        except ValueError:
            continue
        if parts.netloc.lower() in ('schema.org', 'www.schema.org') and parts.path.strip('/') in names:
            return True
    return False


def _properties(scope, issues=None) -> dict[str, list]:
    """Elements owned by this item: nested items are values, not containers."""
    found: dict[str, list] = {}
    stack = list(reversed(scope.find_all(True, recursive=False)))
    seen = 0
    while stack and seen < _MAX_PROPERTIES:
        node = stack.pop()
        seen += 1
        for name in str(node.get('itemprop') or '').split():
            found.setdefault(name, []).append(node)
        if not node.has_attr('itemscope'):
            stack.extend(reversed(node.find_all(True, recursive=False)))
    if stack and issues is not None:
        issues.append({'code': 'microdata_truncated', 'message': f'Stopped reading a microdata item after {_MAX_PROPERTIES} elements'})
    return found


def _value(node) -> str:
    if node.name == 'img':
        return (node.get('data-src') or node.get('src') or '').strip()
    if node.has_attr('content'):
        return str(node['content']).strip()
    attribute = _VALUE_ATTRIBUTE.get(node.name)
    if attribute and node.has_attr(attribute):
        return str(node[attribute]).strip()
    # Text of a nested item (a review, an author) is that item's, not this property's.
    parts = []
    for string in node.strings:
        for parent in string.parents:
            if parent is node:
                if text := string.strip():
                    parts.append(text)
                break
            if parent.has_attr('itemscope'):
                break
    return ' '.join(parts)[:_MAX_VALUE]


def _image(node) -> str:
    """A URL attribute, or the picture nested in a wrapper; visible text is never an image URL."""
    if node.name in ('img', 'a', 'link', 'meta') or node.has_attr('content'):
        return _value(node)
    inner = node.find('img')
    return _value(inner) if inner else ''


def _first(properties, name) -> str:
    for node in properties.get(name, ()):  # a price is read from an attribute, never from visible text
        if not node.has_attr('itemscope') and (not name.lower().endswith('price') or node.has_attr('content') or node.has_attr('value')):
            value = _value(node)
            if value:
                return value
    return ''


def _brand(properties) -> str:
    for node in properties.get('brand', ()):
        if node.has_attr('itemscope'):
            name = _first(_properties(node), 'name')
        elif node.name in ('a', 'link'):
            name = str(node.get('content') or node.get_text(' ', strip=True)).strip()
        else:
            name = _value(node)
        if name:
            return name
    return ''


def _offers(properties) -> list[dict]:
    offers = []
    for node in properties.get('offers', ()):
        if not (node.has_attr('itemscope') and _is_type(node, _OFFER)):
            continue
        owned = _properties(node)
        offer = {'@type': 'AggregateOffer' if _is_type(node, ('AggregateOffer',)) else 'Offer'}
        for field in _OFFER_FIELDS:  # lowPrice and highPrice state a range, never one price
            if value := _first(owned, field):
                offer[field] = value
        stated = offer.pop('availability', '')
        token = stated.rsplit('/', 1)[-1].replace(' ', '').replace('_', '').lower()
        if token in _AVAILABILITY:
            offer['availability'] = 'https://schema.org/' + _AVAILABILITY[token]
        if _is_price(offer.get('price')):
            offers.append(offer)
    return offers


def _is_price(value) -> bool:
    """Only a price the normalizer can read may outrank another source."""
    try:
        number = Decimal(value or '')
    except ArithmeticError:
        return False
    return number.is_finite() and number > 0


def _without_session(url: str) -> str:
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    query = [(k, v) for k, v in pairs if k.lower() not in _SESSION_PARAMETERS]
    return url if len(query) == len(pairs) else urlunsplit(parts._replace(query=urlencode(query)))


def _is_candidate(node) -> bool:
    """A page's own product is never a property of another product or offer."""
    return _is_type(node, _PRODUCT) and not any(
        parent.has_attr('itemscope') and _is_type(parent, (*_PRODUCT, *_OFFER, 'ItemList'))
        for parent in node.parents)


def _declared_url(properties, url) -> str:
    own = _first(properties, 'url')
    # A bare fragment or query joins to the page itself but names no product.
    return '' if not own or own.lstrip().startswith(('#', '?')) else _join(url, own)


def _product(properties, url) -> dict | None:
    name, offers = _first(properties, 'name'), _offers(properties)
    if not name or not offers:
        return None
    product: dict = {'@type': 'Product'}
    for field in _TEXT_FIELDS:
        if value := _first(properties, field):
            product[field] = value
    if brand := _brand(properties):
        product['brand'] = {'@type': 'Brand', 'name': brand}
    images = [_join(url, v) for v in (_image(n) for n in properties.get('image', ())
                                      if not n.has_attr('itemscope')) if v and not v.startswith('data:')]
    if any(images):
        product['image'] = list(dict.fromkeys(filter(None, images)))
    product['url'] = _without_session(_declared_url(properties, url) or url)
    product['offers'] = offers[0] if len(offers) == 1 else offers
    return product


def _same_page(declared, url, strict=False) -> bool:
    """Same path, and no shared query key names something else; strict also needs every declared key."""
    own, page = (urlsplit(_without_session(u)) for u in (declared, url))
    query = dict(parse_qsl(page.query))
    return own.path == page.path and all(query.get(k, None if strict else v) == v for k, v in parse_qsl(own.query))


def _owners(items, pages):
    """Page product among (node, declared url, priced product or None); unpriced items compete.
    Identity is the requested or canonical url, else mainEntity; being alone proves nothing."""
    matched = [i for i in items if i[1] and any(_same_page(i[1], page, True) for page in pages)]
    if len(matched) != 1:
        # A declared key the page lacks only counts when no other item, priced or not, competes.
        matched = [i for i in items if i[1] and any(_same_page(i[1], page) for page in pages)]
        if len(items) != 1:
            matched = []
    if len(matched) != 1:
        matched = [i for i in items if 'mainEntity' in str(i[0].get('itemprop') or '').split()]
    if len(matched) != 1:
        matched = []
    return [product for _, _, product in matched if product]


def _titled(soup, items) -> list[dict]:
    """The one priced item that declares no page identity, when the page's Open Graph title names it."""
    priced, title = [i for i in items if i[2]], soup.select_one('meta[property="og:title"][content]')
    name = str(priced[0][2].get('name') or '').strip().casefold() if len(priced) == 1 else ''
    return [priced[0][2]] if title and name and not priced[0][1] and name in title['content'].casefold() else []


def extract_microdata_products(soup, url, issues) -> list[dict]:
    found = [(node, _properties(node, issues)) for node in soup.select('[itemscope][itemtype]') if _is_candidate(node)]
    items = [(node, _declared_url(owned, url), _product(owned, url)) for node, owned in found]
    canonical = soup.select_one('link[rel~="canonical"][href]')
    owners = _owners(items, (url, _join(url, canonical['href'])) if canonical else (url,)) or _titled(soup, items)
    if not owners and any(product for _, _, product in items):
        issues.append({'code': 'ambiguous_microdata',
                       'message': 'No priced microdata product is identified as this page'})
    return [capture(product, url, 'html_microdata') for product in owners]
