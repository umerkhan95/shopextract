"""Simplified extraction orchestrator.

Provides the main extract() and extract_one() functions that implement
the tiered fallback chain: API > UnifiedCrawl > CSS.
"""

from __future__ import annotations

import asyncio
import httpx
import logging
import os
from collections.abc import Iterator
from typing import Any

from ._scope import catalog_scope
from ._execution import current_policy, browser_allowed, bounded_llm
from ._models import (
    ExtractionResult,
    ExtractionTier,
    ExtractorResult,
    Platform,
    Product,
)
from ._normalize import normalize
from ._quality import QualityScorer

logger = logging.getLogger(__name__)

# Quality threshold for accepting probe results
_QUALITY_THRESHOLD = 0.3

# Concurrency for URL extraction
_EXTRACTION_CONCURRENCY = 10


async def extract(
    url: str,
    *,
    platform: Platform | None = None,
    max_urls: int = 20,
    shop_url: str | None = None,
    llm_api_key: str | None = None,
    llm_model: str = "openai/gpt-4o-mini",
    llm_temperature: float = 0.2,
    enrich_identifiers: bool = False,
    enrich_variants: bool = False,
    restore_short_gtin: bool = False,
    api_options: dict[str, str] | None = None,
    location: str | None = None,
) -> ExtractionResult:
    """Extract products from an e-commerce store.

    This is the main extraction function. It:
    1. Detects the platform (if not provided)
    2. Discovers product URLs
    3. Extracts products using tiered fallback (API > UnifiedCrawl > CSS > LLM)
    4. Normalizes to unified Product model

    Args:
        url: The merchant's website URL.
        platform: Pre-detected platform (auto-detected if None).
        max_urls: Maximum crawl URLs or API products retained; Shopify pagination is bounded.
        enrich_identifiers: Opt into ID-checked Shopify detail barcode reads.
        restore_short_gtin: Opt into checksum-validated 11-digit UPC zero restoration.
        shop_url: Base shop URL for normalization (defaults to url).
        api_options: Optional storefront endpoint/access_token overrides and BigCommerce
            token_type/customer_access_token/customer_id context. Magento
            protocol defaults to "graphql"; set protocol="rest" for legacy REST.
            Shopware/BigCommerce otherwise discover explicitly published runtime keys.
        llm_api_key: API key for LLM extraction. Enables Tier 4 (LLM) as
            final fallback. If not provided, reads from SHOPEXTRACT_LLM_API_KEY
            env var, then falls back to provider-specific env vars (OPENAI_API_KEY,
            ANTHROPIC_API_KEY, etc.). For Ollama, no key is needed.
        llm_model: LLM model identifier in LiteLLM format (default: "openai/gpt-4o-mini").

            Supported providers and models:

            Cloud providers:
              - "openai/gpt-4o-mini"          (cheapest, recommended)
              - "openai/gpt-4o"               (best quality)
              - "anthropic/claude-sonnet-4-20250514"  (strong alternative)
              - "anthropic/claude-haiku-4-5-20251001"  (fast + cheap)
              - "gemini/gemini-2.0-flash"     (Google, fast)
              - "gemini/gemini-2.5-pro-preview-06-05"     (Google, best quality)
              - "deepseek/deepseek-chat"      (cheap, good quality)
              - "groq/llama-3.1-70b-versatile"  (fast, free tier)
              - "groq/llama-3.3-70b-versatile"  (latest Llama)
              - "mistral/mistral-large-latest"  (Mistral AI)
              - "mistral/mistral-small-latest"  (Mistral AI, cheap)
              - "cohere/command-r-plus"       (Cohere)
              - "perplexity/sonar-pro"        (Perplexity)

            Local models (no API key needed):
              - "ollama/llama3.1"             (local, free)
              - "ollama/mistral"              (local, free)
              - "ollama/qwen2.5"              (local, free)
              - "ollama/deepseek-r1"          (local, free)
              - "ollama/phi3"                 (local, small)

            Other providers:
              - "together_ai/meta-llama/..."  (Together AI)
              - "bedrock/anthropic.claude..." (AWS Bedrock)
              - "vertex_ai/gemini-..."        (Google Cloud)
              - "azure/gpt-4o"               (Azure OpenAI)
              - "cloudflare/..."             (Cloudflare Workers AI)
              - "replicate/..."              (Replicate)
              - "openrouter/..."             (OpenRouter, 100+ models)

            Any model supported by LiteLLM works. See https://docs.litellm.ai/docs/providers

        llm_temperature: LLM temperature (default: 0.2).
        location: Delivery area as "Area, City" for storefronts whose prices and
            stock belong to a branch (BlinkX). Rejected for other platforms.

    Returns:
        ExtractionResult with products, tier used, quality score.
    """
    if not isinstance(max_urls, int) or isinstance(max_urls, bool) or max_urls <= 0:
        raise ValueError("max_urls must be a positive integer")
    if api_options is not None:
        if set(api_options) - {'endpoint', 'access_token', 'protocol', 'token_type',
                               'customer_access_token', 'customer_id','capabilities'}:
            raise ValueError('Unknown storefront API option')
        if any(not isinstance(v, str) for k,v in api_options.items() if k!='capabilities'):
            raise ValueError('Storefront API options must be strings')
        if api_options.get('protocol', 'graphql') not in ('graphql', 'rest'):
            raise ValueError('API protocol must be graphql or rest')
    if enrich_variants and platform is not None and platform!=Platform.WOOCOMMERCE:
        raise ValueError('Variant enrichment is only supported for WooCommerce')
    if api_options and 'capabilities' in api_options:
        from .extractors.magento_graphql import validate_capabilities
        validate_capabilities(api_options['capabilities'])
        if platform!=Platform.MAGENTO or api_options.get('protocol','graphql')!='graphql':
            raise ValueError('Capabilities require explicit Magento GraphQL')
    if shop_url is None:
        shop_url = url.rstrip("/")

    # Read LLM config from env if not provided
    policy = current_policy()
    if policy is not None:
        llm_api_key = "explicit-policy" if policy.llm else ""
        if policy.llm:
            llm_model = policy.llm.model
    else:
        if llm_api_key is None:
            llm_api_key = _resolve_llm_api_key(llm_model)
        llm_model = os.environ.get("SHOPEXTRACT_LLM_MODEL", llm_model)

    detection_context = None
    detection_errors: list[str] = []
    # Step 1: Detect platform and retain its bounded source context for extraction.
    if platform is None:
        from ._detect import detect_context
        detection_context = await detect_context(url)
        detection_errors = list(detection_context.errors)
        platform = detection_context.result.platform
        if detection_context.rate_limited:
            return ExtractionResult(
                platform=platform, catalog_complete=False,
                incompleteness_reasons=["rate_limited"], errors=detection_errors,
                retry_after_seconds=detection_context.retry_after_seconds,
            )

    if enrich_variants and platform!=Platform.WOOCOMMERCE:
        raise ValueError('Variant enrichment is only supported for WooCommerce')
    if location is not None and platform != Platform.BLINKX:
        raise ValueError('Location selection is only supported for BlinkX storefronts')
    if api_options and 'protocol' in api_options and platform != Platform.MAGENTO:
        raise ValueError('API protocol option is only supported for Magento')

    from .extractors._bigcommerce_auth import AUTH_OPTIONS, validate_auth
    if api_options and AUTH_OPTIONS.intersection(api_options):
        if platform != Platform.BIGCOMMERCE:
            raise ValueError('BigCommerce authentication options require Platform.BIGCOMMERCE')
        validate_auth(api_options.get('token_type', 'storefront'), api_options.get('access_token'),
                      api_options.get('customer_access_token'), api_options.get('customer_id'))
    customer_context = bool(api_options and (api_options.get('customer_access_token') or
                                             api_options.get('customer_id')))

    observation_scope = catalog_scope(url, platform)
    if customer_context:
        import hashlib
        context = api_options.get('customer_id') or api_options['customer_access_token']
        observation_scope += ':customer:' + hashlib.sha256(context.encode()).hexdigest()

    # A BlinkX catalog is per delivery branch; snapshots of two areas never mix.
    if platform == Platform.BLINKX:
        observation_scope += ':branch:' + ' '.join((location or '').split()).casefold()
    from ._execution import configure_progress_result
    configure_progress_result(platform,observation_scope,restore_short_gtin=restore_short_gtin,shop_url=shop_url)

    # Step 2: Try API extraction first
    api_kwargs = {'max_products': max_urls, 'enrich_identifiers': enrich_identifiers}
    if enrich_variants:api_kwargs['enrich_variants']=True
    if api_options:
        api_kwargs['api_options'] = api_options
    if detection_context is not None:
        api_kwargs['detection_context'] = detection_context
    if location is not None:
        api_kwargs['location'] = location
    api_result = await _try_api_extraction(url, platform, **api_kwargs)
    if api_result is not None and (api_result.products or api_result.complete):
        truncated = len(api_result.products) > max_urls
        api_result.products = api_result.products[:max_urls]
        scorer = QualityScorer()
        quality = scorer.score_batch(api_result.products)
        if quality >= _QUALITY_THRESHOLD or not api_result.products or customer_context:
            products = _normalize_batch(api_result.products, platform, shop_url, restore_short_gtin=restore_short_gtin,progress_tier=ExtractionTier.API)
            reasons = []
            if api_result.complete is not True:
                reasons.append(api_result.completeness_reason or "source_incomplete")
            if api_result.error:
                reasons.append("source_error")
            if truncated:
                reasons.append("product_budget_reached")
            if len(products) != len(api_result.products):
                reasons.append("normalization_dropped_records")
            # Only Shopify's exhaustion-aware enumeration currently certifies
            # coverage; the other API and crawl paths remain unverified.
            if platform != Platform.SHOPIFY:
                reasons.append("catalog_coverage_unverified")
            catalog_complete = not reasons if platform == Platform.SHOPIFY else None
            if any(reason != "catalog_coverage_unverified" for reason in reasons):
                catalog_complete = False
            return ExtractionResult(
                observation_scope=observation_scope,
                catalog_complete=catalog_complete,
                incompleteness_reasons=list(dict.fromkeys(reasons)),
                products=products,
                raw_products=api_result.products,
                tier=ExtractionTier.API,
                quality_score=quality,
                platform=platform,
                urls_attempted=1,
                urls_succeeded=1,
                errors=detection_errors + ([api_result.error] if api_result.error else []) + [
                    error for raw in api_result.products for error in raw.get("_identifier_enrichment_errors", [])
                ],
            )

    api_errors = detection_errors + ([api_result.error] if api_result is not None and api_result.error else [])
    if platform == Platform.BLINKX:
        # Crawled pages carry no branch, so a failed branch read has no fallback.
        reason = (api_result.completeness_reason if api_result is not None else None) or 'source_error'
        return ExtractionResult(observation_scope=observation_scope, catalog_complete=False,
            incompleteness_reasons=[reason], tier=ExtractionTier.API, platform=platform,
            errors=api_errors or ['BlinkX storefront API unavailable'])
    if customer_context:
        return ExtractionResult(observation_scope=observation_scope, catalog_complete=False,
            incompleteness_reasons=['customer_context_unavailable'], tier=ExtractionTier.API,
            platform=platform, errors=api_errors or ['BigCommerce customer context unavailable'])

    # A store that only renders its catalog in the browser has a profile;
    # its server HTML is an empty shell that discovery cannot read.
    from .extractors.rendered_profiles import profile_for
    profile = profile_for(url) if platform == Platform.GENERIC else None
    if profile is not None:
        return await _extract_rendered(url, profile, max_urls=max_urls, platform=platform,
                                       observation_scope=observation_scope, shop_url=shop_url,
                                       errors=api_errors)

    # Step 3: Discover URLs for crawl-based extraction
    from ._discover import discover
    # Borrow this operation's HTTP boundary; direct public discovery owns a worker.
    from ._url_safety import async_client
    async with async_client(timeout=30,follow_redirects=False) as discovery_client:
        urls = await discover(url, platform=platform, max_urls=max_urls,client=discovery_client)

    scope_reasons = [reason for reason in getattr(urls, "reasons", ()) if reason in _SCOPE_REASONS]
    if not urls:
        # The store refused the requested page itself; that, not the scope, is the cause.
        refused = (["blocked"] if detection_context is not None
                   and detection_context.page_status in (401, 403) else [])
        return ExtractionResult(
            observation_scope=observation_scope,
            incompleteness_reasons=["crawl_coverage_unverified", *refused, *scope_reasons],
            platform=platform,
            errors=api_errors + ["No product URLs discovered"] + [
                reason for reason in getattr(urls, "reasons", ()) if reason != "discovery_coverage_unverified"],
        )

    # Step 4: Try UnifiedCrawl on a sample URL
    from .extractors.unified import UnifiedCrawlExtractor

    from .extractors.unified import DEFAULT_HEADERS, get_default_user_agent
    scorer = QualityScorer()
    # One guarded client (and its connection pool) serves the probe and the batch.
    # Its jar stores nothing, so one URL's cookies cannot change another's page;
    # each fetch keeps its own redirect chain's cookies (#154, #161).
    from .extractors._storefront import stateless_cookies
    async with async_client(
        follow_redirects=True, timeout=30.0, cookies=stateless_cookies(),
        headers={**DEFAULT_HEADERS, "User-Agent": get_default_user_agent()},
    ) as fetch_client:
        unified = UnifiedCrawlExtractor(http_client=fetch_client)
        sample_url = urls[0]
        probe_result = await unified.extract(sample_url)

        committed = bool(probe_result.products) and (
            scorer.score_batch(probe_result.products) >= _QUALITY_THRESHOLD)
        if committed:
            # Commit to UnifiedCrawl for all URLs
            all_products = list(probe_result.products)
            remaining = urls[1:]

            if remaining:
                batch_result = await _extract_batch_concurrent(
                    unified, remaining, _EXTRACTION_CONCURRENCY
                )
                all_products.extend(batch_result.products)

    if committed:
        products = _normalize_batch(all_products, platform, shop_url)
        return ExtractionResult(
            observation_scope=observation_scope,
            incompleteness_reasons=["crawl_coverage_unverified", *scope_reasons],
            products=products,
            raw_products=all_products,
            tier=ExtractionTier.UNIFIED_CRAWL,
            quality_score=scorer.score_batch(all_products),
            platform=platform,
            urls_attempted=len(urls),
            urls_succeeded=len(products),
            errors=api_errors,
        )

    # Step 5: CSS fallback with generic schema
    from .extractors.css import CSSExtractor

    generic_schema = _get_generic_css_schema()
    css = CSSExtractor(schema=generic_schema)

    all_products: list[dict] = []
    if browser_allowed():
        for batch_urls in _chunks(urls, _EXTRACTION_CONCURRENCY):
            batch_result = await css.extract_batch(batch_urls)
            all_products.extend(batch_result.products)

    if all_products:
        products = _normalize_batch(all_products, platform, shop_url)
        return ExtractionResult(
            observation_scope=observation_scope,
            incompleteness_reasons=["crawl_coverage_unverified"],
            products=products,
            raw_products=all_products,
            tier=ExtractionTier.CSS,
            quality_score=scorer.score_batch(all_products),
            platform=platform,
            urls_attempted=len(urls),
            urls_succeeded=len(products),
            errors=api_errors,
        )

    # Step 6: LLM extraction (final fallback, requires API key)
    if llm_api_key:
        llm_products = await _try_llm_extraction(
            urls, llm_api_key, llm_model, llm_temperature
        )
        if llm_products:
            products = _normalize_batch(llm_products, platform, shop_url)
            return ExtractionResult(
                observation_scope=observation_scope,
                incompleteness_reasons=["crawl_coverage_unverified"],
                products=products,
                raw_products=llm_products,
                tier=ExtractionTier.LLM,
                quality_score=scorer.score_batch(llm_products),
                platform=platform,
                urls_attempted=len(urls),
                urls_succeeded=len(products),
                errors=api_errors,
            )

    # Nothing worked
    products = _normalize_batch(all_products, platform, shop_url)
    return ExtractionResult(
        observation_scope=observation_scope,
        incompleteness_reasons=["crawl_coverage_unverified"],
        products=products,
        raw_products=all_products,
        tier=ExtractionTier.CSS,
        quality_score=0.0,
        platform=platform,
        urls_attempted=len(urls),
        urls_succeeded=len(products),
        errors=api_errors,
    )

