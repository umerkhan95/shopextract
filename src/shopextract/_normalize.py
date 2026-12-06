"""Product normalizer -- map raw data from any extractor to unified Product model."""

from __future__ import annotations

import logging
import re
from decimal import Decimal, InvalidOperation
from html import unescape
from urllib.parse import quote, urljoin, urlsplit

from ._models import Platform, Product, Variant
from .identity import assign_identity
from ._normalization import Normalizer
from ._product_admission import has_product_evidence
from ._shopify_price import request_price_source

logger = logging.getLogger(__name__)


def _strip_html(html: str) -> str:
    """Simple HTML tag stripper (no bleach dependency)."""
    if not html:
        return ""
    # Remove script and style elements with content
    html = re.sub(r"<script[\s>].*?</script>", "", html, flags=re.IGNORECASE | re.DOTALL)
    html = re.sub(r"<style[\s>].*?</style>", "", html, flags=re.IGNORECASE | re.DOTALL)
    # Strip remaining tags
    html = re.sub(r"<[^>]+>", "", html)
    return unescape(html).strip()


def _validate_gtin(value: str | None) -> str | None:
    """Validate and normalize a GTIN/EAN/UPC value."""
    if not value:
        return None
    value = str(value).strip().replace("-", "").replace(" ", "")
    if not value:
        return None
    if not value.isdigit():
        return None
    if set(value) == {"0"}:
        return None
    if len(value) == 12:
        value = "0" + value
    if len(value) not in (8, 13, 14):
        return None
    return value


def _parse_additional_properties(props: list) -> dict:
    """Extract GTIN/MPN identifiers from Schema.org additionalProperty array."""
    known_ids = {"gtin", "gtin13", "gtin12", "gtin14", "gtin8", "ean", "mpn", "isbn"}
    result = {}
    for prop in props:
        if not isinstance(prop, dict):
            continue
        prop_id = str(prop.get("propertyID", "") or prop.get("name", "")).lower()
        if prop_id in known_ids:
            result[prop_id] = prop.get("value", "")
    return result


def normalize(
    raw: dict,
    platform: Platform = Platform.GENERIC,
    shop_url: str = "",
    *,
    restore_short_gtin: bool = False,
    include_refrigerator_attributes: bool = False,
) -> Product | None:
    """Normalize raw product dict from ANY extractor to unified Product model.

    Args:
        raw: Raw product data dictionary from platform/extractor.
        platform: Source platform enum.
        shop_url: Base shop URL (e.g., "https://example.com").

    Returns:
        Product instance or None if data insufficient.
    """
    if type(include_refrigerator_attributes) is not bool:
        raise ValueError('Refrigerator attribute opt-in must be boolean')
    normalizers = {
        Platform.SHOPIFY: _normalize_shopify,
        Platform.WOOCOMMERCE: _normalize_woocommerce,
        Platform.MAGENTO: _normalize_magento,
        Platform.SHOPWARE: _normalize_shopware,
        Platform.BIGCOMMERCE: _normalize_bigcommerce,
        Platform.BLINKX: _normalize_blinkx,
    }

    normalized_data = None
    method = (raw.get('_capture') or {}).get('method', '')
    generic_source = (method.startswith(('json_ld', 'opengraph', 'css', 'llm', 'feed_'))
                      or raw.get('_source') == 'google_feed'
                      or 'offers' in raw or 'og:title' in raw
                      or 'Product' in str(raw.get('@type', '')))
    if method == 'rendered_dom':
        normalized_data = _normalize_rendered_dom(raw, shop_url)
    elif generic_source:
        normalized_data = _normalize_generic(raw, shop_url)
    elif platform in normalizers:
        normalized_data = normalizers[platform](raw, shop_url)

    if not normalized_data:
        normalized_data = _normalize_generic(raw, shop_url)

    if not normalized_data:
        return None

    trace = Normalizer(raw)
    trace.outcomes = normalized_data.outcomes
    identifier_notes = []
    if platform == Platform.SHOPIFY and restore_short_gtin:
        from .compare.identity_match import _gtin
        for index, variant in enumerate(raw.get("variants") or []):
            barcode = str(variant.get("barcode") or "").strip()
            if len(barcode) == 11 and _gtin("0" + barcode):
                restored = _validate_gtin("0" + barcode)
                identifier_notes.append({"variant_id": str(variant.get("id", "")), "source_barcode": barcode, "normalized_gtin": restored, "policy": "restore_upc_leading_zero"})
                if index == 0:
                    normalized_data["gtin"] = trace.record("gtin", f"/variants/{index}/barcode", restored, operation="restore_upc_leading_zero")
                for output_index, normalized_variant in enumerate(normalized_data.get("variants", [])):
                    if normalized_variant.variant_id == str(variant.get("id", "")):
                        normalized_variant.gtin = trace.record(f"variants/{output_index}/gtin", f"/variants/{index}/barcode", restored, operation="restore_upc_leading_zero")
    # Default condition
    if not normalized_data.get("condition"):
        normalized_data["condition"] = "NEW"

    try:
        product = Product(
            external_id=normalized_data.get("external_id", ""),
            title=normalized_data.get("title", ""),
            description=normalized_data.get("description", ""),
            price=normalized_data.get("price", Decimal("0")),
            compare_at_price=normalized_data.get("compare_at_price"),
            currency=normalized_data.get("currency", "USD"),
            image_url=normalized_data.get("image_url", ""),
            product_url=normalized_data.get("product_url", ""),
            sku=normalized_data.get("sku"),
            gtin=normalized_data.get("gtin"),
            mpn=normalized_data.get("mpn"),
            vendor=normalized_data.get("vendor"),
            product_type=normalized_data.get("product_type"),
            in_stock=normalized_data.get("in_stock", True),
            condition=normalized_data.get("condition"),
            variants=normalized_data.get("variants", []),
            tags=normalized_data.get("tags", []),
            additional_images=normalized_data.get("additional_images", []),
            category_path=normalized_data.get("category_path", []),
            platform=platform,
            raw_data=raw,
        )
    except Exception as e:
        logger.warning("Failed to create Product from normalized data: %s", e)
        return None

    if identifier_notes:
        product.raw_data = {**raw, "_identifier_normalization": identifier_notes}
    if not _is_valid_product(product):
        return None
    product.attributes = trace.emit('attributes', '/attributes', default={},
                                    convert=lambda v: dict(v) if isinstance(v, dict) else None)
    if include_refrigerator_attributes and platform == Platform.GENERIC and ('additionalProperty' in raw or '@type' in raw):
        product.attributes = _project_refrigerator_attributes(raw, trace, product.attributes)
    product.pack_quantity = trace.emit('pack_quantity', '/pack_quantity')
    product.bundle_components = trace.emit('bundle_components', '/bundle_components',
                                          default=[], convert=lambda v: list(v or []))
    if not product.vendor:
        product.vendor = trace.emit('vendor', '/vendor',
                                    *(['/brand'] if isinstance(raw.get('brand'), str) else []), truthy=True)
    for field in ('attributes', 'bundle_components', 'tags', 'additional_images', 'category_path'):
        trace.record_nested(field, getattr(product, field))
    scope = raw.get("supplier_id") or shop_url or product.product_url
    if scope:
        assign_identity(product, scope)
    from ._capture import attach_contract
    attach_contract(product, raw, trace.outcomes)
    return product


