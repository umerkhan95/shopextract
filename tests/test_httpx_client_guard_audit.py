"""Every raw httpx.AsyncClient site must reject a URL that resolves to a private address."""
import asyncio
import hashlib

import httpx
import pytest

from shopextract._models import Platform
from shopextract._url_safety import UnsafeURLTarget
from shopextract.categories.contracts import CategoryScope
from shopextract.categories.woo_tree import WooTreeLimits, fetch_woocommerce_category_tree
from shopextract.taxonomies.shopify import download as download_module
from shopextract.taxonomies.shopify.contracts import ShopifyReleaseSource, TaxonomyIntegrityError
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


async def test_shopify_download_rejects_private_resolution(tmp_path, monkeypatch):
    sent = []
    real = download_module.async_client if hasattr(download_module, 'async_client') else None
    assert real is not None, 'download must build its client with async_client'

    def private_client(**kwargs):
        return real(resolver=lambda host, port: [(0, 0, 0, '', (PRIVATE, port))],
            wire_transport=httpx.MockTransport(lambda request: sent.append(request) or httpx.Response(200, content=b'x')),
            **kwargs)
    monkeypatch.setattr(download_module, 'async_client', private_client)
    source = ShopifyReleaseSource('fixture', '0' * 40, *(hashlib.sha256(b'x').hexdigest(),) * 3)
    with pytest.raises(TaxonomyIntegrityError) as caught:
        await download_module.download_shopify_taxonomy_release(source, staging_root=tmp_path)
    assert isinstance(caught.value.__cause__, UnsafeURLTarget)
    assert sent == []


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
    wire = []

    async def private(host, context):
        return [PRIVATE]
    tree = await fetch_woocommerce_category_tree(
        CategoryScope(Platform.WOOCOMMERCE, 'https://fixture.invalid'),
        limits=WooTreeLimits(requests=1), resolver=private,
        wire_transport=httpx.MockTransport(lambda r: wire.append(r) or httpx.Response(200, json=[])))
    assert wire == [] and tree.outcome != 'complete'
