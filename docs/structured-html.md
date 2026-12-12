# Structured HTML: JSON-LD, microdata and Open Graph

When a store has no usable platform API, extraction reads the product that the
page itself declares. The fast path fetches HTML over HTTP without a browser and
checks three sources in a fixed order:

1. **JSON-LD** `Product` data.
2. **schema.org microdata** (`itemscope` / `itemprop`), used only when JSON-LD
   yields no product.
3. **Open Graph** product tags, used only when neither of the above does.
4. A Salesforce (SFRA) product view, described in
   [static enrichment](static-enrichment-listings.md).

The first source that identifies the page's product wins. Open Graph then fills
only what that product lacks: image, description, URL and, under strict
conditions, currency (see [Currency from Open Graph](#currency-from-open-graph)).
A product with both a price and an image returns without starting a browser.
The same parser serves `extract()`, `extract_one()`, the MCP/tool `extract`
operation and category extraction.

## Microdata

Microdata is read into the same shape as a JSON-LD product, so normalization,
evidence and trust views treat it the same way. Evidence for these fields uses
capture method `html_microdata`.

```html
<link rel="canonical" href="https://shop.example/p/kettle">
<div itemscope itemtype="https://schema.org/Product">
  <h1 itemprop="name">Steel Kettle</h1>
  <link itemprop="url" href="/p/kettle">
  <meta itemprop="sku" content="K-1">
  <div itemprop="offers" itemscope itemtype="https://schema.org/Offer">
    <span itemprop="price" content="49.90">49,90 €</span>
    <meta itemprop="priceCurrency" content="EUR">
    <link itemprop="availability" href="https://schema.org/InStock">
  </div>
</div>
```

**What is read.** Name, description, SKU, MPN, `productID`, GTIN-8/12/13/14,
ISBN, brand, images, URL and each `Offer`/`AggregateOffer` price, currency,
availability and condition. Reviews, ratings and authors are never read, and
text inside a nested item (a review, an author) never leaks into the product's
name or description.

**Price.** A price comes only from a machine-readable `content` or `value`
attribute, never from visible text: `1.299` can mean 1299 in German formatting.
An item with no readable positive price is not a product. `lowPrice` and
`highPrice` describe a range, not one price, and are ignored.

**Availability.** Full schema.org URLs and bare tokens such as `InStock` are
accepted; unknown text stays unstated. `InStock`, `LimitedAvailability` and
`OnlineOnly` mean the product can be bought, so `in_stock` is `True`. This
mapping applies to JSON-LD offers too.

**Images.** An image is read from a URL attribute or from an `<img>` nested in
the `itemprop="image"` element. `data:` URLs are skipped.

### Which item is the page's product

Pages often carry several `Product` items: related products, bundles, listing
cards. Being the only item on a page is not proof that it is the page's product.
A `Product` nested inside another product, offer or `ItemList` is never a
candidate. Among the rest, the page product is chosen in this order:

1. The item whose declared `url` matches the requested URL or the page's
   canonical URL: same path, and every query key it declares is present on the
   page URL with the same value.
2. If no item matches strictly, a looser match (declared query keys may be
   missing from the page URL) counts only when the page has exactly one item.
3. The single item marked `itemprop="mainEntity"`.
4. The single priced item that declares no URL, when the page's `og:title`
   contains its name.

Session parameters (`sid`, `force_sid`, `PHPSESSID`, `jsessionid`) are ignored
when comparing URLs and removed from the returned product URL. A `url` that is
only a fragment (`#reviews`) or only a query (`?tab=2`) names no product and is
treated as missing.

### When no product is identified

If the page has priced microdata items but none can be identified as the page's
product, no microdata product is returned and the diagnostic
`ambiguous_microdata` is recorded. Extraction then continues to Open Graph and,
where allowed, the browser. If nothing is found, `UnifiedCrawlExtractor.extract()`
returns an empty, incomplete result whose `error` names `ambiguous_microdata`,
and `extract_one()` logs that cause as a warning.

Reading stops after 2,048 elements inside one item. The page is then reported as
`microdata_truncated` and handled the same way, so a later source can still run.

## Currency from Open Graph

When the identified product's single offer has a price but no currency, the
currency is taken from Open Graph only if all of these hold:

- one namespace supplies both values (`og:price:*` first, then `product:price:*`);
- its amount equals the offer price exactly as a decimal;
- the page has no `conflicting_currency` diagnostic.

The filled currency keeps its own evidence, pointing at the Open Graph tag. If
the amounts disagree, the currency stays missing.

## HTTP client during a crawl

When `extract()` commits to the unified crawl tier, the probe page and the rest
of the batch share one guarded HTTP client and connection pool, and the client
is closed when the batch ends, including on error. Every request and redirect is
still checked by the same URL safety guard, so a redirect to a private address is
blocked as before.

Cookies use the default domain-scoped jar. A cookie set during a redirect chain
(for example a consent cookie) is sent on the next hop, and a host never receives
another host's cookies. Pages are fetched concurrently, so the jar is not cleared
between fetches.

The other raw `httpx.AsyncClient` sites in tool sources and WooCommerce category
trees use the same guarded transport; `tests/test_httpx_client_guard_audit.py`
checks that each rejects a URL that resolves to a private address. The Shopify
taxonomy download is the deliberate exception: it stays free of the application
package so `scripts/bootstrap_taxonomy.py` can load it, and it accepts only fixed
HTTPS GitHub hosts with hash checks.