async def _extract_rendered(url, profile, *, max_urls, platform, observation_scope, shop_url, errors):
    """Read a client-rendered storefront through its profile; nothing else applies."""
    if not browser_allowed():
        return ExtractionResult(observation_scope=observation_scope, catalog_complete=False,
            incompleteness_reasons=['browser_required'], platform=platform,
            errors=errors + [f'{profile.name} renders its catalog only in the browser; pass --browser'])
    from .extractors.rendered_profiles import render_catalog
    try:
        run = await render_catalog(url, profile, max_urls=max_urls)
    except Exception as error:
        from ._failure_origin import failure_origin
        logger.warning("Rendered storefront read failed for %s: %s", url, failure_origin(error))
        return ExtractionResult(observation_scope=observation_scope, catalog_complete=False,
            incompleteness_reasons=['crawl_coverage_unverified', 'source_error'], platform=platform,
            errors=errors + [f'rendered storefront unavailable: {type(error).__name__}'])
    products = _normalize_batch(run.products, platform, shop_url)
    requested = len(run.listing.product_urls[:max_urls]) if run.listing is not None else 1
    reasons = ['crawl_coverage_unverified']
    if run.listing is not None and not run.listing.exhausted:
        reasons.append('category_listing_truncated')
    if run.listing is not None and not run.listing.product_urls:
        reasons.append('no_product_links')
    if len(products) < requested:
        reasons.append('product_pages_unread')
    return ExtractionResult(
        observation_scope=observation_scope,
        catalog_complete=False if len(reasons) > 1 else None,
        incompleteness_reasons=reasons, products=products, raw_products=run.products,
        tier=ExtractionTier.CSS, quality_score=QualityScorer().score_batch(run.products),
        platform=platform, urls_attempted=requested, urls_succeeded=len(products),
        errors=errors + run.errors,
    )


