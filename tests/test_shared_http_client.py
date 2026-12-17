"""#151: one guarded HTTP client serves a whole crawl batch."""
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import shopextract._url_safety as safety
from shopextract._extract import extract
from shopextract._models import Platform
from shopextract.extractors.unified import UnifiedCrawlExtractor

HOSTS = ("93.184.216.34", "93.184.216.35")


def page(n):
    return ('<html><head><title>Item %d</title><script type="application/ld+json">'
            '{"@type":"Product","name":"Item %d","description":"Long enough description for item %d",'
            '"image":"https://93.184.216.34/i%d.png","sku":"S%d",'
            '"offers":{"price":"%d.50","priceCurrency":"EUR","availability":"InStock"}}'
            '</script></head><body></body></html>') % (n, n, n, n, n, n + 1)


@pytest.fixture
def wire(monkeypatch):
    seen = {"cookies": [], "clients": [], "urls": []}

    def handler(request):
        seen["urls"].append(str(request.url))
        seen["cookies"].append((request.url.host, request.headers.get("cookie")))
        n = int(request.url.path.rsplit("/", 1)[-1] or 0) if request.url.path.startswith("/p/") else 0
        return httpx.Response(200, text=page(n), headers={"set-cookie": "sid=%s; Path=/" % request.url.host})

    real = safety.async_client

    def counting(**kwargs):
        client = real(wire_transport=httpx.MockTransport(handler), **kwargs)
        seen["clients"].append(client)
        return client

    monkeypatch.setattr(safety, "async_client", counting)
    import shopextract.extractors.unified as unified
    monkeypatch.setattr(unified, "async_client",
                        lambda **k: pytest.fail("a client was built per URL"))
    return seen


def urls(count, hosts=HOSTS[:1]):
    return ["https://%s/p/%d" % (hosts[i % len(hosts)], i) for i in range(count)]


async def run(found):
    with patch("shopextract._extract._try_api_extraction", AsyncMock(return_value=None)), \
         patch("shopextract._discover.discover", AsyncMock(return_value=found)):
        return await extract("https://93.184.216.34/", platform=Platform.GENERIC, max_urls=50)


async def test_batch_builds_one_fetch_client_and_closes_it(wire):
    result = await run(urls(20))
    assert len(result.products) == 20
    fetch_clients = [c for c in wire["clients"] if c.follow_redirects]
    assert len(fetch_clients) == 1
    assert fetch_clients[0].is_closed
    assert fetch_clients[0].headers["user-agent"]


async def test_cookie_set_by_one_url_is_not_sent_for_another(wire):
    """#161: every page sets a cookie, so any fetch order would show a leak."""
    result = await run(urls(20, HOSTS))
    assert len(result.products) == 20
    assert wire["cookies"]
    assert [cookie for _, cookie in wire["cookies"] if cookie] == []


def _patched(monkeypatch, handler):
    monkeypatch.setattr(safety, "async_client",
                        lambda **kw: _real(wire_transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr("shopextract._extract.browser_allowed", lambda: False)


async def test_cookie_set_during_redirect_chain_reaches_next_hop(monkeypatch):
    """#154: a cookie-gated redirect still loads; #162: loop shape /p -> /p2 -> /p."""
    first_hops = []

    def handler(request):
        n = request.url.path.rsplit("/", 1)[-1]
        cookie = request.headers.get("cookie") or ""
        if request.url.path.startswith("/p/"):
            first_hops.append(request.headers.get("cookie"))
            if "consent=1" in cookie:
                return httpx.Response(200, text=page(int(n)))
            return httpx.Response(302, headers={"location": "/q/" + n,
                                                "set-cookie": "consent=1; Path=/"})
        return httpx.Response(302, headers={"location": "/p/" + n})

    _patched(monkeypatch, handler)
    result = await run(urls(3))
    assert len(result.products) == 3
    assert first_hops.count(None) == 3  # no URL starts with a cookie (#161)
    assert first_hops.count("consent=1") == 3  # the loop's return hop carries it


async def test_cookie_from_host_a_redirect_is_not_sent_to_host_b(monkeypatch):
    """#169: the cross-host check that can fail."""
    seen = []

    def handler(request):
        seen.append((request.url.host, request.headers.get("cookie")))
        if request.url.host == HOSTS[0]:
            return httpx.Response(302, headers={"location": "https://%s/ok/1" % HOSTS[1],
                                                "set-cookie": "sid=a; Path=/"})
        return httpx.Response(200, text=page(1))

    _patched(monkeypatch, handler)
    result = await run(["https://%s/p/1" % HOSTS[0], "https://%s/p/2" % HOSTS[0]])
    assert result.products
    assert (HOSTS[1], None) in seen
    assert all(cookie is None for host, cookie in seen if host == HOSTS[1])


async def test_redirect_to_private_address_is_blocked_with_default_jar(monkeypatch):
    """#162: the per-fetch jar must not bypass the guarded transport."""
    reached = []

    def handler(request):
        reached.append(request.url.host)
        return httpx.Response(302, headers={"location": "http://10.0.0.5/admin",
                                            "set-cookie": "a=b; Path=/"})

    _patched(monkeypatch, handler)
    ex = UnifiedCrawlExtractor(http_client=safety.async_client(follow_redirects=True))
    assert await ex._fetch_html_httpx("https://%s/p/1" % HOSTS[0]) is None
    assert "10.0.0.5" not in reached


async def test_one_url_failing_keeps_the_rest_and_closes_client_after_batch(wire, monkeypatch):
    def handler(request):
        if request.url.path == "/p/3":
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(200, text=page(int(request.url.path.rsplit("/", 1)[-1])))

    monkeypatch.setattr(safety, "async_client", lambda **kw: wire["clients"].append(
        c := _real(wire_transport=httpx.MockTransport(handler), **kw)) or c)
    monkeypatch.setattr("shopextract._extract.browser_allowed", lambda: False)
    result = await run(urls(8))
    assert len(result.products) == 7
    fetch_clients = [c for c in wire["clients"] if c.follow_redirects]
    assert len(fetch_clients) == 1 and fetch_clients[0].is_closed


_real = safety.async_client


async def test_client_closed_when_batch_raises(wire):
    with patch("shopextract._extract._extract_batch_concurrent",
               AsyncMock(side_effect=RuntimeError("boom"))):
        with pytest.raises(RuntimeError):
            await run(urls(5))
    fetch_clients = [c for c in wire["clients"] if c.follow_redirects]
    assert len(fetch_clients) == 1 and fetch_clients[0].is_closed


async def test_shared_client_still_blocks_redirect_to_private_address(monkeypatch):
    hit = []

    def handler(request):
        hit.append(request.url.host)
        return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})

    client = safety.async_client(follow_redirects=True, wire_transport=httpx.MockTransport(handler))
    async with client:
        assert await UnifiedCrawlExtractor(http_client=client)._fetch_html_httpx(
            "https://93.184.216.34/p/1") is None
    assert "127.0.0.1" not in hit
