"""Every raw httpx.AsyncClient site must reject a URL that resolves to a private address."""
import asyncio

import httpx
import pytest

from shopextract._models import Platform
from shopextract.categories.contracts import CategoryScope
from shopextract.categories.woo_tree import WooTreeLimits, fetch_woocommerce_category_tree
from shopextract.taxonomies.shopify import download as download_module
from shopextract.tools import Limits, ToolConfig
from shopextract.tools.context import OperationBudget, OperationContext
from shopextract.tools.contracts import ToolError
from shopextract.tools.security import GuardedTransport, SourceGuard
from shopextract.tools.sources import GuardedSources, _TransportLease
from tests.tool_api_fixtures import CAPTURE_TIME, ORIGIN

PRIVATE = '10.0.0.1'


@pytest.fixture(autouse=True)
def no_private_override(monkeypatch):
    monkeypatch.delenv('SHOPEXTRACT_ALLOW_PRIVATE_URLS', raising=False)


class NoWorker:
    async def run(self, *args):
        pytest.fail('resolver is injected; no worker expected')

    async def cancel_and_reap(self, *args):
        pass


def make_context():
    return OperationContext('job_audit', asyncio.get_running_loop().time() + 5,
        asyncio.Event(), OperationBudget(Limits()), NoWorker(), CAPTURE_TIME)


def rebinding_resolver(calls):
    """Public on the first lookup (initial authorize), private afterwards."""
    async def resolve(host, context):
        calls.append(host)
        return ['93.184.216.34'] if len(calls) == 1 else [PRIVATE]
    return resolve


def test_taxonomy_download_stays_free_of_the_application_package():
    # download.py keeps a raw httpx client on purpose: scripts/bootstrap_taxonomy.py loads it
    # without the application package, so it cannot import _url_safety. It only reads pinned
    # official URLs, never follows redirects, and checks every file against a pinned sha256.
    import inspect
    source = inspect.getsource(download_module)
    assert '_url_safety' not in source
    assert 'follow_redirects=False' in source


async def test_sources_execute_client_uses_guarded_transport(monkeypatch):
    # sources.py:35. execute() authorizes the URL itself first, so the resolver
    # rebinds to a private address afterwards; only the transport can stop that.
    calls, wire, clients = [], [], []
    original = httpx.AsyncClient

    def spy(**kwargs):
        clients.append(kwargs.get('transport'))
        return original(**kwargs)
    monkeypatch.setattr(httpx, 'AsyncClient', spy)
    config = ToolConfig(allowed_origins=(ORIGIN,))
    guard = SourceGuard(config, resolver=rebinding_resolver(calls))
    sources = GuardedSources(config, guard, httpx.MockTransport(lambda r: wire.append(r) or httpx.Response(200)))
    with pytest.raises(ToolError) as caught:
        await sources.execute('discover', ORIGIN, 10, make_context())
    assert caught.value.code == 'permission_denied'
    assert type(clients[0]) is GuardedTransport
    assert wire == [] and len(calls) >= 2


async def test_transport_lease_rejects_private_resolution():
    # sources.py:184 wraps the same GuardedTransport in a lease.
    wire = []
    config = ToolConfig(allowed_origins=(ORIGIN,))

    async def private(host, context):
        return [PRIVATE]
    guard = SourceGuard(config, resolver=private)
    transport = GuardedTransport(config, make_context(), guard,
        httpx.MockTransport(lambda r: wire.append(r) or httpx.Response(200)))
    async with httpx.AsyncClient(transport=_TransportLease(transport)) as client:
        with pytest.raises(ToolError) as caught:
            await client.get(ORIGIN + '/x')
    assert caught.value.code == 'permission_denied' and wire == []


async def test_woo_tree_rejects_private_resolution():
    # woo_tree.py:465 with a caller wire_transport: per-request validation still runs.
    wire, resolved = [], []

    async def private(host, context):
        resolved.append(host)
        return [PRIVATE]
    tree = await fetch_woocommerce_category_tree(
        CategoryScope(Platform.WOOCOMMERCE, 'https://fixture.invalid'),
        limits=WooTreeLimits(requests=1), resolver=private,
        wire_transport=httpx.MockTransport(lambda r: wire.append(r) or httpx.Response(200, json=[])))
    # Only the guard can produce these: a budget stop or transport error would not
    # call the resolver and would not name the URL as unsafe (#158).
    assert wire == []
    assert resolved
    assert 'unsafe_url' in tree.reasons or any(a.error == 'unsafe_url' for a in tree.attempts)


async def test_woo_tree_with_caller_transport_revalidates_every_request():
    # #159: a caller wire_transport skips socket pinning (the comment at woo_tree.py:465),
    # so DNS rebinding is stopped only by per-request validation. Public first, private
    # afterwards: the second request must never reach the wire.
    wire, calls = [], []
    rows = [{'id': 1, 'name': 'A', 'slug': 'a', 'parent': 0, 'count': 1}]
    tree = await fetch_woocommerce_category_tree(
        CategoryScope(Platform.WOOCOMMERCE, 'https://fixture.invalid'),
        limits=WooTreeLimits(requests=5, per_page=1), resolver=rebinding_resolver(calls),
        wire_transport=httpx.MockTransport(lambda r: wire.append(r) or httpx.Response(
            200, json=rows, headers={'x-wp-total': '3', 'x-wp-totalpages': '3'})))
    assert len(wire) == 1
    assert len(calls) >= 2
    assert tree.outcome != 'complete'


def _release():
    from shopextract.taxonomies.shopify.contracts import ShopifyReleaseSource
    return ShopifyReleaseSource('2025-01', 'a' * 40, 'b' * 64, 'c' * 64, 'd' * 64)


async def test_taxonomy_download_refuses_redirect_to_unlisted_host(monkeypatch, tmp_path):
    # #157: download.py has no resolver check by design (hostname allowlist + manual
    # redirects + pinned sha256). Show the allowlist itself, not source text.
    from shopextract.taxonomies.shopify.contracts import TaxonomyIntegrityError
    seen = []

    def handler(request):
        seen.append(request.url.host)
        return httpx.Response(302, headers={'location': 'https://evil.example/taxonomy.en.json.gz'})
    original = httpx.AsyncClient
    monkeypatch.setattr(download_module.httpx, 'AsyncClient',
        lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    with pytest.raises(TaxonomyIntegrityError):
        await download_module.download_shopify_taxonomy_release(_release(), staging_root=tmp_path)
    assert seen == ['github.com']


async def test_taxonomy_download_rejects_hash_mismatch(monkeypatch, tmp_path):
    # #157: the last guard. Bytes from an allowed host with the wrong digest are not kept.
    from shopextract.taxonomies.shopify.contracts import TaxonomyIntegrityError
    original = httpx.AsyncClient
    monkeypatch.setattr(download_module.httpx, 'AsyncClient',
        lambda **kw: original(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b'x')), **kw))
    with pytest.raises(TaxonomyIntegrityError):
        await download_module.download_shopify_taxonomy_release(_release(), staging_root=tmp_path)
    assert list(tmp_path.iterdir()) == []