# Discovery reasons that change what the caller may conclude about the result.
_SCOPE_REASONS = frozenset({"category_scope_unavailable", "category_listing_truncated",
                            "category_listing_unavailable", "category_listing_source_error",
                            "category_listing_parse_error", "rate_limited", "blocked",
                            "robots_disallowed"})


async def extract_one(
    url: str,
    *,
    llm_api_key: str | None = None,
    llm_model: str = "openai/gpt-4o-mini",
) -> dict:
    """Extract product data from a single product page URL.

    Tries UnifiedCrawl first. If that fails and llm_api_key is provided,
    falls back to LLM extraction.

    Args:
        url: Product page URL.
        llm_api_key: API key for LLM fallback (optional).
        llm_model: LLM model identifier (default: "openai/gpt-4o-mini").

    Returns:
        Raw product dict or empty dict if extraction fails.
    """
    from .extractors.unified import UnifiedCrawlExtractor

    extractor = UnifiedCrawlExtractor()
    result = await extractor.extract(url)
    if result.products:
        return result.products[0]
    if result.error:
        logger.warning("No product from %s: %s", url, result.error)

    # Explicit policy also governs nested single-page fallback.
    policy = current_policy()
    if policy is not None:
        llm_api_key = "explicit-policy" if policy.llm else ""
    # LLM fallback for single page
    if llm_api_key:
        llm_products = await _try_llm_extraction(
            [url], llm_api_key, llm_model, 0.2,
        )
        if llm_products:
            return llm_products[0]

    return {}


