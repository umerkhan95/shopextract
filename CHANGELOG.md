# Changelog

All notable changes to shopextract are recorded here.
Versions follow [Semantic Versioning](https://semver.org/). While the version is 0.x, a minor bump can contain breaking changes.

## 0.2.0 (unreleased)

The first release since 0.1.2 (15 Mar 2026). It adds evidence for every extracted field, stable product identity, taxonomy and category support, an MCP server, and more accurate extraction from real storefronts.

### Breaking changes

- `fuzzy_match()` returns `list[MatchDecision]` instead of `list[tuple[dict, dict, float]]`. Code that unpacks `a, b, score` must read `decision.index_a`, `decision.index_b` and `decision.confidence`. (#103)
- `compare_catalogs()` puts a pair in `in_both` only when it is an accepted exact match. Title-only catalogs give fewer price comparisons, and `only_in_a` / `only_in_b` now include records waiting for review. (#33)
- Requires `crawl4ai>=0.8.7` (was `>=0.6`). (#102)

### Features

- Stable product identity and evidence-backed matching: `match_products`, `classify_match`, `assign_identity`. (#33)
- Field evidence contracts. (#41)
- Field provenance, and authentication for documented storefront APIs. (#42)
- Field source authority: `resolve_fields`, with conflicting observations kept, not dropped. (#43)
- Persisted field evidence and portable trust exports. (#44)
- Change detection that reports only changes backed by evidence. (#48)
- Read-only tool API and MCP server. Install with `pip install "shopextract[mcp]"`. (#54)
- Catalog maintenance jobs and category mapping. (#59)
- Full Shopify product taxonomy, shipped inside the package and usable offline. (#60)
- Bounded WooCommerce category tree acquisition. (#61)
- New CLI commands: `extract-one`, `feed`, `normalize`, `quality`. (#97)
- Google product taxonomy lookup, normalization and a Shopify crosswalk. (#105)
- Products from schema.org microdata, read when a page has no JSON-LD product. See [structured HTML](docs/structured-html.md). (#121)

### Fixes

- Python 3.10: no `datetime.UTC`, `StrEnum` or `asyncio.timeout`. (commits after 0.1.2, 15 Mar)
- Product discovery through sitemap indexes stays within its bounds. (#100)
- Static product enrichment and listing category evidence. (#101)
- Catalog extraction reporting, normalization and readiness. (#102)
- Live extraction on Pakistani storefronts: scoped discovery, BlinkX, rendered stores. (#103)
- Product page, old price, Sapphire, evidence and compare defects found by the benchmark. (#104)
- Taxonomy build requirements install with uv when the interpreter has no pip. (#106)
- Microdata URL matching requires the page URL's declared query keys (#132) and ignores fragment-only URLs (#134).
- A missing microdata currency is filled from an Open Graph price that agrees. (#135)
- `LimitedAvailability` and `OnlineOnly` count as in stock. (#136)
- An empty `extract()` names `ambiguous_microdata` as the cause. (#137)
- Microdata: nested review text stays out of name and description, `lowPrice`/`highPrice` are not read as a price, wrapped images are found, and oversized items report `microdata_truncated`. (#150)
- One guarded HTTP client serves a whole crawl batch. (#153)
- Redirect chains keep their cookies on the shared HTTP client. (#160)

### Internal

- Tests prove the raw httpx clients in `tools` and `woo_tree` are guarded. (#156)
- A written development workflow: tests before implementation. (2f0fb5e)

### Docs

- README: legal and responsible use, test stores, and a testing section.
- New guides in `docs/`: structured HTML (JSON-LD, microdata, Open Graph and the shared HTTP client), product identity, evidence and trust, field resolution, reliable changes, agent tools, catalog maintenance, category mapping, Shopify and Google taxonomy, WooCommerce category tree, storefront APIs, CLI.

## 0.1.2 (15 Mar 2026)

- PyPI documentation update.

## 0.1.1 (15 Mar 2026)

- Single `pip install` setup.

## 0.1.0 (15 Mar 2026)

- First release.