def _is_valid_product(product: Product) -> bool:
    has_price = product.price is not None and product.price > 0
    has_image = bool(product.image_url and product.image_url.strip())
    has_identifier = bool(product.sku) or bool(product.external_id and product.external_id.strip())
    if not has_price and not has_image and not has_identifier:
        logger.info("Rejected non-product: title=%r price=%s", product.title, product.price)
        return False
    return True


def _shopify_stock_status(variants_raw: list[dict]) -> bool:
    if not variants_raw:
        return True
    for variant in variants_raw:
        if isinstance(variant.get("available"), bool):
            if variant["available"]:
                return True
            continue
        inventory_qty = variant.get("inventory_quantity")
        if inventory_qty is None or inventory_qty > 0:
            return True
    return False


def _record_items(trace, field, source, items, paths, operation):
    trace.record(field, source, items, operation=operation)
    for i, path in enumerate(paths):
        trace.record(f'{field}/{i}', path, items[i], operation=operation)
    return items


def _variant_stock(trace, *, shopify):
    if shopify:
        availability = trace.select('/available')
        if isinstance(availability.value, bool):
            return trace.record('in_stock', availability, availability.value)
        quantity = trace.select('/inventory_quantity')
        value = quantity.value is None or quantity.value > 0
        return trace.record('in_stock', quantity, value,
                            accepted=quantity.present and quantity.value is not None,
                            operation='Inventory quantity greater than zero')
    return trace.emit('in_stock', '/in_stock', default=True, convert=bool,
                      operation='Convert explicit Shopware in_stock to boolean')


def _variants(raw, trace, *, shopify):
    variants = []
    for source_index, v in enumerate(raw.get('variants') or []):
        if not isinstance(v, dict):
            continue
        item = Normalizer(v)
        try:
            price = item.money('price', '/price', stringify=not shopify, truthy=not shopify, strict=True)
            stock = _variant_stock(item, shopify=shopify)
            attributes = {}
            if shopify:
                for i in range(1, 4):
                    if v.get(f'option{i}'):
                        attributes[f'option{i}'] = item.emit(f'attributes/option{i}', f'/option{i}', convert=str)
            variant = Variant(
                variant_id=item.emit('variant_id', *(['/id'] if shopify else ['/variant_id', '/id']),
                                     default='', convert=str, truthy=not shopify),
                title=item.emit('title', *(['/title'] if shopify else ['/title', '/name']),
                                default='', truthy=not shopify),
                price=price, sku=item.emit('sku', '/sku'), in_stock=stock,
                gtin=item.emit('gtin', '/barcode', convert=_validate_gtin) if shopify else None,
                attributes=attributes)
        except (ValueError, TypeError, InvalidOperation) as exc:
            logger.debug('Failed to parse variant %s: %s', v.get('id', '?'), exc)
            continue
        trace.inherit(item, f'/variants/{len(variants)}', f'/variants/{source_index}')
        variants.append(variant)
    trace.record('variants', '/variants', variants, operation='Normalize variants; omit invalid items')
    return variants


def _normalize_shopify(raw: dict, shop_url: str) -> dict | None:
    t = Normalizer(raw)
    title = t.emit('title', '/title', default='', convert=str.strip)
    if not title:
        return None
    variants_raw = raw.get('variants', [])
    parts = urlsplit(shop_url)
    shop_base = ""
    try:
        if parts.scheme in ("http", "https") and parts.hostname:
            host = parts.hostname
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            authority = host + (f":{parts.port}" if parts.port else "")
            # Keep a merchant base path (/en-pk); drop a collection or product
            # page the caller extracted from, and never the credentials.
            base_path = re.split(r"/(?:collections|products)(?:/|$)", parts.path, maxsplit=1)[0]
            shop_base = f"{parts.scheme}://{authority}{base_path.rstrip('/')}"
    except ValueError:
        pass
    images = raw.get('images', [])
    additional = [img['src'] for img in images[1:] if img.get('src')]
    image_paths = [f'/images/{i}/src' for i,img in enumerate(images) if i > 0 and img.get('src')]
    if isinstance(raw.get('available'), bool):
        stock = t.emit('in_stock', '/available')
    else:
        stock_inputs = []
        for i, variant in enumerate(variants_raw):
            path = f'/variants/{i}/available' if isinstance(variant.get('available'), bool) else f'/variants/{i}/inventory_quantity'
            stock_inputs.append(t.select(path))
        stock = t.record_inputs('in_stock', stock_inputs, _shopify_stock_status(variants_raw),
                                accepted=all(s.value is not None for s in stock_inputs),
                                operation='Aggregate explicit variant availability/inventory')
    price = t.money('price', '/variants/0/price')
    compare_at_price = t.money('compare_at_price', '/variants/0/compare_at_price', default=None)
    marker_path = request_price_source(raw)
    if marker_path and price == 0:
        marker = t.select(marker_path)
        price = t.record('price', marker, None, accepted=False,
                         reason='Explicit source says price on request; zero is a placeholder',
                         operation='Qualify zero Shopify price using source marker')
        stock = t.record('in_stock', marker, None, accepted=False,
                          reason='Stock eligibility is unknown while price is on request',
                          operation='Do not infer sellable stock from request-price placeholder')
    if compare_at_price == 0:
        compare_at_price = t.record('compare_at_price', '/variants/0/compare_at_price', None,
                                    accepted=False, reason='Zero compare-at price is not a sale price',
                                    operation='Reject zero compare-at price')
    tags = raw.get('tags', '')
    parsed_tags = [tag.strip() for tag in tags.split(',') if tag.strip()] if isinstance(tags, str) else list(tags) if tags else []
    tag_paths = ['/tags']*len(parsed_tags) if isinstance(tags, str) else [f'/tags/{i}' for i in range(len(parsed_tags))]
    category = [raw['product_type']] if raw.get('product_type') else []
    return t.result({
        'external_id': t.emit('external_id', '/id', default='', convert=str),
        'title': title,
        'description': t.emit('description', '/body_html', default='', convert=_strip_html, operation='Strip HTML, decode entities and whitespace'),
        'price': price,
        'compare_at_price': compare_at_price,
        'currency': t.currency('currency', '/variants/0/price_currency', '/currency', '/_shop_currency'),
        'image_url': t.emit('image_url', '/images/0/src', default=''),
        'product_url': t.emit('product_url', '/handle', default=shop_base, truthy=True,
                              convert=lambda handle: f"{shop_base}/products/{quote(str(handle), safe='-._~')}" if shop_base else "",
                              operation='Resolve canonical Shopify product URL at the store base path'),
        'sku': t.emit('sku', '/variants/0/sku'),
        'gtin': t.emit('gtin', '/variants/0/barcode', convert=_validate_gtin, operation='Validate GTIN; pad 12-digit UPC with zero'),
        'vendor': t.emit('vendor', '/vendor'),
        'product_type': t.emit('product_type', '/product_type'),
        'in_stock': stock,
        'variants': _variants(raw, t, shopify=True),
        'tags': _record_items(t, 'tags', '/tags', parsed_tags, tag_paths, 'Parse/trim tags'),
        'additional_images': _record_items(t, 'additional_images', '/images', additional, image_paths, 'Project remaining image URLs'),
        'category_path': _record_items(t, 'category_path', '/product_type', category, ['/product_type']*len(category), 'Project product category'),
    })


