"""schema.org microdata Product items, projected to the JSON-LD product shape."""
from __future__ import annotations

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
                    'iframe': 'src', 'embed': 'src', 'source': 'src', 'audio': 'src',
                    'video': 'src', 'object': 'data', 'data': 'value', 'meter': 'value',
                    'time': 'datetime'}
_MAX_PROPERTIES = 2048
_MAX_VALUE = 20000


def _is_type(node, names) -> bool:
    for token in (node.get('itemtype') or '').split():
        parts = urlsplit(token)
        if parts.netloc.lower() in ('schema.org', 'www.schema.org') and parts.path.strip('/') in names:
            return True
    return False


def _properties(scope) -> dict[str, list]:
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
    return found


def _value(node) -> str:
    if node.name == 'img':
        srcset = node.get('data-srcset') or node.get('srcset') or ''
        source = node.get('data-src') or node.get('src') or ''
        if (not source or source.startswith('data:')) and srcset.strip():
            source = srcset.split(',')[0].split()[0]
        return source.strip()
    if node.has_attr('content'):
        return str(node['content']).strip()
    attribute = _VALUE_ATTRIBUTE.get(node.name)
    if attribute and node.has_attr(attribute):
        return str(node[attribute]).strip()
    return node.get_text(' ', strip=True)[:_MAX_VALUE]


def _first(properties, name) -> str:
    for node in properties.get(name, ()):
        if not node.has_attr('itemscope'):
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
        for field in (*_OFFER_FIELDS, 'lowPrice', 'highPrice'):
            value = _first(owned, field)
            if value:
                offer[field] = value
        if offer.get('price'):
            offers.append(offer)
    return offers


def _without_session(url: str) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k.lower() not in _SESSION_PARAMETERS]
    if len(query) == len(parse_qsl(parts.query, keep_blank_values=True)):
        return url
    return urlunsplit(parts._replace(query=urlencode(query)))


def _is_candidate(node) -> bool:
    """A page's own product is never a property of another product or offer."""
    return _is_type(node, _PRODUCT) and not any(
        parent.has_attr('itemscope') and _is_type(parent, (*_PRODUCT, *_OFFER))
        for parent in node.parents)


def _product(node, url) -> dict | None:
    properties = _properties(node)
    name, offers = _first(properties, 'name'), _offers(properties)
    if not name or not offers:
        return None
    product: dict = {'@type': 'Product'}
    for field in _TEXT_FIELDS:
        value = _first(properties, field)
        if value:
            product[field] = value
    brand = _brand(properties)
    if brand:
        product['brand'] = {'@type': 'Brand', 'name': brand}
    images = [urljoin(url, v) for v in (_value(n) for n in properties.get('image', ())
                                        if not n.has_attr('itemscope')) if v and not v.startswith('data:')]
    if images:
        product['image'] = list(dict.fromkeys(images))
    own = _first(properties, 'url')
    product['url'] = _without_session(urljoin(url, own) if own else url)
    product['offers'] = offers[0] if len(offers) == 1 else offers
    return product


def _owners(candidates, url):
    """Pick the page's product among several items, or none when nothing identifies it."""
    if len(candidates) < 2:
        return candidates
    path = urlsplit(url).path
    matched = [(n, p) for n, p in candidates if urlsplit(p['url']).path == path]
    if len(matched) == 1:
        return matched
    main = [(n, p) for n, p in candidates if 'mainEntity' in str(n.get('itemprop') or '').split()]
    if len(main) == 1:
        return main
    return []


def extract_microdata_products(soup, url, issues) -> list[dict]:
    candidates = []
    for node in soup.select('[itemscope][itemtype]'):
        if _is_candidate(node):
            product = _product(node, url)
            if product:
                candidates.append((node, product))
    owners = _owners(candidates, url)
    if candidates and not owners:
        issues.append({'code': 'ambiguous_microdata',
                       'message': 'Several microdata products and none identifies this page'})
    return [capture(product, url, 'html_microdata') for _, product in owners]