async def from_feed(feed_url: str, *, shop_url: str = "") -> ExtractionResult:
    """Extract products from a Google Shopping feed URL.

    Args:
        feed_url: Google Shopping feed URL (XML or CSV/TSV).
        shop_url: Base shop URL for normalization.

    Returns:
        ExtractionResult with parsed and normalized products.
    """
    from .extractors.feed import GoogleFeedExtractor

    extractor = GoogleFeedExtractor()
    result = await extractor.extract(feed_url)

    if not result.products:
        return ExtractionResult(
            tier=ExtractionTier.GOOGLE_FEED,
            platform=Platform.GENERIC,
            errors=[result.error] if result.error else ["No products found in feed"],
        )

    products = _normalize_batch(result.products, Platform.GENERIC, shop_url or feed_url)
    scorer = QualityScorer()

    return ExtractionResult(
        products=products,
        raw_products=result.products,
        tier=ExtractionTier.GOOGLE_FEED,
        quality_score=scorer.score_batch(result.products),
        platform=Platform.GENERIC,
        urls_attempted=1,
        urls_succeeded=1 if products else 0,
    )


# -- Internal helpers ---------------------------------------------------------

# Provider-specific env var mapping
_PROVIDER_ENV_KEYS = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "groq": "GROQ_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "cohere": "COHERE_API_KEY",
    "perplexity": "PERPLEXITY_API_KEY",
    "together_ai": "TOGETHER_API_KEY",
    "bedrock": "AWS_ACCESS_KEY_ID",
    "vertex_ai": "GOOGLE_APPLICATION_CREDENTIALS",
    "azure": "AZURE_API_KEY",
    "cloudflare": "CLOUDFLARE_API_KEY",
    "replicate": "REPLICATE_API_TOKEN",
    "openrouter": "OPENROUTER_API_KEY",
    "ollama": None,  # No key needed
}