def _woo_text(value):
    """Woo Store API returns WordPress display text with HTML entities encoded."""
    return unescape(value).strip() if isinstance(value,str) else value


def _woo_variants(raw,trace):
    key='variants' if isinstance(raw.get('variants'),list) else 'variations'
    records=raw.get(key) or []
    identifiers=[str(v.get('id')) for v in records if isinstance(v,dict) and v.get('id') is not None]
    duplicates={i for i in identifiers if identifiers.count(i)>1}
    if duplicates:raw.setdefault('_adapter_diagnostics',[]).append({'code':'duplicate_variant_id'})
    variants=[]
    for index,child in enumerate(records):
        if not isinstance(child,dict) or child.get('id') is None or str(child['id']) in duplicates:continue
        n=Normalizer(child)
        if 'prices' in child:
            minor=child['prices'].get('currency_minor_unit',2)
            price=n.money('price','/prices/price',divisor=10**minor)
        else:price=n.money('price','/price')
        if not n.outcomes['/price'].accepted:continue
        attrs={}
        for name,value in (child.get('attributes') or {}).items() if isinstance(child.get('attributes'),dict) else []:
            token=str(name).replace('~','~0').replace('/','~1')
            attrs[name]=n.emit('attributes/'+token,'/attributes/'+token)
        if isinstance(child.get('attributes'),list):
            for j,a in enumerate(child['attributes']):
                if isinstance(a,dict) and a.get('name') and 'value' in a:
                    token=str(a['name']).replace('~','~0').replace('/','~1')
                    attrs[a['name']]=n.emit('attributes/'+token,f'/attributes/{j}/value')
        v=Variant(variant_id=n.emit('variant_id','/id',convert=str),title=n.emit('title','/name','/title',default='',convert=_woo_text,operation='Decode HTML entities'),
            price=price,sku=n.emit('sku','/sku'),in_stock=n.emit('in_stock','/is_in_stock','/in_stock',default=None,convert=lambda x:x if isinstance(x,bool) else None),attributes=attrs)
        trace.inherit(n,f'/variants/{len(variants)}',f'/{key}/{index}')
        variants.append(v)
    return variants


def _normalize_woocommerce(raw: dict, shop_url: str) -> dict | None:
    t = Normalizer(raw)
    title = t.emit('title', '/title', '/name', default='', truthy=True, convert=_woo_text, operation='Decode HTML entities')
    if not title:
        return None
    admin = raw.get('_source') == 'woocommerce_admin_api' or (isinstance(raw.get('price'), str) and 'prices' not in raw)
    if admin:
        price = t.money('price', '/price', truthy=True)
        compare = t.money('compare_at_price', '/compare_at_price', default=None, truthy=True)
        currency = t.currency('currency', '/currency')
    else:
        minor_unit = raw.get('prices', {}).get('currency_minor_unit', 2)
        divisor = 10**minor_unit
        operation = f'Parse decimal minor-unit amount; divide by 10 ** currency_minor_unit ({minor_unit})'
        price = t.money('price', '/prices/price', divisor=divisor, operation=operation)
        compare = t.money('compare_at_price', '/prices/regular_price', default=None,
                          truthy=True, divisor=divisor, operation=operation)
        currency = t.currency('currency', '/prices/currency_code')
    if compare == price:
        compare = None
    images = raw.get('images', [])
    if images and isinstance(images[0], dict):
        image = t.emit('image_url', '/images/0/src', default='')
        additional = [img['src'] for img in images[1:] if img.get('src')]
        paths = [f'/images/{i}/src' for i,img in enumerate(images) if i > 0 and img.get('src')]
        additional = _record_items(t, 'additional_images', '/images', additional, paths, 'Project remaining image URLs')
    else:
        image = t.emit('image_url', '/image_url', default='')
        additional = t.emit('additional_images', '/additional_images', default=[], operation='Retain additional images')
        for i, value in enumerate(additional):
            t.record(f'additional_images/{i}', f'/additional_images/{i}', value)
    tags_raw = raw.get('tags', [])
    if tags_raw and isinstance(tags_raw[0], dict):
        positions = [i for i,v in enumerate(tags_raw) if isinstance(v, dict)]
        tags = [_woo_text(tags_raw[i].get('name', '')) for i in positions]
        paths = [f'/tags/{i}/name' for i in positions]
    else:
        tags, paths = tags_raw, [f'/tags/{i}' for i in range(len(tags_raw))]
    categories = raw.get('categories', [])
    invalid_categories = not isinstance(categories, list)
    if invalid_categories:
        category, cat_paths = [], []
    elif categories and isinstance(categories[0], dict):
        positions = [i for i,v in enumerate(categories) if isinstance(v, dict) and v.get('name')]
        category = [_woo_text(categories[i]['name']) for i in positions]
        cat_paths = [f'/categories/{i}/name' for i in positions]
    else:
        category, cat_paths = categories, [f'/categories/{i}' for i in range(len(categories))]
    brands=raw.get('brands') or []
    names={b.get('name') for b in brands if isinstance(b,dict) and isinstance(b.get('name'),str) and b['name']}
    if len(names)>1:raw.setdefault('_adapter_diagnostics',[]).append({'code':'brand_conflict'})
    vendor=t.emit('vendor',f'/brands/{next((i for i,b in enumerate(brands) if isinstance(b,dict) and b.get("name") in names),0)}/name',convert=_woo_text,operation='Decode HTML entities') if len(names)==1 else None
    return t.result({
        'external_id': t.emit('external_id', '/id', default='', convert=str), 'title':title,
        'description': t.emit('description', '/description', default='', convert=_strip_html, operation='Strip HTML, decode entities and whitespace'),
        'price':price, 'compare_at_price':compare, 'currency':currency, 'image_url':image,
        'product_url': t.emit('product_url', '/permalink', '/product_url', default='', truthy=True),
        'vendor':vendor,'variants':_woo_variants(raw,t),
        'sku': t.emit('sku', '/sku'),
        'gtin': t.emit('gtin', '/gtin', '/ean', '/barcode', truthy=True, convert=_validate_gtin, operation='Validate GTIN; pad 12-digit UPC with zero'),
        'mpn': t.emit('mpn', '/mpn', truthy=True),
        'in_stock': t.emit('in_stock', '/is_in_stock', default=True, convert=lambda v: v if isinstance(v, bool) else None),
        'tags': _record_items(t, 'tags', '/tags', tags, paths, 'Project tag names; decode HTML entities'),
        'additional_images':additional,
        'category_path': (t.record('category_path', '/categories', [], accepted=False,
            reason='Invalid category collection; compatibility default has no support') if invalid_categories else
            _record_items(t, 'category_path', '/categories', category, cat_paths, 'Project category names; decode HTML entities')),
    })


