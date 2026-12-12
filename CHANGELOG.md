# Changelog

Notable changes to shopextract. Versions follow [semantic versioning](https://semver.org/);
PR numbers link to the change on GitHub.

## Unreleased (planned 0.1.3)

Changes on `main` since 0.1.2. Install from the repository to use them before release.

### Added

- Stable product identity and evidence-backed matching ([#33]). See [product identity](docs/product-identity.md).
- Field evidence contracts ([#41]), field provenance and storefront API authentication ([#42]). See [storefront APIs](docs/storefront-apis.md).
- Field source authority with preserved conflicts ([#43]). See [field resolution](docs/field-resolution.md).
- SQLite evidence persistence and portable trust exports ([#44]). See [evidence and portability](docs/evidence-trust.md).
- Evidence-backed reliable change detection ([#48]). See [reliable changes](docs/reliable-changes.md).
- Read-only tool API and MCP server, with the optional `mcp` extra ([#54]). See [agent tools](docs/agent-tools.md).
- Catalog maintenance jobs and category mapping ([#59]). See [maintenance](docs/catalog-maintenance.md) and [category mapping](docs/category-mapping.md).
- The full Shopify taxonomy, packaged for offline lookup ([#60]). See [Shopify taxonomy](docs/shopify-taxonomy.md).
- Bounded WooCommerce category tree acquisition ([#61]). See [WooCommerce category tree](docs/woocommerce-category-tree.md).
- Bounded CLI workflows with versioned JSON output ([#97]). See [CLI](docs/cli.md).
- Google product taxonomy lookup, normalization and a Shopify crosswalk ([#105]). See [Google taxonomy](docs/google-taxonomy.md).
- Products are read from schema.org microdata when a page has no JSON-LD product ([#121]). See [structured HTML](docs/structured-html.md).

### Changed

- `LimitedAvailability` and `OnlineOnly` offers now count as in stock, for JSON-LD and microdata alike ([#136]).
- `extract()` reuses one guarded HTTP client for the probe page and the whole crawl batch ([#153]).
- That shared client keeps cookies per domain, so a cookie set during a redirect chain reaches the next hop; hosts still never share cookies ([#160]).

### Fixed

- Product discovery through sitemap indexes ([#100]).
- Static product enrichment and listing category evidence ([#101]).
- Catalog extraction reporting, normalization and readiness ([#102]).
- Live extraction on Pakistani storefronts: scoped discovery, BlinkX and rendered stores ([#103]).
- Product-page, old-price, Sapphire, evidence and compare defects found in the benchmark ([#104]).
- Taxonomy build requirements install with `uv` when the interpreter has no `pip` ([#106]).
- Microdata page-product identity: a declared URL must carry its query keys on the page URL ([#132]); a fragment-only or query-only `url` names no product ([#134], [#150]).
- A microdata offer without a currency takes it from Open Graph only when the amounts agree ([#135], [#150]).
- An empty result caused by unidentifiable microdata now says `ambiguous_microdata` instead of returning silently; `extract_one()` logs the cause ([#137], [#150]).
- Microdata follow-ups: nested review text stays out of name and description, `lowPrice`/`highPrice` are no longer read as a price, images nested in a wrapper are found, and oversized items report `microdata_truncated` ([#150]).

### Internal

- Tests prove every raw `httpx` client in tool sources and WooCommerce trees uses the guarded transport ([#156]).

### Packaging note

A clean checkout must prepare the pinned Shopify taxonomy before building or
installing, or the build hook stops with "Pinned taxonomy missing or invalid":

```sh
pip install hatchling
python scripts/bootstrap_taxonomy.py --allow-download
python -m build
```

CI and the PyPI publish workflow already do this.

## 0.1.2 (2026-03-15)

Last release on PyPI.

[#33]: https://github.com/umerkhan95/shopextract/pull/33
[#41]: https://github.com/umerkhan95/shopextract/pull/41
[#42]: https://github.com/umerkhan95/shopextract/pull/42
[#43]: https://github.com/umerkhan95/shopextract/pull/43
[#44]: https://github.com/umerkhan95/shopextract/pull/44
[#48]: https://github.com/umerkhan95/shopextract/pull/48
[#54]: https://github.com/umerkhan95/shopextract/pull/54
[#59]: https://github.com/umerkhan95/shopextract/pull/59
[#60]: https://github.com/umerkhan95/shopextract/pull/60
[#61]: https://github.com/umerkhan95/shopextract/pull/61
[#97]: https://github.com/umerkhan95/shopextract/pull/97
[#100]: https://github.com/umerkhan95/shopextract/pull/100
[#101]: https://github.com/umerkhan95/shopextract/pull/101
[#102]: https://github.com/umerkhan95/shopextract/pull/102
[#103]: https://github.com/umerkhan95/shopextract/pull/103
[#104]: https://github.com/umerkhan95/shopextract/pull/104
[#105]: https://github.com/umerkhan95/shopextract/pull/105
[#106]: https://github.com/umerkhan95/shopextract/pull/106
[#121]: https://github.com/umerkhan95/shopextract/pull/121
[#132]: https://github.com/umerkhan95/shopextract/pull/132
[#134]: https://github.com/umerkhan95/shopextract/pull/134
[#135]: https://github.com/umerkhan95/shopextract/pull/135
[#136]: https://github.com/umerkhan95/shopextract/pull/136
[#137]: https://github.com/umerkhan95/shopextract/pull/137
[#150]: https://github.com/umerkhan95/shopextract/pull/150
[#153]: https://github.com/umerkhan95/shopextract/pull/153
[#156]: https://github.com/umerkhan95/shopextract/pull/156
[#160]: https://github.com/umerkhan95/shopextract/pull/160