def _resolve_llm_api_key(model: str) -> str:
    """Resolve API key from environment variables based on model provider."""
    # 1. Check shopextract-specific env var
    key = os.environ.get("SHOPEXTRACT_LLM_API_KEY", "")
    if key:
        return key

    # 2. Check provider-specific env var
    provider = model.split("/")[0] if "/" in model else model
    if provider == "ollama":
        return "ollama"  # Ollama needs no real key

    env_var = _PROVIDER_ENV_KEYS.get(provider)
    if env_var:
        key = os.environ.get(env_var, "")
        if key:
            return key

    return ""


async def _try_llm_extraction(
    urls: list[str],
    api_key: str,
    model: str,
    temperature: float,
) -> list[dict]:
    """Try LLM-based extraction on URLs."""
    if current_policy() is not None:
        return await bounded_llm(urls)
    try:
        from crawl4ai import LLMConfig
        from .extractors.llm import LLMExtractor

        llm_config = LLMConfig(provider=model, api_token=api_key)
        extractor = LLMExtractor(
            llm_config=llm_config,
            temperature=temperature,
        )

        all_products: list[dict] = []
        for url in urls[:10]:  # Limit to 10 URLs for cost control
            try:
                result = await extractor.extract(url)
                all_products.extend(result.products)
            except Exception as e:
                logger.debug("LLM extraction failed for %s: %s", url, e)

        return all_products
    except ImportError:
        logger.warning("LLM extraction requires crawl4ai[llm] — pip install shopextract[llm]")
        return []
    except Exception as e:
        logger.warning("LLM extraction failed: %s", e)
        return []