def _normalize_magento_graphql(raw: dict, shop_url: str) -> dict | None:
    """Normalize public Magento GraphQL products using their native field paths."""
    t = Normalizer(raw)
    title = t.emit('title', '/name', default='', convert=str.strip)
    if not title:
        return None
    price_path = '/price_range/minimum_price/final_price'
    key, suffix = t.select('/url_key'), t.select('/url_suffix')
    product_url = urljoin(shop_url.rstrip('/') + '/', str(key.value or '') + str(suffix.value or ''))
    t.record_inputs('product_url', [key, suffix], product_url,
                    accepted=bool(key.value), operation='Resolve Magento URL key and configured suffix')
    variants = []
    for i, entry in enumerate(raw.get('variants') or []):
        child = entry.get('product') if isinstance(entry, dict) else None
        if not isinstance(child, dict):
            continue
        data = _normalize_magento_graphql(child, shop_url)
        if not data:
            continue
        v = Variant(variant_id=data.get('sku', ''), title=data['title'],
                    price=data['price'], sku=data.get('sku'), in_stock=data['in_stock'])
        t.inherit(data, f'/variants/{len(variants)}', f'/variants/{i}/product')
        t.record(f'variants/{len(variants)}/variant_id', f'/variants/{i}/product/sku', v.variant_id)
        for j, attr in enumerate(entry.get('attributes') or []):
            if attr.get('code') and attr.get('value_index') is not None:
                code = str(attr['code'])
                v.attributes[code] = str(attr['value_index'])
                token = code.replace('~', '~0').replace('/', '~1')
                t.record(f'variants/{len(variants)}/attributes/{token}',
                         f'/variants/{i}/attributes/{j}/value_index', str(attr['value_index']),
                         operation='Represent Magento option value index as string')
        variants.append(v)
    return t.result({
        'external_id': t.emit('external_id', '/sku', default=''),
        'sku': t.emit('sku', '/sku'), 'title': title,
        'price': t.money('price', price_path + '/value', stringify=True),
        'currency': t.currency('currency', price_path + '/currency'),
        'description': t.emit('description', '/description/html', default='',
                              convert=_strip_html, operation='Strip HTML, decode entities and whitespace'),
        'image_url': t.emit('image_url', '/image/url', default=''),
        'vendor':t.emit('vendor','/brand',convert=lambda v:v if isinstance(v,str) and not v.isnumeric() else None),
        'gtin':t.emit('gtin','/gtin',convert=_validate_gtin),
        'additional_images':_record_items(t,'additional_images','/media_gallery',[v['url'] for v in raw.get('media_gallery',[]) if isinstance(v,dict) and v.get('url') and v['url']!=raw.get('image',{}).get('url')],[f'/media_gallery/{i}/url' for i,v in enumerate(raw.get('media_gallery',[])) if isinstance(v,dict) and v.get('url') and v['url']!=raw.get('image',{}).get('url')],'Project captured gallery URLs'),
        'product_url': product_url, 'variants': variants,
        'in_stock': t.emit('in_stock', '/stock_status', default=True,
                           convert=lambda v: {'IN_STOCK': True, 'OUT_OF_STOCK': False}.get(v),
                           operation='Map Magento stock status'),
    })


def _normalize_shopware_store_api(raw: dict, shop_url: str) -> dict | None:
    """Keep Shopware availability and calculated prices tied to native API fields."""
    t = Normalizer(raw)
    title = t.emit('title', '/translated/name', '/name', default='', truthy=True, convert=str.strip)
    if not title:
        return None
    variants = []
    for i, child in enumerate(raw.get('children') or []):
        if not isinstance(child, dict):
            continue
        v = Normalizer(child)
        variant = Variant(
            variant_id=v.emit('variant_id', '/id', default='', convert=str),
            title=v.emit('title', '/translated/name', '/name', default='', truthy=True),
            price=v.money('price', '/calculatedPrice/unitPrice', stringify=True),
            sku=v.emit('sku', '/productNumber'),
            gtin=v.emit('gtin', '/ean', truthy=True, convert=_validate_gtin,
                        operation='Validate GTIN; pad 12-digit UPC with zero'),
            in_stock=v.emit('in_stock', '/available', default=True,
                            convert=lambda x: x if isinstance(x, bool) else None),
        )
        t.inherit(v, f'/variants/{len(variants)}', f'/children/{i}')
        variants.append(variant)
    return t.result({
        'external_id': t.emit('external_id', '/id', default='', convert=str),
        'title': title, 'sku': t.emit('sku', '/productNumber'),
        'description': t.emit('description', '/translated/description', '/description',
                              default='', truthy=True, convert=_strip_html,
                              operation='Strip HTML, decode entities and whitespace'),
        'price': t.money('price', '/calculatedPrice/unitPrice', stringify=True),
        'compare_at_price': t.money('compare_at_price', '/calculatedPrice/listPrice/price',
                                    default=None, stringify=True),
        'currency': t.currency('currency', '/currency'),
        'image_url': t.emit('image_url', '/cover/media/url', default='', truthy=True),
        'product_url': t.emit('product_url', '/seoUrls/0/seoPathInfo', default=shop_url,
                              truthy=True, convert=lambda v: urljoin(shop_url.rstrip('/') + '/', v),
                              operation='Resolve Shopware SEO path'),
        'gtin': t.emit('gtin', '/ean', truthy=True, convert=_validate_gtin,
                       operation='Validate GTIN; pad 12-digit UPC with zero'),
        'vendor': t.emit('vendor', '/manufacturer/translated/name', '/manufacturer/name', truthy=True),
        'in_stock': t.emit('in_stock', '/available', default=True,
                           convert=lambda v: v if isinstance(v, bool) else None),
        'variants': variants,
    })


def _normalize_bigcommerce(raw: dict, shop_url: str) -> dict | None:
    if 'entityId' not in raw:
        return None
    t = Normalizer(raw)
    title = t.emit('title', '/name', default='', convert=str.strip)
    if not title:
        return None
    variants = []
    for i, edge in enumerate((raw.get('variants') or {}).get('edges') or []):
        child = edge.get('node') if isinstance(edge, dict) else None
        if not isinstance(child, dict):
            continue
        v = Normalizer(child)
        item = Variant(
            variant_id=v.emit('variant_id', '/entityId', default='', convert=str),
            title=v.emit('title', '/sku', default='', operation='Use variant SKU as display label'),
            sku=v.emit('sku', '/sku'),
            price=v.money('price', '/prices/price/value', stringify=True),
            gtin=v.emit('gtin', '/upc', truthy=True, convert=_validate_gtin,
                        operation='Validate GTIN; pad 12-digit UPC with zero'),
            in_stock=v.emit('in_stock', '/inventory/isInStock', default=True,
                            convert=lambda x: x if isinstance(x, bool) else None))
        t.inherit(v, f'/variants/{len(variants)}', f'/variants/edges/{i}/node')
        variants.append(item)
    return t.result({
        'external_id': t.emit('external_id', '/entityId', default='', convert=str),
        'title': title, 'sku': t.emit('sku', '/sku'),
        'description': t.emit('description', '/description', default='', convert=_strip_html,
                              operation='Strip HTML, decode entities and whitespace'),
        'price': t.money('price', '/prices/price/value', stringify=True),
        'currency': t.currency('currency', '/prices/price/currencyCode'),
        'image_url': t.emit('image_url', '/defaultImage/urlOriginal', default=''),
        'product_url': t.emit('product_url', '/path', default=shop_url,
                              convert=lambda v: urljoin(shop_url, v),
                              operation='Resolve BigCommerce storefront product path'),
        'gtin': t.emit('gtin', '/upc', truthy=True, convert=_validate_gtin,
                       operation='Validate GTIN; pad 12-digit UPC with zero'),
        'vendor': t.emit('vendor', '/brand/name', truthy=True),
        'in_stock': t.emit('in_stock', '/inventory/isInStock', default=True,
                           convert=lambda x: x if isinstance(x, bool) else None),
        'variants': variants,
    })


def _normalize_magento(raw: dict, shop_url: str) -> dict | None:
    if isinstance(raw.get("price_range"), dict):
        return _normalize_magento_graphql(raw, shop_url)
    t = Normalizer(raw)
    title = t.emit('title', '/name', default='', convert=str.strip)
    if not title:
        return None
    attr_paths = {}
    for i, attr in enumerate(raw.get('custom_attributes', [])):
        if isinstance(attr, dict):
            field = {'description':'description','image':'image_url','url_key':'product_url',
                     'ean':'gtin','gtin':'gtin','barcode':'gtin','mpn':'mpn','manufacturer':'vendor'}.get(attr.get('attribute_code'))
            if field:
                attr_paths[field] = f'/custom_attributes/{i}/value'
    def attr(field, **kwargs):
        return t.emit(field, *([attr_paths[field]] if field in attr_paths else []), **kwargs)
    image_path = t.select(attr_paths['image_url']).value if 'image_url' in attr_paths else ''
    additional, paths = [], []
    for i, entry in enumerate(raw.get('media_gallery_entries', [])):
        if isinstance(entry, dict) and entry.get('file') and not entry.get('disabled') and entry['file'] != image_path:
            additional.append(f"{shop_url.rstrip('/')}/media/catalog/product{entry['file']}")
            paths.append(f'/media_gallery_entries/{i}/file')
    return t.result({
        'external_id':t.emit('external_id', '/sku', '/id', default='', convert=lambda v: v if 'sku' in raw else str(v)),
        'title':title, 'currency':t.currency('currency','/currency'),
        'price':t.money('price','/price',stringify=True),
        'description':attr('description',default='',convert=_strip_html,operation='Strip HTML, decode entities and whitespace'),
        'image_url':attr('image_url',default='',truthy=True,convert=lambda v:f"{shop_url.rstrip('/')}/media/catalog/product{v}",operation='Resolve Magento media path'),
        'product_url':attr('product_url',default=shop_url,truthy=True,convert=lambda v:f"{shop_url.rstrip('/')}/{v}.html",operation='Resolve Magento product URL key'),
        'sku':t.emit('sku','/sku'), 'gtin':attr('gtin',truthy=True),
        'mpn':attr('mpn',truthy=True), 'vendor':attr('vendor',truthy=True),
        'additional_images':_record_items(t,'additional_images','/media_gallery_entries',additional,paths,'Resolve remaining Magento media paths'),
    })


def _normalize_shopware(raw: dict, shop_url: str) -> dict | None:
    if isinstance(raw.get("calculatedPrice"), dict):
        return _normalize_shopware_store_api(raw, shop_url)
    t = Normalizer(raw)
    title = t.emit('title','/title','/name',default='',truthy=True,convert=str.strip)
    if not title:
        return None
    price = t.money('price','/price',stringify=True,truthy=True)
    compare = t.money('compare_at_price','/compare_at_price',default=None,stringify=True,truthy=True)
    if compare == price:
        compare = None
    return t.result({
        'external_id':t.emit('external_id','/id','/sku',default='',truthy=True,convert=str),
        'title':title, 'description':t.emit('description','/description',default='',truthy=True,convert=_strip_html,operation='Strip HTML, decode entities and whitespace'),
        'price':price, 'compare_at_price':compare,
        'currency':t.currency('currency','/currency'),
        'image_url':t.emit('image_url','/image_url',default='',truthy=True),
        'product_url':t.emit('product_url','/product_url',default=shop_url,truthy=True),
        'sku':t.emit('sku','/sku'),
        'gtin':t.emit('gtin','/gtin','/barcode','/ean',truthy=True,convert=_validate_gtin,operation='Validate GTIN; pad 12-digit UPC with zero'),
        'vendor':t.emit('vendor','/vendor',truthy=True),
        'in_stock':t.emit('in_stock','/in_stock',default=True,convert=bool),
        'condition':t.emit('condition','/condition',truthy=True),
        'variants':_variants(raw,t,shopify=False),
        'tags':t.emit('tags','/tags',default=[],convert=lambda v:list(v or [])),
        'additional_images':t.emit('additional_images','/additional_images',default=[],convert=lambda v:list(v or [])),
        'category_path':t.emit('category_path','/categories',default=[],convert=lambda v:list(v or [])),
    })