async def _try_api_extraction(url: str, platform: Platform, *, max_products: int = 20,
                              enrich_identifiers: bool = False,
                              enrich_variants: bool = False,
                              api_options: dict[str, str] | None = None,
                              include_categories: bool = False, category_mode: bool = False, shopify_storefront=None,
                              detection_context=None, location=None) -> ExtractorResult | None:
    """Try platform-specific API extraction."""
    from ._scope import is_store_root
    base_url = url.rstrip("/")

    if platform == Platform.SHOPIFY:
        from .extractors.shopify import ShopifyExtractor
        extractor = ShopifyExtractor()
        from ._detect import _origin
        from ._scope import shopify_catalog_base
        catalog_base = shopify_catalog_base(base_url)
        if catalog_base is None:
            # A product or search page has no catalog endpoint; discovery reads it.
            return None
        # Detection probed the origin catalog; reuse it only for a whole-store request.
        initial = getattr(detection_context, "shopify_response", None) if catalog_base == _origin(base_url) else None
        result = await extractor.extract(catalog_base, max_products=max_products,
            enrich_identifiers=enrich_identifiers, initial_response=initial)
        if shopify_storefront is not None:
            if not category_mode:raise ValueError('Storefront supplement requires category mode')
            from .extractors.shopify_taxonomy import supplement_categories
            await supplement_categories(result.products,shopify_storefront)
        if result.products or result.complete:
            return result

    elif platform == Platform.BLINKX:
        from .extractors.blinkx import BlinkXExtractor
        return await BlinkXExtractor().extract(url, max_products=max_products, location=location)

    elif platform in (Platform.WOOCOMMERCE, Platform.MAGENTO, Platform.SHOPWARE, Platform.BIGCOMMERCE) \
            and not api_options and not category_mode and not is_store_root(base_url):
        # These catalog APIs enumerate the whole store. A category, search or
        # product URL is read through scoped listing discovery instead.
        return None

    elif platform == Platform.WOOCOMMERCE:
        from .extractors.woocommerce import WooCommerceExtractor
        extractor = WooCommerceExtractor(max_pages=max(1, (max_products+99)//100)) if category_mode else WooCommerceExtractor()
        result = await extractor.extract(base_url,max_products=max_products,**({'enrich_variants':True} if enrich_variants else {}))
        if result.products:
            return result

    elif platform in (Platform.MAGENTO, Platform.SHOPWARE, Platform.BIGCOMMERCE):
        options = dict(api_options or {})
        protocol = options.pop('protocol', 'graphql')
        if platform == Platform.MAGENTO and protocol == 'rest':
            from .extractors.magento import MagentoExtractor
            # Explicit legacy mode; never assume unrestricted anonymous REST access.
            extractor = MagentoExtractor(max_pages=100, page_size=min(max_products, 100))
            result = await extractor.extract(base_url, max_products=max_products,
                                              endpoint=options.get('endpoint'),
                                              access_token=options.get('access_token'))
        else:
            from .extractors.magento_graphql import MagentoGraphQLExtractor
            from .extractors.shopware import ShopwareExtractor
            from .extractors.bigcommerce import BigCommerceExtractor
            cls = {Platform.MAGENTO: MagentoGraphQLExtractor,
                   Platform.SHOPWARE: ShopwareExtractor,
                   Platform.BIGCOMMERCE: BigCommerceExtractor}[platform]
            auth = {key: options[key] for key in ('token_type', 'customer_access_token', 'customer_id')
                    if platform == Platform.BIGCOMMERCE and key in options}
            if platform==Platform.MAGENTO and 'capabilities' in options:auth['capabilities']=options['capabilities']
            if include_categories and platform in (Platform.MAGENTO, Platform.BIGCOMMERCE):
                auth['include_categories'] = True
            result = await cls().extract(base_url, max_products=max_products,
                                         endpoint=options.get('endpoint'),
                                         access_token=options.get('access_token'), **auth)
        return result

    return None


async def _extract_batch_concurrent(
    extractor: Any, urls: list[str], concurrency: int
) -> ExtractorResult:
    """Extract from URLs with concurrency limit."""
    all_products: list[dict] = []
    errors: list[str] = []

    semaphore = asyncio.Semaphore(concurrency)

    async def _extract_single(u: str) -> None:
        async with semaphore:
            try:
                result = await extractor.extract(u)
                all_products.extend(result.products)
                if result.error:
                    errors.append(result.error)
            except Exception as e:
                errors.append(f"Error extracting {u}: {e}")

    results = await asyncio.gather(*[_extract_single(u) for u in urls], return_exceptions=True)
    for i, result in enumerate(results):
        if isinstance(result, Exception):
            logger.warning("Unhandled extraction error for URL %s: %s", urls[i], result)

    return ExtractorResult(
        products=all_products,
        complete=not errors,
        error="; ".join(errors) if errors else None,
    )


def _normalize_batch(
    raw_products: list[dict], platform: Platform, shop_url: str, *, restore_short_gtin: bool = False,progress_tier=ExtractionTier.UNIFIED_CRAWL
) -> list[Product]:
    """Normalize a batch of raw product dicts."""
    products = []
    for raw in raw_products:
        # Keep adapter capture context intact; normalize attaches its trust contract.
        product = normalize(raw, platform=platform, shop_url=shop_url, restore_short_gtin=restore_short_gtin)
        if product:
            products.append(product)
    from ._execution import register_progress_source
    register_progress_source(products,platform,shop_url,normalized=True,tier=progress_tier)
    return products


def _get_generic_css_schema() -> dict:
    """Return a generic CSS extraction schema."""
    return {
        "name": "products",
        "baseSelector": "[itemtype*='Product'], .product, [data-product]",
        "fields": [
            {"name": "title", "selector": "h1, h2, .product-title, [itemprop='name']", "type": "text"},
            {"name": "price", "selector": ".price, [itemprop='price'], [data-price]", "type": "text"},
            {"name": "image", "selector": "img.product-image, [itemprop='image'], .product img", "type": "attribute", "attribute": "src"},
            {"name": "description", "selector": "[itemprop='description'], .product-description", "type": "text"},
            {"name": "sku", "selector": "[itemprop='sku']", "type": "text"},
        ],
    }


def _chunks(lst: list, n: int) -> Iterator[list]:
    for i in range(0, len(lst), n):
        yield lst[i:i + n]