def _positive_money(value) -> bool:
    try:
        return Decimal(str(value)) > 0
    except (ArithmeticError, ValueError, TypeError):
        return False


def _blinkx_product_url(t, raw, shop_url):
    origin = raw.get('_storefront_origin')
    if not isinstance(origin, str) or not origin:
        return t.emit('product_url', '/product_url', default=shop_url, truthy=True)
    from .extractors.blinkx import product_url
    return t.emit('product_url', '/id', default=shop_url, convert=lambda _: product_url(origin, raw),
                  operation='Build storefront link /product/<slug>-<id> from the captured id and slug')


def _normalize_blinkx(raw: dict, shop_url: str) -> dict | None:
    """Mirror the BlinkX storefront: a positive discount_price is the selling price
    and price is then struck through; stock is the branch's dish_branch_stock."""
    t = Normalizer(raw)
    title = t.emit('title', '/name', default='', truthy=True, convert=str.strip)
    if not title:
        return None
    discounted = _positive_money(raw.get('discount_price'))
    price = t.money('price', '/discount_price' if discounted else '/price', stringify=True)
    compare = t.money('compare_at_price', '/price', default=None, stringify=True) if discounted else None
    return t.result({
        'external_id': t.emit('external_id', '/id', default='', convert=str),
        'title': title,
        'description': t.emit('description', '/desc', default='', truthy=True, convert=_strip_html,
                              operation='Strip HTML, decode entities and whitespace'),
        'price': price, 'compare_at_price': compare,
        'currency': t.currency('currency', '/currency'),
        'image_url': t.emit('image_url', '/img_url', default='', truthy=True),
        'product_url': _blinkx_product_url(t, raw, shop_url),
        'sku': t.emit('sku', '/tp_deal_code', truthy=True),
        'gtin': t.emit('gtin', '/tp_product_code', truthy=True,
                       convert=lambda v: _validate_gtin(str(v).split(',')[0].strip()),
                       operation='Take the first listed barcode; validate GTIN'),
        'vendor': t.emit('vendor', '/brand_name', truthy=True),
        'in_stock': t.emit('in_stock', '/dish_branch_stock/stock', default=False,
                           convert=lambda v: isinstance(v, int) and not isinstance(v, bool) and v > 0,
                           operation='In stock when the branch holds more than zero units'),
        'category_path': t.emit('category_path', '/category_path', default=[], convert=lambda v: list(v or [])),
    })


def _normalize_rendered_dom(raw: dict, shop_url: str) -> dict | None:
    """Fields a rendered-storefront profile read from the product view."""
    from .extractors.rendered_profiles import availability_in_stock
    t = Normalizer(raw)
    title = t.emit('title', '/title', default='', truthy=True, convert=str.strip)
    if not title:
        return None
    currency = t.currency('currency', '/currency')
    price = t.money('price', '/price', css=True, currency=currency)
    compare = t.money('compare_at_price', '/compare_at_price', default=None, css=True, truthy=True,
                      currency=currency)
    if compare is not None and compare <= price:
        compare = None
    return t.result({
        'external_id': t.emit('external_id', '/product_url', default='', truthy=True,
                              operation='The rendered storefront exposes no product id; use its URL'),
        'title': title, 'price': price, 'compare_at_price': compare, 'currency': currency,
        'image_url': t.emit('image_url', '/image_url', default='', truthy=True),
        'product_url': t.emit('product_url', '/product_url', default=shop_url, truthy=True),
        'in_stock': t.emit('in_stock', '/availability', default=True, truthy=True,
                           convert=availability_in_stock,
                           operation='Read the rendered availability label'),
        'additional_images': t.emit('additional_images', '/additional_images', default=[],
                                    convert=lambda v: list(v or [])),
        'category_path': t.emit('category_path', '/category_path', default=[], convert=lambda v: list(v or [])),
    })


def _normalize_google_feed(raw: dict, shop_url: str) -> dict | None:
    t = Normalizer(raw)
    title = t.emit('title','/title',default='',truthy=True,convert=str.strip)
    if not title:
        return None
    price = t.money('price','/price',truthy=True)
    sale = t.money('sale_price','/sale_price',default=None,truthy=True)
    compare = None
    if sale is not None and 0 < sale < price:
        compare, price = price, sale
        t.outcomes['/compare_at_price'] = t.outcomes['/price']
        t.outcomes['/price'] = t.outcomes['/sale_price']
    t.outcomes.pop('/sale_price',None)
    def condition(value):
        value = value.lower()
        return next((result for source,result in [('new','NEW'),('refurbished','REFURBISHED'),('used','USED')] if source in value),None)
    product_type = raw.get('product_type','')
    category = [c.strip() for c in re.split(r'\s*>\s*',product_type) if c.strip()] if product_type else []
    return t.result({
        'external_id':t.emit('external_id','/id',default=''), 'title':title,
        'description':t.emit('description','/description',default='',convert=_strip_html,operation='Strip HTML, decode entities and whitespace'),
        'price':price,'compare_at_price':compare,
        'currency':t.currency('currency','/currency'),
        'image_url':t.emit('image_url','/image_link',default=''),
        'product_url':t.emit('product_url','/link',default=shop_url,truthy=True),
        'sku':t.emit('sku','/id',default=''),
        'gtin':t.emit('gtin','/gtin',convert=_validate_gtin,operation='Validate GTIN; pad 12-digit UPC with zero'),
        'mpn':t.emit('mpn','/mpn',truthy=True), 'vendor':t.emit('vendor','/brand',truthy=True),
        'product_type':t.record('product_type','/product_type',category[0] if category else None,accepted=bool(category),operation='Select first feed category'),
        'in_stock':t.emit('in_stock','/availability',default=True,truthy=True,convert=lambda v:'in_stock' in v.lower().replace(' ','_'),operation='Map feed availability to boolean'),
        'condition':t.emit('condition','/condition',truthy=True,convert=condition,operation='Map recognized feed condition'),
        'additional_images':t.emit('additional_images','/additional_image_link',default=[]),
        'category_path':_record_items(t,'category_path','/product_type',category,['/product_type']*len(category),'Split feed category path'),
    })


def _normalize_generic(raw: dict, shop_url: str) -> dict | None:
    if raw.get('_source') == 'google_feed':
        return _normalize_google_feed(raw,shop_url)
    is_schema_org = 'name' in raw and ('offers' in raw
        or (isinstance(raw.get('@type'),str) and 'Product' in raw['@type'])
        or (isinstance(raw.get('@type'),list) and any('Product' in str(t) for t in raw['@type'])))
    if is_schema_org:
        return _normalize_schema_org(raw,shop_url)
    if 'og:title' in raw or 'product:price:amount' in raw:
        return _normalize_opengraph(raw,shop_url)
    return _normalize_css_generic(raw,shop_url)


def _parse_condition(condition_str: str) -> str | None:
    if not condition_str:
        return None
    condition_str = str(condition_str)
    if 'NewCondition' in condition_str:
        return 'NEW'
    if 'RefurbishedCondition' in condition_str:
        return 'REFURBISHED'
    if 'UsedCondition' in condition_str or 'DamagedCondition' in condition_str:
        return 'USED'
    return None


def _extract_image_url(img: str | dict) -> str:
    if isinstance(img,dict):
        return img.get('url') or img.get('contentUrl') or ''
    return str(img) if img else ''


# Schema.org availability values that mean the product can be bought.
_SCHEMA_PURCHASABLE = ('InStock', 'LimitedAvailability', 'OnlineOnly')


def _normalize_schema_org(raw: dict, shop_url: str) -> dict | None:
    t = Normalizer(raw)
    title = t.emit('title','/name',default='',convert=str.strip)
    if not title:
        return None
    offer = '/offers/0' if isinstance(raw.get('offers'),list) else '/offers'
    image = raw.get('image','')
    primary = '/image/0' if isinstance(image,list) else '/image'
    image_url = t.emit('image_url',primary,default='',convert=_extract_image_url,operation='Project primary image URL')
    if not image_url:
        image_url = t.emit('image_url','/thumbnailUrl',default='')
    if not image_url:
        image_url = t.emit('image_url','/og:image',default='')
    images, image_paths = [], []
    if isinstance(image,list):
        for i,img in enumerate(image):
            if i > 0 and (url := _extract_image_url(img)):
                images.append(url)
                image_paths.append(f'/image/{i}')
    additional_paths = {}
    for i, prop in enumerate(raw.get('additionalProperty',[])):
        if isinstance(prop,dict):
            key = str(prop.get('propertyID','') or prop.get('name','')).lower()
            additional_paths[key] = f'/additionalProperty/{i}/value'
    gtin_keys = ('gtin13','gtin','gtin14','gtin12','gtin8','isbn')
    additional_keys = ('gtin13','gtin12','gtin14','gtin8','gtin','ean','isbn')
    gtin = t.emit('gtin', *['/'+k for k in gtin_keys],
                  *[offer+'/'+k for k in gtin_keys if k != 'isbn'],
                  *[additional_paths[k] for k in additional_keys if k in additional_paths],
                  truthy=True,convert=_validate_gtin,operation='Validate GTIN; pad 12-digit UPC with zero')
    sku = t.emit('sku','/sku',*([additional_paths['mpn']] if 'mpn' in additional_paths else []),truthy=True)
    external = t.emit('external_id','/sku','/productID',default='',truthy=True)
    if not external and gtin:
        external = gtin
        t.outcomes['/external_id'] = t.outcomes['/gtin']
    category = raw.get('category')
    if isinstance(category,str) and category.strip():
        categories = [c.strip() for c in re.split(r'[>/]',category) if c.strip()]
        cat_paths = ['/category']*len(categories)
    elif isinstance(category,list):
        positions = [i for i,c in enumerate(category) if c]
        categories = [str(category[i]) for i in positions]
        cat_paths = [f'/category/{i}' for i in positions]
    else:
        categories, cat_paths = [], []
    price = t.money('price',offer+'/price',stringify=True)
    return t.result({
        'external_id':external,'title':title,
        'description':t.emit('description','/description',default='',convert=_strip_html,operation='Strip HTML, decode entities and whitespace'),
        'price':price,'compare_at_price':_page_compare_at(t, price),
        'currency':t.currency('currency',offer+'/priceCurrency'),
        'image_url':image_url, 'product_url':t.emit('product_url','/url',default=shop_url),
        'sku':sku,'gtin':gtin,'mpn':t.emit('mpn','/mpn',offer+'/mpn',truthy=True),
        'vendor':t.emit('vendor',*(['/brand/name'] if isinstance(raw.get('brand'),dict) else ['/brand'])),
        'in_stock':t.emit('in_stock',offer+'/availability',default=True,truthy=True,convert=lambda v:any(s in str(v) for s in _SCHEMA_PURCHASABLE),operation='Map Schema.org availability'),
        'condition':t.emit('condition',offer+'/itemCondition',convert=_parse_condition,operation='Map recognized Schema.org condition'),
        'additional_images':_record_items(t,'additional_images','/image',images,image_paths,'Project remaining image URLs'),
        'category_path':_record_items(t,'category_path','/category',categories,cat_paths,'Split/project category path'),
    })


def _page_compare_at(t, price) -> Decimal | None:
    """Regular price a product page renders beside its final price; only a higher one is a sale."""
    compare = t.money('compare_at_price', '/compare_at_price', default=None, stringify=True, truthy=True)
    if compare is not None and (price is None or compare <= price):
        return t.record('compare_at_price', '/compare_at_price', None, accepted=False,
                        reason='Regular price is not above the selling price',
                        operation='Reject compare-at price that is not a sale')
    return compare


def _normalize_opengraph(raw: dict, shop_url: str) -> dict | None:
    if not has_product_evidence(raw):
        return None
    t = Normalizer(raw)
    title = t.emit('title','/og:title',default='',convert=str.strip)
    if not title:
        return None
    # First price/currency uses `or`, second uses `get` semantics (explicit zero survives).
    price_path = '/og:price:amount' if raw.get('og:price:amount') else '/product:price:amount'
    currency_path = '/og:price:currency' if raw.get('og:price:currency') else '/product:price:currency'
    category = [raw['product:category']] if raw.get('product:category') else []
    gallery = raw.get('image')
    gallery = gallery if isinstance(gallery, list) else []
    image_paths = [f'/image/{i}' for i in range(1, len(gallery))]
    additional = [_extract_image_url(item) for item in gallery[1:]]
    price = t.money('price',price_path,stringify=True)
    return t.result({
        'external_id':t.emit('external_id','/og:product_id','/product:retailer_item_id',default=''),
        'title':title,'description':t.emit('description','/og:description',default='',convert=_strip_html,operation='Strip HTML, decode entities and whitespace'),
        'price':price,'compare_at_price':_page_compare_at(t, price),
        'currency':t.currency('currency',currency_path),
        'image_url':t.emit('image_url','/image/0','/og:image',default='',truthy=True,convert=_extract_image_url),
        'sku':t.emit('sku','/sku',truthy=True),
        'vendor':t.emit('vendor','/brand/name' if isinstance(raw.get('brand'),dict) else '/brand',truthy=True),
        'additional_images':_record_items(t,'additional_images','/image',additional,image_paths,'Project remaining DOM gallery images'),
        'product_url':t.emit('product_url','/og:url',default=shop_url),
        'condition':t.emit('condition','/product:condition',truthy=True),
        'category_path':_record_items(t,'category_path','/product:category',category,['/product:category']*len(category),'Project product category'),
    })


def _normalize_css_generic(raw: dict, shop_url: str) -> dict | None:
    t = Normalizer(raw)
    title = t.emit('title','/title','/name','/product_name','/heading',default='',truthy=True,convert=str.strip)
    if not title:
        return None
    currency = t.currency('currency', '/currency', '/price_currency')
    if not t.outcomes['/currency'].accepted:
        price_input = t.select('/price')
        symbols = [code for symbol, code in [('£', 'GBP'), ('€', 'EUR')]
                   if isinstance(price_input.value, str) and symbol in price_input.value]
        if len(symbols) == 1 and '$' not in price_input.value:
            currency = t.record('currency', price_input, symbols[0],
                                operation='Infer currency from unambiguous price symbol')
    return t.result({
        'external_id':t.emit('external_id','/sku','/id',default=''), 'title':title,
        'description':t.emit('description','/description',default='',convert=_strip_html,operation='Strip HTML, decode entities and whitespace'),
        'price':t.money('price','/price',stringify=True,css=True,currency=currency,locale=raw.get('price_locale') or raw.get('locale')),
        'currency':currency,
        'image_url':t.emit('image_url','/image','/image_url','/src',default='',truthy=True,
                           convert=lambda v: urljoin(shop_url, v), operation='Resolve image reference against fetched page URL'),
        'product_url':t.emit('product_url','/product_url','/url','/canonical',default=shop_url,truthy=True),
        'sku':t.emit('sku','/sku'),
        'gtin':t.emit('gtin','/gtin','/ean','/barcode',truthy=True,convert=_validate_gtin,operation='Validate GTIN; pad 12-digit UPC with zero'),
        'mpn':t.emit('mpn','/mpn',truthy=True),
    })


def _project_refrigerator_attributes(raw, trace, attributes):
    """Opt-in exact source labels; retain every contributing/conflicting input."""
    aliases = {'total capacity': ('capacity', 'total_volume'),
               'total volume': ('capacity', 'total_volume'),
               'total refrigerator capacity': ('capacity', 'total_volume'),
               'product width': ('width', 'product_width'),
               'product height': ('height', 'product_height'),
               'product depth': ('depth', 'product_depth'), 'model': ('model', None)}
    declarations, blocked = {}, set()
    all_inputs = []
    def label(value):
        return re.sub(r'[ \t\r\n\v\f]+', ' ', value.strip(' \t\r\n\v\f')).casefold() if isinstance(value, str) else ''
    properties = raw.get('additionalProperty', [])
    for index, item in enumerate(properties if isinstance(properties, list) else []):
        if not isinstance(item, dict):
            continue
        labels = [(key, aliases.get(label(item[key]))) for key in ('name', 'propertyID')
                  if key in item and label(item[key])]
        known = [meaning for _, meaning in labels if meaning is not None]
        if not known:
            continue
        selections = [trace.select(f'/additionalProperty/{index}/{key}') for key, _ in labels]
        selections.append(trace.select(f'/additionalProperty/{index}/value'))
        all_inputs.extend(selections)
        if len(known) != len(labels) or len(set(known)) != 1:
            blocked.update(meaning[0] for meaning in known)
            continue
        field, semantic = known[0]
        selected = selections[-1]
        candidate = {'value': selected.value, 'semantic': semantic} if semantic else selected.value
        if not selected.present or (field == 'model' and not isinstance(candidate, str)):
            blocked.add(field)
            continue
        declarations.setdefault(field, []).append((candidate, selections))
    if 'model' in raw:
        selected = trace.select('/model');all_inputs.append(selected)
        if isinstance(selected.value, str):
            declarations.setdefault('model', []).append((selected.value, [selected]))
        else:
            blocked.add('model')
    result = dict(attributes)
    for field in sorted(set(declarations) | blocked):
        entries = declarations.get(field, [])
        path = 'attributes/' + field
        if field in attributes:
            entries = [(attributes[field], [trace.select('/' + path)])] + entries
        inputs = [selection for _, selections in entries for selection in selections]
        if field in blocked or not entries or any(value != entries[0][0] for value, _ in entries):
            result.pop(field, None)
            trace.record_inputs(path, inputs, None, accepted=False,
                                operation='Reject conflicting refrigerator declarations')
            blocked.add(field)
            continue
        result[field] = trace.record_inputs(path, inputs, entries[0][0],
            operation='Project explicit refrigerator meaning from retained label and value')
    # Give untouched raw fields their own source mapping; the aggregate may have
    # multiple source inputs, so same-shape record_nested cannot fill these later.
    for field, value in result.items():
        if not isinstance(field, str):
            continue
        path = 'attributes/' + field.replace('~', '~0').replace('/', '~1')
        if '/' + path not in trace.outcomes:
            trace.record(path, '/' + path, value)
    parent_inputs = []
    for field in result:
        if not isinstance(field, str):
            continue
        path = '/attributes/' + field.replace('~', '~0').replace('/', '~1')
        parent_inputs.extend(trace.select(pointer) for pointer in trace.outcomes[path].source_paths)
    if blocked:
        parent_inputs.extend(all_inputs)
    trace.record_inputs('attributes', parent_inputs, result, accepted=not blocked,
        operation='Aggregate refrigerator attributes from exact retained inputs')
    if blocked:
        trace.outcomes['/attributes'].reason = 'Conflicting or ambiguous refrigerator source declarations'
    return result
